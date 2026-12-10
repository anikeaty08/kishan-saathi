# Kishan Saathi Backend

Production-oriented FastAPI backend for an authenticated farmer-assistance mobile app.

## Architecture

The backend uses Python 3.12, FastAPI, SQLAlchemy, Alembic, and `uv`. Product modules own
their routes, schemas, services, repositories, and models. External providers sit behind typed
integration boundaries:

- Amazon Cognito validates access tokens and manages the account lifecycle.
- Claude generates structured chat replies, titles, routing decisions, canonical-memory
  candidates, leaf-diagnosis classification, and non-diagnostic progression comparisons — all
  through Claude's vision and text capability, called either directly (`ANTHROPIC_API_KEY`,
  simplest) or through Amazon Bedrock Converse. Both leaf diagnosis and progression comparison
  are provider *plugins* behind typed protocols (`LeafInferenceProvider`, `ProgressionProvider`):
  an evaluated trained checkpoint can replace either later by adding one new class, with no other
  code changes. The transport itself is also swappable behind one typed protocol
  (`ConverseTransport`): when `ANTHROPIC_API_KEY` is set it is preferred everywhere over Bedrock,
  with identical orchestration either way. When `OPENAI_API_KEY` is set, an OpenAI model
  (`OPENAI_MODEL`, default `gpt-5.6-luna`) is used instead of Claude through the same protocol,
  with response storage turned off (`store: false`). On Bedrock, production signs every request with the
  caller's IAM identity (`BEDROCK_USE_IAM=true`, SigV4) when Bedrock access is in the same AWS
  account as the hosting account — otherwise it reads a Bedrock API key from Secrets Manager
  instead, since IAM/SigV4 auth only grants access within one account.
- Amazon RDS for PostgreSQL (private, reached only through an App Runner VPC Connector) stores
  profiles, farms, plots, crop cycles, diagnoses, chat history, reminders, weather snapshots,
  memory records, activity timelines, reports, cleanup jobs, and provider-usage events. Any other
  already-running Postgres (e.g. Supabase) is also supported as a drop-in alternative.
- Amazon S3 stores private, server-side-encrypted, owner-scoped diagnosis and activity images.
  The backend is the only thing that ever talks to the bucket; images are read and written
  through FastAPI, never via a client-facing signed URL or bucket credential.
- OpenWeather supplies current conditions; Open-Meteo supplies forecasts and geocoding.
- Tavily backs the agent's `web_search` tool for fresh farming information not already in
  context (current prices, local advisories, pest/disease news).
- ElevenLabs provides speech-to-text and low-latency streaming text-to-speech for the in-app
  voice turn (record → transcribe → reply → speak); see "Voice" below for what this does and
  does not cover.
- Mem0 indexes canonical facts that remain anchored to PostgreSQL records.

Chat and weather have independent routers, services, repositories, and providers. Plot-scoped
chat receives weather only through the narrow `PlotWeatherPort`; the chat service does not import
the weather module.

## Local setup

