# MessageOps

MessageOps is a single-instance messaging system in development. Phase 2.1 provides a FastAPI application, PostgreSQL readiness checks, and an Alembic migration baseline.

## Local setup in WSL

Run the following from the repository root. Install Python 3.12 with venv support and make Docker with Compose v2 available from WSL.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

Replace the placeholder password in `.env` before starting PostgreSQL for the first time. FastAPI and Alembic load `.env` from the repository root. Exported environment variables take precedence.

| Variable | Default | Purpose |
| --- | --- | --- |
| `POSTGRES_DB` | `messageops` | PostgreSQL database name |
| `POSTGRES_USER` | `messageops` | PostgreSQL login initialized by Compose |
| `POSTGRES_PASSWORD` | Required | Local password shared by Compose, FastAPI, and Alembic |
| `POSTGRES_HOST` | `127.0.0.1` | Host FastAPI and Alembic connect to |
| `POSTGRES_PORT` | `5432` | Published host port used by FastAPI and Alembic |

Compose runs PostgreSQL with a named data volume and publishes the port on loopback only. Change `POSTGRES_PORT` if the default is already in use. PostgreSQL applies its initialization settings when the volume is empty. Keep your connection settings consistent with the database already initialized in that volume.

## Start PostgreSQL, migrate, and run FastAPI

With the virtual environment active:

```bash
docker compose up -d --wait postgres
python -m alembic upgrade head
python -m alembic current
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

The initial migration records revision `0001` in Alembic's `alembic_version` table. The readiness probe checks connectivity with `SELECT 1`.

```bash
curl -i http://127.0.0.1:8000/
curl -i http://127.0.0.1:8000/health/live
curl -i http://127.0.0.1:8000/health/ready
```

| Endpoint | Behavior |
| --- | --- |
| `/` | Returns the application name and version |
| `/health/live` | Returns HTTP 200 whenever the process can serve requests |
| `/health/ready` | Returns HTTP 200 when the query succeeds or HTTP 503 when database connectivity or configuration fails |

## Tests and configuration checks

```bash
python -m pytest -q
python -m alembic heads
python -m alembic upgrade head --sql
docker compose --env-file .env.example config --quiet
```

The endpoint tests replace the database engine with a mock. Offline SQL generation uses the database settings and can run with PostgreSQL stopped.
