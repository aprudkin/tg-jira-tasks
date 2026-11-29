# Repository Guidelines

## Project Overview

`tg-jira-tasks` is a single-process Telegram bot for viewing Jira Cloud or Data Center issues and delivering Jira activity to one subscribed chat. Use [CONTEXT.md](CONTEXT.md) for domain terms such as *sync channel*, *tracked user*, and *muted author*.

## Architecture & Data Flow

- Commands: `bot/main.py` registers the menu and starts aiogram polling. `bot/middlewares/auth.py` checks access before `bot/handlers/tasks.py` validates input, awaits Jira or notification services, and renders replies. `bot/access.py` also authorizes restored notification destinations; changing command access alone is not enough.
- Jira: `bot/services/jira.py` owns JQL, pagination, and event extraction. Cloud uses page tokens; Data Center uses offsets for issue searches. Keep reads bounded and fail closed with `IncompleteJiraDataError` when completeness cannot be established. Never display a known partial list or count.
- Notifications: `bot/services/notifications.py` owns one task, UTC cursor, and dedup history per channel. Personal sync covers assignee, reporter, and watcher; colleague sync is assignee-only. A poll captures its upper bound before Jira access and replays a ten-minute overlap. Confirm an event only after all Telegram chunks succeed; advance the cursor only after a complete fetch, delivery, and durable save. Partial success can save confirmed IDs without advancing the cursor. Delivery is at-least-once; duplicates across channels are intentional.

## Key Directories

- `bot/` — application, split between Telegram handlers/middleware and Jira/notification services.
- `tests/` — offline behavior tests and deployment regressions.
- `scripts/` — packaging, preflight, remote release/rollback, and readiness helpers. `docs/adr/` records notification design decisions.

## Development Commands

| Goal | From repository root |
| --- | --- |
| Install dev dependencies | `uv sync --locked --group dev` |
| Run focused tests | `uv run --locked --group dev python -m pytest tests/test_jira_pagination.py -q` |
| Run full suite | `task test` |
| Run security checks | `task security` (Bandit and locked runtime dependency audit; no lint or formatter is configured) |
| Build / run in Docker | `docker compose build` / `docker compose up --build` |
| Run outside Docker | `STATE_FILE=./data/sync_state.json uv run --locked python -m bot.main` |

For live runs, copy `.env.example` to `.env` and supply Telegram/Jira credentials and an explicit access policy. Use [DEPLOY.md](DEPLOY.md) for production: `task deploy:dry` contacts production, and `task deploy` ships committed `HEAD`. Neither is a local check. Do not print credentials, rendered Compose config, or state JSON.

## Code Conventions & Common Patterns

- Match adjacent Python: four-space indentation, typed `snake_case` functions, and Russian Telegram-facing copy. Log operational details server-side; return safe messages, not exception text.
- Keep handlers async and move blocking Jira client calls to `asyncio.to_thread`. Production wires module-level settings and services; tests inject Jira, state path, and access policy through `NotificationService` rather than replacing its globals.
- Preserve persist-first lifecycle updates and atomic JSON replacement. Reject invalid state without rewriting it. Lock order is lifecycle → channel poll → save; a poll must not acquire the lifecycle lock.
- Reuse `bot/status.py` for Jira status groups, `bot/intervals.py` for strict interval validation, and `bot/render.py` for Telegram entities and UTF-16 chunking. Do not interpolate Jira data into HTML.

## Important Files

- `bot/main.py` owns `BOT_COMMANDS`; `bot/config.py` owns `Settings`. Keep the `README.md` command/config tables and `.env.example` aligned when changing these contracts.
- [ARCHITECTURE.md](ARCHITECTURE.md) documents state schema, lock order, and failure semantics. Read the relevant ADR before changing replay or deduplication.
- `pyproject.toml` and `uv.lock` define dependencies; `Taskfile.yml` and `.github/workflows/ci.yml` define checks. `Dockerfile` and `docker-compose.yml` are the local image and stack; `docker-compose.nc.yml` is the production stack.

## Runtime/Tooling Preferences

Use Python 3.11 and uv `>=0.12.12,<0.13`; this is not an installable package. Run modules from the repo root with locked dependencies. Update dependencies with `uv lock --upgrade-package <package>`, not by hand-editing `uv.lock`. Docker runs as UID/GID `10001:10001` and persists notification state under `/app/data`.

## Testing & QA

Pytest uses `pytest-asyncio` auto mode. `tests/conftest.py` supplies dummy environment defaults before app imports and provides `fake_jira` and temporary `state_path` fixtures. Use fakes for Jira and Telegram; no live secrets or services are needed. Start with `test_check_notifications.py` for replay and delivery, `test_state_validation.py` or `test_state_atomic_save.py` for persistence, and `test_documentation.py` for README contracts (all under `tests/`). Assert failure outcomes as well as success; no coverage threshold is configured. CI runs the full suite, security checks, and a secret-free image build with a non-root user check.
