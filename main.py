import os
import secrets
from contextlib import contextmanager
from datetime import datetime, date, timedelta, timezone
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

DATABASE_URL = os.environ.get("DATABASE_URL")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "change-me")  # set a strong one in Render env vars
LEAVE_QUOTA = int(os.environ.get("LEAVE_QUOTA", "24"))  # leaves per calendar year

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is not set. "
        "Set it to your Neon Postgres connection string in Render's Environment tab."
    )

# Render servers run on UTC. Use India time so "today" is correct for the office.
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist() -> date:
    return now_ist().date()


def is_admin(key: Optional[str]) -> bool:
    if not key:
        return False
    return secrets.compare_digest(key.encode(), ADMIN_KEY.encode())


def require_admin(key: Optional[str]):
    if not is_admin(key):
        raise HTTPException(status_code=403, detail="Invalid admin key")


app = FastAPI(title="softlynx Attendance")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@contextmanager
def get_db():
    conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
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
        # New: reason for leave. Safe on an existing database; old rows keep reason = NULL.
        cur.execute("ALTER TABLE attendance ADD COLUMN IF NOT EXISTS reason TEXT")


init_db()


# ---------- Schemas ----------

class MarkRequest(BaseModel):
    employee_id: int
    status: str  # "present" or "absent"
    reason: Optional[str] = None


class EmployeeRequest(BaseModel):
    name: str


def year_range(year: int):
    if year < 2000 or year > 2100:
        raise HTTPException(status_code=400, detail="Year out of range")
    return date(year, 1, 1), date(year + 1, 1, 1)


# ---------- Employee endpoints ----------

@app.get("/api/employees")
def list_employees():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name FROM employees WHERE active = 1 ORDER BY name")
        return [dict(r) for r in cur.fetchall()]


@app.post("/api/admin/employees")
def add_employee(req: EmployeeRequest, x_admin_key: Optional[str] = Header(None)):
    require_admin(x_admin_key)
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name required")
    with get_db() as conn:
        cur = conn.cursor()
        try:
            cur.execute("INSERT INTO employees (name) VALUES (%s)", (name,))
        except psycopg.errors.UniqueViolation:
            raise HTTPException(status_code=400, detail="Employee already exists")
    return {"ok": True}


@app.delete("/api/admin/employees/{employee_id}")
def remove_employee(employee_id: int, x_admin_key: Optional[str] = Header(None)):
    require_admin(x_admin_key)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE employees SET active = 0 WHERE id = %s", (employee_id,))
    return {"ok": True}


# ---------- Attendance ----------

@app.post("/api/mark")
def mark_attendance(req: MarkRequest):
    if req.status not in ("present", "absent"):
        raise HTTPException(status_code=400, detail="status must be 'present' or 'absent'")

    reason = (req.reason or "").strip()
    if req.status == "absent":
        if len(reason) < 3:
            raise HTTPException(status_code=400, detail="Please enter a reason for your leave.")
        reason = reason[:300]
    else:
        reason = None

    today = today_ist()
    now = now_ist().isoformat(timespec="seconds")
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM employees WHERE id = %s AND active = 1", (req.employee_id,)
        )
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Employee not found")
        cur.execute("""
            INSERT INTO attendance (employee_id, att_date, status, marked_at, reason)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (employee_id, att_date)
            DO UPDATE SET status = EXCLUDED.status,
                          marked_at = EXCLUDED.marked_at,
                          reason = EXCLUDED.reason
        """, (req.employee_id, today, req.status, now, reason))
    return {"ok": True, "date": today.isoformat(), "status": req.status}


@app.get("/api/summary")
def summary(year: Optional[int] = None):
    """Public: leave counts per person (no reasons) plus today's totals."""
    today = today_ist()
    year = year or today.year
    start, end = year_range(year)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT e.id, e.name,
                   COALESCE(SUM(CASE WHEN a.status = 'present' THEN 1 ELSE 0 END), 0) AS present,
                   COALESCE(SUM(CASE WHEN a.status = 'absent' THEN 1 ELSE 0 END), 0) AS leave_taken
            FROM employees e
            LEFT JOIN attendance a
                   ON a.employee_id = e.id AND a.att_date >= %s AND a.att_date < %s
            WHERE e.active = 1
            GROUP BY e.id, e.name
            ORDER BY e.name
        """, (start, end))
        employees = []
        for r in cur.fetchall():
            taken = int(r["leave_taken"])
            employees.append({
                "id": r["id"],
                "name": r["name"],
                "present": int(r["present"]),
                "leave_taken": taken,
                "leave_remaining": max(LEAVE_QUOTA - taken, 0),
                "over_by": max(taken - LEAVE_QUOTA, 0),
            })

        cur.execute("""
            SELECT a.status, COUNT(*) AS n
            FROM attendance a JOIN employees e ON e.id = a.employee_id
            WHERE a.att_date = %s AND e.active = 1
            GROUP BY a.status
        """, (today,))
        counts = {r["status"]: int(r["n"]) for r in cur.fetchall()}

    total = len(employees)
    present_today = counts.get("present", 0)
    absent_today = counts.get("absent", 0)
    return {
        "year": year,
        "quota": LEAVE_QUOTA,
        "today": {
            "date": today.isoformat(),
            "total": total,
            "present": present_today,
            "absent": absent_today,
            "not_marked": max(total - present_today - absent_today, 0),
        },
        "employees": employees,
    }


@app.get("/api/employee/{employee_id}/history")
def employee_history(employee_id: int, x_admin_key: Optional[str] = Header(None)):
    admin = is_admin(x_admin_key)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, name FROM employees WHERE id = %s AND active = 1", (employee_id,)
        )
        emp = cur.fetchone()
        if not emp:
            raise HTTPException(status_code=404, detail="Employee not found")
        cur.execute("""
            SELECT att_date, status, reason
            FROM attendance
            WHERE employee_id = %s
            ORDER BY att_date DESC
        """, (employee_id,))
        records = []
        for r in cur.fetchall():
            rec = {"att_date": r["att_date"].isoformat(), "status": r["status"]}
            if admin:  # reasons are private: only returned with the admin key
                rec["reason"] = r["reason"]
            records.append(rec)
    return {
        "employee_id": emp["id"],
        "name": emp["name"],
        "quota": LEAVE_QUOTA,
        "reasons_visible": admin,
        "records": records,
    }


@app.get("/api/admin/dashboard")
def admin_dashboard(year: Optional[int] = None, x_admin_key: Optional[str] = Header(None)):
    require_admin(x_admin_key)
    data = summary(year)
    start, end = year_range(data["year"])
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT employee_id, att_date, reason
            FROM attendance
            WHERE status = 'absent' AND att_date >= %s AND att_date < %s
            ORDER BY att_date DESC
        """, (start, end))
        leaves = {}
        for r in cur.fetchall():
            leaves.setdefault(r["employee_id"], []).append({
                "date": r["att_date"].isoformat(),
                "reason": r["reason"] or "No reason recorded",
            })
    for e in data["employees"]:
        e["leaves"] = leaves.get(e["id"], [])
    return data


# ---------- Serve frontend ----------

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
def index():
    return FileResponse("static/index.html")
