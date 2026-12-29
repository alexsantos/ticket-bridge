# CLAUDE.md — Ticket Bridge

This file is the source of truth for **why** the system is designed the
way it is. It exists to regain context in future sessions (human or
AI-assisted) without repeating the architecture discussion from scratch.

## Original problem

Two teams used OSTicket as a shared system: one team creates a ticket for
the other, and both track its status in the same place. OSTicket is being
decommissioned. Each team will move to its own operational support
application (different from each other), and the ability to correlate and
synchronize the state of a "process" across the two (and potentially more)
systems needs to be preserved.

## Decision 1 — Central bridge, not direct point-to-point integration

**Rejected alternative**: each system exposes an API and calls the other's
API directly.

**Why it was rejected**:
- Couples the two systems to each other's contract; changing one's schema
  forces the other to react.
- Doesn't scale to N systems — direct integration is O(N²).
- Without a single owner of correlation, there's no central place for
  auditing, reprocessing, or diagnosing a sync that fails midway.
- Risk of a notification loop (A updates → notifies B → B updates →
  notifies A → ...) with no natural cutoff.

**Decision made**: a neutral bridge service, with its own correlation
table (`conversations` / `conversation_participants`) that doesn't belong
to either system. This lightly recreates the "source-of-truth hub" role
that OSTicket implicitly played — but now explicit, federated, and
independent of the number of systems involved.

## Decision 2 — Outbox pattern on Postgres, not RabbitMQ/Pub-Sub

**Rejected alternative**: a dedicated message queue (RabbitMQ, as used in
other projects by the author, or Cloud Pub/Sub).

**Why it was rejected for this specific case**:
- The explicit requirement was "a very lightweight system that can run on
  Cloud Run alone." RabbitMQ assumes an always-on consumer, which doesn't
  fit Cloud Run scaling to zero between traffic spikes.
- An external broker is one more component to operate, upgrade, and
  monitor for an event volume that is, by nature, low (ticket status
  changes between two teams, not a high-throughput pipeline).

**Decision made**: the `outbox` table works as the queue. Writing the
business event (conversation/participant) and inserting into the queue
happen in the **same Postgres transaction**, eliminating the "dual write"
problem that would exist with a separate external broker. `SELECT ... FOR
UPDATE SKIP LOCKED` guarantees that multiple concurrent invocations of the
`/sync` endpoint never process the same row twice, with no external
coordination.

**Consciously accepted trade-off**: synchronization latency on the order of
minutes (originally Cloud Scheduler's cadence, now the in-process
scheduler's interval - see update below), not seconds. For synchronizing
ticket state between teams — not for real-time clinical events — this is
adequate. If the latency requirement changes in the future, the natural
migration would be to replace polling with Pub/Sub push, keeping the
`outbox` table as an audit/replay log.

**Update — in-process scheduler instead of Cloud Scheduler**: the original
rationale for driving `/sync` from an external pinger (Cloud Scheduler)
was specifically Cloud Run's scale-to-zero model — a Cloud Run instance
can't be relied on to keep a background thread alive between requests.
Once the deployment target changed to a continuously-running process (a
VM, a long-lived container), that constraint no longer applies, and the
external dependency became unnecessary complexity rather than a
requirement. `app/scheduler.py` now runs an in-process APScheduler
(`AsyncIOScheduler`) job on the same event loop as the rest of the app,
calling the same `sync_service.run_sync_batch()` the HTTP endpoint uses
(the endpoint was kept as a manual/on-demand trigger, not removed). The
outbox's `FOR UPDATE SKIP LOCKED` concurrency guarantee is what makes this
safe even if the app ever runs as multiple instances, each with its own
independent scheduler firing on its own timer — at worst this means
redundant polling queries across instances, never double-processing. If
this deployment ever moves back to something that scales to zero (Cloud
Run), `SYNC_SCHEDULER_ENABLED=false` reverts to the original
externally-triggered model with no code changes.

## Decision 3 — Support for N systems from the start, not just A/B

When the question "what if a third application shows up?" came up, the
answer wasn't "add more columns" but to generalize the model:
- `conversation_participants` is an associative table (conversation ↔
  system), not fixed `system_a_ref` / `system_b_ref` columns.
- The outbox fan-out on insert is "every participant of the conversation
  except the source," not "the other side of the pair."
- Each system's configuration (`systems`) includes everything specific to
  it (URL, authentication), so that adding a new system is a configuration
  operation via the frontend, not a code change. (Status vocabulary and
  payload shape are deliberately *not* part of this per-system
  configuration - see Decision 4.)

Cost of this decision: one extra table and one extra FK, essentially nil.
Benefit: avoids rewriting the data model when a 3rd or 4th system shows up
— which, given the author's integration history (Mirth Connect linking
multiple clinical systems), was a realistic scenario, not a hypothetical
one.

## Decision 4 — One canonical status vocabulary, enforced, not mapped

**Superseded approach**: the bridge originally let each system define its
own `status_mapping` (`{internal: external}`, e.g. `system_a` mapped
`new`→`Open`, `system_b` mapped `new`→`NEW`) and its own `payload_template`
(a JSON shape with placeholder substitution, optionally split into
`on_create`/`on_update` variants). The bridge adapted itself to each
destination's own vocabulary and format; adding a system meant configuring
translation rules, not writing code.

**Why it was reversed**: this flexibility recreated exactly the kind of
per-integration drift that a shared correlation hub is supposed to
eliminate. The author's prior experience with OSTicket was the opposite
model — one fixed set of concepts/statuses/formats that every integrating
team had to conform to, a "closed spec." Integrating teams generally
*prefer* a closed spec: it's a fixed contract to build against once, not a
configuration surface to keep in sync as the bridge's mapping/template
JSON evolves. It also closed a real, previously-undetected gap: inbound
`status` was never actually translated from a source system's own
vocabulary in the first place (`external_to_internal` existed but was
dead code — never called), so in practice every caller already had to send
canonical vocabulary for the system to behave correctly. The per-system
mapping was only ever doing half its intended job, silently.

