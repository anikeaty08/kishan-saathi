# AWS Deployment Runbook

## Current production setup (ECS) — read this first

App Runner is **denied** by the AWS organization's service control policy for account
`406169239164`, so production runs on ECS Fargate in `ap-southeast-2`:

- Cluster `kishan-saathi-cluster`, task family `kishan-saathi-task`, container
  `kishan-saathi-app`, private RDS `kishan-saathi-db`, bucket `kishan-saathi-storage`.
- ALB `kishan-saathi-api` accepts only CloudFront (managed prefix list plus an
  `X-Origin-Verify` header whose value lives in `kishan/cloudfront-origin-verify`).
- Public HTTPS URL: CloudFront distribution `E31BO88823LWTF`
  (`https://d2t5fm7pfujqgb.cloudfront.net`). Build the mobile app with this
  `API_BASE_URL`.
- The `kishan/*` secrets are Secrets Manager key/value secrets, so every task-definition
  secret must name its JSON key: `<secret-arn>:kishan/<name>::`. Without the key the
  app receives the JSON object, and settings now refuse to start (`*_IS_A_JSON_OBJECT`).
- `RUN_MIGRATIONS_ON_START=1`; the container migrates RDS on boot.
- Trained leaf model: set `LEAF_INFERENCE_BACKEND=local_onnx`,
  `PROGRESSION_BACKEND=local_onnx`, `LEAF_MODEL_DIR=/app/models/leaf` and
  `LEAF_MODEL_S3_URI=s3://kishan-saathi-storage/models/leaf/<run>`; the container
  downloads the checkpoint at start. Use `bedrock_claude` / `claude` to go back to
  Claude vision.
- The manually dispatched `.github/workflows/deploy-aws.yml` workflow swaps only the image
  in the live task definition. Merges to `main` leave this account untouched.

Train a checkpoint with `training/train_leaf_classifier.py` (official PlantWild v1
split; the run deployed on 2026-10-11 scored 76.1% top-1 / 96.0% top-5 / 0.728
macro-F1 on the held-out test split) and upload `leaf_classifier.onnx`,
`labels.json` and `metrics.json` to the S3 prefix. PlantWild is CC-BY-NC-ND-4.0:
check the licence before commercial use.

The sections below describe the original App Runner stack and remain for reference.

The backend runs as one Docker container on AWS App Runner, pulling the image from
Amazon ECR. A push to `main` builds and pushes the image, runs the database migration
(from the container itself on start for the default private-RDS setup, or from this
workflow for an external database), then updates the App Runner service — the AWS
equivalent of the old Render Blueprint's auto-deploy. This runbook is ordered so
secrets never enter Git and a failed dependency cannot produce a deceptively healthy
deployment.

## 1. Rotate any credential that was ever pasted into chat or committed

Any key that has been shared outside AWS Secrets Manager (Anthropic, Bedrock, Mem0,
ElevenLabs, Tavily, OpenWeather) must be rotated before production use. Use only the
replacement values below.

## 2. Complete provider prerequisites

1. **Cognito.** Locate the app client for pool `ap-northeast-1_2tJtNxZbb`. Enable
   `ALLOW_USER_AUTH` (choice-based sign-in; the pool must allow `PASSWORD` as a first
   factor) and refresh-token auth, and record the app client ID. Do not
   create a client secret for a mobile public client.
