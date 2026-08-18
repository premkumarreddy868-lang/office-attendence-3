import os
from datetime import datetime, date
from contextlib import contextmanager
from typing import Optional

import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

DATABASE_URL = os.environ.get("DATABASE_URL")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "change-me")  # set this in Render env vars

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is not set. "
        "Set it to your Neon Postgres connection string in Render's Environment tab."
    )

app = FastAPI(title="Office Attendance")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                id SERIAL PRIMARY KEY,
                employee_id INTEGER NOT NULL REFERENCES employees(id),
                att_date DATE NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('present','absent')),
                marked_at TEXT NOT NULL,
                UNIQUE(employee_id, att_date)
            )
        """)


init_db()


# ---------- Schemas ----------

class MarkRequest(BaseModel):
    employee_id: int
    status: str  # "present" or "absent"


class EmployeeRequest(BaseModel):
    name: str


# ---------- Employee endpoints ----------

@app.get("/api/employees")
def list_employees():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name FROM employees WHERE active = 1 ORDER BY name")
        return [dict(r) for r in cur.fetchall()]


@app.post("/api/admin/employees")
def add_employee(req: EmployeeRequest, x_admin_key: Optional[str] = Header(None)):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Invalid admin key")
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name required")
    with get_db() as conn:
        cur = conn.cursor()
        try:
            cur.execute("INSERT INTO employees (name) VALUES (%s)", (name,))
        except psycopg2.errors.UniqueViolation:
            raise HTTPException(status_code=400, detail="Employee already exists")
    return {"ok": True}


@app.delete("/api/admin/employees/{employee_id}")
def remove_employee(employee_id: int, x_admin_key: Optional[str] = Header(None)):
    if x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Invalid admin key")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE employees SET active = 0 WHERE id = %s", (employee_id,))
    return {"ok": True}


# ---------- Attendance endpoints ----------

@app.post("/api/mark")
def mark_attendance(req: MarkRequest):
    if req.status not in ("present", "absent"):
        raise HTTPException(status_code=400, detail="status must be 'present' or 'absent'")
    today = date.today().isoformat()
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM employees WHERE id = %s AND active = 1", (req.employee_id,)
        )
        emp = cur.fetchone()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")
        cur.execute("""
            INSERT INTO attendance (employee_id, att_date, status, marked_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (employee_id, att_date)
            DO UPDATE SET status = EXCLUDED.status, marked_at = EXCLUDED.marked_at
        """, (req.employee_id, today, req.status, now))
    return {"ok": True, "date": today, "status": req.status}


@app.get("/api/today")
def today_status():
    today = date.today().isoformat()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT e.id as employee_id, e.name, a.status, a.marked_at
            FROM employees e
            LEFT JOIN attendance a ON a.employee_id = e.id AND a.att_date = %s
            WHERE e.active = 1
            ORDER BY e.name
        """, (today,))
        return {"date": today, "records": [dict(r) for r in cur.fetchall()]}


@app.get("/api/employee/{employee_id}/history")
def employee_history(employee_id: int):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, name FROM employees WHERE id = %s AND active = 1", (employee_id,)
        )
        emp = cur.fetchone()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")
        cur.execute("""
            SELECT att_date, status
            FROM attendance
            WHERE employee_id = %s
            ORDER BY att_date DESC
        """, (employee_id,))
        rows = cur.fetchall()
        records = [{"att_date": r["att_date"].isoformat(), "status": r["status"]} for r in rows]
        present_count = sum(1 for r in records if r["status"] == "present")
        absent_count = sum(1 for r in records if r["status"] == "absent")
        return {
            "employee_id": emp["id"],
            "name": emp["name"],
            "present_count": present_count,
            "absent_count": absent_count,
            "total_marked": len(records),
            "records": records,
        }


@app.get("/api/day")
def day_detail(day: str):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT e.name, a.status, a.marked_at
            FROM employees e
            LEFT JOIN attendance a ON a.employee_id = e.id AND a.att_date = %s
            WHERE e.active = 1
            ORDER BY e.name
        """, (day,))
        return {"date": day, "records": [dict(r) for r in cur.fetchall()]}


# ---------- Serve frontend ----------

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def index():
    return FileResponse("static/index.html")