**Decision made**: the bridge defines one canonical status vocabulary
(`new`, `in_progress`, `waiting_third_party`, `resolved`, `closed` — see
`CanonicalStatus` in `schemas.py`) and one fixed outbound payload shape
(`OutboundTicketEvent`, built by `payload_builder.build_outbound_payload`)
that every system receives identically. There is no per-system
`status_mapping` or `payload_template` anymore (removed by migration
`003_standardize_ticket_status.sql`, which also adds `CHECK` constraints
on `conversations.overall_status` and `conversation_participants.local_status`
so the vocabulary is enforced at the database level too, not just at the
API boundary via Pydantic's `CanonicalStatus` enum). Translating between
this canonical vocabulary and whatever a given system's own internal
states are is now that system's own adapter code's job entirely — the
bridge no longer knows or cares what "Open" or "NEW" mean to anyone.

**Note**: this is specifically about the *status vocabulary and payload
shape*. `external_ref` (each system's own ticket ID) intentionally stays
system-specific — there is no ID mapping today and none is proposed; the
two concepts are easy to conflate but are independent decisions.

This means the bridge itself never grows per-system special-casing: the
contract is the same size regardless of how many systems join. The cost
moved from "bridge configuration, per system" to "each system's own
integration code," which is exactly where the user wants it.

**Update — `metadata` passthrough**: the first version of this decision
also dropped `IncomingEvent.metadata` from the outbound contract entirely
(it was accepted on input but only ever recorded in `audit_log`, never
forwarded), reasoning that untyped passthrough would recreate the same
per-integration drift this decision removes. That reasoning held only as
long as no concrete use actually needed it. The flagship use case
(`examples/README.md` — a clinical system and a patient-registration/
insurance system exchanging updates on a single case almost like a chat)
made the gap obvious: `system_b` finds a patient's insurance number and
has no way to hand it to `system_a` — only `status` crosses the bridge,
never the actual result of the work. So `OutboundTicketEvent` now carries
`metadata` too, forwarded from `IncomingEvent.metadata` as-is, per event
(not accumulated across the conversation - each message's metadata stands
alone, same as `status` does). This keeps the *shape* fixed (every
destination still gets the same top-level fields, always) while letting
the *contents* of `metadata` be whatever the two teams on either side of a
given topic agree to put there - the bridge itself never interprets it.

**Where that agreement is recorded**: since the bridge deliberately does
not validate `metadata`'s contents, there has to be *somewhere* the two
integrating teams write down which keys they expect (e.g. `insurance_number`,
`note`) - otherwise it's tribal knowledge. That place is the topic's own
`description` field (`topics.description`, editable via the "Topics" tab
or `PATCH /api/v1/topics/{code}`, visible to any integrating team via
`GET /api/v1/topics`) - see the seeded `PATIENT_ADMIN` topic in
`002_seed_example.sql` for the convention. This is documentation, not
enforcement: nothing rejects a call that omits or misspells an expected
key. If that turns out not to be enough, the natural next step is a
per-topic JSON Schema column that the bridge actually validates `metadata`
against - deliberately not implemented yet, since it reintroduces a
configuration surface and should only be added once there's a concrete
need for it, the same reasoning `metadata` passthrough itself only
existed once a concrete need appeared.

## Decision 5 — Loop prevention

Each `outbox` row explicitly records `source` (who generated the event)
and `destination` (who it's going to). The fan-out when processing a
received event always excludes the source from the list of destinations.
This alone prevents the immediate echo (A→B→A in the same operation).

**Note for future evolution**: the current skeleton does not yet implement
deduplication of semantically identical events coming from different
sources within short time windows (e.g. both systems updating the same
field almost simultaneously). If this becomes a real problem in
production, the natural place to solve it is
`correlation_service.find_or_create_conversation`, comparing the already
stored `local_status` against the new one before generating fan-out.

## Decision 6 — No ORM

Database interaction uses explicit SQL via asynchronous `psycopg3`, not
SQLAlchemy or another ORM. With a handful of tables and relatively simple
queries, an ORM would add a layer of abstraction with no real benefit, and
the concurrency logic (`FOR UPDATE SKIP LOCKED`) is more direct to write
and reason about in plain SQL than through ORM abstractions.

## Decision 7 — Frameworkless frontend

The configuration/audit frontend is vanilla HTML + CSS + JavaScript,
served as static files by FastAPI itself (`StaticFiles`). There is no
build step (webpack/vite/etc.). Rationale: this is a low-traffic internal
admin panel, not an end-user application — the maintenance cost of a build
pipeline isn't justified by the gain.

## Decision 8 — Topics: mandatory ticket categorization + subscription-driven fan-out

**Problem closed**: Decision 3's fan-out only reaches systems that already
hold a `conversation_participants` row for a conversation — a brand-new
conversation notified nobody, because nobody had linked to it yet. A second
system had to learn the `conversation_id` out-of-band and call
`/api/v1/events` itself before it received anything. There was also no way
to route a ticket to only the systems actually interested in that kind of
work.

**Decision made**: every conversation must declare a `topic_code` (from a
`topics` lookup table, e.g. `INFRA`, `SPM`, `SALES`) at creation, immutable
afterward. Each system declares its own interests in
`system_topic_subscriptions`. Fan-out (`correlation_service.
list_fanout_destinations`) is now driven strictly by "is this system
currently subscribed to the conversation's topic" — not by prior
participant membership. The name **`topic`** (not `subject`) was chosen
deliberately to avoid colliding with the pre-existing free-text
`conversations.subject` column (the human-readable ticket title, left
untouched) — pub/sub terminology maps directly onto what this is.

**Consciously chosen trade-offs**:
- **A system must be subscribed to a topic to create a ticket under it.**
  Not enforced as a side effect — an explicit check in
  `app/api/events.py` before `find_or_create_conversation` runs.
- **Unsubscribing is immediate and absolute.** A system that removes its
  subscription to a topic stops receiving any further fan-out for that
  topic right away, even for conversations it already has an open ticket
  on — there is no "grandfathering" of existing participants. This favors
  predictability ("your subscriptions are exactly what you get") over
  guaranteeing continuity on tickets already in flight. If that proves too
  strict in practice, the extension point is
  `list_fanout_destinations`: add a `UNION` with systems that already hold
  a `conversation_participants` row, the same way Decision 3's original
  model worked.
- **No new loop risk relative to Decision 5**: the source is still
  unconditionally excluded from its own fan-out, and the destination query
  still runs exactly once per inbound event — subscriptions only widen the
  candidate list evaluated once, they don't add a new recursive trigger
  path.

**Payload shape**: since fan-out can now reach a system with no prior link
to the conversation, `OutboundTicketEvent` (see Decision 4) has an `event`
field — `"ticket.created"` when the destination has no
`conversation_participants` row yet, `"ticket.updated"` otherwise — so a
destination can tell "please open a ticket" apart from "update your
existing ticket X" (via `external_ref`, present only on `ticket.updated`).
This was originally implemented as a per-system `on_create`/`on_update`
payload-template mechanism; Decision 4 replaced that with one fixed shape
for every destination, `event` included.

## Decision 9 — One generic outbound authentication mechanism, not a choice of types

**Superseded approach**: `systems.auth_type` was an enum (`api_key` |
`bearer` | `basic`), each branch hardcoding how `dispatcher.deliver()`
applied the resolved secret: `api_key` put it in a configurable header
(default `X-API-Key`); `bearer` always used `Authorization: Bearer
<secret>`; `basic` always used `Authorization: Basic <secret>`.

**Why it was reversed**: answering a support question about how to
configure Basic Auth surfaced that it never actually worked ergonomically
- HTTP Basic Auth requires `Authorization: Basic base64("user:password")`,
but the code did `f"Basic {resolved_secret}"` with no encoding step, so
`secret_ref` had to resolve to an already-base64-encoded credential pair,
pre-computed by hand, with nothing in the code, UI, or docs explaining
that. Looking at the other two options while fixing this, `api_key` and
`bearer` turned out to be doing the exact same thing - put a secret in a
header - differing only in *which* header and whether there's a fixed
string prefix on the value. Three enum branches for what's really one
mechanism with two knobs was accidental complexity, not a real design
requirement.

**Decision made**: `systems.auth_type` is gone (dropped by migration
`004_unify_auth_mechanism.sql`). There is one mechanism: if a secret is
configured, it's placed into `auth_config['header']` (default
`X-API-Key`), optionally prefixed with `auth_config['value_prefix']`
(e.g. `"Bearer "`, with a trailing space, reproduces the old `bearer`
behavior exactly; empty by default reproduces the old `api_key`
behavior exactly). Basic Auth is dropped entirely rather than fixed -
nothing in this project needs it today, and if it's needed later the
right fix is a real `base64(username:password)` encoding step in
`dispatcher.py`, not resurrecting a three-way enum.

**What's still out of scope**: this only covers "secret in a header"
schemes. A system requiring OAuth2 token exchange (fetch a short-lived
token, then use it) or HMAC request signing would need real new code in
`dispatcher.py`, not a config change - no worse off than before this
decision, since none of the three original options covered those either.

**Amended by Decisions 13-14**: the secret's value is now set from the
frontend and stored encrypted; `secret_ref` was removed in 0.8.0. The
header / value-prefix mechanism described here is unchanged.

## Decision 10 — Inbound API key lifecycle: an endpoint + a one-time reveal, not manual SQL

**Problem closed**: `api_keys` (the table backing `X-API-Key` on `POST
/api/v1/events`, see `app/security.py`) has always stored `active` and
`revoked_at` alongside `key_hash`, but until now nothing in the API or
frontend actually used them — a new inbound key could only be issued by
generating one by hand and inserting its hash directly via SQL (still
documented as the fallback in `migrations/002_seed_example.sql`'s
comment). That's a reasonable stopgap for a skeleton's seed data, not a
sustainable way to onboard a real system or to revoke a leaked key
without shell/DB access.

**Decision made**: `POST /api/v1/systems/{code}/api-keys` generates a key
server-side (`secrets.token_urlsafe(32)`, via
`app/security.py:generate_api_key`), persists only its SHA-256 hash, and
returns the plaintext exactly once, in that response. `GET
.../api-keys` lists a system's keys by metadata only (`description`,
`active`, `created_at`, `revoked_at` — never plaintext or hash); `DELETE
.../api-keys/{key_id}` sets `active = FALSE, revoked_at = now()` rather
than hard-deleting, so a revoked key still shows up in the audit trail
instead of silently disappearing. All three write to `audit_log`
(`inbound_api_key_created` / `inbound_api_key_revoked`), the same
convention `systems.py`'s existing CRUD already follows.

The frontend mirrors this exactly: the "Systems" tab's edit dialog (only
once a system has been saved and has a `code` to attach keys to) gets an
"Inbound API keys" section with the same list/generate/revoke, and
generating a key opens a one-time reveal dialog — plaintext shown once in
a read-only field with a copy button and an explicit "won't be shown
again" warning, then the field is cleared on close so the value doesn't
linger in the DOM. This is the same UX Kibana uses for Elasticsearch API
keys and Stripe/GitHub use for theirs — not a novel pattern, chosen
because it's the shape users already expect for a secret that is
mechanically incapable of being displayed again (only the hash exists
server-side after creation).

