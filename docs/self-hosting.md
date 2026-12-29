# Self-Hosting the agent-kit Cloud Backend

The `server/` directory contains the FastAPI backend that backs agent-kit Cloud. Run it yourself for air-gapped environments, compliance requirements, or cost control. The backend has its own license, the [Rising Sun License v1.0](../server/LICENSE); the library is Apache-2.0.

## What runs

Three containers, one public entry point:

```
 SDK (CloudReporter) · Claude/OpenAI adapters · OTLP exporters
                   │  HTTPS
                   ▼
        reverse proxy (Caddy/nginx, yours)
                   │  127.0.0.1:8020
       ┌───────────┴───────────┐
       ▼                       ▼
  api (uvicorn)          worker (alerts, budgets, retention)
       │                       │
       └────────▶ postgres ◀───┘   (named volume: agentkit-db)
```

The API container applies Alembic migrations at start. The worker is a separate container so exactly one
process evaluates alerts, however many API workers are serving traffic.

---

## Quick start (Docker)

```bash
git clone https://github.com/maco144/agent-kit.git
cd agent-kit/server
cp .env.example .env

# Fill in the two secrets
python3 -c "import secrets; print('POSTGRES_PASSWORD=' + secrets.token_urlsafe(24))"
python3 -c "import base64, os; print('AGENTKIT_SIGNING_KEY=' + base64.b64encode(os.urandom(32)).decode())"
$EDITOR .env

docker compose up -d --build
curl http://127.0.0.1:8020/healthz     # {"status":"ok"}
```

