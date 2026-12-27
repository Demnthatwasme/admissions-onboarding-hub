import csv
import io
import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from automation import (
    dispatch_outbound_webhook,
    is_signature_required,
    sign_payload,
    verify_webhook_signature,
)
from db import get_connection, init_db

FRONTEND_DIR = Path(__file__).parent / "frontend"
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
Track = Literal["AI/ML", "Web Dev"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Admissions & Onboarding Automation Hub",
    description=(
        "End-to-end EdTech admissions intake, signed/idempotent payment webhooks, "
        "capacity-aware mentor matching, and non-technical ops portal."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class StudentApply(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., pattern=EMAIL_PATTERN)
    track: Track


class PaymentWebhook(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    event_id: str = Field(..., min_length=3, max_length=100)
    student_email: str = Field(..., pattern=EMAIL_PATTERN)
    amount_usd: float = Field(..., gt=0, le=100_000)
    status: Literal["succeeded", "failed"] = "succeeded"


class SimulatePaymentRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    amount_usd: float = Field(default=499.0, gt=0, le=100_000)
    status: Literal["succeeded", "failed"] = "succeeded"
    event_id: str | None = Field(default=None, min_length=3, max_length=100)


class MentorCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., pattern=EMAIL_PATTERN)
    track: Track
    max_students: int = Field(..., ge=1, le=50)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def log_event(
    conn: sqlite3.Connection,
    student_id: int | None,
    action: str,
    status_value: Literal["ok", "error"],
    message: str,
) -> None:
    conn.execute(
        """
        INSERT INTO automation_logs (student_id, action, status, message)
        VALUES (?, ?, ?, ?)
        """,
        (student_id, action, status_value, message),
    )


def record_outbound_dispatch(
    student_id: int | None,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch downstream automation webhook AFTER DB commit and record outcome."""
    ok, msg = dispatch_outbound_webhook(event_type, payload)
    conn = get_connection()
    try:
        log_event(conn, student_id, "webhook_dispatch", "ok" if ok else "error", msg)
        conn.commit()
    finally:
        conn.close()
    return {"ok": ok, "message": msg}


def find_available_mentor(
    conn: sqlite3.Connection,
    track: str,
) -> sqlite3.Row | None:
    """
    Pick the least-loaded mentor for the requested track with open capacity.
    Tie-break deterministically by mentor id.
    """
    return conn.execute(
        """
        SELECT
            m.id,
            m.name,
            m.email,
            m.track,
            m.max_students,
            COUNT(s.id) AS assigned_count
        FROM mentors m
        LEFT JOIN students s
            ON s.mentor_id = m.id
            AND s.status = 'enrolled'
        WHERE m.track = ?
        GROUP BY m.id
        HAVING COUNT(s.id) < m.max_students
        ORDER BY assigned_count ASC, m.id ASC
        LIMIT 1
        """,
        (track,),
    ).fetchone()


def fetch_student_with_mentor(
    conn: sqlite3.Connection,
    student_id: int,
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            s.id,
            s.name,
            s.email,
            s.track,
            s.status,
            s.mentor_id,
            m.name AS mentor_name,
            m.email AS mentor_email,
            s.created_at,
            s.updated_at
        FROM students s
        LEFT JOIN mentors m ON m.id = s.mentor_id
        WHERE s.id = ?
        """,
        (student_id,),
    ).fetchone()
    return dict(row)


def _csv_safe(value: Any) -> Any:
    """Guard against spreadsheet formula injection on exported CSV cells."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@"):
        return f"'{value}"
    return value


def process_payment_event(payload: PaymentWebhook) -> dict[str, Any]:
    """
    Core transactional payment processor shared by /webhooks/payment and
    /admin/simulate-payment/{student_id}.
    """
    email = payload.student_email.strip().lower()
    event_id = payload.event_id.strip()

    outbound_event: tuple[int, str, dict[str, Any]] | None = None
    result: dict[str, Any]

    conn = get_connection(explicit_transactions=True)
    try:
        conn.execute("BEGIN IMMEDIATE;")

        student = conn.execute(
            "SELECT * FROM students WHERE email = ?",
            (email,),
        ).fetchone()
        if student is None:
            log_event(
                conn,
                student_id=None,
                action="payment_webhook",
                status_value="error",
                message=f"Payment event '{event_id}' referenced unknown student: {email}",
            )
            conn.execute("COMMIT;")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No student application found for {email}.",
            )

        existing_payment = conn.execute(
            "SELECT * FROM payments WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_payment is not None:
            # Idempotency hit: acknowledge safely without side effects.
            log_event(
                conn,
                student_id=student["id"],
                action="payment_idempotent_skip",
                status_value="ok",
                message=f"Duplicate payment event '{event_id}' ignored safely.",
            )
            student_data = fetch_student_with_mentor(conn, student["id"])
            conn.execute("COMMIT;")
            return {
                "outcome": "already_processed",
                "event_id": event_id,
                "payment_status": existing_payment["status"],
                "student": student_data,
                "outbound_webhook": None,
            }

        try:
            conn.execute(
                """
                INSERT INTO payments (event_id, student_id, amount_usd, status)
                VALUES (?, ?, ?, ?)
                """,
                (event_id, student["id"], payload.amount_usd, payload.status),
            )
        except sqlite3.IntegrityError:
            # Secondary guard against concurrent duplicate delivery.
            student_data = fetch_student_with_mentor(conn, student["id"])
            conn.execute("ROLLBACK;")
            return {
                "outcome": "already_processed",
                "event_id": event_id,
                "payment_status": payload.status,
                "student": student_data,
                "outbound_webhook": None,
            }

        if payload.status == "failed":
            log_event(
                conn,
                student_id=student["id"],
                action="payment_failed",
                status_value="error",
                message=(
                    f"Payment '{event_id}' (${payload.amount_usd:.2f}) failed; "
                    f"student remains '{student['status']}'."
                ),
            )
            student_data = fetch_student_with_mentor(conn, student["id"])
            conn.execute("COMMIT;")
            outbound_event = (
                student["id"],
                "payment_failed",
                {"event_id": event_id, "amount_usd": payload.amount_usd, "student": student_data},
            )
            result = {
                "outcome": "payment_failed",
                "event_id": event_id,
                "payment_status": "failed",
                "student": student_data,
            }
        elif student["status"] == "enrolled" and student["mentor_id"] is not None:
            log_event(
                conn,
                student_id=student["id"],
                action="payment_recorded",
                status_value="ok",
                message=(
                    f"Additional payment '{event_id}' (${payload.amount_usd:.2f}) recorded "
                    "for already-enrolled student."
                ),
            )
            student_data = fetch_student_with_mentor(conn, student["id"])
            conn.execute("COMMIT;")
            result = {
                "outcome": "already_enrolled",
                "event_id": event_id,
                "payment_status": "succeeded",
                "student": student_data,
            }
        else:
            mentor = find_available_mentor(conn, student["track"])
            if mentor is not None:
                conn.execute(
                    """
                    UPDATE students
                    SET status = 'enrolled', mentor_id = ?, updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (mentor["id"], student["id"]),
                )
                log_event(
                    conn,
                    student_id=student["id"],
                    action="student_enrolled",
                    status_value="ok",
                    message=(
                        f"Payment '{event_id}' (${payload.amount_usd:.2f}) succeeded; "
                        f"assigned mentor {mentor['name']} ({mentor['track']})."
                    ),
                )
                student_data = fetch_student_with_mentor(conn, student["id"])
                conn.execute("COMMIT;")
                outbound_event = (
                    student["id"],
                    "student_enrolled",
                    {
                        "event_id": event_id,
                        "amount_usd": payload.amount_usd,
                        "student": student_data,
                    },
                )
                result = {
                    "outcome": "enrolled",
                    "event_id": event_id,
                    "payment_status": "succeeded",
                    "student": student_data,
                }
            else:
                conn.execute(
                    """
                    UPDATE students
                    SET status = 'onboarding_failed', mentor_id = NULL, updated_at = datetime('now')
                    WHERE id = ?
                    """,
                    (student["id"],),
                )
                log_event(
                    conn,
                    student_id=student["id"],
                    action="mentor_assignment",
                    status_value="error",
                    message=(
                        f"Payment '{event_id}' succeeded, but no mentor capacity is available "
                        f"for track '{student['track']}'. Manual ops action required."
                    ),
                )
                student_data = fetch_student_with_mentor(conn, student["id"])
                conn.execute("COMMIT;")
                outbound_event = (
                    student["id"],
                    "onboarding_failed",
                    {
                        "event_id": event_id,
                        "reason": "no_mentor_capacity",
                        "student": student_data,
                    },
                )
                result = {
                    "outcome": "onboarding_failed",
                    "event_id": event_id,
                    "payment_status": "succeeded",
                    "student": student_data,
                }
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    if outbound_event is not None:
        sid, evt_type, evt_payload = outbound_event
        result["outbound_webhook"] = record_outbound_dispatch(sid, evt_type, evt_payload)
    else:
        result["outbound_webhook"] = None

    return result


# ---------------------------------------------------------------------------
# Frontend Pages
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def serve_apply_page():
    page = FRONTEND_DIR / "index.html"
    if not page.exists():
        return {"message": "Admissions & Onboarding Hub API is running. Visit /docs."}
    return FileResponse(page)


@app.get("/ops", include_in_schema=False)
def serve_ops_page():
    page = FRONTEND_DIR / "ops.html"
    if not page.exists():
        raise HTTPException(status_code=404, detail="Ops dashboard not found.")
    return FileResponse(page)


# ---------------------------------------------------------------------------
# Public & Webhook API Endpoints
# ---------------------------------------------------------------------------


@app.get("/health")
def health_check():
    conn = get_connection()
    try:
        conn.execute("SELECT 1;").fetchone()
        return {"status": "ok", "database": "connected"}
    finally:
        conn.close()


@app.post("/apply", status_code=status.HTTP_201_CREATED)
def apply_student(payload: StudentApply):
    email = payload.email.strip().lower()
    name = payload.name.strip()

    conn = get_connection()
    try:
        try:
            cursor = conn.execute(
                """
                INSERT INTO students (name, email, track, status)
                VALUES (?, ?, ?, 'lead')
                """,
                (name, email, payload.track),
            )
        except sqlite3.IntegrityError:
            log_event(
                conn,
                student_id=None,
                action="student_applied",
                status_value="error",
                message=f"Duplicate application rejected for email: {email}",
            )
            conn.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A student with this email has already applied.",
            )

        student_id = cursor.lastrowid
        log_event(
            conn,
            student_id=student_id,
            action="student_applied",
            status_value="ok",
            message=f"Lead created for {name} ({payload.track}).",
        )
        conn.commit()
        student_data = fetch_student_with_mentor(conn, student_id)
    finally:
        conn.close()

    # Dispatch outside the DB write transaction so slow/failed CRM sync never breaks intake.
    record_outbound_dispatch(student_id, "student_applied", {"student": student_data})
    return student_data