2. **Claude.** Either works; the backend prefers whichever is configured
   (`ANTHROPIC_API_KEY` wins over Bedrock when both are set):
   - **Direct Anthropic API** (simplest). Create a key at
     [console.anthropic.com](https://console.anthropic.com), store it as
     `ANTHROPIC_API_KEY`. No AWS account relationship to worry about.
   - **Amazon Bedrock.** Request access to `global.anthropic.claude-sonnet-4-6` in
     `ap-southeast-2`. Two auth modes are supported (`BedrockAuthMode` parameter in the
     CloudFormation stack, step 5): `iam` signs every request with the App Runner
     instance role's own SigV4 credentials, with no stored key at all — but this only
     works when Bedrock access lives in the **same** AWS account as the hosting
     account. If Bedrock tokens are billed on a **different** AWS account than the
     one hosting this service, use `api_key` (the default): create a Bedrock API key
     in the Bedrock account and store it as a Secrets Manager secret in the hosting
     account.
3. **ElevenLabs.** Create an API key and choose or clone a voice; record both the
   secret key (starts `sk_`, not the key *ID*) and the voice ID. This alone is
   enough for in-app voice (record → transcribe → reply → speak).

   For two-way **phone calls** (Saathi calling a farmer; see step 7a), additionally:
   - Create a Conversational AI agent in the ElevenLabs dashboard and a phone number
     for it (SIP trunk or Twilio); record the agent id and agent-phone-number id.
   - Under the agent's LLM settings, choose **Custom LLM**, set the server URL to
     `https://<your-app-runner-url>/webhooks/elevenlabs/custom-llm`, and set the "API
     key" field to a random shared secret you generate (`openssl rand -hex 32`) — this
     becomes `ELEVENLABS_INBOUND_SHARED_SECRET` below; ElevenLabs sends it back as
     `Authorization: Bearer <secret>` on every turn, which the backend verifies before
     routing the turn through the real Saathi Agent.
   - Enable post-call webhooks (workspace settings → webhooks) pointed at
     `https://<your-app-runner-url>/webhooks/elevenlabs/post-call`, and record the
     signing secret it gives you as `ELEVENLABS_WEBHOOK_SECRET`.
4. **Tavily.** Create an API key for the `web_search` agent tool.
5. **OpenWeather.** Create or rotate an API key.
6. **Mem0.** Record the platform API key.

## 3. Database: Amazon RDS for PostgreSQL

Default (`DatabaseMode=rds` in step 5): the CloudFormation stack provisions a private
RDS PostgreSQL instance itself, with no public endpoint. You only need to supply a VPC
and subnets to put it in — your account's **default VPC** works fine:

```bash
aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text
aws ec2 describe-subnets --filters Name=vpc-id,Values=<vpc-id-from-above> \
  --query 'Subnets[*].SubnetId' --output text
```

Pick at least two subnet IDs from different Availability Zones. RDS manages its own
master password in Secrets Manager (`ManageMasterUserPassword: true`) — nothing to
generate or store by hand, and the stack's `SecretsManagerRead` policy already grants
the service access to it. The container runs its own migrations on start
(`RUN_MIGRATIONS_ON_START=1`), since this private subnet is not reachable from GitHub
Actions.

Alternative (`DatabaseMode=external`): point at any already-running Postgres (e.g.
Supabase's shared session pooler, port `5432`, `sslmode=require`) with a plain
`DATABASE_URL` secret instead — unchanged from the original design:

```bash
cd backend
DATABASE_URL='postgresql://postgres.PROJECT_REF:ENCODED_PASSWORD@POOLER:5432/postgres?sslmode=require' \
  uv run alembic upgrade head --sql > /tmp/kishan-saathi-schema.sql
```

Either way, never grant a client-facing credential or anon key direct table access; the
FastAPI backend is the ownership and authorization boundary.

## 4. Create the AWS resources Secrets Manager will reference

In AWS Secrets Manager (in the account hosting this service), create one plaintext
secret per value and record its ARN: `COGNITO_APP_CLIENT_ID`,
`AUTH_RATE_LIMIT_HMAC_KEY` (32+ random characters — generate with
`openssl rand -base64 32`), `OPENWEATHER_API_KEY`, `MEM0_API_KEY`, `TAVILY_API_KEY`,
`ELEVENLABS_API_KEY`, `ELEVENLABS_VOICE_ID`, and:

- `ANTHROPIC_API_KEY`, only if using direct Anthropic — leave the parameter blank in
  the console otherwise and the stack omits it entirely, nothing to fake;
- `BEDROCK_API_KEY`, only when actually using Bedrock (`BedrockAuthMode=api_key` and
  `AnthropicApiKeySecretArn` left blank), created from a Bedrock API key generated in
  whichever account bills for Bedrock — leave the parameter blank otherwise, same as
  above, no placeholder needed;
- `ELEVENLABS_WEBHOOK_SECRET` and `ELEVENLABS_INBOUND_SHARED_SECRET`, from step 2's
  phone-calling setup — the stack requires both ARNs regardless, so pass any existing
  secret ARN as a harmless placeholder if you are not enabling calling yet;
- `DATABASE_URL`, only when `DatabaseMode=external` (skip entirely for the default
  `DatabaseMode=rds` — RDS creates its own secret for you).

Create an ECR repository named `kishan-saathi-api` in `ap-southeast-2`.

## 5. Deploy the CloudFormation stack

From a machine with AWS CLI access to the target account:

```bash
aws cloudformation deploy \
  --stack-name kishan-saathi-api \
  --template-file infra/aws/apprunner.cfn.yaml \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    ImageUri=<account>.dkr.ecr.ap-southeast-2.amazonaws.com/kishan-saathi-api:latest \
    DatabaseMode=rds \
    DatabaseVpcId=<vpc-id> \
    DatabaseSubnetIds=<subnet-id-1>,<subnet-id-2> \
    AnthropicApiKeySecretArn=<arn> \
    CognitoAppClientIdSecretArn=<arn> \
    AuthRateLimitHmacKeySecretArn=<arn> \
    OpenWeatherApiKeySecretArn=<arn> \
    Mem0ApiKeySecretArn=<arn> \
    TavilyApiKeySecretArn=<arn> \
    ElevenLabsApiKeySecretArn=<arn> \
    ElevenLabsVoiceIdSecretArn=<arn> \
    ElevenLabsWebhookSecretArn=<arn-or-placeholder> \
    ElevenLabsInboundSharedSecretArn=<arn-or-placeholder> \
    ElevenLabsAgentId=<agent-id-or-blank> \
    ElevenLabsAgentPhoneNumberId=<agent-phone-number-id-or-blank> \
    CorsAllowedOrigins='[]'
```

Using `DatabaseMode=external` instead, replace the three `Database*` parameters above
with `DatabaseMode=external DatabaseUrlSecretArn=<arn>`.

The first run needs a real, already-pushed image at `ImageUri` — push one manually
(`docker build`, `docker push`) before the first `cloudformation deploy`, or run the
`deploy-aws.yml` GitHub Actions workflow once by hand after the stack exists in a
minimal state. RDS provisioning takes several minutes; `cloudformation deploy` waits
for it. Record the stack's `ServiceArn` for the next step.

## 6. Configure the GitHub Actions auto-deploy

In the repository's Actions secrets, set: `AWS_DEPLOY_ROLE_ARN` (an IAM role trusted
for GitHub OIDC federation, scoped to ECR push + `apprunner:UpdateService` +
`apprunner:DescribeService` on this one service) and `APP_RUNNER_SERVICE_ARN` (from
step 5's output). Only set `DATABASE_URL` too if you used `DatabaseMode=external` — it
is used solely to run Alembic from the runner, which cannot reach a private
`DatabaseMode=rds` instance; leave it unset in that case and the workflow skips that
step, since the container migrates itself on start instead.

From then on, every push to `main` touching `backend/` builds the image, updates the
App Runner service, and (in `external` mode only) runs `alembic upgrade head` from the
runner — see `.github/workflows/deploy-aws.yml`.

## 7. Production acceptance test

Create a dedicated test user in Cognito and run actual HTTPS requests against the App
Runner service URL (`aws apprunner describe-service ... --query Service.ServiceUrl`):

1. Sign in and retain the access and refresh tokens outside shell history.
2. `GET /api/v1/me`, then complete the profile.
3. Create a farm, plot, crop, activity, reminder, and activity photo; retrieve each and
   verify a second Cognito user receives `404` for owner-scoped IDs.
4. Call current weather and plot forecast with valid and invalid locations.
5. Create a general chat, send a message, confirm `web_search` and the plot weather
   tools are invoked only when relevant, retrieve persisted messages, send a contextual
   follow-up, and delete the chat.
6. In the database (`psql` against the RDS endpoint, or Supabase's table editor in
   `external` mode), verify the two user messages and two assistant messages belong to
   that farmer and chat, then verify the deleted chat is inaccessible through the API.
7. Upload a multi-image diagnosis case with no plant name and with an optional plant
   name; confirm a Claude-vision assessment returns with a confidence label, and that a
   low-confidence case asks for a retake instead of asserting certainty.
8. Record a short voice note through `/voice/chats/{chat_id}/transcriptions`, confirm
   the transcript, then stream `/voice/chats/{chat_id}/messages/{message_id}/speech` and
   confirm playable MP3 audio starts arriving within roughly a second.
9. Delete uploaded media records and confirm cleanup jobs remove their private S3
   objects.
10. Hit `/health/ready` and confirm every configured dependency reports `up`.
11. If phone calling is enabled (step 2): register the test farmer's `phone_number`,
    `POST /api/v1/voice/calls` to have Saathi call that number, answer it, and confirm
    the agent actually answers questions in real time (not a canned greeting) — then
    check `/health/ready` or the database `voice_call_logs` row for that conversation
    once the call ends, confirming `status=completed` and a transcript summary arrived
    through the post-call webhook.

Record request IDs and HTTP status codes, but never tokens, farmer data, or provider
secrets.

## 8. Rollback

`aws apprunner update-service` with the previous image tag rolls the application back.
Database migrations are forward-only in production; do not run Alembic downgrades
without a reviewed data-preservation plan. If a provider fails, restore its secret or
configuration in Secrets Manager and verify `/health/ready` before resuming traffic.

## Two-way phone calls

Voice in the app (record → transcribe → reply → speak) and two-way telephone calling
are both fully implemented end to end: `POST /api/v1/voice/calls` has Saathi call a
farmer's registered number; every turn of that live conversation is routed through
the same `ChatService` used for text chat via a Custom-LLM webhook
(`/webhooks/elevenlabs/custom-llm`), so replies come from the real Saathi Agent, not a
generic model; `/webhooks/elevenlabs/post-call` records the final transcript summary
and status once the call ends. See `tests/integration/test_voice_calls_integration.py`
for the end-to-end proof (real HTTP request → real agent reply → real persisted chat
message → valid SSE response ElevenLabs can speak) and `tests/unit/test_elevenlabs_calls.py` /
`tests/unit/test_voice_calling_service.py` for the provider- and service-level tests.

What this runbook cannot do for you — these are account-level, one-time setup steps in
the ElevenLabs dashboard, covered in step 2 above:

- Creating the Conversational AI agent and a telephony number for it (SIP trunk or
  Twilio) is a purchase/account action, not something this template provisions.
- **Inbound calls** (a farmer phoning Saathi directly) work once a number is assigned
  to the agent, but a call that never went through `POST /api/v1/voice/calls` has no
  reliable way for the backend to know which farmer is calling — ElevenLabs' Custom-LLM
  request carries no caller-ID field today. Such calls still get a safe, honest reply
  explaining how to link a phone number in the app, rather than guessing whose data to
  show; full inbound personalization needs a caller-ID-to-farmer lookup ElevenLabs does
  not yet expose to a Custom-LLM integration.

## In-app Realtime voice pilot

Deploy the backend with migration 0021. Inject a fresh OpenAI project key as
`REALTIME_VOICE_API_KEY` using the staging service's secret configuration.
Set `REALTIME_VOICE_PILOT_FARMERS` to a JSON array of enrolled farmer UUIDs.
An empty list disables the pilot. The backend needs outbound HTTPS and WebSocket
access to OpenAI, and the phone needs network access to the WebRTC media endpoint.

The pilot streams simple greetings and acknowledgements through Realtime.
Saathi's checked chat pipeline handles farm answers. Its existing ElevenLabs
speech configuration reads approved farm answers aloud. The call stores captions
in the selected chat and releases the microphone on hang-up or backgrounding.

Before enrolling real farmers, install the Android build on a physical phone.
Compare Hindi and Kannada turns with the existing voice flow on mobile data,
using speakerphone. Ask about a plot's forecast, interrupt Saathi, ask about
tomorrow, and reopen the same chat to check the captions. Verify a treatment
question goes through reviewed chat, and test both a lost connection and the
ten-minute call limit. Use a non-private leaf photo to verify the scan separately.
