# Ticket Bridge

[![Tests](https://github.com/alexsantos/ticket-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/alexsantos/ticket-bridge/actions/workflows/tests.yml)
[![Docker image](https://github.com/alexsantos/ticket-bridge/actions/workflows/docker-publish.yml/badge.svg)](https://github.com/alexsantos/ticket-bridge/pkgs/container/ticket-bridge)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Lightweight ticket correlation service across multiple support applications,
designed to replace the "central hub" role that OSTicket used to play
implicitly when two (or more) teams used the same tool to track processes
between each other.

Each team keeps using its own operational support application. Ticket
Bridge sits in the middle: it receives creation/update events from one
system, maintains the correlation (`conversation_id`), and distributes
("fans out") the status change to every system currently subscribed to
that ticket's **topic** (a mandatory category like `INFRA`, `SPM`, or
`SALES` — see section 1).

### A concrete example

Two systems, one shared thread: a clinical system (`system_a`) flags that
a patient has no insurance on file; a patient registration/insurance
system (`system_b`) picks it up, verifies coverage, and reports back the
confirmed insurance number - almost like a chat, via the shared
`conversation_id`:

```
system_a → "Patient #4471 has no insurance on file"        (new)
system_b → "On it - contacting the insurer now."           (in_progress)
system_b → "The insurance number is now configured."       (resolved, metadata.insurance_number: "INS-2298104")
system_a → "Confirmed, patient record updated. Closing."   (closed)
```

Every message, on every topic, uses the exact same fixed shape (see
"Integration contract" below) - only the values, and whatever's in
`metadata`, differ. See [`examples/README.md`](examples/README.md) for
the full runnable walkthrough of this scenario, including a live-delivery
demo that lets you watch a real payload arrive over HTTP.

See **`CLAUDE.md`** for the full rationale behind the architecture decisions.

### What it looks like

The admin panel follows Apple's design language: a sidebar on the desktop,
a tab bar on a phone, automatic dark mode. Every conversation reads as a
thread, with a receipt for each system it was delivered to.

![Overview: failed deliveries, delivery counts and recent conversations](docs/screenshots/overview.jpg)

| A conversation, as a thread | …and in dark mode |
|---|---|
| ![A conversation between two systems, with delivery receipts under each message](docs/screenshots/conversation.jpg) | ![The same conversation in dark mode](docs/screenshots/conversation-dark.jpg) |
| **Deliveries**: what was sent where, and what failed | **One delivery**: why it failed, the exact payload, *Retry* |
| ![Deliveries list with delivered and failed entries](docs/screenshots/deliveries.jpg) | ![A failed delivery's detail sheet](docs/screenshots/delivery-detail.jpg) |
| **Setup**: a system's settings | **Simulator**: a stand-in system, like Messages |
| ![A system's settings sheet](docs/screenshots/system-settings.jpg) | ![The simulator showing the same conversation from one system's side](docs/screenshots/simulator.jpg) |

![The admin panel and the simulator on a phone](docs/screenshots/mobile.jpg)

---

## Integration contract

Every system that integrates with Ticket Bridge speaks the same fixed
contract - there is no per-system status mapping or payload template to
configure (see CLAUDE.md Decision 4). If your team is building the
adapter that connects your support tool to the bridge, this section is
everything you need.

### Canonical status vocabulary

Every `status` value, in both directions (what you send to the bridge and
what you receive from it), must be exactly one of these five:

| Status | Meaning |
|---|---|
| `new` | Ticket just created, not yet worked on |
| `in_progress` | Actively being worked on |
| `waiting_third_party` | Blocked on someone outside the two systems |
| `resolved` | Fix applied, pending confirmation/closure |
| `closed` | Done |

Your own system's internal statuses (`Open`, `NEW`, `In Progress`, etc.)
are **your** adapter's responsibility to translate to/from this list. The
bridge enforces this at the API boundary (`POST /api/v1/events` rejects
anything else with `422`) and at the database level (a `CHECK` constraint
on the stored status columns) - there is nothing to configure on the
bridge side.

### Outbound payload shape

When your system is subscribed to a topic (see section 1) and a ticket in
it is created or updated, your `base_url` receives exactly this shape -
identical for every system, always:

```json
{
  "event": "ticket.created",
  "conversation_id": "8a1ca7f4-0c8a-4e4d-843f-05c0ab201f07",
  "conversation_ref": "PATIENT_ADMIN-1042",
  "status": "new",
  "source_system": "system_a",
  "source_ref": "CASE-4471",
  "external_ref": null,
  "conversation_subject": "Patient #4471 - no insurance on file",
  "metadata": {"note": "Patient checked in without an insurance card - please verify coverage."}
}
```

- `event`: `"ticket.created"` the first time your system sees this
  conversation (you have no ticket of your own yet, so `external_ref` is
  `null`); `"ticket.updated"` every time after (referencing the ticket ref
  you yourself reported back the first time).
- `conversation_id` / `conversation_ref`: the conversation's ID, and a
  readable reference for it - `<topic_code>-<number>`, e.g.
  `PATIENT_ADMIN-1042`. Show the ref to people (in your ticket, in emails,
  on the phone) and use it to find the conversation in the admin panel.
  Keep `conversation_id` for calling the bridge: it's the only identifier
  `POST /api/v1/events` accepts. Neither ever changes. The number comes
  from one counter for the whole bridge, so a topic's numbers have gaps.
  Messages queued before 0.17.0 (e.g. an old failed delivery retried
  later) don't have `conversation_ref`, so don't require it.
- `source_system` / `source_ref`: which system and ticket ID originated
  this event - useful for cross-referencing even before you've linked
  your own ticket.
- `external_ref`: **your own** ticket ID for this conversation, once
  known - report it via `POST /api/v1/events` (below) so future updates
  include it.
- `metadata`: whatever structured data *you* attached to *your own* update
  via `POST /api/v1/events` (below) - forwarded as-is, per event, not
  accumulated across the conversation. This is where actual business data
  travels (e.g. a confirmed insurance number, a resolution note) - the
  bridge only enforces the shape around it (`status`, the IDs), never the
  contents of `metadata` itself. Two systems on the same topic need to
  agree between themselves on what keys they expect to find here - **check
  that topic's `description`** (`GET /api/v1/topics/{code}`, or
  *Setup › Topics* in the admin panel) first; that's the documented (not enforced) contract for
  `metadata` on that topic. See CLAUDE.md Decision 4.

### Receiving messages without a webhook

If your system can't expose a URL the bridge can reach - e.g. it runs in
a cloud that only allows outbound calls - ask the bridge's admin to set it
to **"It collects them"** (*Setup › Systems*, or `"delivery_mode":
"pull"`). The bridge then never calls you; your messages wait in an inbox
you read with your usual `X-API-Key`:

```
GET /api/v1/inbox?limit=50            → oldest first
{
  "items": [
    {"delivery_id": 123, "queued_at": "2026-10-29T10:15:02Z",
     "message": { …exactly the payload above… }}
  ],
  "has_more": false
}

POST /api/v1/inbox/ack                 ← once you've processed them
{"delivery_ids": [123]}
→ {"acknowledged": [123], "skipped": []}
```

A message stays in the inbox until you acknowledge it, so nothing is lost
if you crash halfway through a batch - you'll get it again next time.
That means you can see the same `delivery_id` twice: **process each
`delivery_id` once and acknowledge it again** (that's safe). While
`has_more` is true, acknowledge and call again. Poll every few seconds to a
minute - the bridge records each call, and its admin panel flags a system
that hasn't collected in 15 minutes. A system set to receive by webhook
gets `409` from the inbox, so a message is never both pushed and collected.
The simulator's *Collect them* mode (`simulator/README.md`) is a working
example.

### Reporting your own ticket / status changes

`POST /api/v1/events`, authenticated with your system's API key
(`X-API-Key` header):

```json
{
  "conversation_id": "8a1ca7f4-0c8a-4e4d-843f-05c0ab201f07",
  "external_ref": "INSVER-8842",
  "status": "resolved",
  "metadata": {
    "insurance_number": "INS-2298104",
    "note": "The insurance number is now configured."
  }
}
```

This is `system_b` reporting the third message from "A concrete example"
above - `conversation_id` is the thread `system_a` started; `external_ref`
is `system_b`'s own case ref, reported back the first time it linked
itself to this conversation. `conversation_id` is omitted only when
creating a brand-new ticket (in which case `topic_code` is required, and
your system must be subscribed to it - see `examples/README.md` step 1
for that call). `subject` and `metadata` are optional on every call -
`subject` is only meaningful at creation, `metadata` travels with
whichever specific update it's attached to. See
[`examples/README.md`](examples/README.md) for the full worked walkthrough
(two systems, both directions, plus a live-delivery demo you can run
locally).

---

## Credentials at a glance

There are only four credentials, and each one protects exactly one thing.
Every integrated system has its own pair - **one per direction**:

```mermaid
flowchart LR
    SYS["Integrated system<br/>(each one has its own ① and ②)"]
    BR["Ticket Bridge"]
    ADM["Admin<br/>(browser)"]
    ENV[".env<br/>SECRETS_ENCRYPTION_KEY"]
    DB[("Database")]

    SYS -- "① inbound API key<br/>X-API-Key on POST /api/v1/events" --> BR
    BR -- "② outbound secret<br/>in the configured header, on every delivery" --> SYS
    ADM -- "③ admin password<br/>then a session cookie" --> BR
    ENV -. "④ encrypts ② at rest" .-> BR
    BR --- DB
```

| | Credential | Direction | Who creates it | Stored as | To rotate |
|---|---|---|---|---|---|
| ① | **Inbound API key** | system → bridge (also reads its inbox, if it collects its messages) | The bridge generates it (Systems → system → *+ Generate key*), shown once; you hand it to that system's team | SHA-256 hash only | Generate a new one, then *Revoke* the old |
| ② | **Outbound secret** | bridge → system (webhook systems only) | That system's team decides (whatever their webhook checks); you enter it in the system's settings (*Setup › Systems*) | Encrypted with ④ | Type the new value, *Save* |
| ③ | **Admin password** | admin → admin panel | Each person, at their first sign-in (the seeded `admin` / `ChangeMe-Immediately!` must be changed then too); other users are added in *Setup › Users* with a temporary password, shown once | bcrypt hash | *Account › Change password*; a forgotten one: another admin resets it in *Setup › Users* |
| ④ | **`SECRETS_ENCRYPTION_KEY`** | never sent anywhere | You, once per deployment, in `.env` | Only in the environment | Don't: changing it means re-entering every ② |

**Why two per system instead of one shared secret?** They protect
different doors and are created by different parties. ① proves to the
bridge who is calling it; the bridge only keeps its hash, so a leaked
database can't be used to impersonate a system. ② proves to the system
that the call really comes from the bridge; the system chooses it, and
the bridge has to be able to send it, so it's encrypted rather than
hashed. Sharing one value would mean a leak on either side compromises
both directions.

**What an integrating team configures on their side**: store ① and send it
on every call to the bridge; make their webhook accept only requests
carrying ②. (The simulator's Config tab is exactly this pair: "API key" is
①, "Expected header value" is ② with its prefix - see
[`simulator/README.md`](simulator/README.md).)

**Not on this list**: there are no per-system secrets in `.env` - since
0.8.0 the environment only holds ④ (plus the database URL). The optional
`SCHEDULER_SHARED_SECRET` is only for an external scheduler on Cloud Run
that can't log in (section 4.6); on a VM, the in-process scheduler needs
nothing, and admins trigger a manual sync with their session (*Send
pending now* on the Overview or Deliveries screen).

---

## 1. Architecture overview

```
System A ──POST /api/v1/events──▶ ┌───────────────────────────┐
                                  │ Ticket Bridge             │
System B ──POST /api/v1/events──▶ │ (FastAPI, any host        │
                                  │  that runs it             │
System C ──POST /api/v1/events──▶ │  continuously)            │
                                  │                           │
              ◀── outbox (HTTP) ──│ PostgreSQL:               │
                                  │  - conversations          │
                                  │  - participants           │
                                  │  - topics + subscriptions │
                                  │  - outbox (queue)         │
                                  │  - audit_log              │
                                  └─────────────┬─────────────┘
                                                │
                                              in-process scheduler
                                              (app/scheduler.py, triggers
                                               sync every 1-2 min by default -
                                               see section 3.4)
```

- **No external broker** (RabbitMQ/Pub-Sub): the queue is a Postgres table
  (`outbox`), processed with `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Stateless**: any instance can process any request; all state lives in
  the database.
- **No external pinger required**: an in-process scheduler
  (`app/scheduler.py`) triggers outbox processing automatically on a fixed
  interval - see section 3.4. `POST /api/v1/sync` still exists as a manual
  trigger, and as the integration point for an external scheduler (e.g.
  Cloud Scheduler) if this ever runs on something that scales to zero.
- **N systems, not just 2**: `conversation_participants` allows associating
  as many systems as needed with the same conversation.
- **Topic-driven, proactive fan-out**: every conversation belongs to exactly
  one `topic` (e.g. `INFRA`); a system receives a ticket and every one of
  its updates as long as it's subscribed to that topic — including brand
  new tickets it has never seen before, not just ones it already linked to.
  See CLAUDE.md Decision 8.

---

## 2. Project structure

```
ticket-bridge/
├── app/
│   ├── main.py                  # app startup, routers, /health and /ready
│   ├── config.py                # configuration via environment variables
│   ├── database.py              # Postgres connection pool (psycopg3)
│   ├── scheduler.py              # in-process periodic outbox-sync trigger (APScheduler)
│   ├── models.py                # internal domain models
│   ├── schemas.py                # API request/response contracts
│   ├── security.py              # authentication (API keys, sync trigger secret, admin sessions)
│   ├── api/
│   │   ├── events.py            # POST /api/v1/events   (inbound)
│   │   ├── inbox.py             # GET /api/v1/inbox, POST .../ack (pull systems collect their messages)
│   │   ├── sync.py              # POST /api/v1/sync     (manual/on-demand outbox trigger)
│   │   ├── auth.py              # POST /api/v1/auth/login, /logout, /change-password, GET /me
│   │   ├── users.py             # /api/v1/users: add, reset password, deactivate/reactivate admins
│   │   ├── systems.py           # CRUD /api/v1/systems  (configuration + topic subscriptions +
│   │   │                        #   inbound API key lifecycle: .../api-keys)
│   │   ├── topics.py            # CRUD /api/v1/topics   (ticket categories, e.g. INFRA/SPM/SALES)
│   │   ├── conversations.py     # GET  /api/v1/conversations
│   │   ├── audit.py             # GET  /api/v1/audit
│   │   └── deliveries.py        # GET  /api/v1/deliveries, POST .../retry (outbox entries)
│   ├── services/
│   │   ├── correlation_service.py  # conversation/participant management + fan-out resolution
│   │   ├── payload_builder.py      # builds the one fixed outbound payload shape
│   │   ├── outbox_service.py       # table-based transactional queue (outbox pattern)
│   │   ├── sync_service.py         # outbox batch processing (called by scheduler.py and api/sync.py)
│   │   ├── dispatcher.py           # HTTP delivery to each system
│   │   ├── secret_store.py         # encryption of stored outbound secrets
│   │   └── audit_service.py        # audit_log read/write
│   └── frontend/
│       ├── index.html           # configuration/audit panel (requires an admin session)
│       ├── login.html           # admin sign-in page
│       ├── style.css
│       ├── app.js
│       ├── login.js
│       └── favicon.svg
├── migrations/
│   ├── 001_initial_schema.sql              # full schema, incl. topics/subscriptions (run first)
│   ├── 002_seed_example.sql                # sample systems, topics, subscriptions (development only)
│   ├── 003_standardize_ticket_status.sql   # drops per-system status_mapping/payload_template, adds CHECK constraints
│   ├── 004_unify_auth_mechanism.sql        # drops auth_type - one generic header-based auth mechanism
│   ├── 005_admin_authentication.sql        # users/sessions tables + seeded default admin
│   ├── 006_stored_outbound_secrets.sql     # encrypted outbound secret column on systems
│   ├── 007_retire_secret_ref.sql           # drops secret_ref where a stored secret replaces it
│   ├── 008_per_system_tls_verification.sql # per-system verify_tls flag (self-signed destinations)
│   ├── 009_overall_status_follows_latest_event.sql # backfills each conversation's status from its latest event
│   ├── 010_pull_delivery_mode.sql          # systems that collect their messages instead of a webhook
│   ├── 011_archive_and_delete_systems.sql  # archived_at; audit_log no longer blocks deleting a system
│   ├── 012_conversation_ref.sql            # readable conversation refs (PATIENT_ADMIN-1042)
│   └── 013_user_management.sql             # must_change_password; seeded admin must replace its default
├── tests/
│   ├── conftest.py              # real Postgres per test (Docker or TEST_DATABASE_URL), app client fixtures
│   ├── helpers.py               # seeded keys/credentials, send_event(), query()
│   ├── test_api_*.py            # integration: each router over HTTP against a real database
│   ├── test_sync_and_deliveries.py  # integration: outbox delivery, retries, failed -> retry
│   └── test_*.py                # unit: dispatcher, payload builder, secrets, auth helpers, scheduler
├── examples/
│   ├── README.md                # flagship walkthrough: patient insurance verification "chat"
│   ├── walkthrough.sh           # runs the full scenario locally
│   ├── live_delivery_demo.sh    # same, but with a real HTTP delivery you can watch
│   ├── dummy_system.sh          # plays the other side when only one real system is connected
│   ├── _admin_session.sh        # admin login helper sourced by the scripts above
│   └── mock_receiver.py         # tiny local webhook stand-in used by live_delivery_demo.sh / dummy_system.sh
├── simulator/                   # stand-in external system with a UI: send/receive tickets (see simulator/README.md)
├── pyproject.toml               # project metadata and dependencies (uv)
├── uv.lock                      # pinned, reproducible dependency versions
├── .python-version              # Python version pinned for uv
├── Dockerfile
├── docker-compose.yml           # local/dev stack: app + its own Postgres (section 3.6)
├── docker-compose.ha.yml        # production on several VMs, shared Cloud SQL (section 3.7)
├── .env.example
├── CLAUDE.md                    # architecture rationale
└── README.md                    # this file
```

Each `.py` file has a docstring at the top explaining its responsibility —
start there when exploring the code in PyCharm.

---

## 3. Running locally (development)

### 3.1. Prerequisites
- [uv](https://github.com/astral-sh/uv) (manages the Python version, the
  virtual environment, and dependencies - no separate Python install needed)
- Local PostgreSQL 15+ (or via Docker)
- PyCharm (open the `ticket-bridge/` folder as a project; point the
  interpreter at `.venv` created by `uv sync`, and mark `app` as "Sources
  Root" if needed)

### 3.2. Steps

```bash
# 1. Install uv, if not already installed
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Install dependencies (uv creates .venv and installs the pinned
#    versions from uv.lock automatically)
uv sync

# 3. Create the local database
createdb ticketbridge

# 4. Run the migrations, in order
psql "postgresql://localhost/ticketbridge" -f migrations/001_initial_schema.sql
psql "postgresql://localhost/ticketbridge" -f migrations/002_seed_example.sql   # optional, sample data
psql "postgresql://localhost/ticketbridge" -f migrations/003_standardize_ticket_status.sql
psql "postgresql://localhost/ticketbridge" -f migrations/004_unify_auth_mechanism.sql
psql "postgresql://localhost/ticketbridge" -f migrations/005_admin_authentication.sql  # seeds the default admin - see section 5
psql "postgresql://localhost/ticketbridge" -f migrations/006_stored_outbound_secrets.sql
psql "postgresql://localhost/ticketbridge" -f migrations/007_retire_secret_ref.sql
psql "postgresql://localhost/ticketbridge" -f migrations/008_per_system_tls_verification.sql
psql "postgresql://localhost/ticketbridge" -f migrations/009_overall_status_follows_latest_event.sql
psql "postgresql://localhost/ticketbridge" -f migrations/010_pull_delivery_mode.sql
psql "postgresql://localhost/ticketbridge" -f migrations/011_archive_and_delete_systems.sql
psql "postgresql://localhost/ticketbridge" -f migrations/012_conversation_ref.sql
psql "postgresql://localhost/ticketbridge" -f migrations/013_user_management.sql

# 5. Configure environment variables
cp .env.example .env
# edit .env with your local DB credentials

# 6. Start the server
uv run uvicorn app.main:app --reload --port 8080
```

Access:
- **Frontend**: http://localhost:8080/ (redirects to a login page - see
  section 5 for the seeded admin credentials)
- **Interactive API documentation (Swagger)**: http://localhost:8080/docs
- **Health check**: http://localhost:8080/health

### 3.3. Testing the end-to-end flow locally

The seed data (`002_seed_example.sql`) subscribes `system_a` to `INFRA`,
and `system_b` to both `INFRA` and `SPM`. Creating an `INFRA` ticket as
`system_a` therefore fans out immediately to `system_b`, since it's
subscribed - no prior linking required:

```bash
# Create a ticket from "system_a" under the INFRA topic (uses the seed's sample key)
curl -X POST http://localhost:8080/api/v1/events \
  -H "Content-Type: application/json" \
  -H "X-API-Key: dev-key-system-a" \
  -d '{"external_ref": "TICKET-123", "status": "new", "subject": "Lab printer malfunction", "topic_code": "INFRA"}'

# Because "system_b" is subscribed to INFRA, this immediately creates an
# outbox row destined for it - check via:
psql "postgresql://localhost/ticketbridge" -c "SELECT id, destination, status FROM outbox;"

# A system may only create tickets under topics it is itself subscribed
# to - e.g. creating under "SALES" as "system_a" (not subscribed) returns 403.
```

For a full walkthrough of this scenario in both directions (including a
live-delivery demo that lets you watch the real fan-out payload arrive
over HTTP instead of just reading about it), see
[`examples/README.md`](examples/README.md).

To exchange tickets with the bridge interactively - e.g. when only one
real system is connected in dev - run the **simulator**, a stand-in
external system with its own small UI for sending, receiving and replying
to tickets. The compose file has two of them (`simulator-a` and
`simulator-b`), so you can play both sides of a conversation:
`docker compose --profile simulator up -d`, see
[`simulator/README.md`](simulator/README.md).

To run the automated tests, with a coverage report:
```bash
uv run pytest --cov
```
Most tests are integration tests: the real app, over HTTP, against a real
Postgres - one fresh database per test, cloned from a template with every
migration applied (`tests/conftest.py`). Locally they start a throwaway
`postgres:17-alpine` container with Docker by themselves; to use an
existing server instead, set `TEST_DATABASE_URL` to one where the tests
may create databases (CI does this with a Postgres service container).
Without either, only the unit tests run. Coverage must stay at or above
80% (`[tool.coverage.report]` in `pyproject.toml`), or CI fails.

**Verifying auth by hand** — the login/session round trip is covered by
`tests/test_api_auth.py`; to see it against your own running instance:
```bash
# 1. Rejected before login
curl -i http://localhost:8080/api/v1/systems   # expect 401

# 2. Log in as the seeded admin (see section 5), keeping the session cookie
curl -i -c /tmp/cookies.txt -X POST http://localhost:8080/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "ChangeMe-Immediately!"}'

# 3. Still on the default password: everything but /me and change-password is refused
curl -i -b /tmp/cookies.txt http://localhost:8080/api/v1/systems   # expect 403 "Set a new password first."
curl -i -b /tmp/cookies.txt -X POST http://localhost:8080/api/v1/auth/change-password \
  -H "Content-Type: application/json" \
  -d '{"current_password": "ChangeMe-Immediately!", "new_password": "<your new password>"}'   # expect 204
curl -i -b /tmp/cookies.txt http://localhost:8080/api/v1/systems   # expect 200

# 4. Log out and confirm access is revoked again
curl -i -b /tmp/cookies.txt -c /tmp/cookies.txt -X POST http://localhost:8080/api/v1/auth/logout
curl -i -b /tmp/cookies.txt http://localhost:8080/api/v1/systems   # expect 401

# 5. Throttling: 5 wrong passwords, then even the right one is refused
for i in 1 2 3 4 5; do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST http://localhost:8080/api/v1/auth/login \
    -H "Content-Type: application/json" -d '{"username": "admin", "password": "wrong"}'
done                                                                # expect 401 x5
curl -i -X POST http://localhost:8080/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "password": "<your new password>"}'     # expect 429
# (wait LOGIN_LOCKOUT_MINUTES, or clear it:
#  DELETE FROM audit_log WHERE event_type = 'admin_login_failed' AND detail->>'username' = 'admin';)
```
Or just open http://localhost:8080/ in a browser — it should redirect to
`login.html`; the first sign-in asks for a new password, and after that *Change password* and *Log out* are in
the account sheet (your name at the bottom of the sidebar, or the person
icon on the Overview screen on a phone).

### 3.4. Automatic background sync

By default, the app starts an in-process scheduler (`app/scheduler.py`,
built on [APScheduler](https://apscheduler.readthedocs.io/)) that calls
the same outbox-processing logic as `POST /api/v1/sync` every
`SYNC_INTERVAL_SECONDS` (120s by default) - no external pinger like Google
Cloud Scheduler is required. This is why the delivery in the example above
happens automatically within about two minutes even if you never call
`/api/v1/sync` yourself; to see it immediately, either lower
`SYNC_INTERVAL_SECONDS` in `.env` or click **Send pending now** in the
admin panel (`POST /api/v1/sync` with the admin session; see
`examples/README.md` step 5 for the curl equivalent).

Set `SYNC_SCHEDULER_ENABLED=false` to disable the in-process scheduler
entirely and drive sync purely through the endpoint (e.g. if you deploy to
Cloud Run and use Cloud Scheduler instead - see section 4.6).

### 3.5. Running as a plain container (VM, no GCP)

Because sync no longer depends on an external pinger, running this on a
plain VM is just: build the image, run it with a reachable Postgres, and
leave it running - nothing else to wire up.

```bash
docker build -t ticket-bridge .

docker run -d --name ticket-bridge \
    -p 8080:8080 \
    -e DATABASE_URL="postgresql://ticketbridge:PASSWORD@your-postgres-host:5432/ticketbridge" \
    -e SECRETS_ENCRYPTION_KEY="$(openssl rand -base64 32 | tr '+/' '-_')" \
    -e ENVIRONMENT=production \
    ticket-bridge
```

`SECRETS_ENCRYPTION_KEY` protects the systems' outbound secrets stored in
the database - generate it once and keep it (see "Credentials at a
glance"). Everything else - systems, their secrets and API keys, topics -
is configured from the admin panel, not the environment.

Run the migrations against that same `DATABASE_URL` first (section 3.2,
step 4). `SYNC_SCHEDULER_ENABLED` defaults to `true`, so outbox processing
starts automatically as soon as the container comes up - no Cloud
Scheduler, no cron, nothing external to configure. The rest of this
section (4) is GCP/Cloud Run-specific and can be skipped entirely for this
deployment mode.

### 3.6. Running with Docker Compose

`docker-compose.yml` is sections 3.2 and 3.5 combined into one command -
Postgres with the migrations (and seed data) applied automatically, plus
the app, using the image `docker-publish.yml` already publishes to GHCR
(no local build):

```bash
cp .env.example .env   # if you don't already have one - same file as section 3.2 step 5
docker login ghcr.io   # only if the package is private - see section 7
docker compose pull
docker compose up -d
```

`db`'s init scripts are the same numbered migrations from section 3.2,
mounted read-only into `/docker-entrypoint-initdb.d` - the official
postgres image runs every `*.sql` file there, in filename order, against
an empty data volume on first startup, so this reproduces section 3.2
step 4 exactly (seed data included). Access is the same as section 3.2
(frontend, Swagger docs, health check on `localhost:8080`). That happens
only on first startup - migrations added by later versions have to be
applied by hand, see section 3.6.2.

`db` intentionally publishes no host port - it's reachable only from
`app`, over the compose file's own `ticket-bridge` network, by service
name (`db:5432`). This matters on a host that already runs other Postgres
instances/containers: there's no host port to collide with, and nothing
outside this compose project's network can reach this database directly.

`app` loads its configuration from that same `.env` (`env_file:` in
`docker-compose.yml`) - `SECRETS_ENCRYPTION_KEY`, `ROOT_PATH`,
everything - so
there's one file to edit regardless of whether you run this via `uv run
uvicorn` or `docker compose`, not a separate copy hardcoded in the
compose file. The one exception is `DATABASE_URL`: `docker-compose.yml`
overrides it to point at `db` (this stack's own Postgres, reachable only
by that service name on the `ticket-bridge` network) instead of `.env`'s
`localhost`, which would resolve to the `app` container itself. For
anything beyond local/dev use, generate a real `SECRETS_ENCRYPTION_KEY`
in `.env`, and pin `image:` in `docker-compose.yml` to a specific `X.Y.Z`
tag instead of `latest` (section 7.1 cuts those tags).

The scheduler starts automatically (`SYNC_SCHEDULER_ENABLED=true` in
`.env.example`), same as section 3.4.

```bash
docker compose down       # stop, keep the db volume
docker compose down -v    # stop and wipe the db volume too
```

#### 3.6.1. Behind a reverse proxy under a path prefix

`.env`'s `ROOT_PATH` (empty by default - the domain root, i.e. no prefix) is
for running behind a reverse proxy (e.g. HAProxy) that mounts the app
under a path prefix instead, e.g. `/ticket-bridge`: a `path_beg
/ticket-bridge` ACL routing to this container's port 8080, with the
prefix stripped before forwarding (HAProxy: `http-request set-path
%[path,regsub(^/ticket-bridge,)]`), and a redirect adding the trailing
slash when it's missing so relative asset paths resolve correctly (see
below). Set `ROOT_PATH=/ticket-bridge` in `.env` to match.

`ROOT_PATH` is passed to uvicorn's `--root-path` (see `Dockerfile`, which
also bakes in an empty default for plain `docker run` - section
3.5), which fixes ASGI-level path generation - the OpenAPI `servers`
entry, redirects Starlette itself issues - so `/docs` works correctly
under the prefix. That alone isn't sufficient, though:
`app/frontend/index.html` and `app.js` reference their own assets and the
API with paths relative to the current document (`style.css`, `app.js`,
`api/v1/...`, `health` - no leading `/`), specifically so they keep
working unmodified under whatever prefix the proxy strips, without the
app needing to know the prefix to render its own HTML - only the
browser's URL bar needs to end in `/ticket-bridge/` (with the trailing
slash) for that relative resolution to land on the right path.

`.env` is not consumed by local `uv run uvicorn` (section 3.2) - there's
no proxy in front of it locally, so `ROOT_PATH` only matters for the
containerized app (`docker run` - section 3.5 - or `docker compose`).

#### 3.6.2. Upgrading an existing deployment

Postgres runs `/docker-entrypoint-initdb.d` only when the `db_data`
volume is empty, so a new version's migrations are **not** applied by
`docker compose pull && docker compose up -d`. Check the release for new
files in `migrations/` and apply each one, in order, **before** starting
the new image - the previous app version keeps working against the
migrated schema, but the new one may not work against the old schema.
E.g. upgrading to 0.9.0 (`008_per_system_tls_verification.sql`):

```bash
# 1. Put the new migration file in ./migrations next to docker-compose.yml
#    (git pull, or copy it from the repo)

# 2. Apply it inside the db container (./migrations is mounted there)
docker compose exec db psql -U ticketbridge -d ticketbridge \
    -f /docker-entrypoint-initdb.d/008_per_system_tls_verification.sql

# 3. Pull and start the new images
docker compose pull
docker compose up -d
```

Without a `./migrations` directory on the host, pipe the file in instead:

```bash
docker compose exec -T db psql -U ticketbridge -d ticketbridge \
    < 008_per_system_tls_verification.sql
```

To confirm it applied (for 008):

```bash
docker compose exec db psql -U ticketbridge -d ticketbridge -c '\d systems' | grep verify_tls
# verify_tls | boolean | not null default true
```

Don't put new migrations in place and then wipe the volume to "re-run
init" - `docker compose down -v` deletes all data.

#### 3.6.3. Troubleshooting

**Every request is logged with a double slash, but answers normally**
(`"GET //health HTTP/1.1" 200 OK`): `ROOT_PATH=/` in `.env`, the default
before 0.19.1. uvicorn's access log prints the root path followed by the
request path, so `/` + `/health` shows as `//health`; the request itself
was `/health`. Set `ROOT_PATH=` (empty) and recreate the container. A
double slash with a **404** is the next problem below instead.

**404s on every path, proxied requests still show the prefix in the
logs** (`app` logs `GET /ticket-bridge/... 404`, or even
`GET //ticket-bridge/...` with a doubled slash): the reverse proxy isn't
actually stripping the path prefix before forwarding - `ROOT_PATH`
(section 3.6.1) can't compensate for this, since it only affects URLs the
app *generates* (OpenAPI, redirects), never how it parses an *incoming*
request. The app is mounted at `/`, so any request that still has
`/ticket-bridge` in it 404s. With nginx specifically, this happens even
with a `location /ticket-bridge/ { ... }` block if `proxy_pass` gets its
target from a variable (e.g. `set $upstream http://...; proxy_pass
$upstream;`, often done for lazy/runtime DNS resolution) - a variable
target disables nginx's usual "replace the matched location prefix"
behavior entirely, regardless of a trailing slash on the target. Fix by
adding an explicit rewrite before `proxy_pass` - **`set` must come
*before* `rewrite ... break;`, not after**: `break` halts processing of
every remaining rewrite-module directive in the block for that request,
`set` included, so a `set $upstream ...;` placed after `break` never
runs, leaving `$upstream` empty (nginx error log: `using uninitialized
"upstream" variable` / `invalid URL prefix in ""`, a 500 to the client):
```nginx
location /ticket-bridge/ {
    set $upstream http://127.0.0.1:8080;
    rewrite ^/ticket-bridge/(.*)$ /$1 break;
    proxy_pass $upstream;
    ...
}
```
`break` stops nginx from re-running location matching against the
rewritten URI; since `proxy_pass $upstream` has no URI part of its own,
it forwards the now-stripped `$uri` instead of the original request path.
(With HAProxy: `http-request set-path %[path,regsub(^/ticket-bridge,)]`,
as in section 3.6.1.) Note that a plain prefix `location /ticket-bridge/`
block only matches requests that already include the trailing slash - add
`location = /ticket-bridge { return 301 /ticket-bridge/; }` if you want
the bare path (no trailing slash) to work too.

**`psycopg.errors.UndefinedTable: relation "outbox" does not exist`**
(or any other core table) on `app` startup or the first scheduled sync:
the migrations never ran. `db`'s schema comes entirely from the numbered
`*.sql` files bind-mounted into `/docker-entrypoint-initdb.d` (section
3.6) - Postgres only executes those on the *very first* boot against a
truly empty `db_data` volume, and never retries. If you deployed by
copying just `docker-compose.yml` (+ `.env`) to a server rather than the
whole repo, `./migrations` won't exist there - and because that's a bind
mount, Compose silently creates an *empty* directory for the missing
source instead of erroring, so Postgres initializes with zero init
scripts to run. Fix: copy all of this repo's `migrations/*.sql` files
(`001_initial_schema.sql` through the latest) to
that same path next to `docker-compose.yml` on the server, then wipe the
already-initialized (but schema-less) volume and let it redo first-boot
init:
```bash
docker compose down -v
docker compose up -d
docker compose logs db | grep -i "CREATE TABLE"   # confirm the migrations actually ran
curl -s http://localhost:8080/api/v1/topics       # should list the seeded topics
```

### 3.7. High availability: several VMs, one Cloud SQL database

The bridge can run on two (or more) VMs at once, behind a load balancer,
with nothing to coordinate between them (CLAUDE.md Decision 22):

- **Sessions and the login lockout are in the database**, so any VM can
  serve any admin request - no sticky sessions.
- **Every VM's scheduler can stay on.** A sync locks the outbox rows it
  delivers (`FOR UPDATE SKIP LOCKED`) until it records the result, so two
  VMs never deliver the same message; the second one just finds nothing
  to do. If a VM dies mid-sync, its transaction rolls back and the other
  VM delivers those messages on its next run.

What makes it highly available is everything around the app:

```
                 systems, admins
                        │
                 load balancer          health check: GET /ready
                 ┌──────┴──────┐
               VM 1           VM 2       docker-compose.ha.yml, same .env
               app            app        (+ Cloud SQL Auth Proxy, optional)
                 └──────┬──────┘
          Cloud SQL (regional, automatic failover)
```

**1. One shared Cloud SQL instance, itself highly available.** Every VM
uses the same database - never `docker-compose.yml`'s `db` service, which
would give each VM a separate bridge. Create the instance as in section
4.2 with `--availability-type=REGIONAL` (a standby in a second zone with
automatic failover; `gcloud sql instances patch ticket-bridge-db
--availability-type=REGIONAL` converts an existing one). A failover keeps
the same connection name and takes about a minute; meanwhile `/ready`
answers 503 on both VMs and deliveries wait in the outbox. The app tests
every pooled connection before using it, so it recovers by itself
afterwards.

**2. Run `docker-compose.ha.yml` on each VM**, with the same `.env` on
all of them. It runs the app and no database. If the VMs are in the
instance's VPC, the app connects straight to its private IP:

```bash
# .env - identical on every VM (start from .env.example)
TICKET_BRIDGE_VERSION=0.19.1
DATABASE_URL=postgresql://ticketbridge:PASSWORD@10.x.x.x:5432/ticketbridge
ENVIRONMENT=production         # the panel must then be reached over HTTPS
SECRETS_ENCRYPTION_KEY=...     # the SAME key everywhere
```

Add `?sslmode=require` to `DATABASE_URL` if the instance only accepts
SSL connections. If the VMs can't reach a private IP, start the [Cloud
SQL Auth Proxy](https://cloud.google.com/sql/docs/postgres/sql-proxy)
next to the app instead - same file, enabled from `.env`:

```bash
COMPOSE_PROFILES=cloud-sql-proxy
CLOUD_SQL_INSTANCE=PROJECT_ID:europe-west1:ticket-bridge-db
CLOUD_SQL_PRIVATE_IP=false     # true to have the proxy use the private IP
DATABASE_URL=postgresql://ticketbridge:PASSWORD@cloud-sql-proxy:5432/ticketbridge
```

```bash
docker compose -f docker-compose.ha.yml pull
docker compose -f docker-compose.ha.yml up -d
curl -s http://localhost:8080/ready    # {"status":"ok","database":"ok"}
```

The values that must match across VMs:

- `SECRETS_ENCRYPTION_KEY`: a VM with a different key can't decrypt the
  outbound secrets another VM stored, and its deliveries fail.
- `TICKET_BRIDGE_VERSION`: never run two versions against one database.
- `ROOT_PATH`, `SESSION_COOKIE_NAME`, `SESSION_LIFETIME_HOURS` and the
  login lockout settings.

With the proxy, it authenticates as the VM's service account, which needs the
*Cloud SQL Client* role (`roles/cloudsql.client`). On a Compute Engine VM
it uses the VM's own service account, with nothing else to configure.
For a VM outside GCP, give it a service-account key in a
`docker-compose.override.yml` next to the HA file:

```yaml
services:
  cloud-sql-proxy:
    environment:
      CSQL_PROXY_CREDENTIALS_FILE: /secrets/key.json
    volumes:
      - ./cloud-sql-key.json:/secrets/key.json:ro
```

and start it with `-f docker-compose.ha.yml -f docker-compose.override.yml`.

**3. A load balancer in front, probing `/ready`.** `/ready` answers 200
only when that VM can also reach the database (503 otherwise), so a VM
that lost its connection is taken out of rotation; `/health` only says
the process is running. On GCP, an Application Load Balancer with both
VMs in an instance group does this; elsewhere, nginx or HAProxy with
active health checks, or keepalived moving a virtual IP between the two.
Integrating systems (webhooks, `POST /api/v1/events`, the inbox) and
admins use only the load balancer's address, never a VM's.

**4. Migrations run once**, from one machine, against the shared
database. The image doesn't contain them: take `migrations/` from the
release (`curl -sL https://github.com/alexsantos/ticket-bridge/archive/refs/tags/X.Y.Z.tar.gz
| tar xz --strip-components=1 ticket-bridge-X.Y.Z/migrations`), and run
them with a throwaway `psql`, using the same `.env`. On an empty database
(002 is development seed data, so it's skipped):

```bash
docker run --rm --env-file .env -v "$PWD/migrations:/migrations:ro" \
  postgres:17-alpine sh -c '
    for f in /migrations/*.sql; do
      case "$f" in *002_seed_example.sql) continue;; esac
      echo "== $f"; psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q -f "$f" || exit 1
    done'
```

Through the proxy, add `--network <folder>_default` so `cloud-sql-proxy`
resolves. On a database that already has the schema, run only the files
newer than its version, one `-f` each. For an upgrade:
apply the new migrations, then change `TICKET_BRIDGE_VERSION` and run
`pull` and `up -d` on each VM in turn, so the load balancer always has
one VM to send traffic to. If a release's migrations would break the
previous version, stop both VMs before migrating instead.

**Things to know:**

- **Deliveries are at least once** - as with a single VM. If a VM dies
  after a destination accepted a webhook but before the bridge recorded
  it, the other VM sends it again. A webhook receiver should treat the
  same message arriving twice (same `conversation_id`, `source_ref` and
  `status`) as harmless.
- **A pull system should poll from one place at a time.** The inbox
  has no leases (Decision 18): two pollers of the same system can receive
  the same messages.

---

## 4. Deploying to GCP (production)

This section assumes an existing GCP project and an authenticated `gcloud`
(`gcloud auth login`, `gcloud config set project YOUR_PROJECT_ID`).

### 4.1. Enable required APIs

```bash
gcloud services enable \
    run.googleapis.com \
    sqladmin.googleapis.com \
    secretmanager.googleapis.com \
    cloudscheduler.googleapis.com \
    artifactregistry.googleapis.com
```

### 4.2. Database (Cloud SQL - PostgreSQL)

```bash
# Create the instance (adjust the tier to expected load - db-f1-micro
# is more than enough for this traffic volume)
gcloud sql instances create ticket-bridge-db \
    --database-version=POSTGRES_16 \
    --tier=db-f1-micro \
    --region=europe-west1 \
    --storage-auto-increase

# Create the database and user
gcloud sql databases create ticketbridge --instance=ticket-bridge-db
gcloud sql users create ticketbridge \
    --instance=ticket-bridge-db \
    --password="SET_A_STRONG_PASSWORD_HERE"

# Run the migrations via the Cloud SQL Auth Proxy
cloud-sql-proxy YOUR_PROJECT_ID:europe-west1:ticket-bridge-db &
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/001_initial_schema.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/003_standardize_ticket_status.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/004_unify_auth_mechanism.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/005_admin_authentication.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/006_stored_outbound_secrets.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/007_retire_secret_ref.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/008_per_system_tls_verification.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/009_overall_status_follows_latest_event.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/010_pull_delivery_mode.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/011_archive_and_delete_systems.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/012_conversation_ref.sql
psql "postgresql://ticketbridge:PASSWORD@localhost:5432/ticketbridge" \
    -f migrations/013_user_management.sql
# (002_seed_example.sql is for development only - do not run in production.
#  005_admin_authentication.sql, unlike 002, must run here too - it's the
#  only way an admin account exists at all. The first sign-in asks for a
#  new password before anything else - see section 5.)
```

### 4.3. Secrets (Secret Manager)

Only the bridge's own deployment secrets live here - Cloud Run injects
them as environment variables (`--set-secrets`, section 4.5), and the app
itself never calls Secret Manager. The systems' outbound secrets are not
among them: they're set per system in the admin panel and stored
encrypted with `SECRETS_ENCRYPTION_KEY` (see "Credentials at a glance").

```bash
echo -n "DB_PASSWORD" | gcloud secrets create db-password --data-file=-
echo -n "$(openssl rand -base64 32 | tr '+/' '-_')" | gcloud secrets create secrets-encryption-key --data-file=-
# Only for Cloud Scheduler (section 4.6) - a VM doesn't need it:
echo -n "$(openssl rand -base64 32)" | gcloud secrets create scheduler-shared-secret --data-file=-
```

### 4.4. Dedicated service account

```bash
gcloud iam service-accounts create ticket-bridge-sa \
    --display-name="Ticket Bridge Cloud Run"

# Access to Cloud SQL
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
    --member="serviceAccount:ticket-bridge-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
    --role="roles/cloudsql.client"

# Access to secrets
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
    --member="serviceAccount:ticket-bridge-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor"
```

### 4.5. Build and deploy to Cloud Run

```bash
# Build the image (Artifact Registry)
gcloud artifacts repositories create ticket-bridge \
    --repository-format=docker --location=europe-west1

gcloud builds submit --tag \
    europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/ticket-bridge/app:latest

# Deploy
gcloud run deploy ticket-bridge \
    --image=europe-west1-docker.pkg.dev/YOUR_PROJECT_ID/ticket-bridge/app:latest \
    --region=europe-west1 \
    --service-account=ticket-bridge-sa@YOUR_PROJECT_ID.iam.gserviceaccount.com \
    --add-cloudsql-instances=YOUR_PROJECT_ID:europe-west1:ticket-bridge-db \
    --set-env-vars="ENVIRONMENT=production,SYNC_SCHEDULER_ENABLED=false" \
    --set-env-vars="DATABASE_URL=postgresql://ticketbridge:PASSWORD@/ticketbridge?host=/cloudsql/YOUR_PROJECT_ID:europe-west1:ticket-bridge-db" \
    --set-secrets="SECRETS_ENCRYPTION_KEY=secrets-encryption-key:latest,SCHEDULER_SHARED_SECRET=scheduler-shared-secret:latest" \
    --no-allow-unauthenticated \
    --min-instances=0 \
    --max-instances=3
```

> **Note on the DB password in `DATABASE_URL`**: for real production use,
> prefer mounting the full `DATABASE_URL` via `--set-secrets` as well
> instead of passing it in `--set-env-vars`, or use the
> [Cloud SQL Python Connector](https://cloud.google.com/sql/docs/postgres/connect-connectors)
> instead of a connection string with an embedded password.

### 4.6. Cloud Scheduler (triggers `/sync`) - only needed on Cloud Run

**Skip this section if you're not deploying to Cloud Run.** The
in-process scheduler (section 3.4) already triggers sync automatically
for any deployment that runs as a continuous process (a VM, a persistent
container). Cloud Scheduler is only needed here because Cloud Run can
scale an instance to zero between requests, so it can't be relied on to
run a background job on its own - `SYNC_SCHEDULER_ENABLED` should be set
to `false` on Cloud Run to avoid pointless scheduler start/stop churn on
every cold start.

```bash
# Give the Scheduler an identity that can invoke the Cloud Run service
gcloud iam service-accounts create ticket-bridge-scheduler \
    --display-name="Ticket Bridge Scheduler Invoker"

gcloud run services add-iam-policy-binding ticket-bridge \
    --region=europe-west1 \
    --member="serviceAccount:ticket-bridge-scheduler@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
    --role="roles/run.invoker"

SERVICE_URL=$(gcloud run services describe ticket-bridge --region=europe-west1 --format='value(status.url)')

gcloud scheduler jobs create http ticket-bridge-sync \
    --location=europe-west1 \
    --schedule="*/2 * * * *" \
    --uri="${SERVICE_URL}/api/v1/sync" \
    --http-method=POST \
    --oidc-service-account-email="ticket-bridge-scheduler@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
    --headers="X-Scheduler-Secret=VALUE_OF_scheduler-shared-secret"
```

> **`/sync` security**: Cloud Scheduler can't log in, so it's the one
> caller that uses `SCHEDULER_SHARED_SECRET` (the `X-Scheduler-Secret`
> header) - accepted only when that variable is set; admins use their
> session instead. The example above combines it with Cloud Scheduler's
> native OIDC (`--no-allow-unauthenticated` on Cloud Run +
> `--oidc-service-account-email`) as defense in depth.

### 4.7. Registering the real systems

After deployment, access the frontend at `${SERVICE_URL}/` (authenticated
via IAM — see the next section) and create the real systems in *Setup ›
Systems* (the Overview screen's checklist walks through the steps until
every system has a topic and a key).

Each system has two credentials, one per direction — see
[Credentials at a glance](#credentials-at-a-glance) for the picture.

**① Inbound API key** (the system → the bridge) — what *it* sends as
`X-API-Key` on `POST /api/v1/events`. Generate one either in *Setup ›
Systems* (open an already-saved system — a new, unsaved one has no
`code` to attach a key to yet — and use "Generate new key" under *Keys
this system uses to send messages*) or directly via the API:

```
POST /api/v1/systems/{code}/api-keys
{"description": "System C - production key"}
```

The response's `api_key` field — and the frontend's *New key* sheet after
generating one — is shown **once**: only its SHA-256 hash is stored
(`api_keys` table), so it cannot be retrieved again afterward, in either
place. Hand it to that system's team out-of-band. `GET
/api/v1/systems/{code}/api-keys` lists existing keys (metadata only, no
plaintext or hash); `DELETE /api/v1/systems/{code}/api-keys/{key_id}` (or
the "Revoke" button next to a key in the frontend) revokes one
immediately.

A key is refused with `403` while its system is inactive or archived. To post
to an existing conversation, the system must subscribe to its topic or
already have a ticket in it; otherwise that's a `403` too.

**② Outbound secret** (the bridge → the system) — what the bridge sends on
every webhook delivery, under *How the bridge signs in to this system*
in the system's settings (API: `outbound_secret` / `clear_outbound_secret` on
`POST`/`PATCH /api/v1/systems`). Use whatever value that system's webhook
expects; it's stored encrypted and never shown again. It goes into one
header, `auth_config.header` (defaults to `X-API-Key`), optionally
prefixed with `auth_config.value_prefix` (CLAUDE.md Decision 9). Common
patterns:

| Pattern | Header name | Value prefix |
|---|---|---|
| Custom API key header (default) | *(leave blank → `X-API-Key`)* | *(leave blank)* |
| Standard bearer token | `Authorization` | `Bearer ` (with a trailing space) |
| Some other custom scheme | whatever the destination expects | whatever prefix it expects, if any |

Leave the secret empty for a system that doesn't check who calls it. If a
stored secret can't be decrypted (e.g. `SECRETS_ENCRYPTION_KEY` changed),
deliveries to that system fail — and are retried — with the reason in the
audit log; they're never sent without the header.

**Self-signed certificates**: if a system's Base URL uses HTTPS with a
self-signed (or otherwise untrusted) certificate, deliveries fail with a
`CERTIFICATE_VERIFY_FAILED` network error. Turn on "Accept a self-signed
certificate" in that system's settings (API: `"verify_tls": false` on
`POST`/`PATCH /api/v1/systems`) to skip verification for that system
only; every other system keeps full verification (CLAUDE.md Decision 15).
The connection is still encrypted, but no longer authenticated, so the
outbound secret could be intercepted by anyone able to sit in the middle
— prefer a certificate from a trusted (or internal) CA where possible.

There's no built-in HTTP Basic Auth support — it needs a real
`base64(username:password)` encoding step this project doesn't implement
(see CLAUDE.md Decision 9); OAuth2 token exchange and HMAC request
signing aren't supported either, for the same reason (not a config
option, would need new code in `dispatcher.py`).

---

## 5. Configuration frontend security

The configuration (`/api/v1/systems`, `/api/v1/topics`, `/api/v1/users`) and audit
(`/api/v1/conversations`, `/api/v1/deliveries`, `/api/v1/audit`) endpoints, and the static
frontend's own data, require an **authenticated admin session** —
implemented in-app (`app/api/auth.py`, `require_login` in
`app/security.py`), not delegated to an external proxy. See CLAUDE.md
Decision 11 for why this changed from the original design (which assumed
Cloud Run IAP sat in front of the service — no longer the case now that
this deploys to a self-hosted VM/container behind plain nginx).

**How it works**: `POST /api/v1/auth/login` (username + password) sets an
httpOnly session cookie on success; the session is tracked server-side in
the `sessions` table (SHA-256 hash of the token only, same pattern as
inbound API keys — see `migrations/005_admin_authentication.sql`) and
expires after `SESSION_LIFETIME_HOURS` (default 12). The frontend
(`app/frontend/app.js`) redirects to `login.html` whenever any API call
returns 401 — on page load or mid-session, once the session expires or is
revoked — and the account sheet has *Change password* and *Log out* (`POST
/api/v1/auth/change-password`, `POST /api/v1/auth/logout`). Changing the
password also revokes every *other* active session of that user; the one
used to make the change stays signed in.

**Brute-force throttling**: after `LOGIN_MAX_FAILED_ATTEMPTS` (default 5)
failed logins for one username within `LOGIN_LOCKOUT_MINUTES` (default
15), further attempts for that username get `429 Too Many Requests` —
even with the correct password — until the window slides past them. A
successful login resets the count. Failures are recorded in the audit log
as `admin_login_failed`, which is also what the throttle counts. It's
per-username, not per-IP, so someone hammering `admin` can keep the real
admin locked out for as long as they keep trying; if that happens, block
the source at nginx.
Trying many *different* usernames isn't locked out, so also rate-limit
`/api/v1/auth/login` per client address there.

**Default admin account**: migration `005` seeds one admin user:
- Username: `admin`
- Password: `ChangeMe-Immediately!`

It's a known value in git history, so it only works to choose a new one:
since 0.18.0 (migration `013`), signing in with it opens a *Set a new
password* sheet that can't be dismissed, and every admin endpoint
answers `403 Set a new password first.` until it's done (`POST
/api/v1/auth/change-password` does the same from a script). A deployment
that already changed it isn't affected.

**More users** (*Setup › Users*, `/api/v1/users` - CLAUDE.md Decision
21): *Add user* takes a username and returns a **temporary password,
shown once** - give it to the person privately; they choose their own
at their first sign-in, the same way. Everyone is a full admin, including
over other users; the audit log records who added, reset or deactivated
whom. From a user's sheet:
- *Reset password* - for a forgotten password or a lockout: signs them
  out everywhere and gives them a new temporary one (it also lifts the
  failed-login lockout for that username).
- *Deactivate* - signs them out and refuses their sign-in from then on;
  *Reactivate* undoes it, with the password they had. Users are never
  deleted, so their history in the audit log keeps a name.

You can't reset or deactivate yourself there (use *Account › Change
password*), and the last active user can't be deactivated.

`POST /api/v1/events` (called by external systems) is **not** covered by
admin sessions — it keeps its own per-system API key (credential ① in
[Credentials at a glance](#credentials-at-a-glance)), since those are
machine-to-machine callers, not human admins. `POST /api/v1/sync` accepts
an admin session (*Send pending now* in the frontend), plus `SCHEDULER_SHARED_SECRET` only
if you configured one for Cloud Scheduler (section 4.6).

An external layer (Cloud Run IAP, an authenticated `gcloud run services
proxy` tunnel, or your reverse proxy's own auth) is now optional
defense-in-depth on top of the above, rather than the only mechanism.

---

## 6. Day-to-day operation

- **Following a conversation**: *Conversations*, then open one. It reads
  as a thread: each message a system sent (status, its own ticket ref,
  `metadata`), with a receipt per destination underneath - delivered,
  waiting, or failed with an inline *Retry*. Select a receipt for the
  exact payload. Search by subject, ticket ref or conversation ref
  (`PATIENT_ADMIN-1042`); `#/conversations/PATIENT_ADMIN-1042` opens it
  directly, as does `GET /api/v1/conversations/PATIENT_ADMIN-1042`.
- **Adding a new system (e.g. a 3rd team)**: *Setup › Systems* → *Add
  system*. Requires no code deployment. Until every system has a topic
  and a key, the Overview screen lists what's missing.
- **A system the bridge can't reach** (no public URL): under *How this
  system receives messages*, choose *It collects them*. It then reads its
  messages from its inbox with its own key ("Receiving messages without a
  webhook" above); its waiting messages show as *Waiting to be collected*,
  and Overview warns if it hasn't collected for 15 minutes.
- **Retiring a system**: open it in *Setup › Systems* and scroll to the
  bottom. **Archive system** switches it off and hides it from lists and
  filters: its keys are refused, it gets no messages, and its history
  stays (*Show archived* below the list brings it back into view, and
  *Unarchive* restores it, still switched off). **Delete system** is only
  offered for a system that never exchanged a message - one created by
  mistake or for a test; its keys and subscriptions go with it, its audit
  entries stay. API: `POST /api/v1/systems/{code}/archive`, `.../unarchive`,
  `DELETE /api/v1/systems/{code}` (`409` if it has messages; `deletable`
  in each system says which).
- **Adding a new topic / changing subscriptions**: *Setup › Topics* →
  *Add topic*; turn it on or off under *Topics this system receives* in a
  system's settings to change what that system receives. Both are no-deploy configuration
  changes - unsubscribing takes effect immediately (see CLAUDE.md
  Decision 8).
- **Seeing what was sent**: *Deliveries* (status *All*, filter by
  destination) - one row per message per destination; select a row for
  the exact JSON body POSTed (or still to be POSTed) to that system, and
  a link to its conversation.
- **Diagnosing a failed delivery**: the red badge on *Deliveries* (and
  the banner on Overview) counts failed ones. *Deliveries* with status
  *Failed* shows each with its last error; *Activity* shows every attempt
  (`delivery_failure`).
  An entry stays `pending` (retried on each sync) until `max_attempts`, at
  which point it becomes `failed` for manual intervention.
- **Retrying failed deliveries**, once the cause is fixed (URL, secret,
  certificate setting): in *Deliveries*, click *Select*, pick the failed
  entries and click *Retry* - or use *Retry* on one delivery, in its
  sheet or in the conversation thread (API: `POST /api/v1/deliveries/retry`
  with `{"outbox_ids": [...]}`, then `POST /api/v1/sync`). They go back
  in the queue with their original payload and attempts reset, and the
  frontend sends them right away and reports what happened. Only `failed` entries can be retried; the audit
  log records each retry (`delivery_retry_requested`, with the previous
  error). Each payload's `event` was decided when it was queued, so if a
  system never received a conversation's first message, its follow-ups
  are `ticket.created` too - its adapter should key on `conversation_id`
  rather than open a ticket per message. Without the frontend, the SQL
  equivalent is:
  ```sql
  UPDATE outbox SET status = 'pending', attempts = 0
  WHERE id = <row_id> AND status = 'failed';
  ```

---

## 7. Continuous Integration / Continuous Delivery

Two GitHub Actions workflows live in `.github/workflows/`:

- **`tests.yml`** — runs `uv run pytest --cov -v` (with a Postgres service
  container for the integration tests, failing below 80% coverage) on
  every push to `main` and on every pull request targeting `main`. This is the "Tests" badge at
  the top of this file.
- **`docker-publish.yml`** — on every push to `main` (and on tags matching
  `X.Y.Z`, no `v` prefix), runs the test suite again as a gate, then builds
  the image from the `Dockerfile` and pushes it to the
  [GitHub Container Registry](https://github.com/alexsantos/ticket-bridge/pkgs/container/ticket-bridge)
  (`ghcr.io/alexsantos/ticket-bridge`). Pushes to `main` are tagged
  `latest` and with the commit SHA; version tags additionally get a
  semver tag. This is the "Docker image" badge at the top of this file.
  On a tag push, it also creates a GitHub Release (see below).

Both workflows authenticate with the repository's built-in `GITHUB_TOKEN` -
no extra secrets need to be configured. The GHCR package's visibility
(public/private) is managed from the repository's **Packages** settings on
GitHub, independently of these workflows.

To deploy a published image to Cloud Run instead of building it locally
(see section 4.5), point `gcloud run deploy` at
`--image=ghcr.io/alexsantos/ticket-bridge:latest`; Cloud Run can pull from
GHCR directly if the package is public, or via a registry credential if
it's kept private.

### 7.1. Cutting a release

`pyproject.toml`'s `version` field is the single source of truth - the
git tag must match it exactly (no `v` prefix), or the workflow fails
before building or releasing anything:

```bash
# 1. Bump the version in pyproject.toml, then commit it
git commit -am "Bump version to 0.2.0"

# 2. Tag with the exact same version and push the tag
git tag 0.2.0
git push origin main --tags
```

This triggers `docker-publish.yml`'s tag path: tests → validate the tag
matches `pyproject.toml` → build and push `ghcr.io/alexsantos/ticket-bridge:0.2.0`
(and `:latest`) → create a GitHub Release named `0.2.0` with
auto-generated notes (the commit list since the previous tag) and a link
to the published image.

---

## 8. Suggested next steps (out of scope for this skeleton)

- Alerts (e.g. Telegram, similar to other internal projects) when outbox
  entries reach `status = 'failed'`.
- Pagination on `GET /api/v1/conversations` for higher production volumes
  (`GET /api/v1/audit` already paginates - `limit`/`offset`, response
  wrapped in `{items, limit, offset, has_more}`, see the Activity screen).
- Webhook signature validation (HMAC) instead of just an API key, if any
  external system supports it.

## License

MIT — see [LICENSE](LICENSE).
