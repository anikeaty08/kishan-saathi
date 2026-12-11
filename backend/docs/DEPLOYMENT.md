# AWS deployment

Kishan Saathi's pilot runs in account 1052 in `ap-southeast-2`. It uses ECS Fargate,
private PostgreSQL, private S3 storage, Cognito, and a CloudFront HTTPS endpoint.
The [pilot infrastructure runbook](../../infra/aws/README.md) covers bootstrap,
provider secrets, and tester enrollment.

GitHub Actions deploys from the dedicated pilot branch. It verifies the target
AWS account, publishes the image by Git commit, waits for the service to become
healthy, and builds a signed Android APK for that backend.

The backend applies Alembic migrations at task start. The pilot uses OpenAI for
typed chat, vision, voice-note transcription, direct voice, and speech
rendering. It has separate data and sign-in. The pilot test login is stored in
Secrets Manager under `kishan-saathi-pilot/demo-login`.

Before enrolling farmers, check Hindi and Kannada on a real handset. Ask about
the selected plot, interrupt Saathi while it speaks, ask a follow-up, and reopen
the same chat to check the saved captions. Check that the app offers typed chat
if speech generation fails or the call disconnects. Rendered speech is not
checked against the written answer, so confirm important quantities in text.
