# Launch audit, round 2: agent-kit

2026-12-29, task 1372. Read-only. agent-kit at `3a48879` (SDK 0.6.1, server migrations up to 015).

This belongs in `docs/launch/` of rising-team, but that repo is not on this runner, nor are its `README.md`
(step 5) and `agent-kit.md`. It is written here in the same shape as Concord's round 3, so it can be moved as is.
Round 1 (`agent-kit.md`, #885-#887, PRs 72-77) is taken as done, as Alex said. Branch protection is left to Alex.
Nothing on rising and no public URL was looked at: the live checks below are for whoever may log in there.

Out of scope as asked: hosted billing and Square (`server/app/routers/billing.py`, `docs/billing.md`,
migration 015), going more public (sign-ups, releases, announcements), key rotation.

## What works (checked today, Python 3.12)

| Check | Result |
|---|---|
| SDK `ruff check agent_kit tests` | clean |
| SDK `mypy agent_kit` (strict) | no issues in 56 files |
| SDK `pytest` (all extras installed) | 659 passed, 0 skipped, in 60 s; includes every example run offline (`test_examples.py`) |
| Server `pip install --require-hashes -r requirements-dev.txt`, `pip check` | installs, no broken requirements |
| Server `ruff check app tests` | clean |
| Server `pytest` | 506 passed, **95 skipped** (all Postgres tests, see gap 1) |
| `alembic upgrade head` on SQLite | 001 to 015 apply cleanly |
| `python -m build` | sdist and wheel 0.6.1 build; the sdist holds only `agent_kit/`, `tests/`, `examples/`, README, LICENSE, CHANGELOG, pyproject (no `server/`, no local files) |
| Relative links in README, `docs/`, CONTRIBUTING, `examples/README.md` | all resolve |
| Docs about hosting | README and `cloud-quickstart.md` say there is no hosted service and point to self-hosting; no page promises a dashboard |
| Auth | every router uses `get_current_org` or `get_admin_org`; keys are stored as SHA-256 and looked up by hash; `revoke-key` deletes the key; only `/`, `/healthz` and `/.well-known/agentkit-signing-keys` are open (and the Square webhook `/v1/billing/square`, billing, not audited) |
| Request limits | decompressed bodies capped at 64 MiB with a 413 (#70); `/healthz` answers 503 without the database (#71) |

## Gaps

### 1. The 95 Postgres tests cannot run on the team's runners, so nothing local proves them

Evidence:
- All 95 skips are `needs_postgres` (`server/tests/conftest.py:124`): "Postgres is not installed, or refuses
  to run as root". They cover billing, budget alerts under concurrency, migrations 009-013 on Postgres and more.
- This runner has only the Postgres client tools (`/usr/lib/postgresql/16/bin` has no `initdb`), and Docker is
  not open to workers. `/opt/rising-team/rising/with-postgres` exists, but only inside the Elixir test image.
- The conftest makes CI fail instead of skip (`CI` set), but GitHub's checks may not run at all, so for any PR
  touching the server the runner's green run leaves out what production uses.

Done when: on the runner, `cd server && pytest -q` reports `0 skipped` (for example via a test image with
Postgres 16 and `with-postgres`, as the Elixir one has), and the task template says to use it for agent-kit.

### 2. CORS allows every origin with credentials on a public host

Evidence: `server/app/main.py:56-62` sets `allow_origins=["*"]`, `allow_credentials=True`, with the comment
"Tighten for production". The API is public at `agentkit.eudaimonia.win` (`docs/deploy-rising.md`). Risk is low
today: auth is a Bearer header, not a cookie, and there is no browser client. But any site may call the API from a
visitor's browser with a key it holds, and a future cookie (for example a billing page) would be exposed at once.

Done when: allowed origins come from a setting (`AGENTKIT_CORS_ORIGINS`, empty by default, documented in
`self-hosting.md`), and a test shows a preflight from `https://evil.example` gets no
`access-control-allow-origin`, while one from a listed origin does.

### 3. No backup runs by itself on rising

Evidence: backups are a command to type (`docs/deploy-rising.md`, "Operating"; `self-hosting.md:409`). The
`agentkit-db` volume holds the audit chains that evidence bundles and deletion receipts rest on, and the doc
itself says to "back it up on the schedule you would want for auditor-facing records". No schedule exists in the
repo. Whether one exists on rising is not known from here.

Done when: `ssh rising systemctl list-timers` (or `crontab -l`) shows a daily `pg_dump` of `agentkit`, the dump
is kept off the volume, the newest dump passes the `grep "^-- PostgreSQL database dump complete"` check from
`self-hosting.md`, and `deploy-rising.md` names the schedule and where the dumps go.

### 4. Live state not checked: rising may not run what main says

Evidence: none either way. The last upgrade on rising is not recorded; main now has migrations 014 and 015,
and 0.5.3 needs the API and worker stopped for 009 and 010.

Done when, run on rising in `/opt/agentkit/server`:
- `git log -1 --format=%h` matches main, and `docker compose exec -T api alembic current` says `015 (head)`;
- `docker compose ps` shows exactly one `worker`;
- `curl -fsS https://agentkit.eudaimonia.win/healthz` gives `{"status":"ok"}` and
  `/.well-known/agentkit-signing-keys` lists the key that signs a fresh bundle, which `agent-kit verify` accepts.

### 5. `PROJECT_INDEX.md` is three months old, and CONTRIBUTING sends people to it first

Evidence: it says SDK **v0.3.0** and "Generated: 2026-09-15"; migrations "001–010" (there are 15); "9 routers,
39 routes" (there are 10 routers counting `billing` and the well-known one, and 45 routes in all); "16 test files"
for the server (23) and "25 SDK test files" (30). `CONTRIBUTING.md` says "Read it before going file-hunting".

Done when: the index names 0.6.1, migrations 001-015, the billing router and today's file counts, and
`PROJECT_INDEX.json` agrees with it.

## Minor, no action needed now

- The CHANGELOG's Unreleased part (bundles' `chain_origins`, #81, and the dashboard wording) is not on PyPI.
  A release is going more public, which is shelved.
- `datetime.utcnow()` is called 35 times in `agent_kit/` and `server/app/`; Python 3.12 warns on each, about
  51,000 warnings in one run of both suites. It still works; worth one sweep before Python drops it.
- `pyproject.toml` calls the package "Production-ready" while its classifier says Alpha. Wording is Alex's.
- There is no rate limit per key on ingest; the hosted run limit (#80, #82) bounds runs, not requests per
  second. Fine while keys are given out by hand.
