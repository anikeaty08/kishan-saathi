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
- `.github/workflows/deploy-aws.yml` swaps only the image in the live task definition.

Train a checkpoint with `training/train_leaf_classifier.py` (official PlantWild v1
split; the run deployed on 2026-10-11 scored 76.1% top-1 / 96.0% top-5 / 0.728
macro-F1 on the held-out test split) and upload `leaf_classifier.onnx`,
`labels.json` and `metrics.json` to the S3 prefix. PlantWild is CC-BY-NC-ND-4.0:
check the licence before commercial use.

## Fresh pilot deployment

The [pilot stack](../../infra/aws/ecs-pilot.cfn.yaml) creates isolated resources
in `ap-southeast-2`. It starts ECS at zero tasks until the first image is built.
The pilot workflow deploys only from the dedicated pilot branch and verifies
the target account before updating ECS. See [pilot bootstrap and operations](../../infra/aws/README.md).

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

What this runbook cannot do for you — these are account-level setup steps in the ElevenLabs dashboard:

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
