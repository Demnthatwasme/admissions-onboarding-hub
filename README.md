# Admissions & Onboarding Automation Hub

An end-to-end admissions intake, payment webhook, mentor-matching, and internal operations portal built for EdTech startup workflows. Replaces fragile manual spreadsheets with a transactional SQLite/FastAPI core, HMAC-verified idempotent webhooks, a vanilla HTML/JS portal for non-technical teams, and an outbound webhook bridge for **n8n / Make.com / Zapier**.

## Architecture

```mermaid
flowchart LR
    A["Application Form<br/>(HTML/CSS/JS)"] -->|"POST /apply"| B["FastAPI Backend"]
    P["Payment Provider<br/>(Stripe/Razorpay)"] -->|"POST /webhooks/payment<br/>(HMAC-SHA256 + event_id)"| B
    O["Ops Portal (/ops)<br/>(HTML/CSS/JS)"] -->|"GET /admin/dashboard<br/>POST /admin/mentors<br/>POST /retry-onboarding"| B
    B --> D[("SQLite DB<br/>students · mentors<br/>payments · automation_logs")]
    B -->|"Post-commit JSON event<br/>(non-blocking fallback)"| W["n8n / Make.com / Slack<br/>(Google Sheets CRM + Email)"]
```

## Key Engineering Guarantees

- **Idempotent Payment Processing:** `payments.event_id` is enforced `UNIQUE` at the database level *and* checked inside an explicit `BEGIN IMMEDIATE` transaction. Duplicate webhook retries return `200 {"outcome": "already_processed"}` without double-charging or re-assigning mentors.
- **HMAC-SHA256 Webhook Security:** `POST /webhooks/payment` verifies `X-Webhook-Signature` against raw request bytes using constant-time `hmac.compare_digest` before touching the database. Invalid attempts return `401` and are recorded in `automation_logs`.
- **Capacity-Aware Load Balancing:** Automatic mentor assignment picks the least-loaded mentor for the student's track (`COUNT(enrolled) < max_students`). If all mentors in a track are full, the student transitions to `onboarding_failed` for safe one-click retry once ops adds capacity.
- **Graceful Downstream Automation Failure:** Lifecycle events (`student_applied`, `student_enrolled`, `payment_failed`, `onboarding_failed`) dispatch to `OUTBOUND_WEBHOOK_URL` *after* the DB commit. Outages are logged as `error` rows without rolling back student records.
- **Non-Technical Ops Visibility:** `/ops` shows live KPIs, mentor capacity bars, payment history, error-filtered audit logs, one-click retry/simulation actions, and formula-safe CSV log export.
- **XSS & SQL Injection Protection:** Parameterized SQLite queries (`?`) throughout backend and HTML escaping (`escapeHtml`) across frontend DOM rendering.

## Quickstart

```bash
cd admissions-hub
python3 -m venv .venv        # or: uv venv
source .venv/bin/activate
pip install -r requirements.txt   # or: uv pip install -r requirements.txt

uvicorn main:app --reload
```

Open:
- **Application Form:** `http://127.0.0.1:8000/`
- **Internal Ops Portal:** `http://127.0.0.1:8000/ops`
- **Interactive API Docs:** `http://127.0.0.1:8000/docs`

Run tests:
```bash
pytest -v
```

## API Reference

| Method & Path | Purpose |
| :--- | :--- |
| `GET /health` | Liveness + SQLite connectivity check |
| `POST /apply` | Validate & save a new lead (`201`, or `409` on duplicate email) |
| `POST /webhooks/payment` | HMAC-verified, idempotent payment handler + mentor matcher |
| `GET /admin/dashboard` | Summary KPIs, students, mentors, payments, logs (`?log_status=error`) |
| `POST /admin/mentors` | Add a new mentor with track and student capacity |
| `POST /admin/students/{id}/retry-onboarding` | Retry mentor assignment for `onboarding_failed` students |
| `POST /admin/simulate-payment/{id}` | Ops demo action running a signed webhook through the real processor |
| `GET /admin/logs/export` | Download `automation_logs.csv` for spreadsheet reporting |

### Testing a Signed Webhook with `curl`

```bash
BODY='{"event_id":"evt_demo_1","student_email":"riya@example.com","amount_usd":499,"status":"succeeded"}'
SIG=$(python3 -c "import hmac,hashlib; print('sha256='+hmac.new(b'dev-webhook-secret', b'''$BODY''', hashlib.sha256).hexdigest())")

curl -X POST http://127.0.0.1:8000/webhooks/payment \
  -H "Content-Type: application/json" \
  -H "X-Webhook-Signature: $SIG" \
  -d "$BODY"
```

Run it twice with the same `event_id` to verify `already_processed`.

## Non-Technical Ops SOP

1. **When a student gets stuck in `onboarding_failed`:**
   - Open `/ops` → scroll to **Mentor Capacity** → verify the track is `Full`.
   - Use **Add Mentor** to add capacity (name, email, track, max students).
   - Click **Retry Onboarding** next to the student. Status switches to `enrolled` and logs update automatically.
2. **When an automation looks missing (CRM row / welcome email):**
   - Open `/ops` → **Automation Logs** → click **Errors Only**.
   - Check `webhook_dispatch` or `webhook_signature` entries, or click **Export Logs CSV** to share with engineering.
3. **Connecting n8n / Make.com / Slack:**
   - Import `n8n_workflow_sample.json` into n8n (or create a Custom Webhook in Make.com).
   - Set `OUTBOUND_WEBHOOK_URL` to your webhook URL and restart the server.

## Configuration

See `.env.example`:
- `WEBHOOK_SECRET` (default: `dev-webhook-secret`)
- `ENFORCE_WEBHOOK_SIGNATURE` (default: `true`)
- `OUTBOUND_WEBHOOK_URL` (optional; dry-run logged when blank)
- `ADMISSIONS_DB_PATH` (optional; defaults to `app.db`)

## Trade-offs & Production Roadmap

- **SQLite → PostgreSQL:** SQLite with `BEGIN IMMEDIATE` is ideal for zero-setup demos and single-instance deployments; multi-worker production would swap in Postgres with row-level locks (`SELECT ... FOR UPDATE`).
- **Synchronous Outbound Dispatch → Task Queue:** Outbound webhooks currently run with a 3s timeout post-commit; moving to a background queue (e.g., Celery/Redis or FastAPI worker + exponential backoff retries) improves tail latency under spikes.
- **Admin Authentication:** `/admin/*` endpoints are open for local demo simplicity; production requires SSO/RBAC or API-key auth plus HTTPS.
- **Live Provider Adapter:** Replace the canonical payload parser with Stripe/Razorpay event adapters and rotated secrets from a secret manager.