**Why generation is server-side, not typed in by an admin**: unlike
`systems.auth_config.secret_ref` (Decision 9), which names a secret that
already exists somewhere else (Secret Manager, `.env`), an inbound key
has no other source of truth to point at — the bridge itself is the only
party that needs to mint it. Letting an admin type in an arbitrary string
would reintroduce exactly the weak/reused/guessable-secret problem
`secrets.token_urlsafe` exists to avoid.

**Consciously not done**: no endpoint to *list keys across all systems*
(only per-`code`, matching how `auth_config` and topic subscriptions are
already scoped in this file) - there is no dedicated top-level "API Keys"
page, since every key belongs to exactly one system and the existing
Systems tab is already the natural place an admin would look for it. If
key volume per system ever grows large enough that this list becomes
unwieldy, the extension point is `list_api_keys` in `app/api/systems.py`.

## Decision 11 — Admin frontend authentication: bcrypt + DB-backed sessions, not JWT/IAP

**Problem closed**: this project's original design (see the now-removed
"Human authentication for the frontend" item below) deliberately deferred
human auth for the Systems/Topics/Conversations/Audit frontend to an
external layer - specifically Cloud Run IAP, or an authenticated tunnel.
That assumption held only as long as the deployment target was Cloud Run.
It has since moved to a self-hosted VM/container behind a plain nginx
reverse proxy (see the reverse-proxy-path-prefix work earlier in this
file's history), which provides no such layer - the admin frontend had,
in practice, zero authentication of its own.

**Decision made**: real in-app authentication, added by
`migrations/005_admin_authentication.sql` and `app/api/auth.py`:

- **Password hashing: bcrypt**, not a hand-rolled stdlib scheme. Every
  other credential in this project (`api_keys.key_hash`,
  `sessions.token_hash`) is a fast SHA-256 hash of a high-entropy
  server-generated secret, which is correct for those - they're never
  brute-forceable dictionary targets. A human-chosen password is exactly
  that kind of target, so it needs a deliberately slow, salted algorithm;
  bcrypt is the well-audited standard for this, and the one new dependency
  it costs is a reasonable trade against hand-rolling PBKDF2 iteration
  counts and constant-time comparisons correctly.
- **Sessions are DB-backed** (`sessions` table), not a stateless JWT.
  Chosen specifically so logout/revocation is immediate and inspectable
  via plain SQL - the same reasoning `api_keys` already uses
  (`active`/`revoked_at`, never a hard delete). A stateless JWT would need
  a separate revocation blocklist to get the same property, which is more
  moving parts for no benefit at this project's scale (Decision 6: no ORM,
  plain SQL, keep it simple).