```bash
cd backend
uv sync --group dev
cp .env.example .env
docker compose up -d postgres
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

The API exposes OpenAPI at `/docs`, liveness at `/health/live`, and database-backed readiness at
`/health/ready`. Product endpoints are under `/api/v1`.

## Required production configuration

| Area | Variables |
| --- | --- |
| App | `APP_ENV=production`, `DEBUG=false`, `AUTH_RATE_LIMIT_HMAC_KEY` |
| Database | `DATABASE_URL` with TLS, pool size and timeout settings |
| Cognito | `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID` |
| OpenAI (optional, takes priority over Claude) | `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_REASONING_EFFORT` |
| Claude | Either `ANTHROPIC_API_KEY` (calls Claude directly, preferred when set) or Bedrock: `BEDROCK_MODEL_ID`, `BEDROCK_REGION`, and either `BEDROCK_USE_IAM=true` (Bedrock in the same AWS account) or `BEDROCK_API_KEY` (Bedrock billed on a different account) |
| Leaf vision | `LEAF_INFERENCE_BACKEND=bedrock_claude` (swap to a trained-model backend later without touching other code) |
| S3 storage | `STORAGE_BACKEND=s3`, `S3_BUCKET`, `S3_REGION` (defaults to `AWS_REGION`), optional `S3_KMS_KEY_ID` |
| Weather | `OPENWEATHER_API_KEY`; Open-Meteo needs no key for the configured APIs |
| Web search | `TAVILY_API_KEY` (optional; the `web_search` agent tool is omitted when unset) |
| Voice | `ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID` (optional; voice returns `VOICE_PROVIDER_NOT_CONFIGURED` when unset) |
| Memory | `MEM0_API_KEY` |
| Web clients | `CORS_ALLOWED_ORIGINS` as a JSON array; keep `[]` for native-mobile-only access |

See [.env.example](.env.example) for every setting and safe defaults. Never commit a populated
`.env` file.

### Chat streaming

Chat sends execute directly on the request path. The mobile client uses
`POST /api/v1/chats/{chat_id}/messages/stream` and renders NDJSON token events
as they arrive; `POST /api/v1/chats/{chat_id}/messages` remains the direct JSON
contract for non-streaming clients. There is no chat worker, polling contract,
or queue fallback. Completed sends are persisted atomically, and the same
idempotency key replays the stored result without duplicating messages.

### Database: Amazon RDS for PostgreSQL

The default, `infra/aws/apprunner.cfn.yaml` with `DatabaseMode=rds` (the default), provisions a
private RDS PostgreSQL instance with no public endpoint. App Runner reaches it only through an
`AWS::AppRunner::VpcConnector` in the same VPC, and RDS's own `ManageMasterUserPassword` feature
owns the master password in Secrets Manager — nothing to generate or store by hand. The
container migrates itself on start (`RUN_MIGRATIONS_ON_START=1`) because that private subnet is
not reachable from the GitHub Actions runner; `DATABASE_HOST`/`DATABASE_PORT`/`DATABASE_NAME` are
plain env vars and `DATABASE_USER`/`DATABASE_PASSWORD` are injected from the RDS-managed secret.

`DatabaseMode=external` keeps the alternative path for anyone who already has a running Postgres
elsewhere (e.g. Supabase): pass a full `DATABASE_URL` secret ARN instead, reachable over the
public internet; migrations then run from the GitHub Actions workflow as before:

```bash
DATABASE_URL='postgresql://postgres.PROJECT_REF:ENCODED_PASSWORD@POOLER:5432/postgres?sslmode=require' \
  uv run alembic upgrade head
```

Settings normalize a plain `postgres://` or `postgresql://` URL to SQLAlchemy's asyncpg dialect
and translate `sslmode` to the asyncpg `ssl` parameter either way.

The mobile app must never connect to this database directly with a database credential; it only
ever talks to the FastAPI backend.

The authenticated smoke scripts accept credentials only through environment variables and never
print tokens or chat content.

### Amazon Cognito

The Cognito and Bedrock regions are intentionally separate. The configured user pool region is
used to build and verify the exact issuer, JWKS URL, token expiry, `token_use`, and app-client
binding. The app client must enable the password and refresh-token flows used by the auth routes.

### Amazon Bedrock

The adapter calls the official Converse endpoint directly, either with a Bedrock API key read
from Secrets Manager (`BEDROCK_USE_IAM=false`, the default — required whenever the AWS account
paying for Bedrock tokens differs from the account hosting this service, since IAM/SigV4 auth
only grants access within one account) or with a SigV4-signed request built from the process's
own AWS credentials (`BEDROCK_USE_IAM=true`; on AWS this is the App Runner instance role, so no
key is stored anywhere — but only correct when Bedrock access is in that same account). It uses
validated JSON-schema outputs, bounded retries, a maximum four-step tool
loop, deterministic Pydantic safety validation, a second structured safety review, and usage
recording. Provider authentication, authorization, throttling, timeout, invalid-model, and
malformed-response errors map to neutral application errors without exposing provider details.
The same transport backs both the chat agent and the Claude-vision leaf classifier.

### Amazon S3

Production images live in one non-public, server-side-encrypted bucket. Object keys have the form
`<prefix>/<farmer-id>/<category>/<opaque-id>.jpg`. Every read and delete validates that owner
prefix before any network access. The backend streams bytes through FastAPI itself — the client
never receives a bucket URL, signed or otherwise. Deletes are idempotent so the durable cleanup
worker can retry safely.

