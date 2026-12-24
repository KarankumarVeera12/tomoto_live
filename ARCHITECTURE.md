# Architecture

## System overview

```mermaid
flowchart LR
    Browser[Customer / Restaurant / Rider browser]
    API[FastAPI API and static console]
    DB[(PostgreSQL)]
    Redis[(Redis GEO, heartbeat, Pub/Sub, Celery broker)]
    Worker[Celery dispatch and sweep worker]
    Pay[Mock payment provider]

    Browser -->|HTTPS REST and SSE| API
    API -->|orders, users, menus, offers, payment events| DB
    API -->|locations, rider search, tracking publish| Redis
    API -->|dispatch task| Redis
    Worker -->|consume and schedule tasks| Redis
    Worker -->|read/write dispatch state| DB
    Pay -->|signed webhook| API
    Redis -->|tracking events| API
    API -->|SSE status, location, ETA| Browser
```

In Docker Compose, PostgreSQL and Redis are real services and dispatch runs in
Celery. Tests use SQLite and FakeRedis with an in-process dispatch worker. The
Render Blueprint uses a web service, background worker, PostgreSQL, and a
Redis-compatible Key Value service.

## Data model

```mermaid
erDiagram
    USER ||--o| RESTAURANT : owns
    USER ||--o| RIDER : operates
    USER ||--o{ ORDER : places
    RESTAURANT ||--o{ MENU_ITEM : offers
    RESTAURANT ||--o{ ORDER : receives
    RIDER ||--o{ ORDER : assigned
    ORDER ||--o{ DISPATCH_OFFER : offered
    RIDER ||--o{ DISPATCH_OFFER : receives
    ORDER ||--o{ PAYMENT_EVENT : paid_by
```

- **User** stores the login identity, password hash, and role.
- **Restaurant** and **Rider** are role-specific actor records linked to a user.
- **MenuItem** belongs to a restaurant.
- **Order** stores customer, restaurant, optional assigned rider, lifecycle and
  payment states, item snapshot, coordinates, ETA, and idempotency metadata.
- **DispatchOffer** records the rider/order offer history and its expiry state.
- **PaymentEvent** deduplicates signed provider webhook events.

## Important flows

1. A customer creates an order with an optional `Idempotency-Key`. The order
   begins in `PLACED` / `PENDING`.
2. The signed payment webhook is verified and deduplicated. Successful payment
   moves the order to `ACCEPTED`.
3. Restaurant changes it to `READY`; dispatch queues work for Celery.
4. Dispatch searches for the nearest fresh, available rider and creates a
   30-second offer. Rider acceptance atomically claims the order and capacity.
5. Rider pings update Redis GEO/heartbeat and persisted last-known coordinates.
   The tracking endpoint streams order, rider location, and ETA changes.
6. Support tools read order, rider, dispatch, and delay data before answering.

## Trade-offs and limitations

- **PostgreSQL is the source of truth; Redis is the fast location/queue layer.**
  Rider location is also persisted to PostgreSQL for freshness fallback, trading
  extra writes for simpler recovery.
- **Redis GEO** makes nearby rider lookup efficient. The heartbeat TTL and
  periodic sweep mark silent riders offline after 60 seconds.
- **SSE** is used for browser tracking because updates are server-to-client;
  WebSocket is also available. Redis Pub/Sub supports multiple API instances,
  but it is ephemeral and does not replay missed updates.
- **Dispatch safety** combines process-local locks, a short Redis lock, and
  conditional database updates for assignment and rider capacity. The current
  model does not add a database uniqueness constraint for one pending offer per
  order; high-contention multi-instance dispatch needs further hardening before
  a production SLA.
- **The payment provider is mocked.** HMAC validation and event idempotency are
  implemented, but no real payment processor is integrated.
- **AI support** uses verified internal tools and deterministic grounded answers
  when `OPENAI_API_KEY` is absent. If an LLM is enabled, its generated prose is
  not independently checked against the tool results; deterministic fallback
  is the safer default.
- **Evaluation actor seeding is disabled by default.** Enable it only in a
  trusted local environment; it creates actors and returns bearer tokens.
- The Render Blueprint provisions separate web/worker/DB/Redis services. Render
  may charge for these resources; check the dashboard's current pricing and
  review the deployment plan before provisioning.
