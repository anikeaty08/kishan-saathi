# Kishan Saathi

An AI farming companion for farmers. A farmer can type a question, snap a photo of a sick leaf, speak in the app, or simply phone Saathi, and every one of those paths reaches the same Saathi Agent. The agent remembers the farmer and each of their crops, checks the weather, runs the leaf-disease models when there is a photo, searches the web when it needs fresh information, and answers in the farmer's own language as text and voice. Saathi can also call the farmer back, for example before heavy rain or when a treatment follow-up is due.

This document is the full system design and build plan.

## Contents

1. [Farmer user flow](#1-farmer-user-flow)
2. [System architecture](#2-system-architecture)
3. [Agent and tool orchestration](#3-agent-and-tool-orchestration)
4. [Crop and leaf vision pipeline](#4-crop-and-leaf-vision-pipeline)
5. [Memory architecture (Mem0)](#5-memory-architecture-mem0)
6. [Voice and two-way calling](#6-voice-and-two-way-calling)
7. [Data model and storage](#7-data-model-and-storage)
8. [Deployment and infrastructure](#8-deployment-and-infrastructure)
9. [End-to-end sequence: leaf diagnosis](#9-end-to-end-sequence-leaf-diagnosis)
10. [Tech stack](#10-tech-stack)
11. [Privacy and security](#11-privacy-and-security)
12. [Build plan](#12-build-plan)

---

## 1. Farmer user flow

![Farmer user flow](docs/diagrams/01-farmer-user-flow.png)

1. The farmer opens Kishan Saathi and signs in through AWS Cognito (first time: sign up).
2. They choose the crop or plot the question is about.
3. They ask in whichever way suits them: type, snap a leaf photo, speak in the app, or call Saathi on the phone.
4. The Saathi Agent works on it using memory, weather, the vision models and web search.
5. The reply comes back in the farmer's language, as text and spoken voice.
6. If the problem is not solved, the farmer asks a follow-up in the same chat, for the same crop.
7. The advice and any diagnosis are saved to that crop's history, and the farmer acts in the field.

Saathi can also start the conversation: an outbound call for a rain alert or a treatment check-in.

---

## 2. System architecture

![System architecture](docs/diagrams/02-system-architecture.png)

- **Clients.** The Flutter app (text, photo, voice). In-app voice, Saathi calling a farmer, and a farmer phoning Saathi are all implemented (see section 6); the one remaining step is an account-level ElevenLabs telephony number, not backend code.
- **Managed identity and voice.** AWS Cognito issues JWTs; ElevenLabs provides speech-to-text and low-latency streaming text-to-speech for the in-app voice turn.
- **Backend (Docker on AWS App Runner).** FastAPI checks each token against Cognito's JWKS, then hands chat, diagnosis and voice turns to the Saathi Agent. The agent works through a tool and data layer that wraps Claude's vision capability for both leaf diagnosis and defect comparison.
- **External APIs.** Claude, for reasoning, language, and vision — called either directly (`ANTHROPIC_API_KEY`) or through Amazon Bedrock's Converse API, authenticated either with AWS IAM (SigV4, no stored key — only when Bedrock access is in the same AWS account as the hosting account) or a Bedrock API key in Secrets Manager (needed whenever Bedrock billing is a separate AWS account from hosting). OpenWeather and Open-Meteo for weather; Nominatim and Open-Meteo geocoding to turn a farmer's location into coordinates; and Tavily web search.
- **Data layer.** Mem0 memory, a private Amazon RDS PostgreSQL instance with schema managed by Alembic (any already-running Postgres, e.g. Supabase, also works), and Amazon S3 for private, encrypted leaf images. All data is scoped per farmer.
- **Background workers.** Memory capture turns saved conversations into Mem0 memories (PostgreSQL → Mem0). Report retention deletes old reports from PostgreSQL. Object cleanup removes orphaned rows from PostgreSQL along with their S3 objects.

---

## 3. Agent and tool orchestration

![Agent and tool orchestration](docs/diagrams/03-agent-tool-orchestration.png)

The Saathi Agent is the orchestrator. Claude's vision and the external APIs are tools it chooses to call; there is no fixed pipeline.

**Inputs.** A text message, a leaf photo (stored privately in S3 and referenced by its object key), or a voice transcript from ElevenLabs. Each is wrapped into a request context: farmer, crop, language, location.

**The loop.**
1. Recall memory from Mem0 (farmer + this crop).
2. Plan with Claude on Bedrock: which tools does this question need?
3. Call those tools, in parallel where possible.
4. Read the results. If there is not enough to answer, plan again.
5. Compose the answer in simple words, in the farmer's language, with a safety check.
6. Save the chat history. The memory capture worker later turns it into Mem0 memories.

**Tools.**

| Tool | Backed by |
|---|---|
| `diagnose_leaf` | Claude on Amazon Bedrock (vision) |
| `compare_defect` | Claude on Amazon Bedrock (vision) |
| `geocode` | Nominatim, Open-Meteo geocoding |
| `live_weather` | OpenWeather, Open-Meteo (now) |
| `forecast` | OpenWeather, Open-Meteo (next 7 days) |
| `web_search` | Tavily |
| `memory` search | Mem0 (written by the memory capture worker) |
| `crop_profile` | PostgreSQL (plot, crop, history) |

A photo question needs Claude's vision; a sowing question needs weather and memory. Claude picks only what the question needs, using tool calling through the Bedrock Converse API.

---

## 4. Crop and leaf vision pipeline

![Crop and leaf vision pipeline](docs/diagrams/04-leaf-ml-pipeline.png)

1. The farmer snaps a leaf; the app sends it to FastAPI, which sanitizes it (strips EXIF, resizes, re-encodes) and stores it privately in Amazon S3. The client never talks to the bucket directly.
2. Diagnosis and progression comparison run on the trained ConvNeXt classifier (`local_onnx`, the
   production setting shown in the diagram) or on a vision model (Claude, or OpenAI when
   `OPENAI_API_KEY` is set), each behind its own typed provider protocol so a trained checkpoint can later replace either with no other code changes:
   - **Leaf diagnosis (`diagnose_leaf`):** ranked crop/disease candidates, constrained to a reviewed label manifest, plus a per-image quality score.
   - **Defect/progression comparison (`compare_defect`):** a non-diagnostic visual-change read (improving/worsening/unchanged/unclear) against earlier photos of the same case, so progress can be tracked.
3. The results are combined into a label, severity and confidence.
4. **Confidence gate.** If confidence is high enough, the diagnosis goes to the Saathi Agent, which adds weather and crop memory to produce treatment advice. If not, Saathi asks for a clearer photo or checks Tavily for similar cases.
5. Every diagnosis is stored in the `diagnoses` table with the image, label, score and model version.

---

## 5. Memory architecture (Mem0)

![Mem0 memory architecture](docs/diagrams/05-mem0-memory.png)

There are two memory scopes:

| Scope | Key | Examples |
|---|---|---|
| Global farmer memory | `user_id` | Prefers Hindi voice replies; farms 2 acres with drip irrigation |
| Crop memory | `user_id` + `crop_id` | Tomato sown mid-June; early blight found in August; copper spray, improving |

- **Write path (memory capture worker).** Each conversation is saved to PostgreSQL first. The memory capture worker then reads it, uses Claude to keep lasting facts and drop chit-chat, and writes each fact to the right scope in Mem0.
- **Read path (before answering).** Both scopes are searched, the top memories are ranked and merged, and they are added to the agent's context.
- **Mem0 vs PostgreSQL.** Mem0 holds short facts the agent recalls by meaning. PostgreSQL holds the full record: chats, diagnoses, crops, plots.

---

## 6. Voice and two-way calling

![Voice and two-way calling](docs/diagrams/06-voice-two-way-calling.png)

ElevenLabs handles speech. The thinking is done by the same Saathi Agent used for text chat.
Both in-app voice (A) and real two-way telephone calls (B) are implemented. (B) still needs
an ElevenLabs Conversational AI agent and a telephony number — an account-level purchase in the
ElevenLabs dashboard, not a backend gap — see `backend/docs/DEPLOYMENT.md` step 2 for that setup.

**A. In-app voice turn.**
1. The farmer records in the app; the clip is sent to `POST /voice/chats/{chat_id}/transcriptions`,
   which ElevenLabs transcribes.
2. The transcript is sent as an ordinary chat message to the same Saathi Agent used for text,
   with the chat's farmer, farm, and crop context already attached.
3. The agent uses its tools and memory, then returns reply text exactly as it would for a typed
   message.
4. The app requests `POST /voice/chats/{chat_id}/messages/{message_id}/speech`, and ElevenLabs
   streams the reply back as audio — playback starts from the first chunk, not after the whole
   clip renders, which is what keeps the turn feeling real-time.
5. The message and its text are already saved as part of the ordinary chat history.

**B. Phone calls — outbound (implemented) and inbound (implemented, with one honest limit).**
1. The farmer taps "call me" in the app (`POST /api/v1/voice/calls`); the backend checks their
   registered number and asks ElevenLabs to place the call.
2. ElevenLabs routes every live turn of that call to the backend's Custom-LLM endpoint
   (`/webhooks/elevenlabs/custom-llm`) instead of its own model — the backend hands that turn to
   the same Saathi Agent as (A), carrying the farmer and chat identity set when the call started,
   and returns the reply as streamed text for ElevenLabs to speak.
3. `/webhooks/elevenlabs/post-call`, HMAC-verified, records the call's outcome and transcript
   summary once it ends.
4. Inbound calls (a farmer phoning Saathi directly) work once a number is assigned to the agent,
   but ElevenLabs' Custom-LLM request carries no caller-ID today, so the backend cannot always
   tell which farmer is calling; such a turn gets a safe, generic reply pointing the caller to the
   app instead of guessing whose data to show.

---

## 7. Data model and storage

![Data model and storage](docs/diagrams/07-data-model.png)

Amazon RDS PostgreSQL schema, managed with Alembic migrations:

| Table | Key columns |
|---|---|
| `users` | `id`, `cognito_sub` (unique), `name`, `phone`, `language`, `village / location` |
| `plots` | `id`, `user_id`, `name`, `lat, lng`, `area_acres` |
| `crops` | `id`, `plot_id`, `crop_type`, `variety`, `sowing_date`, `growth_stage` |
| `leaf_images` | `id`, `crop_id`, `s3_object_key`, `captured_at` |
| `diagnoses` | `id`, `image_id`, `disease`, `confidence`, `model_version`, `advice` |
| `conversations` | `id`, `user_id`, `crop_id` (optional), `channel` (text / voice / call), `started_at` |
| `messages` | `id`, `conversation_id`, `role` (farmer / saathi), `content`, `created_at` |

Relationships: a user has many plots, a plot has many crops, a crop has many leaf images, and an image has many diagnoses. A user has many conversations; a conversation can be about one crop and has many messages.

Around the database:
- **AWS Cognito** owns identity; `users.cognito_sub` links to it.
- **Amazon S3** stores the actual image files, private and server-side encrypted. Postgres keeps
  only the owner-scoped object key; the client never receives a bucket credential or URL.
- **Mem0** stores memories tagged with `user_id` and `crop_id`.

Background workers keep the data tidy:
- **Object cleanup** removes orphaned rows and their S3 objects.
- **Report retention** deletes reports once they pass the retention period.
- **Memory capture** reads saved conversations and writes memories to Mem0.

---

## 8. Deployment and infrastructure

![Deployment and infrastructure](docs/diagrams/08-deployment.png)

- A push to `main` that touches the backend builds the Docker image, pushes it to Amazon ECR, and
  updates the AWS App Runner service — a GitHub Actions workflow
  (`.github/workflows/deploy-aws.yml`), the AWS equivalent of the Render auto-deploy this project
  used before. Database migrations run from the container itself on start (the default, private
  RDS deployment is not reachable from the GitHub runner), or from this workflow when pointed at
  an already-running external Postgres instead.
- The CloudFormation template at `infra/aws/apprunner.cfn.yaml` defines the App Runner service,
  its ECR-pull role, an instance role scoped to exactly Bedrock Converse and the private S3
  prefix, and — by default — a private Amazon RDS PostgreSQL instance reached only through a VPC
  Connector, with its master password managed entirely by RDS in Secrets Manager.
- The service runs one container: uvicorn + FastAPI, the Saathi Agent, and the background workers
  (object cleanup, report retention, memory capture). Leaf diagnosis and defect comparison call
  out to Claude (direct or via Bedrock) rather than loading any model weights into the container.
- Secrets (Cognito app client ID, the database credential, and the provider keys) live in AWS
  Secrets Manager and are injected as environment variables at start; Bedrock IAM access uses the
  instance role's AWS credentials instead of a stored key.
- The Flutter app talks to the service over HTTPS at the App Runner URL.
- Everything else is a managed service: AWS Cognito, ElevenLabs, Claude (direct or Amazon
  Bedrock), OpenWeather, Open-Meteo, Nominatim, Tavily, Mem0, Amazon S3, Amazon RDS PostgreSQL.

---

## 9. End-to-end sequence: leaf diagnosis

![Leaf diagnosis sequence](docs/diagrams/09-leaf-diagnosis-sequence.png)

1. The farmer snaps a leaf and asks a question.
2. The app gets or refreshes its JWT from Cognito.
3. The app sends the photo and question to FastAPI, which verifies the token and sanitizes the
   image before storing it privately in Amazon S3 — the app never talks to the bucket itself.
4. FastAPI runs the Saathi Agent for this farmer, crop and image.
5. The agent recalls farmer and crop facts from Mem0.
6. The agent calls `diagnose_leaf`, which sends the sanitized image to Claude on Bedrock and
   returns ranked crop/disease candidates plus a confidence.
7. The agent asks OpenWeather / Open-Meteo for the forecast (for example, rain in the next 48 hours).
8. Claude writes the advice in the farmer's language, and the agent saves the diagnosis
   and message to PostgreSQL.
9. FastAPI returns the advice as text; the app shows it and, if the farmer taps to listen, streams
   ElevenLabs audio for it.

Afterwards, the memory capture worker reads the saved conversation from PostgreSQL and updates Mem0.

---

## 10. Tech stack

![Tech stack](docs/diagrams/10-tech-stack.png)

| Layer | Technology | Role |
|---|---|---|
| Mobile app | Flutter | Android app for text, photo and voice |
| Sign-in | AWS Cognito | Sign-up, login, JWT tokens |
| Backend API | FastAPI (Python) | REST routes, auth guard, uploads, voice endpoints |
| Agent | Saathi Agent | Plans, calls tools, writes the reply |
| LLM & vision | Claude, direct or via Amazon Bedrock Converse | Reasoning, tool use, replies in the farmer's language, leaf diagnosis, and defect comparison — all vision-capable Claude, no separate model weights |
| Claude auth | `ANTHROPIC_API_KEY` (direct, preferred when set), or Bedrock via AWS IAM (SigV4) or a Bedrock API key | IAM when Bedrock and hosting share an AWS account (no stored key); an API key in Secrets Manager when Bedrock billing is a separate account |
| Voice | ElevenLabs | Speech-to-text and low-latency streaming text-to-speech for in-app voice and two-way phone calls (section 6) |
| Memory | Mem0 | Global farmer memory and per-crop memory |
| Web search | Tavily | Fresh farming information, as one agent tool |
| Weather | OpenWeather, Open-Meteo | Live conditions and forecast |
| Geocoding | Nominatim, Open-Meteo geocoding | Farmer's location to coordinates |
| Database | Amazon RDS PostgreSQL + Alembic | Records and schema migrations |
| Images | Amazon S3 | Private, encrypted leaf photos, read only through the backend |
| Deploy | Docker + AWS App Runner | One container, ECR image, GitHub Actions auto-deploy |

---

## 11. Privacy and security

![Privacy and security](docs/diagrams/11-privacy-security.png)

- **Authentication.** Every API call carries a Cognito JWT, which FastAPI verifies against Cognito's JWKS before doing any work.
- **Claude access.** Calls to Claude carry either a direct Anthropic API key or a Bedrock API key, both read from AWS Secrets Manager, or are SigV4-signed with the App Runner instance role's own AWS credentials (same-account Bedrock) — either way, never in the mobile app.
- **Per-farmer isolation.** Every database row, memory and image is scoped by `user_id`. One farmer's data or memories are never returned for another farmer.
- **Private images.** Leaf photos sit in one non-public, server-side-encrypted S3 bucket. The app never receives a bucket URL or credential; every read and write goes through the backend, which validates the owner prefix first. Postgres stores object keys, not images.
- **Private database.** The default Amazon RDS instance has no public endpoint; App Runner reaches it only through a VPC Connector, and RDS manages its own master password in Secrets Manager.
- **Secrets.** API keys and the database credential live in AWS Secrets Manager and reach the container only as runtime environment variables, never in the app or the repository.
- **Nothing kept forever.** The report retention worker deletes old reports, and the object cleanup worker removes orphaned photos and their rows.
- **Safe advice.** The agent's compose step includes a safety check, and low-confidence diagnoses ask for a better photo instead of guessing.

---

## 12. Build plan

![Build plan](docs/diagrams/12-build-plan.png)

**Phase 1: Foundation — done**
- Flutter app shell with Cognito sign-up and login.
- FastAPI service with the JWT auth guard.
- Amazon RDS PostgreSQL schema with Alembic migrations.
- Docker image; AWS App Runner deploy via CloudFormation, with the container running its own migrations on start.

**Phase 2: Leaf diagnosis — done, on Claude vision**
- Private photo upload from the app, stored in Amazon S3.
- Preprocessing (EXIF strip, resize, re-encode) plus Claude-on-Bedrock vision diagnosis.
- Defect/progression comparison against earlier photos, also on Claude vision.
- Confidence gate and the `diagnosis_images` / `diagnosis_assessments` tables. Both vision calls
  sit behind typed provider protocols so a trained checkpoint can replace either later.

**Phase 3: Saathi Agent — done**
- Agent loop on Claude, called directly or through Amazon Bedrock Converse (AWS IAM/SigV4 or a Bedrock API key, whichever matches whether Bedrock billing shares an account with hosting).
- Tools: OpenWeather and Open-Meteo (live + forecast), Nominatim / Open-Meteo geocoding, Tavily
  web search, crop profile.
- Mem0 global and per-crop memory, written by the memory capture worker.
- Conversations and messages, with replies in the farmer's language.

**Phase 4: Voice and calling — done**
- ElevenLabs speech-to-text and streaming text-to-speech for in-app voice.
- Inbound and outbound phone calls, routed through the same Saathi Agent via a Custom-LLM
  webhook, plus the signed post-call webhook. Needs an ElevenLabs Conversational AI agent and a
  telephony number (account-level setup, not backend work) to go live.

**Phase 5: Hardening — ongoing**
- Privacy review of per-farmer scoping across database, Mem0 and S3.
- Object cleanup and report retention workers.
- Model evaluation, versioning and confidence tuning for the vision calls.
- Monitoring and logging on AWS.
