# Tomato Live

FastAPI food-delivery demo with PostgreSQL, Redis GEO, asynchronous rider
dispatch, live order tracking, signed mock-payment webhooks, and order-grounded
support tools.

## Features and verification status

| Requirement | Status |
|---|---|
| JWT authentication, customer/restaurant/rider/admin roles, validation, consistent error shape | Implemented; automated tests pass |
| Legal order transitions, payment gate, idempotency with `Idempotency-Key` | Implemented; automated tests pass |
| Redis GEO rider pings and 60-second offline handling | Implemented; automated tests pass |
| Nearest-rider dispatch, 30-second offers, capacity and assignment checks | Implemented and tested; multi-instance contention still needs stronger database-level uniqueness/locking |
| SSE/WebSocket tracking and live ETA updates | Implemented; automated tests and browser flow pass |
| HMAC payment webhook and event idempotency | Implemented for the mock provider; automated tests pass |
| Order support and delay classification | Grounded deterministic fallback tested; optional LLM prose is not independently verified |

The current test run completed on 2026-12-24: **27 passed**. A local Docker
browser smoke flow completed order creation, mock payment, rider assignment,
pickup, GPS update, delivery, SSE updates, and a support query. This is
development evidence, not a production certification.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for diagrams, data model, and trade-offs.

## Run locally with Docker

Requirements: Docker Desktop with Compose.

1. Copy `.env.example` to `.env`.
2. Replace the placeholder values for `POSTGRES_PASSWORD`, `JWT_SECRET`,
   `PAYMENT_WEBHOOK_SECRET`, and `ADMIN_BOOTSTRAP_KEY` with private random
   values. Keep `POSTGRES_PASSWORD` URL-safe (letters and numbers).
3. Start the stack:

   ```powershell
   docker compose up --build
   ```

4. Open <http://localhost:8000/> or <http://localhost:8000/docs>.
   Health check: <http://localhost:8000/health>.

Do not commit `.env`; it is ignored by Git and excluded from the Docker build.
For local development only, set `ENABLE_EVAL_HOOKS=true` in `.env` to enable
the **Seed Live City** demo button. Leave it disabled for any public deployment.
The evaluation endpoint creates actors and returns their tokens.

## Run tests

Use Python 3.11+:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q
```

Tests create disposable users, orders, riders, and payment events in an isolated
SQLite database with FakeRedis. No permanent test credentials are shared. For a
manual API login, create a disposable account using `POST /api/auth/register`;
the response contains its access token and actor ID.

## First admin

Set a private `ADMIN_BOOTSTRAP_KEY` before starting the service. Call
`POST /api/auth/bootstrap-admin` once with that value in the
`X-Admin-Bootstrap-Key` header. The key is not a user password and must not be
published. Public admin registration is rejected.

## API endpoints

- `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`
- `POST /api/auth/bootstrap-admin`
- `POST /api/orders` (optional `Idempotency-Key` header)
- `GET /api/orders`, `GET /api/orders/{id}`
- `POST /api/orders/{id}/status`
- `POST /api/restaurants/{id}/menu`, `GET /api/restaurants/{id}/menu`
- `POST /api/riders` (admin only)
- `POST /api/riders/{id}/location`
- `GET /api/riders/{id}/offers`
- `POST /api/riders/{id}/offers/{offerId}/accept`
- `POST /api/riders/{id}/offers/{offerId}/reject`
- `GET /api/orders/{id}/track` (SSE)
- `WS /ws/orders/{id}/track`
- `POST /api/payments/webhook`
- `POST /api/payments/mock-success` (development and eval hooks only)
- `POST /api/support/ask`
- `GET /api/support/ops/delays` (admin only)
- `POST /api/eval/actors` (disabled by default; trusted local testing only)

The support tools keep these exact names: `get_order_status`,
`get_rider_location_and_eta`, `get_dispatch_history`, and
`classify_delay_reason`.

## Vercel + Render deployment

Vercel hosts the static browser UI. `vercel.json` proxies its `/api`, `/health`,
and `/docs` requests to the Render API; `scripts/build-vercel.mjs` packages the
existing UI files without adding a frontend framework. The free Render Blueprint
(`render.yaml`) hosts FastAPI, PostgreSQL, and Redis-compatible Key Value. It
runs dispatch in the API process instead of a separate Celery worker, so it
supports a single-instance demo rather than production-scale background work.

Free Render services sleep after 15 minutes without traffic; free Postgres
expires after 30 days, and free Key Value data can be lost when it restarts.
The API uses the configured real payment webhook; mock payments and evaluation
actor seeding remain disabled. A successful payment webhook is required before
an order can enter dispatch.

After creating the Blueprint, set the Vercel rewrite destinations to the new
Render API URL and redeploy Vercel. The WebSocket endpoint is available
directly on the Render API; the browser console uses SSE through the Vercel
rewrite. The Blueprint generates private JWT, webhook, and admin-bootstrap
secrets.

The public API health check is `/health`; the browser app is served at `/`.
`OPENAI_API_KEY` is optional; without it, support uses the deterministic
order-data fallback.

## AI usage log

- AI assistance was used to implement and document the menu/rider APIs,
  authentication hardening, order dispatch, live tracking, payment webhook,
  and support workflows.
- The final local verification ran the project's automated tests and a
  browser-driven delivery flow; see the test evidence above.
- The runtime OpenAI integration is optional. No OpenAI key was configured for
  the reported local verification, so support used the deterministic grounded
  fallback and actual database/Redis tool data.
- No real customer records, credentials, or production secrets are included in
  this usage log or should be placed in this repository.