@app.post("/webhooks/payment")
async def payment_webhook(request: Request):
    raw_body = await request.body()

    if is_signature_required():
        signature = request.headers.get("X-Webhook-Signature")
        if not verify_webhook_signature(raw_body, signature):
            conn = get_connection()
            try:
                log_event(
                    conn,
                    student_id=None,
                    action="webhook_signature",
                    status_value="error",
                    message="Rejected payment webhook due to missing or invalid HMAC signature.",
                )
                conn.commit()
            finally:
                conn.close()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-Webhook-Signature header.",
            )

    try:
        payload = PaymentWebhook.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=json.loads(exc.json()),
        )

    return process_payment_event(payload)


# ---------------------------------------------------------------------------
# Internal Ops / Admin Endpoints
# ---------------------------------------------------------------------------


@app.get("/admin/dashboard")
def admin_dashboard(
    log_status: Literal["all", "ok", "error"] = Query(default="all"),
):
    conn = get_connection()
    try:
        students = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    s.id,
                    s.name,
                    s.email,
                    s.track,
                    s.status,
                    s.mentor_id,
                    m.name AS mentor_name,
                    m.email AS mentor_email,
                    s.created_at,
                    s.updated_at
                FROM students s
                LEFT JOIN mentors m ON m.id = s.mentor_id
                ORDER BY s.id DESC
                """
            ).fetchall()
        ]

        mentors = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    m.id,
                    m.name,
                    m.email,
                    m.track,
                    m.max_students,
                    COUNT(s.id) AS assigned_count,
                    (m.max_students - COUNT(s.id)) AS available_slots
                FROM mentors m
                LEFT JOIN students s
                    ON s.mentor_id = m.id
                    AND s.status = 'enrolled'
                GROUP BY m.id
                ORDER BY m.track ASC, m.id ASC
                """
            ).fetchall()
        ]

        payments = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    p.id,
                    p.event_id,
                    p.student_id,
                    s.name AS student_name,
                    s.email AS student_email,
                    p.amount_usd,
                    p.status,
                    p.received_at
                FROM payments p
                JOIN students s ON s.id = p.student_id
                ORDER BY p.id DESC
                """
            ).fetchall()
        ]

        if log_status == "all":
            logs_rows = conn.execute(
                """
                SELECT
                    l.id,
                    l.student_id,
                    s.email AS student_email,
                    l.action,
                    l.status,
                    l.message,
                    l.created_at
                FROM automation_logs l
                LEFT JOIN students s ON s.id = l.student_id
                ORDER BY l.id DESC
                LIMIT 100
                """
            ).fetchall()
        else:
            logs_rows = conn.execute(
                """
                SELECT
                    l.id,
                    l.student_id,
                    s.email AS student_email,
                    l.action,
                    l.status,
                    l.message,
                    l.created_at
                FROM automation_logs l
                LEFT JOIN students s ON s.id = l.student_id
                WHERE l.status = ?
                ORDER BY l.id DESC
                LIMIT 100
                """,
                (log_status,),
            ).fetchall()
        logs = [dict(r) for r in logs_rows]

        error_logs_count = conn.execute(
            "SELECT COUNT(*) FROM automation_logs WHERE status = 'error'"
        ).fetchone()[0]
        total_revenue = conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0) FROM payments WHERE status = 'succeeded'"
        ).fetchone()[0]

        summary = {
            "total_students": len(students),
            "leads": sum(1 for s in students if s["status"] == "lead"),
            "enrolled": sum(1 for s in students if s["status"] == "enrolled"),
            "onboarding_failed": sum(
                1 for s in students if s["status"] == "onboarding_failed"
            ),
            "total_mentors": len(mentors),
            "open_mentor_slots": sum(m["available_slots"] for m in mentors),
            "total_revenue_usd": round(float(total_revenue), 2),
            "error_logs": error_logs_count,
        }

        return {
            "summary": summary,
            "students": students,
            "mentors": mentors,
            "payments": payments,
            "automation_logs": logs,
        }
    finally:
        conn.close()


@app.post("/admin/mentors", status_code=status.HTTP_201_CREATED)
def add_mentor(payload: MentorCreate):
    email = payload.email.strip().lower()
    name = payload.name.strip()

    conn = get_connection()
    try:
        try:
            cursor = conn.execute(
                """
                INSERT INTO mentors (name, email, track, max_students)
                VALUES (?, ?, ?, ?)
                """,
                (name, email, payload.track, payload.max_students),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A mentor with this email already exists.",
            )

        mentor_id = cursor.lastrowid
        log_event(
            conn,
            student_id=None,
            action="mentor_added",
            status_value="ok",
            message=(
                f"Added mentor {name} ({payload.track}, capacity={payload.max_students})."
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM mentors WHERE id = ?", (mentor_id,)).fetchone()
        return dict(row)
    finally:
        conn.close()


@app.post("/admin/students/{student_id}/retry-onboarding")
def retry_onboarding(student_id: int):
    outbound_event: tuple[int, str, dict[str, Any]] | None = None
    result: dict[str, Any]

    conn = get_connection(explicit_transactions=True)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        student = conn.execute(
            "SELECT * FROM students WHERE id = ?",
            (student_id,),
        ).fetchone()
        if student is None:
            conn.execute("ROLLBACK;")
            raise HTTPException(status_code=404, detail="Student not found.")

        if student["status"] != "onboarding_failed":
            student_data = fetch_student_with_mentor(conn, student_id)
            conn.execute("COMMIT;")
            return {
                "outcome": "no_action_needed",
                "student": student_data,
                "outbound_webhook": None,
            }

        mentor = find_available_mentor(conn, student["track"])
        if mentor is None:
            log_event(
                conn,
                student_id=student_id,
                action="onboarding_retry",
                status_value="error",
                message=(
                    f"Retry failed: still no mentor capacity for track '{student['track']}'."
                ),
            )
            student_data = fetch_student_with_mentor(conn, student_id)
            conn.execute("COMMIT;")
            return {
                "outcome": "onboarding_failed",
                "student": student_data,
                "outbound_webhook": None,
            }

        conn.execute(
            """
            UPDATE students
            SET status = 'enrolled', mentor_id = ?, updated_at = datetime('now')
            WHERE id = ?
            """,
            (mentor["id"], student_id),
        )
        log_event(
            conn,
            student_id=student_id,
            action="onboarding_retry",
            status_value="ok",
            message=(
                f"Retry succeeded: assigned mentor {mentor['name']} ({mentor['track']})."
            ),
        )
        student_data = fetch_student_with_mentor(conn, student_id)
        conn.execute("COMMIT;")
        outbound_event = (
            student_id,
            "student_enrolled",
            {"retry": True, "student": student_data},
        )
        result = {"outcome": "enrolled", "student": student_data}
    except HTTPException:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    if outbound_event is not None:
        sid, evt_type, evt_payload = outbound_event
        result["outbound_webhook"] = record_outbound_dispatch(sid, evt_type, evt_payload)
    else:
        result["outbound_webhook"] = None

    return result


@app.post("/admin/simulate-payment/{student_id}")
def simulate_payment(student_id: int, payload: SimulatePaymentRequest):
    """
    Demo helper for the internal ops UI: generates a signed webhook payload and
    executes the exact same HMAC verification + transactional payment processor.
    """
    conn = get_connection()
    try:
        student = conn.execute(
            "SELECT * FROM students WHERE id = ?",
            (student_id,),
        ).fetchone()
        if student is None:
            raise HTTPException(status_code=404, detail="Student not found.")
    finally:
        conn.close()

    event_id = payload.event_id or f"sim_{uuid4().hex[:12]}"
    event = PaymentWebhook(
        event_id=event_id,
        student_email=student["email"],
        amount_usd=payload.amount_usd,
        status=payload.status,
    )
    raw_bytes = event.model_dump_json().encode("utf-8")
    signature = sign_payload(raw_bytes)
    if not verify_webhook_signature(raw_bytes, signature):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to verify simulated webhook signature.",
        )
    return process_payment_event(event)


@app.get("/admin/logs/export")
def export_logs_csv():
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT
                l.id,
                l.student_id,
                COALESCE(s.email, '') AS student_email,
                l.action,
                l.status,
                COALESCE(l.message, '') AS message,
                l.created_at
            FROM automation_logs l
            LEFT JOIN students s ON s.id = l.student_id
            ORDER BY l.id DESC
            """
        ).fetchall()
    finally:
        conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["id", "student_id", "student_email", "action", "status", "message", "created_at"]
    )
    for r in rows:
        writer.writerow([_csv_safe(r[col]) for col in r.keys()])

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="automation_logs.csv"'},
    )
