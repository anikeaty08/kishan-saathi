<div align="center">
  <img src="mobile/assets/branding/app_icon.png" alt="Kishan Saathi logo" width="96" />
  <h1>Kishan Saathi</h1>
  <p><strong>A secure, multilingual farmer-assistance platform for farm records, weather, image-led crop workflows, reminders, and context-aware AI guidance.</strong></p>
  <p>
    <a href="#quick-start">Quick start</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#api-overview">API</a> ·
    <a href="#deployment">Deployment</a> ·
    <a href="#verification">Verification</a>
  </p>
</div>

## Overview

Kishan Saathi combines a Flutter mobile client with a modular FastAPI backend. Farmers can manage
farms, plots, crop cycles, activities, images, reminders, weather, scoped conversations, and
privacy-controlled records through one authenticated application.

The system is designed around explicit ownership boundaries and replaceable provider adapters.
Amazon Cognito manages accounts, Supabase PostgreSQL is the durable system of record, Amazon
Bedrock powers structured assistant responses, Cloudinary stores private media, Mem0 indexes
canonical memories, and weather data comes from OpenWeather and Open-Meteo.

> [!IMPORTANT]
> Leaf-disease classification and voice transcription/synthesis intentionally fail closed until
> evaluated providers are supplied. The application does not substitute a general-purpose LLM for
> a trained plant-disease classifier or invent chemical treatment instructions.

## Product capabilities

| Area | Capabilities |
| --- | --- |
| Authentication | Email sign-up, confirmation, sign-in, refresh, password reset, Cognito JWT validation, and secure token storage |
| Farm management | Multiple farms, plots, crop cycles, crop stages, activities, photos, deletion-impact previews, and chronological history |
| Leaf workflows | Camera/gallery capture, multi-image cases, optional plant context, plot linking, quality metadata, retakes, feedback, progression comparison, and consented reports |
| Saathi chat | General, farm, plot, and diagnosis scopes; structured Bedrock replies; NDJSON streaming; history; archive/delete; idempotent sends; and safe tool use |
| Memory | PostgreSQL-anchored canonical memories with scoped Mem0 indexing, review, retry, and deletion controls |
| Reminders | Assistant proposals, farmer approval/rejection, reminder actions, and immutable event history |
| Weather and location | Device-location current conditions, plot weather, seven-day forecasts, geocoding, caching, and stale-data handling |
| Privacy and media | Owner-scoped Cloudinary objects, signed downloads, durable cleanup jobs, report revocation, and cross-user access protection |
| Accessibility and language | Adaptive phone/tablet layouts, large-text support, RTL handling, and bundled English plus all 22 Eighth Schedule languages |

## Architecture

```mermaid
flowchart LR
    Mobile[Flutter mobile app] -->|HTTPS + Cognito access token| API[FastAPI API]
    API --> Cognito[Amazon Cognito]
    API --> DB[(Supabase PostgreSQL)]
    API --> Bedrock[Amazon Bedrock Converse]
    API --> Cloudinary[Cloudinary authenticated media]
    API --> Mem0[Mem0 memory index]
    API --> Weather[OpenWeather / Open-Meteo]
    API --> Geo[Nominatim / Open-Meteo geocoding]

    subgraph Backend workers
      Cleanup[Object cleanup]
      Retention[Report retention]
      Memory[Memory capture]
    end

    Cleanup --> DB
    Cleanup --> Cloudinary
    Retention --> DB
    Memory --> DB
    Memory --> Mem0
```

### Design principles

- **Feature ownership:** backend modules own their routers, schemas, services, repositories, and
  models; Flutter code follows the same feature-first organization.
- **Typed provider boundaries:** external services implement narrow interfaces and can be replaced
  without provider-specific conditionals spreading through product logic.
- **PostgreSQL as the authority:** Mem0 is an index, Cloudinary is object storage, and provider
  responses never replace durable application records.
- **Fail-closed safety:** unavailable classifiers, speech services, unsafe model output, invalid
  tokens, and cross-owner resource access return controlled application errors.
- **Operational durability:** idempotency keys, transactional writes, retryable cleanup jobs,
  structured logs, readiness checks, and Alembic migrations support recovery and deployment.

## Technology stack

| Layer | Technology |
| --- | --- |
| Mobile | Flutter, Dart, Provider, GoRouter, secure storage, camera/image picker, geolocation, and Flutter Map |
| API | Python 3.12, FastAPI, Pydantic v2, SQLAlchemy asyncio, asyncpg, and Uvicorn |
| Database | PostgreSQL with Alembic migrations; production connection through the Supabase Session Pooler |
| Authentication | Amazon Cognito public mobile app client and asymmetric JWT verification |
| AI | Amazon Bedrock Converse with Claude Sonnet 4.6 structured outputs and bounded tool loops |
| Media | Cloudinary authenticated delivery with signed, short-lived access URLs |
| Memory | Canonical PostgreSQL records with scoped Mem0 indexing |
| Weather | OpenWeather current conditions and Open-Meteo forecasts/geocoding |
| Delivery | Docker and Render; local PostgreSQL through Docker Compose |
| Quality | Ruff, strict mypy, pytest, Flutter analyzer, and Flutter tests |