`docker compose ps` shows `db`, `api`, and `worker`. The API is published on `127.0.0.1` only — put a reverse
proxy in front of it to reach it from anywhere else (see [Put it behind TLS](#put-it-behind-tls)).

---

## Local development (no Docker)

```bash
cd server
pip install -r requirements-dev.txt
pip install --no-deps --no-build-isolation -e .

export DATABASE_URL="sqlite+aiosqlite:///./agentkit.db"   # or a postgresql+asyncpg:// URL
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

Interactive API docs at `http://localhost:8000/docs`. For the alert worker in this mode, either run
`python -m app.worker` in a second terminal or start the API with `ENABLE_ALERT_WORKER=1`.

### Upgrading

Stop the API and worker, back up the database, then run `alembic upgrade head` and start them again. A server that keeps
running while a migration changes its tables can lose events. With Docker Compose, in `server/`:

```bash
docker compose build && docker compose stop api worker
```

Now [make a backup](#backups); the database is still running. Then migrate and start:

```bash
docker compose run --rm api true && docker compose up -d
```

`docker compose run --rm api true` applies the migrations and exits (unless `.env` sets `RUN_MIGRATIONS=0`). Without it,
the worker starts while the API container is still migrating, and the two can deadlock. If a migration fails, the API and
worker stay down.

A SQLite database whose tables the server created itself (no
`alembic upgrade` before) first has to be marked with the version it was made by; for 0.5.1 that is:

```bash
alembic stamp 007 && alembic upgrade head
```

---

## Create your first org and API key

The server has no sign-up UI yet. Use the `agentkit-server` CLI that ships in the image:

```bash
docker compose exec api agentkit-server create-org "My Org"
# created org 'My Org' (free) with id 6f1e...  ← copy the id

docker compose exec api agentkit-server create-key 6f1e... --name laptop
# store this key now - it cannot be shown again:
#   akt_live_...
```

That is an ingest key: it sends and reads the org's data. Changing plan metadata, audit retention or legal holds needs
an admin key, which should not be given to agents:

```bash
docker compose exec api agentkit-server create-key 6f1e... --name admin --scope admin
```

Other commands: `list-orgs`, `list-keys [--org <id>]`, `revoke-key <key-id>`, `set-tier <org-id> free|pro|enterprise`
and `limits <org-id> on|off`. An org's tier changes only this way (or, on the hosted service, by a payment): no API key
can change it. Plan limits are off for every org unless you switch them on, so a self-hosted server stays unlimited;
with `limits on`, an org may start the monthly number of runs its tier allows (`server/app/plans.py`), and `list-orgs`
shows this month's count. Keys are stored as SHA-256
hashes with a 13-character prefix for identification, so a key is recoverable only at creation time.

Point an agent at the server:

```bash
export AGENTKIT_BASE_URL=http://127.0.0.1:8020
export AGENTKIT_API_KEY=akt_live_...
```

Without Docker, run the same commands directly: `agentkit-server create-org "My Org"` (it reads
`DATABASE_URL` from the environment, like the server).

---

## Production deployment

### Environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | Yes (production) | `sqlite+aiosqlite:///./agentkit_cloud.db` | SQLAlchemy async URL (e.g. `postgresql+asyncpg://user:pass@host/db`). SQLite URLs auto-create tables on startup; anything else expects `alembic upgrade head`. |
| `ENABLE_ALERT_WORKER` | No | unset | `1` or `true` runs the 60-second worker inside the API process (local development). The compose stack sets `0` and runs `worker` as its own container |
| `POSTGRES_PASSWORD` | Yes (compose) | unset | Password for the bundled Postgres; compose builds `DATABASE_URL` from it |
| `API_PORT` | No | `8020` | Host port the API is published on, bound to `127.0.0.1` |
| `AGENTKIT_CORS_ORIGINS` | No | unset | Comma-separated browser origins allowed to call the API, e.g. `https://app.example.com,https://admin.example.com`. Unset = no cross-origin browser calls; the SDK, `curl` and other non-browser clients are not affected. `*` is refused at startup |
| `RUN_MIGRATIONS` | No | `1` | `0` skips `alembic upgrade head` in the entrypoint (the worker container sets this) |
| `AGENTKIT_SIGNING_KEY` | Recommended | unset | Base64 32-byte Ed25519 seed that signs evidence bundles and deletion receipts; never stored. Generate with `python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"`. Unset → a key is generated and its seed stored in the database |
| `AGENTKIT_SIGNING_KEY_ID` | No | derived | Key ID published for the env key (default `ak-` + 12 hex of its public key hash). Changing the key retires the old one but keeps it published |
| `SMTP_HOST` | For email alerts | unset | SMTP server. Unset = email channels log instead of sending |
| `SMTP_PORT` | No | `587` (`465` with `ssl`) | SMTP port |
| `SMTP_SECURITY` | No | `starttls` | `starttls`, `ssl` (implicit TLS), or `none` |
| `SMTP_USERNAME` / `SMTP_PASSWORD` | No | unset | Credentials; login is skipped when `SMTP_USERNAME` is unset |
| `SMTP_FROM` | No | `agent-kit <alerts@localhost>` | `From:` header — set this to a domain your SMTP relay is allowed to send as |

Webhook channels sign deliveries with their own per-channel `secret` (see [API reference](api-reference.md#webhook-signatures)); there is no server-wide signing key.

### PostgreSQL

```bash
export DATABASE_URL="postgresql+asyncpg://agentkit:password@localhost/agentkit"
alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 4
```

### Docker

The image and stack ship in `server/`: `Dockerfile`, `docker-entrypoint.sh` (runs `alembic upgrade head`,
then the given command), `docker-compose.yml`, and `.env.example`. Build and run them with the Quick start
above, or build the image alone:

```bash
docker build -t agentkit-server server/
```

Environment contract for the compose stack: `POSTGRES_PASSWORD` (required), `API_PORT` (default 8020),
`AGENTKIT_SIGNING_KEY`, and any `SMTP_*` settings. `RUN_MIGRATIONS=0` skips migrations for a container (the
worker uses this so only the API migrates).

### Package versions

Every Python package in the image is pinned with its hash in `server/requirements.txt`, so a rebuild installs the
same versions. `requirements-build.txt` pins the build backend, and `requirements-dev.txt` adds the test tools to
the same versions. The base images (`python:3.12-slim`, `postgres:16-alpine`) are not pinned, so a rebuild still
picks up their security updates.

`lock.sh` writes all three files from `pyproject.toml` and only accepts versions that have been on PyPI for at least
7 days. It needs [uv](https://docs.astral.sh/uv/) 0.13 or later:

```bash
cd server
./lock.sh             # after a change in pyproject.toml; other pins stay
./lock.sh --upgrade   # move every pin to the newest allowed version
```

Then install `requirements-dev.txt`, run the server checks in [CONTRIBUTING](../CONTRIBUTING.md), and commit the
three files together. After a build, the image should match the file:

```bash
docker compose build
docker compose run --rm --no-deps --entrypoint pip api freeze   # requirements.txt plus agentkit-cloud-server
```

### Put it behind TLS

The API binds to `127.0.0.1` on purpose — terminate TLS in a reverse proxy:

```caddyfile
agentkit.example.com {
	reverse_proxy 127.0.0.1:8020
}
```

nginx equivalent:

```nginx
server {
    listen 443 ssl;
    server_name agentkit.example.com;
    location / {
        proxy_pass http://127.0.0.1:8020;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

### Kubernetes (untested sketch)

The compose stack above is what we run. This manifest is a starting point, not a tested deployment.

Before an upgrade, scale both Deployments to 0, wait until their pods are gone, and back up the database. A rolling update
keeps the old pods running during the migration, so they can lose events. Start the new version with 1 replica, and scale
up once it is ready: pods that start together all try to migrate, and those that lose the race fail and retry.

Create the secret first. The values below are placeholders: use your own database URL and signing key, and add any
`SMTP_*` settings the same way.

```bash
kubectl create secret generic agentkit-secrets \
  --from-literal=DATABASE_URL='postgresql+asyncpg://agentkit:CHANGE_ME@db.example.internal/agentkit' \
  --from-literal=AGENTKIT_SIGNING_KEY='CHANGE_ME_BASE64_32_BYTE_SEED'
```

Push the image to your own registry (`registry.example.com` below is a placeholder). The worker runs as its own
Deployment with exactly 1 replica, like the compose stack; the API leaves `ENABLE_ALERT_WORKER` unset, so it runs no
evaluator of its own.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agentkit-server
spec:
  replicas: 1  # start with 1; scale up once it is ready
  selector:
    matchLabels:
      app: agentkit-server
  template:
    metadata:
      labels:
        app: agentkit-server
    spec:
      initContainers:
        - name: migrate
          image: registry.example.com/agentkit-server:latest
          command: ["alembic", "upgrade", "head"]
          envFrom: [{secretRef: {name: agentkit-secrets}}]
      containers:
        - name: server
          image: registry.example.com/agentkit-server:latest
          command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
          envFrom: [{secretRef: {name: agentkit-secrets}}]
          ports: [{containerPort: 8000}]
          readinessProbe:
            httpGet: {path: /healthz, port: 8000}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: agentkit-worker
spec:
  replicas: 1  # exactly one: more evaluators send duplicate alerts
  selector:
    matchLabels:
      app: agentkit-worker
  template:
    metadata:
      labels:
        app: agentkit-worker
    spec:
      containers:
        - name: worker
          image: registry.example.com/agentkit-server:latest
          command: ["python", "-m", "app.worker"]
          envFrom: [{secretRef: {name: agentkit-secrets}}]
```

---

## Migrations

Migrations live in `server/migrations/versions/` and are managed with Alembic.

```bash
# Apply all pending migrations
alembic upgrade head

# Roll back one migration
alembic downgrade -1

# Show current revision
alembic current

# Generate a new migration after model changes
alembic revision --autogenerate -m "describe change"
```

Migration history:

| Revision | Description |
|---|---|
| `001` | Initial schema: organizations, api_keys, audit_runs, audit_events |
| `002` | Metrics schema: active_run_cache, agent_metric_snapshots, circuit_breaker_events |
| `003` | Alerting: alert_channels, alert_rules, alert_firings |
| `004` | Support tiers: adds `tier` and `plan_metadata` to organizations |
| `005` | OTLP ingest: `audit_runs.chain_origin`, `active_run_cache.last_event_at` / `failure_message` |
| `006` | Fleet budgets: `budgets` |
| `007` | Compliance: `signing_keys`, `legal_holds`, `deletion_receipts`, `organizations.audit_retention_days` |
| `008` | Run and event ids unique per organization; `api_keys.scope` |
| `009` | 64-bit token totals in `active_run_cache` and `agent_metric_snapshots` |
| `010` | 64-bit turn and duration totals in `agent_metric_snapshots` |
| `011` | Fleet budgets by day: `active_run_cache.booked_cost_usd`, `agent_metric_snapshots.budget_shift_usd` |
| `012` | Muted alert rules: `alert_firings.held_event` |
| `013` | Acknowledged budget alerts whose budget closed before the upgrade are resolved without a message |
| `014` | Hosted plans: `organizations.limits_on` (off for existing orgs), `run_usage` |

---

## Email alerts (SMTP)

Email channels deliver through any SMTP relay (SES, Postmark, SendGrid, Mailgun, your own MTA). Set `SMTP_HOST` and credentials:

```bash
export SMTP_HOST="email-smtp.us-east-1.amazonaws.com"
export SMTP_USERNAME="..."
export SMTP_PASSWORD="..."
export SMTP_FROM="agent-kit <alerts@yourcompany.com>"
```

Then create a channel with `{"type": "email", "config": {"to": ["oncall@yourcompany.com"]}}` — a test email is sent on creation, and `POST /v1/alerts/channels/{id}/test` returns `{"sent": false, "error": ...}` if the relay rejects it. Without `SMTP_HOST`, email notifications are logged and dropped, which is the right behaviour for local dev and tests.

---

## Alert worker

One container (`python -m app.worker`) evaluates polled alert rules (cost anomaly, error rate), fleet budgets,
and audit retention purges every 60 seconds. The compose stack runs exactly one, and sets
`ENABLE_ALERT_WORKER=0` on the API.

Run more than one evaluator and every polled alert fires once per evaluator, so keep it to a single container
(or a single process with `ENABLE_ALERT_WORKER=1` outside Docker). The worker is safe to restart: it keeps no
in-memory state.

Event-driven alerts (circuit breaker open, audit integrity failure, flagged tool output) fire immediately
through the ingest pipeline and do not need the worker.

```bash
docker compose logs -f worker
```

---

## Health check

```bash
curl http://localhost:8000/healthz
# {"status": "ok"}
```

Use this as your load balancer health check endpoint. It does not touch the database.

---

## How long data is kept

The server deletes no audit data unless you set a limit, whatever the org's tier. To delete runs older than, say, 90 days:

```bash
curl -X PUT -H "Authorization: Bearer $AGENTKIT_ADMIN_KEY" -H "Content-Type: application/json" \
  $AGENTKIT_BASE_URL/v1/compliance/retention -d '{"audit_retention_days": 90}'
```

The limit is per org, from 1 to 2555 days. The worker starts within about a minute, deletes up to 500 runs per org
per minute, and deleted runs come back only from a backup. It covers audit runs and their chain events only: metrics
and the raw event log (`cloud_event_log`) are kept. `{"audit_retention_days": null}` removes the limit; `GET` on the same path shows the current one.
Changing it needs an admin key (`agentkit-server create-key <org-id> --scope admin`). To protect a project or run from a limit, use a [legal hold](api-reference.md#legal-holds).

**Upgrading from 0.5.1 or earlier:** that server deleted audit data after 7 days on the free tier, 90 on pro and
365 on enterprise. This stops with the upgrade. If you relied on it, set the limit yourself.
Those servers ignored a stored limit unless the org was on enterprise; now it applies on every tier. Before you upgrade,
check for limits you no longer want, and set those to `NULL`:

```bash
docker compose exec db psql -U agentkit -d agentkit -c \
  "SELECT id, name, tier, audit_retention_days FROM organizations WHERE audit_retention_days IS NOT NULL"
```

---

## Backups

In `server/`:

```bash
docker compose exec db pg_dump -U agentkit agentkit > agentkit-$(date +%F).sql
```

### Restoring

This deletes the current `agentkit` database and everything written since the backup. In `server/`, stop the API and
worker:

```bash
docker compose up -d --wait db && docker compose stop api worker
```

If you may still need the current data, back it up now under another file name. Then restore:

```bash
backup=agentkit-2026-09-16.sql
grep "^-- PostgreSQL database dump complete" "$backup" &&
  docker compose exec -T db dropdb -U agentkit --if-exists agentkit &&
  docker compose exec -T db createdb -U agentkit agentkit &&
  docker compose exec -T db psql -U agentkit -d agentkit -q -v ON_ERROR_STOP=1 < "$backup" &&
  echo "Restore complete"
```

If you do not see `Restore complete`, a step failed. A missing or cut-off file stops it before anything is deleted. After
any other error, leave the API and worker stopped, fix the cause and run it again. Then start the version that was running
before the backup. For a backup made during an upgrade, that is the old version, not the one you were upgrading to:

```bash
git checkout <version> && docker compose up -d --build
```

An older version does not start on a newer backup. To go to a newer version afterwards, run `git checkout main && git pull`
and follow [Upgrading](#upgrading). API keys revoked since the backup work again, so revoke them again; legal holds added
since then are gone, so add them again.

The database holds the audit chains your evidence bundles are built from, so back it up on the same schedule
as anything else you would have to produce for an auditor.

---

## Pointing CloudReporter at your server

```python
from agent_kit.cloud import CloudReporter

reporter = CloudReporter(
    api_key="akt_live_...",
    base_url="https://agentkit.internal.mycompany.com",
    project="production",
    agent_name="billing-agent",
)
```
