# MessageOps

MessageOps is a workplace messaging application and DevOps portfolio project. GitHub Actions tests and publishes the application. Argo CD deploys it to Kubernetes from a Helm chart in this repository.

For local development, follow the [WSL setup](#local-setup-in-wsl) and open `http://127.0.0.1:8000/app` after starting FastAPI.

## Architecture

- A Python 3.12 modular monolith runs FastAPI on Uvicorn and serves the HTML, CSS and JavaScript workspace. REST handles authenticated operations and idempotent message submission. WebSockets deliver live messages and replay missed updates.
- SQLAlchemy manages persistence and Alembic manages schema changes. PostgreSQL 17 is the source of truth. Messages commit before acknowledgement or notification. Redis Pub/Sub wakes subscribers across replicas, which read committed messages from PostgreSQL.
- Docker Compose supports local development. The Minikube configuration enables Redis and routes `messageops.local` through NGINX Ingress to a ClusterIP Service. PostgreSQL runs as a StatefulSet with persistent storage. The backend runs one replica with a `Recreate` strategy, so upgrades can interrupt service. The optional HorizontalPodAutoscaler is disabled.
- The backend exposes startup and liveness checks at `/health/live`, database readiness at `/health/ready`, Prometheus metrics at `/metrics` and structured JSON logs on stdout.

## CI/CD and GitOps

```mermaid
flowchart TD
    A[Pull request or push to main] --> B[Pytest with PostgreSQL]
    A --> C[Node.js frontend tests]
    A --> D[Helm lint and template]
    B --> E[Docker Buildx]
    C --> E
    D --> E
    E -->|Push to main only| F[Docker Hub image tagged with commit SHA]
    F --> G[Bot updates values-gitops.yaml on main]
    G --> H[Argo CD renders Helm chart]
    H --> I[PreSync Job runs Alembic]
    I -->|Success| J[Kubernetes applies desired resources]
    J --> K[Verify rollout and readiness]
```

### From push to deployment

1. [MessageOps CI](.github/workflows/ci.yml) runs three parallel checks on pull requests targeting `main` and pushes to `main`. Python 3.12 runs `python -m pytest -q` against an isolated PostgreSQL 17 database. Node.js 22 runs `node --test tests/*.test.mjs`. Helm runs `lint` and `template` with `values-local.yaml`. CI does not supply Redis for the optional integration tests or validate the combined GitOps values.
2. Docker Buildx builds after all three checks pass. Only pushes to `main` log in and publish to Docker Hub using the full source commit SHA as the tag. Configure the Actions secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`. The publishing account must match the configured repository, `docker.io/oriyahazan/messageops`.
3. After publication, the GitOps job uses repository write access to regenerate [values-gitops.yaml](helm/messageops/values-gitops.yaml). It pins both backend and migration images to the same SHA and pushes a bot commit to `main` if the file changed. Keep other configuration outside this generated file.
4. The [Argo CD Application](argocd/messageops-application.yaml) tracks `main` at `helm/messageops`. It applies `values-local.yaml` followed by `values-gitops.yaml` over chart defaults and automatically syncs release `messageops` into the `messageops` namespace. Chart changes can sync **before CI finishes** because Argo CD watches the same branch.
5. The [PreSync Job](helm/messageops/templates/migration-job.yaml) checks PostgreSQL with `SELECT 1` and runs `alembic upgrade head`. A successful hook allows the normal sync to proceed. `HookSucceeded` removes successful Jobs. `BeforeHookCreation` removes a previous named Job before the next attempt. Inspect failed Jobs before retrying.

Self-Heal restores managed resources after manual drift. Automatic pruning removes managed resources deleted from the rendered chart when `prune: true`. **Policy discrepancy at rollback commit `afea19e`** — the committed Application sets `prune: false`. The local manifest enables pruning. Check the live setting below. The Application manifest sits outside the chart path, so chart sync alone does not update this policy.

### Deploy and verify on a prepared cluster

Use a cluster with Argo CD in `argocd`, repository access, a `messageops` namespace, the `standard` StorageClass and an NGINX ingress controller. Supply `messageops-postgres-secret` (key `POSTGRES_PASSWORD`) and `messageops-auth-secret` (key `JWT_SECRET_KEY`) outside Git.

**Fresh-cluster limitation** — PreSync needs the `messageops-app-config` ConfigMap, PostgreSQL Secret and reachable PostgreSQL Service and database before normal sync creates the chart resources. Bootstrap these dependencies separately or resolve the ordering before a first installation.

Run from the repository root. Review the context and pruning policy before applying the Application, which enables automated deployment.

```bash
kubectl config current-context
chart=helm/messageops
helm lint "$chart" -f "$chart/values-local.yaml"
helm template messageops "$chart" -f "$chart/values-local.yaml" -f "$chart/values-gitops.yaml" > /dev/null
kubectl apply -f argocd/messageops-application.yaml
kubectl -n argocd get application messageops -o jsonpath='{.spec.syncPolicy.automated}{"\n"}'
kubectl -n argocd get application messageops -w
```

Wait for `Synced` and `Healthy` at the intended Git revision, then stop the watch with Ctrl+C. Compare the deployed image tag with the values file. The bot commit SHA differs from the image SHA.

```bash
kubectl -n messageops get deployment,statefulset,pods,service,ingress,pvc
kubectl -n messageops rollout status deployment/messageops-backend --timeout=180s
kubectl -n messageops get deployment messageops-backend -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
kubectl -n messageops port-forward service/messageops-backend 8000:80
```

Run the [service checks](#service-checks) in another terminal. For sync errors, migration failures or restarts, inspect the operation history, events and available logs. Replace `POD_NAME` with the affected backend pod. Previous logs require a restarted container in the same pod.

```bash
kubectl -n argocd describe application messageops
kubectl -n messageops get events --sort-by=.metadata.creationTimestamp
kubectl -n messageops describe job messageops-migrate
kubectl -n messageops logs job/messageops-migrate
kubectl -n messageops describe pod POD_NAME
kubectl -n messageops logs POD_NAME --previous
```

### GitOps rollback

On an up-to-date `main`, use `git log -p -- helm/messageops/values-gitops.yaml` to identify a previous full image SHA. Confirm the tag still exists on Docker Hub and the old application and migration image support the current schema. An image rollback does not downgrade PostgreSQL.

Edit both `backend.image.tag` and `migration.image.tag` to the selected SHA. Review and validate locally because `[skip ci]` prevents a replacement build and **also skips automated validation**.

```bash
chart=helm/messageops
helm lint "$chart" -f "$chart/values-local.yaml" -f "$chart/values-gitops.yaml"
helm template messageops "$chart" -f "$chart/values-local.yaml" -f "$chart/values-gitops.yaml" | grep 'image:'
git diff -- helm/messageops/values-gitops.yaml
git commit -m "Roll back MessageOps image [skip ci]" -- helm/messageops/values-gitops.yaml
git push origin main
```

Argo CD still observes the rollback commit. Repeat the sync, image and readiness checks above.

### Validated scenarios

The completed deployment exercise recorded these outcomes. Git history documents the changes, while cluster outcomes come from the exercise.

- A push triggered validation, publication, a GitOps update and automated Kubernetes deployment.
- The PreSync migration completed successfully before rollout.
- Self-Heal restored a manually modified Service configuration.
- With pruning enabled, Argo CD removed the temporary ConfigMap added in `a38caf5` and removed from Git in `907701d`.
- Rollback commit `afea19e` restored the previously published image from `7637b50` for both workloads.

### Remaining limitations and follow-up

- Migration failure testing was intentionally deferred. Verify rollout blocking and recovery in an isolated environment. Fresh installations also need the bootstrap work described above.
- Application and GitOps configuration share one repository. Infrastructure-only pushes currently trigger unnecessary image builds. Consider path filters and separate validation for deployment changes.
- The workflow cancels older runs in the same concurrency group, but concurrent pushes can still conflict with the bot update. Consider checking the branch head before pushing and handling rejected updates.
- The backend was `OOMKilled` during concurrent user registration. Investigate peak memory usage against the 256 MiB limit before changing resources. The root cause remains open.
- The reported desktop unread badge issue could not be reproduced.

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
| `WS_ALLOWED_ORIGINS` | `["http://localhost:8000","http://127.0.0.1:8000"]` | JSON array of exact browser Origin values |
| `WS_AUTH_TIMEOUT_SECONDS` | `5` | Deadline from upgrade through token and user verification |
| `WS_MAX_FRAME_BYTES` | `4096` | UTF-8 byte limit per inbound application frame |
| `WS_OUTBOUND_QUEUE_SIZE` | `16` | Number of queued messages per authenticated connection |
| `WS_SEND_TIMEOUT_SECONDS` | `2` | Timeout for each application send or close |
| `WS_MAX_CONNECTIONS` | `256` | Maximum pending and authenticated connections per worker |
| `WS_MAX_SUBSCRIPTIONS` | `16` | Maximum conversation subscriptions per connection |
| `WS_REPLAY_BATCH_SIZE` | `32` | Maximum message rows per delivery query |
| `WS_POLL_INTERVAL_SECONDS` | `2` | Idle interval before reading PostgreSQL again |

Compose runs PostgreSQL with a named data volume and publishes the port on loopback only. Change `POSTGRES_PORT` if the default is already in use. PostgreSQL applies its initialization settings when the volume is empty. Keep your connection settings consistent with the database already initialized in that volume.

## Start PostgreSQL, migrate, and run FastAPI

With the virtual environment active:

```bash
docker compose up -d --wait postgres
python -m alembic upgrade head
python -m alembic current
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 \
  --ws websockets --ws-max-size 16384 --ws-max-queue 4 --ws-per-message-deflate false
```

Migration `0002` adds the users table after the `0001` baseline. Migration `0003` adds conversations and messages while preserving existing users. The readiness probe checks connectivity with `SELECT 1`.

## Messaging workspace

FastAPI serves the HTML, CSS, and JavaScript at `/app`. Sign in or create an account, then use the People directory to open a direct conversation. The browser uses one authenticated WebSocket for the workspace and checks for new conversations every 15 seconds while online. It subscribes up to `WS_MAX_SUBSCRIPTIONS`, which FastAPI passes to the app shell. Extra conversations use bounded REST polling. When the socket is full, opening an extra conversation prioritizes its next poll and gives it the first slot on reconnect. The protocol keeps subscriptions for the life of the connection.

The JWT, drafts, pending sends, unread counts, and applied recovery checkpoints live in the current tab's memory. Logout and reload clear that state. A new sign-in snapshots the committed positions of existing conversations, so their initial history carries no unread counts. Incoming messages committed after that snapshot also count when recovered after a disconnect. An open chat clears its unread badge when the tab is visible and the reader reaches the latest messages. A retry of a failed send in the same session reuses its original client message ID. **Sent** means PostgreSQL has accepted the message. Keep the page origin in `WS_ALLOWED_ORIGINS`, and forward WebSocket upgrades through the same reverse proxy origin when serving over HTTPS.

To exercise the frontend with disposable accounts, point the migration and FastAPI commands at a separate PostgreSQL database. For example, with the local Compose PostgreSQL service running:

```bash
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" messageops_test_frontend'
POSTGRES_DB=messageops_test_frontend python -m alembic upgrade head
POSTGRES_DB=messageops_test_frontend python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 \
  --ws websockets --ws-max-size 16384 --ws-max-queue 4 --ws-per-message-deflate false
```

Run the dependency-free frontend tests with `node --test tests/*.test.mjs`. Node is optional and only used for these tests.

## Service checks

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

## Conversations and messages API

All four endpoints require a bearer JWT. Use the recipient UUID from `GET /api/users` to create a private conversation.

```http
POST /api/conversations
Authorization: Bearer <signed-jwt>
Content-Type: application/json

{"user_id":"f92c22ec-cdf0-4fa1-b5bf-ade317900ee9"}
```

HTTP 201 creates the conversation. HTTP 200 returns the same object if either participant already created it.

```json
{
  "id": "78df8545-f3f8-4a3d-a3e7-c9063c373b44",
  "user_one_id": "08ca141c-201f-4fe4-a332-120f20991eed",
  "user_two_id": "f92c22ec-cdf0-4fa1-b5bf-ade317900ee9",
  "created_at": "2026-11-30T12:00:00Z"
}
```

`GET /api/conversations` with the same authorization header returns HTTP 200 and a JSON array of these objects for the authenticated user's conversations, newest first. Creating a conversation with yourself returns HTTP 422. Creating one with an unknown user returns HTTP 404.

```http
POST /api/conversations/78df8545-f3f8-4a3d-a3e7-c9063c373b44/messages
Authorization: Bearer <signed-jwt>
Content-Type: application/json

{"client_message_id":"d2d90f35-c79e-44ab-a841-48ccf29157a8","content":"Hello!"}
```

HTTP 201 returns the stored message after commit. The server derives the sender identity from the JWT. Content must contain non-whitespace text and can contain up to 4,000 characters. The API preserves whitespace in accepted messages.

```json
{
  "id": "bedc0f2a-09da-4167-b9f7-55d36d09cd61",
  "conversation_id": "78df8545-f3f8-4a3d-a3e7-c9063c373b44",
  "sender_id": "08ca141c-201f-4fe4-a332-120f20991eed",
  "client_message_id": "d2d90f35-c79e-44ab-a841-48ccf29157a8",
  "content": "Hello!",
  "created_at": "2026-11-30T12:01:00Z"
}
```

Generate a new UUID for each new message and reuse it with identical content when retrying. HTTP 200 returns the original message for a retry. Reusing the UUID with different content in the same conversation as the same sender returns HTTP 409. If a write returns HTTP 503 or no response, retry with the same UUID and content to recover the result if PostgreSQL already committed it.

```http
GET /api/conversations/78df8545-f3f8-4a3d-a3e7-c9063c373b44/messages?limit=20
Authorization: Bearer <signed-jwt>
```

HTTP 200 returns a page of message objects. An empty page is `{"items":[],"next_cursor":null}`. For a nonempty page, `items` contains the same message objects as the POST response, newest first by creation time and then message UUID. `limit` defaults to 20 and accepts 1–100. When `next_cursor` is a UUID, pass it as `before=<next_cursor>` to fetch the next older page. A null cursor marks the end. A cursor outside the conversation returns HTTP 422. Message routes return HTTP 404 for both unknown conversations and conversations outside the authenticated user's membership.

### Schema and transaction behavior

- `conversations` has a UUID primary key, two non-null user foreign keys, and a timezone-aware creation timestamp. A check requires the first UUID to sort before the second, which prevents self-conversations and gives each pair one canonical order. A unique constraint covers that pair. The unique index serves lookups by the first participant, and a separate index serves lookups by the second.
- `messages` has a UUID primary key, non-null conversation and sender foreign keys, a non-null client UUID, bounded content with a nonempty check, and a timezone-aware creation timestamp. The unique key is `(conversation_id, sender_id, client_message_id)`. Indexes support history queries by `(conversation_id, created_at, id)` and sender foreign-key lookups.
- PostgreSQL resolves conflicting inserts through the unique constraints. Under its default read-committed isolation, a follow-up query reads the winning committed row. The API compares stored content exactly. Closing the request's session rolls back any open transaction after a database failure.

### Known limitations

Conversation lists are unpaginated. Message cursors are tied to stored messages and support backward history pagination. Pages are live reads, so they do not provide a snapshot or guarantee delivery of messages that commit late. Conversation and message operations use REST and support one-to-one conversations.

## WebSocket authentication and delivery

Connect to `/api/ws` and send `{"type":"auth","token":"<access token>"}` as the first text message. The token comes from `POST /api/auth/login`. After JWT verification and PostgreSQL user lookup, the server replies with `{"type":"auth_ok"}`. To use a fresh token, open a new connection and authenticate again.

Browser Origins must exactly match a configured value, including scheme and port. Clients that omit Origin still need a valid token. Query strings are rejected. Use `wss://` outside local development and keep frame-level debug logging disabled. Configure upstream components to omit query strings from access logs.

The application uses close code `1008` for policy and authentication failures, `1013` for database availability, lookup timeout, and capacity failures, and `1011` for unexpected database errors. Lifespan cleanup closes remaining connections with `1001` when it controls the close. The ASGI server can close connections earlier during shutdown. The Uvicorn transport limit applies before the ASGI message reaches the application and uses `1009`; keep `--ws-max-size` slightly above `WS_MAX_FRAME_BYTES` to allow application-level rejection near the configured limit.

Run one ASGI worker. Each authenticated socket has a dedicated writer and a bounded queue. The per-worker limit includes connections awaiting authentication. Database lookups use short-lived sessions in worker threads with a three-second PostgreSQL statement timeout. An expired authentication deadline closes the socket immediately while a running synchronous lookup finishes and releases its session.

After `auth_ok`, send a subscription for each conversation to follow. The
`after` checkpoint is exclusive. Use `"0"` to replay from the beginning.

```json
{"type":"subscribe","conversation_id":"30000000-0000-4000-8000-000000000001","after":"41"}
{"type":"message","position":"42","message":{"id":"30000000-0000-4000-8000-000000000002","conversation_id":"30000000-0000-4000-8000-000000000001","sender_id":"30000000-0000-4000-8000-000000000003","client_message_id":"30000000-0000-4000-8000-000000000004","content":"Hello","created_at":"2026-12-01T12:00:00Z"}}
{"type":"caught_up","conversation_id":"30000000-0000-4000-8000-000000000001","position":"42"}
```

Each line is a separate frame. Positions are canonical decimal strings in
the range 0 through 9223372036854775807. A client can use JavaScript
`BigInt` for comparisons and keep positions as strings in JSON and storage.
Malformed frames, unavailable conversations (including nonmembership),
checkpoints above the committed head, and attempts to change the checkpoint
of an active subscription close the connection with `1008`. Repeating the
same subscription and checkpoint is ignored. Exceeding the subscription
limit or exhausting the writer's time budget closes with `1013`.
Subscriptions last until disconnect. Frames from different conversations
can interleave.

The server registers the subscription before the first read, takes the
committed head from that read, and replays through that head in ascending
position order. It queues `caught_up` after the replay, including when the
checkpoint already equals the head. Each read checks membership and reads
rows in one PostgreSQL snapshot, then releases the session before queueing
frames. The same subscription task immediately checks for newer rows and
continues in order. REST commits both the message and head before signaling
the worker. Wake-ups coalesce per subscription, and periodic PostgreSQL reads
cover missed wake-ups. Active subscriptions each generate idle polling load.
A retryable database failure closes the socket with `1013`.

Recovery is at least once. The workspace keeps a separate in-memory checkpoint
for each conversation, deduplicates messages by server ID, and advances each
checkpoint after applying its next contiguous message. It validates the
`caught_up` position, then continues consuming live frames. After a retryable
close, it reconnects with backoff, authenticates, and resubscribes from the
applied checkpoints. An expired session requires signing in again.

The workspace uses two authenticated REST reads for background delivery.
`GET /api/conversations/sync` lists the user's conversations with their
committed positions for discovery and the initial unread baseline.
`GET /api/conversations/{id}/delivery?after=0` returns the committed head
and up to 100 message frames in ascending position order for overflow
conversations. Both responses encode positions as decimal strings.

### Manual verification on an isolated database

```bash
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" messageops_test_phase242'
POSTGRES_DB=messageops_test_phase242 python -m alembic upgrade head
POSTGRES_DB=messageops_test_phase242 python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 \
  --ws websockets --ws-max-size 16384 --ws-max-queue 4 --ws-per-message-deflate false
```

Create the database once. With the isolated server running, use a second terminal in the active virtual environment to create a disposable account and check authentication and Origin rejection.

```bash
python - <<'PY'
import json
from secrets import token_urlsafe
from urllib.request import Request, urlopen

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

base = "127.0.0.1:8000"
credentials = json.dumps({
    "username": "ws_" + token_urlsafe(12).replace("-", "_"),
    "password": token_urlsafe(24),
}).encode()

def post(operation):
    request = Request(f"http://{base}/api/auth/{operation}", credentials,
                      {"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)

post("register")
token = post("login")["access_token"]
with connect(f"ws://{base}/api/ws", origin=f"http://{base}") as socket:
    socket.send(json.dumps({"type": "auth", "token": token}))
    assert json.loads(socket.recv(timeout=5)) == {"type": "auth_ok"}
with connect(f"ws://{base}/api/ws", origin="https://other.example") as socket:
    try:
        socket.recv(timeout=5)
    except ConnectionClosed as error:
        assert error.rcvd is not None and error.rcvd.code == 1008
    else:
        raise AssertionError("Unexpected message from rejected connection")
print("WebSocket authentication and Origin rejection passed")
PY
```

To verify live delivery and recovery on the same isolated server, register a
second disposable user, then create a conversation with their user ID via
`POST /api/conversations`. Authenticate a WebSocket with the first user's
token, subscribe with `after: "0"`, and expect `caught_up` at position
`"0"`. With that socket open, POST a message to
`/api/conversations/{conversation_id}/messages` and check for a `message`
at `"1"` with the REST response's ID. Retry using the same
`client_message_id` and content and check for HTTP 200 with the same ID.
Close the socket, POST another message with a fresh client message ID, and
reconnect and subscribe with `after: "1"`. Expect position `"2"` followed
by `caught_up` at `"2"`. Keep tokens and message contents out of logs.

## Tests and configuration checks

Run the full suite against a dedicated database on the local PostgreSQL server. Create it once with the following command.

```bash
docker compose up -d --wait postgres
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" messageops_test_phase23'
```

```bash
POSTGRES_DB=messageops_test_phase23 python -m alembic upgrade head
MESSAGEOPS_TEST_DATABASE=messageops_test_phase23 python -m pytest -q
python -m pip check
python -m alembic history
python -m alembic heads
python -m alembic upgrade head --sql
POSTGRES_DB=messageops_test_phase23 python -m alembic current
POSTGRES_DB=messageops_test_phase23 python -m alembic check
docker compose --env-file .env.example config --quiet
```

The integration fixture requires a database name beginning with `messageops_test_` distinct from the configured application database. It applies migrations there and uses randomly named test users so reruns can reuse the test database. Test rows remain in that database. Running pytest without `MESSAGEOPS_TEST_DATABASE` runs the tests that can operate without PostgreSQL and skips the integration cases. Offline SQL generation uses the database settings and works with PostgreSQL stopped.

### Optional Redis Pub/Sub

Set `REDIS_ENABLED=true` in `.env` and run `docker compose up -d --build`.
`REDIS_ENABLED` defaults to `false`. `REDIS_URL` defaults to
`redis://redis:6379/0` inside Compose. For a backend running directly on the
host, use a URL reachable from that process. Keep URLs with credentials in
runtime secrets. Compose uses `redis:7.4.12-alpine` without a published port,
RDB snapshots, or AOF. Backend startup does not depend on Redis.

Each backend owns its WebSocket connections and one Redis subscriber. The
sender commits the message and conversation position in PostgreSQL, signals
local subscriptions, and sends the HTTP response. A response background task
publishes the conversation, message, and sender-instance UUIDs on
`messageops:message-committed:v1`. Redis Pub/Sub keeps no history. Use a
separate Redis service per deployment that needs channel isolation, since Redis
database indexes share Pub/Sub channels.

Receiving replicas wake local subscriptions for the conversation. They read
authorized rows from PostgreSQL after the last position sent on each
subscription, in batches up to `WS_REPLAY_BATCH_SIZE`. The sender ignores its
own notification. Duplicate or out-of-order hints can trigger extra reads,
while the per-subscription cursor keeps WebSocket frames ordered and prevents
duplicate frames on that subscription. Idempotent HTTP retries return the
existing row and skip publishing.

Publishing has a one-second deadline and a capped Redis connection pool.
A failed, dropped, or unsent notification leaves the PostgreSQL commit and
local wake-up intact. Active subscriptions reconcile on their existing
`WS_POLL_INTERVAL_SECONDS` interval (two seconds by default), including when
Redis is healthy, to cover the commit-to-publish gap. This costs one periodic
read per idle subscription. A subscriber verifies idle connections and retries
with jittered exponential backoff capped at five seconds. On subscription
confirmation it immediately wakes all active local subscriptions for
reconciliation. Catch-up timing depends on PostgreSQL availability, backlog,
and WebSocket backpressure.

`/health/live` remains process-only and `/health/ready` checks PostgreSQL.
`/metrics` exposes the following Redis metrics without labels.

| Metric | Meaning |
|---|---|
| `messageops_redis_enabled` | Redis configured for this worker |
| `messageops_redis_available` | Subscriber connected and subscription confirmed |
| `messageops_redis_publish_failures_total` | Failed or timed-out publish attempts |
| `messageops_redis_events_received_total` | Valid received notifications, including self notifications |
| `messageops_redis_reconnections_total` | Subscription confirmations after the initial connection |

Structured Redis logs record state transitions and failed publications without
URLs or event payloads. Alerting can combine enabled and availability gauges
and track publish failure rates.

To include the two-replica integration tests, set `MESSAGEOPS_TEST_REDIS_URL`
to a dedicated local Redis instance reachable from pytest, together with
`MESSAGEOPS_TEST_DATABASE`. These tests need a TCP `redis://` URL and simulate
an outage through a local proxy. For host-based testing, a temporary Redis
container can bind to loopback.

```bash
docker run --rm -p 127.0.0.1:56379:6379 --tmpfs /data redis:7.4.12-alpine \
  redis-server --save "" --appendonly no
```

In a second terminal, with the dedicated PostgreSQL database set up as above:

```bash
MESSAGEOPS_TEST_REDIS_URL=redis://127.0.0.1:56379/0 \
  MESSAGEOPS_TEST_DATABASE=messageops_test_phase23 python -m pytest -q
node --test tests/*.test.mjs
```

### Migrating to durable message positions (revision 0004)

Stop the API and any other message writers before upgrading. Keep PostgreSQL
running. Keep writers paused until the migration finishes and the upgraded
application is ready to start. The backfill updates existing message rows and
builds a unique index, so allow a maintenance window for larger databases.

```bash
python -m alembic upgrade head
python -m alembic current
python -m alembic check
```

Run these commands with the intended local database settings. The current
revision should be `0004 (head)`, and the schema check should report no new
upgrade operations. Existing messages receive positions in `(created_at, id)`
order within each conversation. New messages receive positions in transaction
order within their conversation. REST message responses and history pagination
keep their existing format and ordering.

### Database outage and recovery

Database-dependent API requests return HTTP 503 with `{"detail":"Database unavailable"}` for connection and availability failures. Readiness returns HTTP 503 with `{"status":"not_ready"}` and liveness remains HTTP 200. Other unhandled SQLAlchemy errors return a generic HTTP 500. The pool checks connections at checkout with `pool_pre_ping`. Waiting for a pooled connection and establishing a new PostgreSQL connection each have a three-second timeout. Requests can use the database again after it returns. The application does not replay failed writes.

Use a separate Compose project with an unused local port. Run these commands from the repository root with the virtual environment active.

```bash
outage_project="messageops-outage-$(date +%s)"
export POSTGRES_PORT=55432 POSTGRES_DB=messageops_test_manual_outage
docker compose -p "$outage_project" up -d --wait postgres
python -m alembic upgrade head
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 &
outage_api_pid=$!
```

Once Uvicorn is listening, create a test user and obtain a token without printing it.

```bash
outage_url=http://127.0.0.1:8001
outage_password=$(python -c 'from secrets import token_urlsafe; print(token_urlsafe(24))')
outage_credentials=$(printf '{"username":"outage_test","password":"%s"}' "$outage_password")
curl -fsS -H 'Content-Type: application/json' -d "$outage_credentials" "$outage_url/api/auth/register"
outage_token=$(curl -fsS -H 'Content-Type: application/json' -d "$outage_credentials" "$outage_url/api/auth/login" |
  python -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')
```

Stop only the isolated project. Expect HTTP 200, 503, 503, and 503 in that order.

```bash
docker compose -p "$outage_project" stop postgres
curl -si "$outage_url/health/live"
curl -si "$outage_url/health/ready"
curl -si -H "Authorization: Bearer $outage_token" "$outage_url/api/users"
curl -si -H 'Content-Type: application/json' -d "$outage_credentials" "$outage_url/api/auth/login"
```

Start PostgreSQL again with Uvicorn still running. Expect HTTP 200 for all three requests. The login command prints only the status to keep the new token out of the terminal output.

```bash
docker compose -p "$outage_project" up -d --wait postgres
curl -si "$outage_url/health/ready"
curl -si -H "Authorization: Bearer $outage_token" "$outage_url/api/users"
curl -s -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' -d "$outage_credentials" "$outage_url/api/auth/login"
kill "$outage_api_pid"
docker compose -p "$outage_project" stop postgres
unset POSTGRES_PORT POSTGRES_DB outage_project outage_api_pid outage_url outage_password outage_credentials outage_token
```

## Application observability

MessageOps writes one JSON object per log line to stdout. Set `LOG_LEVEL` in
the environment or `.env` to `DEBUG`, `INFO`, `WARNING`, `ERROR`, or
`CRITICAL`. The default and fallback are `INFO`. Logs have a UTC
`timestamp`, `severity`, `service` (`messageops`), and `event`.
HTTP responses include a generated `X-Request-ID`, including error responses.
The application uses the same ID in related request logs and ignores IDs
supplied by clients. Request summaries include the method, route template,
status, and duration in milliseconds.

Successful delivery polls and routine health and scrape requests omit request
summaries. Readiness logs transitions into failure and recovery as observed
by existing probes. PostgreSQL and HTTP/WebSocket error logs use predefined
events and categories. Uvicorn access and protocol information logs are
suppressed, and warnings and errors are formatted without raw messages or
tracebacks. Log output excludes request URLs, headers, bodies, credentials,
private message content, and database exception text.

```bash
curl -i http://127.0.0.1:8000/
curl -i http://127.0.0.1:8000/health/ready
curl -fsS http://127.0.0.1:8000/metrics
```

`GET /metrics` serves Prometheus text exposition from an in-memory registry.
Scraping works with PostgreSQL down and performs no database queries. The
endpoint has no application authentication. Keep it on the internal network
and **exclude `/metrics` from the production ingress**.

| Metric | Type | Labels | Semantics |
| --- | --- | --- | --- |
| `messageops_http_requests_total` | Counter | `method`, `route`, `status` | One per HTTP request that started an HTTP response, recorded when ASGI processing ends. Excludes `/health/live`, `/health/ready`, and `/metrics`. |
| `messageops_http_request_duration_seconds` | Histogram | `method`, `route` | Time from ASGI entry until processing ends for the same requests, in seconds. Histogram buckets have the standard `le` label. |
| `messageops_ws_active_connections` | Gauge | — | Authenticated, registered WebSocket connections. |
| `messageops_ws_active_subscriptions` | Gauge | — | WebSocket subscriptions after the first successful membership and cursor check, until the subscription task exits. |
| `messageops_ws_connections_total` | Counter | — | WebSockets registered after authentication. |
| `messageops_ws_disconnections_total` | Counter | `reason` | Ended accepted WebSockets, including pre-authentication rejections. Reasons are `peer`, `policy`, `expired`, `slow_client`, `subscription_limit`, `capacity`, `database`, `shutdown`, and `internal`. |
| `messageops_ws_auth_failures_total` | Counter | — | Rejected authentication frames or credentials, authentication deadlines, and database errors during authentication. Origin and capacity rejections and peer disconnects during authentication are excluded. |
| `messageops_ws_subscription_failures_total` | Counter | — | Rejections for malformed subscription requests, conflicting checkpoints, membership or cursor checks, and subscription limits, plus backend errors during initial validation. |
| `messageops_messages_committed_total` | Counter | — | Newly inserted messages counted after a successful commit. |
| `messageops_message_duplicates_total` | Counter | — | Successful same-content idempotent submissions, counted after commit. Content conflicts are excluded. |
| `messageops_message_delivery_total` | Counter | `transport` | For `http`, message items included in successful delivery-poll results. For `websocket`, message frames for which the ASGI send completed, including replay. Repeated delivery to different connections or across reconnects counts again. Client receipt is unconfirmed. |
| `messageops_message_replay_total` | Counter | — | Subset of WebSocket deliveries through each subscription's initial committed head. Control frames are excluded. |
| `messageops_delivery_failures_total` | Counter | `transport` | HTTP delivery-poll backend failures and WebSocket subscription drain errors, enqueue timeouts, or failed message/control frame sends during delivery. Policy rejections are excluded. |
| `messageops_database_failures_total` | Counter | `category` | One per failed database operation observed by the REST error handler, readiness probe, or WebSocket lifecycle. Categories are `unavailable` for connectivity errors, `timeout` for pool/statement or authentication lookup deadlines, `operation` for other SQLAlchemy errors, and `configuration` for invalid readiness database settings. Expected application conflicts are excluded. |

HTTP route labels come from registered templates, a fixed asset route, or
`<unmatched>`. Nonstandard methods map to `OTHER`. No per-user,
per-conversation, per-message, or per-request metric labels are emitted.
Prometheus client counters and histograms also expose their standard creation
timestamps. Use `/health/ready` to check current database readiness. A past
database failure does not determine current availability.

Metrics are process-local and reset on process restart. Keep the existing
single-worker deployment model. Future Kubernetes monitoring should scrape
each application instance directly so Prometheus can handle counter resets
and aggregate rates across instances.
