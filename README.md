# MessageOps

MessageOps is a single-instance messaging system in development. Phase 2.2 adds user registration, login, and authenticated user discovery to the FastAPI application.

## Local setup in WSL

Run the following from the repository root. Install Python 3.12 with venv support and make Docker with Compose v2 available from WSL.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
cp -n .env.example .env
```

Replace the placeholder password in `.env` before starting PostgreSQL for the first time. Run the following command and paste its output into the empty `JWT_SECRET_KEY` entry.

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Keep the key private and use a different key for each environment. Restart the application after changing the authentication settings. FastAPI and Alembic load `.env` from the repository root. Exported environment variables take precedence.

| Variable | Default | Purpose |
| --- | --- | --- |
| `POSTGRES_DB` | `messageops` | PostgreSQL database name |
| `POSTGRES_USER` | `messageops` | PostgreSQL login initialized by Compose |
| `POSTGRES_PASSWORD` | Required | Local password shared by Compose, FastAPI, and Alembic |
| `POSTGRES_HOST` | `127.0.0.1` | Host FastAPI and Alembic connect to |
| `POSTGRES_PORT` | `5432` | Published host port used by FastAPI and Alembic |
| `JWT_SECRET_KEY` | Required for JWT issuance and verification | Random signing key of at least 32 characters |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | Access token lifetime in minutes, from 1 through 1440 |

Compose runs PostgreSQL with a named data volume and publishes the port on loopback only. Change `POSTGRES_PORT` if the default is already in use. PostgreSQL applies its initialization settings when the volume is empty. Keep your connection settings consistent with the database already initialized in that volume.

## Start PostgreSQL, migrate, and run FastAPI

With the virtual environment active:

```bash
docker compose up -d --wait postgres
python -m alembic upgrade head
python -m alembic current
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Migration `0002` adds the users table after the `0001` baseline. The readiness probe checks connectivity with `SELECT 1`.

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

## Authentication API

Usernames are case-sensitive and accept 3–32 ASCII letters, digits, or underscores. Registration accepts passwords of 12–128 characters and stores an Argon2id hash. Public user responses contain the UUID, username, and creation timestamp.

### Register

```http
POST /api/auth/register
Content-Type: application/json

{"username":"sam_dev","password":"<your-password>"}
```

HTTP 201

```json
{"id":"08ca141c-201f-4fe4-a332-120f20991eed","username":"sam_dev","created_at":"2026-11-30T12:00:00Z"}
```

A duplicate username returns HTTP 409 with `{"detail":"Registration could not be completed"}`. Invalid input returns HTTP 422.

### Log in

```http
POST /api/auth/login
Content-Type: application/json

{"username":"sam_dev","password":"<your-password>"}
```

HTTP 200 with `Cache-Control: no-store`

```json
{"access_token":"<signed-jwt>","token_type":"bearer"}
```

A wrong password or unknown username returns HTTP 401 with `{"detail":"Invalid credentials"}`.

### Find users

```http
GET /api/users?username=sam_&limit=20&offset=0
Authorization: Bearer <signed-jwt>
```

HTTP 200

```json
[{"id":"08ca141c-201f-4fe4-a332-120f20991eed","username":"sam_dev","created_at":"2026-11-30T12:00:00Z"}]
```

The optional `username` filter matches a literal, case-sensitive prefix. Results are sorted by username. `limit` defaults to 20 and accepts 1–100. `offset` defaults to 0 and accepts 0–10,000. Missing, expired, or invalid bearer tokens return HTTP 401. Missing or invalid JWT configuration returns HTTP 503 when token issuance or verification is needed.

Access tokens can be reused until expiration. Rotating the signing key invalidates existing tokens. Registration and login have no application-level rate limits, and the duplicate-registration response reveals whether a username is taken.

## Tests and configuration checks

Run the full suite against a dedicated database on the local PostgreSQL server. Create it once with the following command.

```bash
docker compose up -d --wait postgres
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" messageops_test_phase22'
```

```bash
MESSAGEOPS_TEST_DATABASE=messageops_test_phase22 python -m pytest -q
python -m pip check
python -m alembic history
python -m alembic heads
python -m alembic upgrade head --sql
POSTGRES_DB=messageops_test_phase22 python -m alembic current
POSTGRES_DB=messageops_test_phase22 python -m alembic check
docker compose --env-file .env.example config --quiet
```

The integration fixture requires a database name beginning with `messageops_test_` distinct from the configured application database. It applies migrations there and uses randomly named test users so reruns can reuse the test database. Test rows remain in that database. Running pytest without `MESSAGEOPS_TEST_DATABASE` runs the tests that can operate without PostgreSQL and skips the integration cases. Offline SQL generation uses the database settings and works with PostgreSQL stopped.