## Repository layout

```text
kishan-saathi/
├── backend/
│   ├── app/                  # FastAPI application, modules, providers, and persistence
│   ├── migrations/           # Alembic schema history
│   ├── scripts/              # Provider smoke checks and LLM evaluations
│   ├── tests/                # Unit, integration, and contract tests
│   ├── docs/                 # Deployment runbook and endpoint verification report
│   ├── Dockerfile
│   └── pyproject.toml
├── mobile/
│   ├── lib/                  # Flutter app, feature modules, networking, storage, and UI
│   ├── test/                 # Widget, repository, security, and flow tests
│   ├── config/               # Non-secret compile-time configuration examples
│   └── docs/                 # Frontend audit and API coverage
├── render.yaml               # Render Blueprint for the paid production topology
├── AGENTS.md                 # Engineering and contribution rules
└── README.md
```

## Quick start

### Prerequisites

- Git
- Python 3.12
- [`uv`](https://docs.astral.sh/uv/)
- Docker with Compose for local PostgreSQL
- Flutter with a Dart SDK compatible with `mobile/pubspec.yaml`
- Android Studio or Xcode when running the corresponding mobile target

### 1. Start the backend

```bash
git clone https://github.com/anikeaty08/kishan-saathi.git
cd kishan-saathi/backend

uv sync --group dev
cp .env.example .env
docker compose up -d postgres
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

The local API is available at `http://127.0.0.1:8000`:

- OpenAPI UI: `http://127.0.0.1:8000/docs`
- Liveness: `http://127.0.0.1:8000/health/live`
- Readiness: `http://127.0.0.1:8000/health/ready`

Development can start with the safe defaults in `.env.example`. Provider-backed workflows require
their own credentials. Never commit a populated `.env` file.

### 2. Run the mobile application

```bash
cd ../mobile
flutter pub get
cp config/dev.example.json config/dev.local.json
flutter run --dart-define-from-file=config/dev.local.json
```

Use `http://10.0.2.2:8000` for an Android emulator, `http://127.0.0.1:8000` for
an iOS simulator, and the development computer's LAN address for a physical device. Non-local and
production builds must use HTTPS.

The mobile binary receives only public runtime configuration such as `API_BASE_URL`, `AWS_REGION`,
`APP_ENV`, preview-mode selection, and the map tile URL. Database passwords and provider API keys
belong exclusively in the backend environment.

## Backend configuration

Copy [`backend/.env.example`](backend/.env.example) to `backend/.env` for local development. The
following groups are required when `APP_ENV=production`:

| Group | Required variables |
| --- | --- |
| Application | `APP_ENV=production`, `DEBUG=false`, `LOG_LEVEL`, `AUTH_RATE_LIMIT_HMAC_KEY` |
| PostgreSQL | `DATABASE_URL` with TLS; optional pool and connection timeout settings |
| Cognito | `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID` |
| Bedrock | `BEDROCK_API_KEY`, `BEDROCK_MODEL_ID`, `BEDROCK_REGION` |
| Cloudinary | `STORAGE_BACKEND=cloudinary`, `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET`, `CLOUDINARY_FOLDER` |
| Weather | `OPENWEATHER_API_KEY`; the configured Open-Meteo endpoints do not require a key |
| Memory | `MEM0_API_KEY` |
| Browser clients | `CORS_ALLOWED_ORIGINS` as a JSON array; keep `[]` for native-mobile-only access |

Production validation rejects debug mode, plaintext/local database connections, wildcard CORS,
missing Cognito/Bedrock/Cloudinary/OpenWeather/Mem0 settings, and short rate-limit HMAC keys.

### Provider requirements

- The Cognito client must be a **public client without a client secret** and must enable password
  and refresh-token authentication flows.
- Bedrock and Cognito may intentionally use different AWS regions. The configured model is
  `global.anthropic.claude-sonnet-4-6` through Bedrock Converse.
- Cloudinary uses separate cloud-name, API-key, and API-secret values; `CLOUDINARY_URL` is not used
  by the application.
- All provider credentials must be stored in local ignored files or deployment secret fields and
  rotated immediately if disclosed.

## API overview

Product routes use the `/api/v1` prefix. Health endpoints are intentionally unversioned.

| Domain | Primary routes |
| --- | --- |
| Health | `/health/live`, `/health/ready` |
| Authentication | `/api/v1/auth/*` |
| Farmer profile | `/api/v1/me` |
| Farm organization | `/api/v1/farms`, `/api/v1/plots`, `/api/v1/crops`, `/api/v1/activities` |
| Diagnosis cases | `/api/v1/diagnoses/*` |
| Chat | `/api/v1/chats/*`, including `/messages/stream` for NDJSON events |
| Memory | `/api/v1/memories/*` and farm/plot-scoped memory routes |
| Reminders | `/api/v1/reminder-proposals`, `/api/v1/reminders/*` |
| Weather and location | `/api/v1/weather/*`, `/api/v1/locations/search` |
| Reports | Diagnosis report creation, revocation, private images, and consented public views |
| Privacy | `/api/v1/privacy/object-deletions/retry` |
| Voice | `/api/v1/voice/*`—currently returns a provider-not-configured result |

The generated OpenAPI specification is the source of truth for request and response schemas. See
[`mobile/docs/API_COVERAGE.md`](mobile/docs/API_COVERAGE.md) for the client-to-backend contract.

## Data, safety, and privacy

- Every farmer-owned record is authorized through the Cognito subject; cross-owner identifiers do
  not disclose resource existence.
- Chat sends are atomic and idempotent. Bedrock text is released only after schema validation and
  a second structured safety review.
- Diagnosis accepts one or more images and does not require a crop name. Supplied crop context may
  narrow candidates but never overrides image evidence.
- Cloudinary assets use authenticated delivery, owner-prefixed opaque public IDs, short-lived
  signed downloads, and retryable deletion.
- Cognito tokens are stored in platform secure storage. Backend/provider credentials are never
  compiled into the mobile application.
- Exact chemical ingredient, dosage, mixing, frequency, and application instructions remain
  blocked until an approved authoritative source is integrated.

## Database and migrations

Alembic is the only schema authority. For Supabase, use the shared **Session Pooler** on port
`5432`, percent-encode reserved password characters, and require TLS:

```text
postgresql://postgres.PROJECT_REF:ENCODED_PASSWORD@POOLER:5432/postgres?sslmode=require
```

Apply and inspect migrations from the backend directory:

```bash
uv run alembic upgrade head
uv run alembic current
```

Do not expose application tables through Supabase's anonymous key. The FastAPI API is the current
authorization boundary; direct Data API access requires separately designed and tested RLS
policies.

## Verification

### Backend

```bash
cd backend
uv sync --group dev
uv run ruff check app tests scripts
uv run mypy app tests scripts
uv run pytest
uv run alembic upgrade head --sql
```

Live provider checks are opt-in because they incur network requests and possible usage charges:

```bash
uv run python -m scripts.provider_smoke
uv run python -m scripts.llm_response_eval
```

### Mobile

```bash
cd mobile
flutter analyze
flutter test
flutter build apk --release --split-per-abi \
  --dart-define-from-file=config/dev.local.json
```

A signed iOS archive must be produced on macOS with Xcode and an authorized signing team.

## Deployment

The supported production topology is Supabase PostgreSQL plus a Docker web service on Render.
Follow [`backend/docs/DEPLOYMENT.md`](backend/docs/DEPLOYMENT.md) for provider prerequisites,
migration sequencing, acceptance checks, and rollback guidance.

### Paid Render / Blueprint

The root [`render.yaml`](render.yaml) defines a Singapore service, Docker build, Alembic pre-deploy
step, `/health/ready` health check, graceful shutdown window, and required secret inputs. Review
all provider identifiers and supply every `sync: false` value before deploying.

### Render Free for evaluation

Free Render web services do not support pre-deploy commands and sleep after periods of inactivity.
Run `uv run alembic upgrade head` against Supabase before deployment, create a Docker web service
with `backend` as its root directory, leave the Docker command empty, and configure
`/health/ready` as its health-check path. Free compute is appropriate for evaluation, not a
production availability target.

## Current limitations

- **Leaf classification:** disabled until an evaluated checkpoint, immutable class manifest, and
  serving contract are supplied. Case creation and image history work; classification returns
  `LEAF_MODEL_NOT_CONFIGURED`.
- **Voice:** transcription and synthesis return `VOICE_PROVIDER_NOT_CONFIGURED` until an approved
  provider is integrated.
- **Treatment specificity:** exact chemical recommendations remain unavailable without an approved
  local authoritative source.
- **Localization review:** catalogs intentionally fall back to English where reviewed agricultural
  translations are missing; native-speaker review is required before a public launch.
- **Map tiles:** production mobile configuration must use an approved tile provider rather than the
  public OpenStreetMap tile endpoint.

## Additional documentation

- [Backend guide](backend/README.md)
- [Deployment runbook](backend/docs/DEPLOYMENT.md)
- [Endpoint verification report](backend/docs/ENDPOINT_TEST_REPORT.md)
- [Mobile guide](mobile/README.md)
- [Mobile API coverage](mobile/docs/API_COVERAGE.md)
- [Frontend audit](mobile/docs/FRONTEND_AUDIT.md)

## Contributing

Read [`AGENTS.md`](AGENTS.md) before changing the repository. Contributions must use a focused
`codex/` branch, keep secrets and generated runtime files out of Git, pass the relevant checks,
and open a pull request into `main`. Pull-request descriptions must state what changed, how it was
verified, and any known limitation or deferred work.

## License

This repository does not currently include an open-source license. Contact the repository owner
before redistributing or reusing the project outside its intended collaboration context.