- **Transport is an httpOnly cookie**, not a bearer token the frontend
  holds in JS/localStorage. This was the deciding factor for not touching
  every existing `fetch()` call site in `app.js`: the browser attaches the
  cookie automatically, so `loadSystems`/`loadTopics`/etc. needed zero
  changes. A single `window.fetch` wrapper at the top of `app.js`
  redirects to `login.html` on any 401, so an expired/revoked session
  mid-use is handled the same way as on page load (`start()`'s `GET
  /api/v1/auth/me`) - consequently no admin endpoint may use 401 for
  anything but "no valid session" (a wrong *current* password on
  `change-password` is a 400 for this reason). `SameSite=Lax` plus this being a
  same-origin, low-traffic internal admin tool is judged sufficient CSRF
  mitigation without adding a separate CSRF-token mechanism.
- **Default admin seeded in the migration**, not bootstrapped from env
  vars at startup. Simpler and always present after running migrations,
  at the cost of a known-shape default credential (`admin` /
  `ChangeMe-Immediately!`, see README.md section 5) sitting in git
  history - the same trade-off `002_seed_example.sql` already makes for
  its dev API keys, except this one seeds in every environment (there is
  no other bootstrap path into `users`), so the loud "change this
  immediately" documentation matters more here than it does for dev-only
  seed data.
- **Login brute-force throttling is per-username, counted from
  `audit_log`**, not a separate table or an in-memory counter. Failed
  logins are recorded as `admin_login_failed` (worth auditing anyway);
  `_recent_failed_logins` in `app/api/auth.py` counts them within
  `LOGIN_LOCKOUT_MINUTES`, ignoring any before the username's last
  successful login, and at `LOGIN_MAX_FAILED_ATTEMPTS` further attempts
  get a 429 before bcrypt runs. Being DB-backed, it holds across multiple
  instances, which an in-process counter wouldn't. Per-username rather
  than per-IP because the known default username is the real target, and
  a per-IP limit behind nginx would need trusted `X-Forwarded-For`
  handling. Accepted cost: anyone can keep a known username locked out by
  continuing to fail against it - an availability nuisance, not a breach,
  handled by blocking the source at the proxy.
- **Changing a password revokes the user's other sessions**, not the one
  making the change - a leaked or forgotten session must not outlive the
  password it was opened with.

**Scope, deliberately**: this protects the human admin surface only -
`systems`/`topics`/`conversations`/`audit` routers, plus a client-side
redirect for the static frontend. `POST /api/v1/events` (per-system API
key) and `POST /api/v1/sync` (scheduler shared secret - since Decision 14
it also accepts an admin session) are untouched -
those already authenticate distinct, non-human callers correctly; folding
them into admin sessions would conflate two different trust boundaries.

**Consciously not done**: no password-change *policy* beyond a minimum
length (8 chars, `ChangePasswordRequest` in `schemas.py`) - no complexity
rules, no expiry, no MFA. No self-service account creation - `users` rows
were DB-only, same maturity level `api_keys` was at before Decision 10.
*Superseded by Decision 21: admins now add users from the frontend.*
No pruning of expired/revoked `sessions` rows - mirrors
`api_keys`, which also never prunes; fine at this data volume.

## Decision 12 — The simulator is an independent sub-project, not part of the app

**Problem closed**: testing a conversation end to end needs at least two
systems, and a dev environment often has only one real one.
`examples/dummy_system.sh` covers that from a terminal; `simulator/` is
the same idea with a UI - a stand-in external system that sends, receives
and replies to tickets.

**Decision made**: it lives in this repo (`simulator/`) but shares nothing
with `app/` at the code level - its own `pyproject.toml`/`uv.lock`,
Dockerfile, CI job, and its own copy of the integration contract
(`simulator/sim/contract.py`), talking to the bridge only over the
public HTTP API with a per-system API key. That's deliberate: it should
behave exactly like another team's adapter, including breaking the same
way if the contract changes - importing `app.schemas` would hide exactly
the drift it exists to catch. Same repo rather than a separate one so it
versions and runs (compose profile `simulator`) alongside the bridge it
targets; being self-contained, it can move to its own repo as-is if other
teams ever want it as a reference adapter. It's published as its own image
(`ghcr.io/<repo>-simulator`, same tags as the bridge) so hosts that only
`docker compose pull` can run it too.

**Consciously not done**: no login on the simulator UI (it's a dev tool -
compose binds it to 127.0.0.1 only); no bridge admin calls - registering it as a
system stays a manual step in the bridge's Systems tab, so the simulator
never needs admin credentials.

## Decision 13 — Outbound secrets can be set from the frontend, stored encrypted

**Problem closed**: Decision 9 left the outbound secret's *value* outside
the bridge - `auth_config.secret_ref` only names an environment variable
or Secret Manager secret, so setting or rotating one meant shell access
to the host to edit `.env` and restart. Investigating that surfaced a
worse bug: `secrets.py` read environment variables **only** when
`ENVIRONMENT=local` and went to Secret Manager otherwise. On a
self-hosted VM with `ENVIRONMENT=production` (which Decision 11's
HTTPS-only session cookie asks for), `.env` secrets were silently
ignored - and since an unresolved secret meant "deliver without auth",
destinations received unauthenticated calls with only a log line to
show for it.

*Partly superseded by Decision 14: `secret_ref` and the env-var/Secret
Manager lookup below were removed in 0.8.0, and `has_stored_secret` became
`has_secret`. The encryption design is unchanged.*

**Decision made** (`migrations/006_stored_outbound_secrets.sql`,
`app/services/secret_store.py`):

- **A write-only "Outbound secret" field** per system (API
  `outbound_secret` / `clear_outbound_secret`; `has_stored_secret` in
  `SystemOut`), same UX as inbound API keys - set, replace or clear,
  never shown back. The audit log records only that it changed.
- **Encrypted at rest with Fernet**, keyed by `SECRETS_ENCRYPTION_KEY`
  from the environment. Unlike `api_keys.key_hash` it can't be a hash -
  the bridge must send the real value - so the choice was plaintext vs.
  encrypted; encrypted means a database dump or backup alone reveals
  nothing. Costs one dependency (`cryptography`) and one key that must be
  kept: lose or change it and stored secrets have to be re-entered. With
  no key configured, saving a secret is refused (400), never stored in
  plaintext as a fallback. Single key, no rotation support (`MultiFernet`
  would be the extension point if needed).
- **Stored secret wins over `secret_ref`** when both are set;
  `secret_ref` stays for Secret Manager / env-var setups.
- **`resolve_secret` no longer depends on `ENVIRONMENT`**: env var
  (`secret_ref.upper()`) first, then Secret Manager if
  `GOOGLE_CLOUD_PROJECT` is set. Only successful lookups are cached, so a
  Secret Manager outage doesn't leave a secret "missing" for the life of
  the process.
- **A configured-but-unavailable secret fails the delivery**
  (`sync_service.resolve_outbound_secret` raises `DeliveryError`: marked
  failed, retried, reason in the audit log) instead of sending it
  without the header. A system with no secret configured at all is
  still delivered to without auth, as before.

## Decision 14 — Fewer credentials: one source per secret, nothing per-system in the environment

**Problem closed**: after Decision 13 an admin faced six credential
concepts - per-system inbound key, per-system outbound secret set in the
UI *or* by `secret_ref` (env var *or* Secret Manager), the scheduler
shared secret, the admin password, and the encryption key - and it wasn't
obvious which ones a VM deployment actually needed. Two of them had no
job left there: `secret_ref` duplicated the stored secret, and
`SCHEDULER_SHARED_SECRET` guarded `/sync` for an external pinger the VM
doesn't have - with a known default (`change-me-in-production`) when
left unset.

**Decision made** (0.8.0):

- **The stored secret is the only outbound secret.** `secret_ref`,
  `app/services/secrets.py` and the `google-cloud-secret-manager`
  dependency are gone; the API rejects `auth_config.secret_ref` (and any
  key other than `header`/`value_prefix`). On Cloud Run,
  `SECRETS_ENCRYPTION_KEY` comes from Secret Manager through Cloud Run's
  own `--set-secrets`, so the app never calls Secret Manager itself.
- **Leftover references fail loudly, never silently.** Migration
  `007_retire_secret_ref.sql` removes `secret_ref` only where a stored
  secret already took precedence. Anywhere else it stays as a marker:
  `resolve_outbound_secret` fails the delivery with an explanation, and
  `SystemOut.has_legacy_secret_ref` makes the Systems dialog show a
  warning, until an admin sets a secret or ticks "Send without a secret"
  (either one drops the reference). Stripping them all in the migration
  would have quietly switched those systems to unauthenticated delivery.
- **`/sync` accepts an admin session** (`authorize_sync`), which is what
  the new *Audit → Sync now* button and the example scripts use.
  `SCHEDULER_SHARED_SECRET` is now optional with an empty default, and
  when empty the `X-Scheduler-Secret` header is never accepted - so it
  can't be matched by an empty or guessed value. It remains for Cloud
  Scheduler on Cloud Run, the one caller that can't log in.

**What stays, deliberately**: two credentials per system, one per
direction, rather than one shared secret. They're created by different
parties and stored differently for a reason - the inbound key is minted by
the bridge and kept only as a hash (a database leak can't impersonate a
system), while the outbound secret is chosen by the receiving system and
must be recoverable to be sent (so it's encrypted). One value for both
would let a leak on either side compromise both directions. README.md
"Credentials at a glance" is the one-picture explanation of the result.

## Decision 15 — Per-system opt-out of TLS verification, for self-signed destinations

**Problem closed**: a destination system served its webhook over HTTPS
with a self-signed certificate, so every delivery failed in httpx with
`CERTIFICATE_VERIFY_FAILED` and there was no way around it short of
changing that system's certificate.

**Decision made** (`migrations/008_per_system_tls_verification.sql`):
`systems.verify_tls` (default `TRUE`), passed straight to
`httpx.AsyncClient(verify=...)` in `dispatcher.deliver()`. Set from the
system's dialog ("Accept a self-signed certificate") or as `verify_tls`
on `POST`/`PATCH /api/v1/systems`; the Systems table flags systems that
have it off.

- **Per system, not a global env flag**: one system's certificate problem
  must not turn off verification for every other destination - and, like
  the rest of a system's configuration (Decision 3), it's a frontend
  operation, not an `.env` edit plus restart.
- **Off, not pinned**: turning verification off still encrypts the
  connection but no longer authenticates the destination, so the
  outbound secret (Decision 13) can be intercepted by a man in the
  middle. Accepted as an explicit, visible per-system choice for internal
  networks. The safer extension point, if needed, is a per-system CA
  bundle / pinned certificate (`verify=` also accepts an `ssl.SSLContext`
  or a CA file path) - not done until there's a concrete need.

## Decision 16 — Retrying failed deliveries: chosen entries only, payload unchanged

**Problem closed**: an outbox entry that reaches `max_attempts` stays
`failed` for good (Decision 2's "manual intervention"), and the only
intervention was an `UPDATE outbox` by hand - e.g. after fixing a
system's TLS setting (Decision 15), every delivery that failed meanwhile
needed SQL to go out again.

**Decision made**: a "Deliveries" tab (`GET /api/v1/deliveries`, paged
and filtered like the audit log) and `POST /api/v1/deliveries/retry`
with explicit `outbox_ids` - `outbox_service.requeue_failed` sets them
back to `pending` with `attempts = 0`, and the normal sync delivers them.

- **The admin picks the entries; there is no "retry all"** (also not per
  system). A backlog of failures can include entries that are stale or
  no longer wanted, and once retried they can't be taken back.
- **Only `failed` entries**: `pending` ones are already being retried,
  and `sent` ones were delivered - resending those would be a replay,
  which is a different operation (duplicates at the destination) and not
  what this is for. Anything else in the request is reported as
  `skipped`, not an error.
- **Same row, same payload** - not a new outbox row with a rebuilt
  payload. The audit trail keeps one entry per delivery, and what's sent
  is exactly what was queued. Accepted consequence: `event`
  (`ticket.created`/`ticket.updated`, Decision 8) reflects the moment it
  was queued, so an adapter that never got a conversation's first message
  sees each follow-up as `ticket.created` too.
- **The reset clears `last_error`**, so the previous attempts and error
  are recorded in the audit log (`delivery_retry_requested`) first.

*Amended by Decision 17: the frontend's Retry now also runs a sync right
after requeueing, so a retry is delivered immediately. The API is
unchanged - `POST .../retry` still only requeues.*

## Decision 17 — Frontend organised around conversations, in Apple's idiom

**Problem closed**: the admin panel was five tabs of tables. Rows that
opened something looked exactly like rows that didn't (Deliveries'
payload view was invisible until clicked), conversations couldn't be
opened at all even though following one across systems is the main job,
events were shown by their internal names (`delivery_retry_requested`,
raw JSON), feedback mixed `alert()`, `confirm()` and hint lines far from
the button, a failed topic save was silently ignored, and nothing told a
new admin what to set up, in which order.

**Decision made**: same no-build vanilla stack (Decision 7), rebuilt
after Apple's Human Interface Guidelines, because its conventions are the
ones most people already know for "this opens", "this edits", "this is
destructive":

- **Sections, not tabs**: Overview, Conversations, Deliveries, Setup
  (Systems | Topics), Activity - a macOS-style sidebar that becomes an iOS
  bottom tab bar on a phone. Hash routes (`#/conversations/<id>`,
  `#/deliveries?status=failed`) so Back, reload and shared links work;
  the hash never reaches the server, so a `ROOT_PATH` prefix is
  unaffected.