### Tavily and ElevenLabs

Both are optional, narrowly-scoped tools behind the same typed-provider pattern as every other
integration: unset the API key and the feature fails honestly (`web_search` is omitted from the
agent's tool list; voice endpoints return `VOICE_PROVIDER_NOT_CONFIGURED`) rather than guessing.
ElevenLabs streaming starts forwarding audio as soon as the first chunk is ready, which is what
keeps an in-app voice turn feeling real-time. A live telephone call (inbound or outbound) is a
separate, also-implemented capability: `app/modules/voice/calls_router.py` exposes
`POST /api/v1/voice/calls` to trigger an outbound call and the two webhooks ElevenLabs needs
(`/webhooks/elevenlabs/custom-llm` for live turns, `/webhooks/elevenlabs/post-call` for the
signed wrap-up) — see "Two-way phone calls" in `docs/DEPLOYMENT.md` for the one remaining
account-level setup step (an ElevenLabs agent and telephony number) and the known limitation on
inbound caller identification.

## Chat lifecycle

Chats are owned by one authenticated farmer and may be general, farm, plot, or scan scoped.
`POST /api/v1/chats/{chat_id}/messages` returns a direct JSON result, while the `/messages/stream`
variant returns NDJSON events. Bedrock output is released only after structured validation and the
second safety review complete. Both paths persist the farmer message and assistant reply atomically,
preserve history, prevent duplicate paid calls with an idempotency key, and enforce ownership on
list, read, update, and delete operations.

The agent's prompt, trusted-context envelope, and reply rendering live in
`app/modules/chats/prompts.py`, kept separate from `app/modules/chats/service.py`'s
orchestration so the prompt can be read and changed on its own. Besides the plot-scoped weather
tools, the agent has one `web_search` tool (Tavily) for information that is not already in
context; every tool is otherwise zero-argument, bound entirely from the chat's own verified
context, matching this backend's few-thoughtful-tools policy.

## Verification

```bash
uv sync --group dev
uv run ruff check app tests scripts
uv run mypy app tests scripts
uv run pytest
uv run alembic upgrade head --sql
```

Run configured provider probes with `uv run python -m scripts.provider_smoke` and the live LLM
evaluation set with `uv run python -m scripts.llm_response_eval`. These scripts make real network
requests and must only be run with rotated, non-committed credentials. AWS can spend several
minutes compiling a newly seen structured-output schema, so the default Bedrock timeout allows a
bounded five-minute cold path.

## AWS deployment

The repository's `infra/aws/apprunner.cfn.yaml` CloudFormation template defines the App Runner
service, its ECR-pull role, and an instance role scoped to exactly Bedrock Converse and the
private S3 prefix. `.github/workflows/deploy-aws.yml` builds the image, runs Alembic against the
real database, and updates the service on every push to `main` — the AWS equivalent of the
Render Blueprint this project used before. Follow
[the deployment runbook](docs/DEPLOYMENT.md) before creating the stack.

## Known limitations

- Exact chemical product, ingredient, dosage, mixing, frequency, and application instructions
  remain blocked until an approved local authoritative source is configured. This is a product
  safety decision, not a missing integration.
- Phone calls — a farmer calling Saathi, or Saathi calling a farmer, on an ordinary telephone
  number — are fully implemented (outbound trigger, Custom-LLM turn routing, signed post-call
  webhook; see `docs/DEPLOYMENT.md`), but still need an ElevenLabs Conversational AI agent plus a
  telephony number (for example through Twilio), which is an account-level purchase outside this
  repository. Inbound calls additionally cannot always resolve which farmer is calling, since
  ElevenLabs' Custom-LLM request carries no caller-ID field; such a turn gets a safe, generic
  reply instead of guessing whose data to show.
- Leaf diagnosis and the progression comparison both currently run on Claude vision rather than
  an evaluated trained checkpoint; see "Amazon Bedrock" above for how to replace either later.
- A live deployment cannot be fully verified until the database, Cognito app client, Claude
  access, and the optional provider keys are all genuinely valid credentials you control. See
  `docs/ENDPOINT_TEST_REPORT.md` for the exact verified/unverified split as of its last run, and
  rotate any credential that was ever pasted into a chat or shared outside a secrets manager.