- **A conversation is a thread** - the signature view. Each
  `event_received` audit row is a message bubble (status, the sender's
  ticket ref, `metadata` as fields), paired with its deliveries through
  the `outbox_ids` of the `fanout_scheduled` row written in the same
  transaction, shown as receipts ("Delivered to …", "Couldn't deliver to
  … - Retry"). This needed one API addition: `conversation_id` as a
  filter on `GET /api/v1/deliveries`.
- **Affordance rules**: every row that opens something has a chevron and
  hover/pressed states; editing happens in sheets (Cancel / title /
  Save); toggles are switches; destructive actions get an iOS-style alert;
  results are toasts named after the action; every empty list says what
  to do next.
- **Attention is pushed, not hunted for**: a red badge on Deliveries
  with the failed count, a banner on Overview, and a setup checklist
  (topic → systems → subscriptions → keys) that disappears once complete.
- **Retry sends immediately**: requeue, then `POST /api/v1/sync`, then
  report what happened to those deliveries. Waiting for the next
  scheduler run made "Retry" look like it did nothing.
- **Plain language** for audit events, system and topic names instead of
  codes wherever a name exists, and friendly text for the common errors
  (e.g. a duplicate code).

**Consciously not done**: no client-side framework or bundler; no
pagination on the conversations list beyond the API's 200 most recent
(client-side search over those); dark mode follows the OS only, with no
in-app switch.

**Status shown for a conversation**: `conversations.overall_status`,
which follows the latest event since 0.14.0 (see "What this skeleton
assumes" below). Before that it was never updated after creation, and
the frontend briefly worked around it with the latest participant
status.

**Update - the simulator too**: `simulator/sim/static` got the same
treatment, modelled on Messages/Mail since the simulator *is* a
participant: a ticket list next to the open conversation, its own
messages as blue bubbles on the right, a composer at the bottom,
Settings and New ticket as sheets. Still its own copy of the styles,
never imported from `app/frontend` (Decision 12). Screenshots of both
are in `docs/screenshots/`, used by README.md.

## Decision 18 — Pull delivery: a system can collect its messages instead of a webhook

**Problem closed**: a system hosted by a cloud provider couldn't expose
any URL the bridge could call, so push delivery was impossible. Its
team worked around it by logging in to the admin API and polling
`/api/v1/conversations` - an admin password in integration code, admin
power for a machine caller, no notion of "what's new", and its outbox
rows failing five times each against a URL that didn't exist.

**Decision made** (`migrations/010_pull_delivery_mode.sql`,
`app/api/inbox.py`): `systems.delivery_mode` - `push` (default, as
before) or `pull`. A pull system needs no `base_url`; the sync skips its
outbox rows (`fetch_pending_batch`), and it reads them itself:
`GET /api/v1/inbox` (oldest first, `has_more`) and
`POST /api/v1/inbox/ack`, authenticated with its own inbound API key -
the same one it uses for `POST /api/v1/events`.

- **The outbox *is* the inbox.** No new table or queue: a pull system's
  pending rows are its waiting messages, and acknowledging marks them
  `sent` (audited as `delivery_success` with `collected: true`). So
  fan-out, topics, Deliveries, Retry, the audit trail and the thread
  view all work unchanged.
- **Same contract.** Each item wraps the exact `OutboundTicketEvent` a
  webhook receives (Decision 4), plus the `delivery_id` to acknowledge.
- **At-least-once, explicit ack.** A message stays waiting until
  acknowledged, so a crash mid-batch loses nothing; the system must
  process each `delivery_id` once. Chosen over a cursor ("give me
  everything after id N"), which would need per-system cursor state and
  can't express "processed some of these".
- **One mode at a time.** A push system gets `409` from the inbox, so
  a message is never both pushed and collected. Switching a system back
  to push simply lets the sync deliver whatever was waiting.
- **Visible when it stops.** Every inbox call records
  `systems.last_polled_at`; the admin panel flags an active pull system
  that hasn't collected in 15 minutes, since "stopped polling" otherwise
  looks exactly like "nothing to deliver".
- **The simulator collects too** (Settings → *Collect them*), as a
  reference adapter: poll, process, remember the `delivery_id`, then
  acknowledge.

**Consciously not done**: long polling (`?wait=`), and leases for
several concurrent pollers on one system (`FOR UPDATE SKIP LOCKED` plus a
visibility timeout) - both natural next steps in `inbox.py` once there's
a need. Pull messages never "fail": they wait until collected, with no
`max_attempts`.

## Decision 19 — Retiring systems: archive keeps history, delete only what has none

**Problem closed**: there was no way to remove a system. Systems created
for tests or no longer used piled up in every list and filter, and a
plain `DELETE` failed for anything that had ever exchanged a message
(conversations, deliveries and the audit log all reference it) - and even
for unused ones, because every system has audit rows from its own
creation and keys.

**Decision made** (`migrations/011_archive_and_delete_systems.sql`):

- **Archive** (`POST /api/v1/systems/{code}/archive`, any system):
  `systems.archived_at` is set and the system switched off. Its keys are
  refused with `403` (`authenticate_system`, so sending and collecting
  both stop), fan-out skips it even if someone switches it back on, and
  the sync treats queued messages to it like an inactive destination's.
  Nothing is deleted. The admin panel hides archived systems from lists,
  filters, topic subscriber counts and the setup checklist, behind a
  *Show archived* toggle; the API still returns them (with `archived_at`),
  so names keep resolving in threads, deliveries and activity.
  **Unarchive** clears it but leaves the system inactive - nothing
  reaches it until an admin switches it on deliberately.
- **Delete** (`DELETE /api/v1/systems/{code}`) only for a system that
  never exchanged a message: no `conversation_participants` rows and no
  `outbox` rows in either direction (`SystemOut.deletable`). Otherwise
  `409` - deleting it would cut those conversations' history - and the
  panel offers Archive instead. Keys and subscriptions cascade.
- **The audit log no longer has a foreign key to systems.** It's
  append-only history and has to outlive what it describes; rows keep
  the system code as text, and `system_deleted` records the name. The
  foreign keys from `conversation_participants` and `outbox` stay - they
  are what makes "has messages" un-deletable.

**Consciously not done**: no bulk archive/delete, and no purge of an
archived system's history - if a development database needs scrubbing,
that's plain SQL against `outbox`, `conversation_participants` and
`audit_log`, done deliberately by hand.

## Decision 20 — A readable conversation reference next to the UUID, not instead of it

**Problem closed**: integrating teams asked for something easier to
read than `conversation_id` (a UUID) to put in their tickets, emails and
phone calls.

**Decision made** (0.17.0, `migrations/012_conversation_ref.sql`):
`conversations.conversation_ref`, `<topic_code>-<number>` (e.g.
`PATIENT_ADMIN-1042`), generated by Postgres from `topic_code` and
`conversation_number`. It's sent in `OutboundTicketEvent` and
`IncomingEventResponse`, listed by conversations and deliveries, shown and
searchable in the admin panel, and accepted in place of the UUID by
`GET /api/v1/conversations/{conversation}` and `#/conversations/<ref>`.

- **Added, not replacing the key.** `conversation_id` stays the primary
  key, every foreign key, and the only identifier `POST /api/v1/events`
  accepts. Making the ref a second accepted input there would give two
  ways to name one conversation in the contract. The ref is for people.
- **Topic prefix.** A topic can't change after creation (Decision 8), so
  neither can the ref, and the prefix tells a reader what kind of case
  it is.
- **One sequence for the whole bridge, not one counter per topic.** A
  per-topic gapless count (Jira-style) needs a counter row locked on every
  new conversation. Accepted cost: a topic's numbers have gaps, and a
  rolled-back insert skips a number.
- **Existing conversations are numbered in creation order** by the
  migration, with the `updated_at` trigger paused so it doesn't count as
  activity.
- **Optional for adapters.** Payloads queued before 0.17.0 don't have it,
  and a retry sends the stored payload unchanged (Decision 16), so the
  README tells adapters not to require it. The simulator keeps the last
  ref it saw.

## Decision 21 — Admin users managed from the frontend, with one-time temporary passwords

**Problem closed**: there was exactly one way into the admin panel - the
seeded `admin` - and adding a second person meant computing a bcrypt
hash and an `INSERT INTO users` by hand (Decision 11 had left this out
until more than one admin was needed; the VIC team made it needed).
Sharing the one account would have made the audit log unable to say who
did anything.

**Decision made** (0.18.0, `migrations/013_user_management.sql`,
`app/api/users.py`): *Setup › Users* lists users and adds, resets,
deactivates and reactivates them (`/api/v1/users`).

- **The bridge generates the first password, shown once.** Adding a
  user, or resetting one's password, returns a temporary password
  (`generate_temporary_password`, 16 URL-safe characters) in that
  response only - the same one-time reveal as inbound API keys
  (Decision 10, and literally the same sheet in `app.js`). Chosen over
  the admin typing one in, so no admin ever knows a password that stays
  in use.
- **...and the user must replace it before doing anything.**
  `users.must_change_password` is set with it; `require_login` then
  answers **403** on every admin endpoint (403, not 401 - `app.js`
  treats any 401 as "go to login", which would loop), and only `GET
  /auth/me` and `POST /auth/change-password` take the looser
  `require_session`. The frontend opens the change-password sheet with
  no Cancel and Escape blocked. The new password must differ from the
  current one, or the temporary one could simply be kept.
- **The seeded default is treated as a temporary password too.** 013
  sets the flag on `admin` only while its hash is still 005's - closing
  the "known default credential" gap Decision 11 accepted, without
  touching deployments that already changed it. The example scripts'
  `_admin_session.sh` says so plainly instead of failing on a 403 later.
- **No roles.** Every user is a full admin, including over other users;
  `audit_log` records `{username, by}` for `admin_user_created`,
  `admin_password_reset`, `admin_user_deactivated`,
  `admin_user_reactivated`. A read-only role would need a check on every
  write endpoint - not done until someone needs it.
- **Deactivate, never delete** - same as `api_keys`. Deactivating ends
  the user's sessions (they'd be refused anyway, `require_session` joins
  on `u.active`, but this makes it visible in `sessions`).
  Reactivating keeps the password they had; reset it too if that's not
  wanted.
- **Guards that keep the panel reachable**: nobody resets or deactivates
  themselves here (*Account › Change password* is for that), and the
  last active user can't be deactivated (409). Since self-deactivation is
  refused, that check only matters when two admins deactivate each other
  at once, so the deactivate transaction locks every active user row
  first (`FOR UPDATE`).
- **A reset lifts the login lockout**: `_recent_failed_logins` now also
  ignores failures before the username's latest `admin_password_reset`,
  otherwise a locked-out user (the usual reason for a reset) would stay
  locked out with their new temporary password.
- **Usernames**: `^[a-z0-9][a-z0-9._-]{2,63}$` for new users, and a
  case-insensitive duplicate check, since users inserted by hand before
  this may have capitals.

**Consciously not done**: no self-service sign-up or "forgot password"
email (there's no mail sending in this project - another admin resets
it), no expiry of an unused temporary password, no hard delete, no
roles.

## Decision 22 — High availability: several stateless instances, one shared Cloud SQL

**Problem closed**: production needs to survive losing a VM, and the
only deployment files assumed one host - `docker-compose.yml` bundles its
own Postgres, so the same file on two VMs gives two separate bridges.

**Decision made** (0.19.0, `docker-compose.ha.yml`, README.md section 3.7):
active-active app instances behind a load balancer, all on one Cloud SQL
for PostgreSQL instance made highly available by Cloud SQL itself
(`--availability-type=REGIONAL`). Nothing new in the app coordinates
instances, because nothing needed to:

- **Already instance-safe**: sessions and the login lockout are in the
  database (Decision 11); the outbox's `FOR UPDATE SKIP LOCKED` holds the
  rows a sync is delivering until it records the result, so every
  instance's scheduler can stay on (Decision 2's update) - no leader
  election, no "scheduler on one VM only" setting to get wrong.
- **The database is the shared piece, and its HA is bought, not built.**
  Cloud SQL's regional failover over Patroni or replicas on the VMs:
  nothing to operate, and the connection name survives a failover.
- **Direct private-IP connection by default, Cloud SQL Auth Proxy
  optional** (0.19.1). VMs in the instance's VPC connect straight to its
  private IP - one container fewer, nothing to authorise. The proxy
  (IAM-authorised and encrypted, the same tool section 4.2 uses for
  migrations) is a compose profile, enabled with
  `COMPOSE_PROFILES=cloud-sql-proxy` in `.env`, for VMs that can't reach a
  private IP. 0.19.0 always started the proxy, which the first real
  deployment (private IP) didn't need. Configured through its
  `CSQL_PROXY_*` environment variables so `.env` stays the one file per
  deployment.
- **`GET /ready`** checks the database (`SELECT 1`, 3-second limit) and
  answers 503 when it can't; `/health` stays a pure liveness check. A load
  balancer probing `/health` would keep routing to an instance that can
  only answer with errors.
- **The pool tests a connection before handing it out**
  (`check=AsyncConnectionPool.check_connection`), so connections broken
  by a failover or a proxy restart are replaced instead of failing one
  request each.

**Consciously accepted**: deliveries stay at-least-once (a VM dying
between a destination's 2xx and the `sent` update resends it, exactly as
a single-instance crash would). Pull-mode inboxes still have no leases
(Decision 18), so each pull system should poll from one place. Migrations
are applied once, by hand, not by the app at startup - two instances
racing to migrate is a problem this avoids by not having it.

## Decision 23 — What a security review tightened

**Problem closed**: a review found that one mistyped system URL stopped
every delivery, that a system could write to any conversation whose UUID
it knew, that a switched-off system's key still worked, and that login
revealed which usernames exist and stored whatever it was sent.

**Decision made**:

- **Any failure to deliver is a failed delivery.** `dispatcher.deliver()`
  turns every exception into a `DeliveryError`. A sync batch is one
  transaction, so an exception escaping it rolled back the `sent` marks
  of messages already delivered and sent them again on every run. URL,
  secret and header settings are also validated when saved. Errors that
  could quote the secret are reported without their text, since they go
  to the audit log.
- **Posting to an existing conversation takes a subscription to its
  topic, or a ticket already in it** (`_may_post`), otherwise `403`. The
  second half is deliberate: a system that unsubscribed stops receiving
  (Decision 8), but can still close the ticket it has open.
- **Inactive means both directions**: `authenticate_system` refuses an
  inactive system's key with `403`, for events and inbox alike. Messages
  waiting for a pull system stay waiting.
- **Login**: username at most 128 characters and password at most 72
  *bytes* (bcrypt's limit), refused before anything is stored; an unknown
  username is checked against a dummy hash so it takes as long as a wrong
  password; bcrypt runs in a thread, and at most two logins are handled
  at once per instance, so a flood can't stall the API or take every
  database connection.

**Consciously not done**: no per-IP login limit in the app - it would
need trusted `X-Forwarded-For` handling (Decision 11), so rate-limit
`/api/v1/auth/login` at the reverse proxy. Under a flood, real logins
queue behind it.

## What this skeleton assumes and leaves undecided

- **Field-conflict reconciliation** (who "wins" when both systems write the
  same field almost simultaneously): not implemented. The skeleton assumes
  each system is authoritative over its own `local_status`, and a
  conversation's `overall_status` is informational, not a normative source
  of truth. If an explicit per-direction field owner is needed (as
  initially discussed), the place to extend is `correlation_service.py`.
- **`conversations.overall_status` follows the latest event** (0.14.0):
  every event on an existing conversation sets it to that event's
  `status`, whichever system sent it - "last writer wins", with no notion
  of one system's status outranking another's (that's the field-conflict
  question above). Before 0.14.0 it was written once at creation and
  never updated; migration `009_overall_status_follows_latest_event.sql`
  backfills existing conversations from their latest `event_received`.
  Updating it also bumps the conversation's `updated_at`, so lists sort
  by latest activity rather than by creation.
- **Failure alerts** (e.g. Telegram, as used in other projects by the
  author): not implemented in this skeleton; the natural place is inside
  `outbox_service.mark_failed`, when an entry reaches `max_attempts`.

## Code conventions

- Identifiers (function, variable, table, column names), comments,
  docstrings, and user-facing text (frontend, error messages) are all in
  English.
- Each `.py` file has a module docstring at the top explaining its
  responsibility — reading those docstrings is the fastest way to
  navigate the project for the first time.
- `app/services/` holds pure business logic, with no dependency on
  FastAPI; `app/api/` holds thin HTTP orchestration on top of the
  services.
- Tests that touch the database run against a real Postgres, never a
  mocked connection - most of the logic *is* SQL (Decision 6).
  `tests/conftest.py` migrates a template database once and clones it
  per test; Postgres comes from `TEST_DATABASE_URL` (CI's service
  container) or a throwaway Docker container. Only outbound HTTP is
  replaced (the `deliveries` fixture). Coverage must stay at or above
  80% for both the bridge and the simulator, or CI fails.
