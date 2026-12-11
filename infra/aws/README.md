# Kishan Saathi AWS pilot

The ECS pilot in account 902284151052 is separate from production. Its
database, uploads and Cognito users start empty.

## Bootstrap

Use an AWS CLI session in the pilot account. Create or reuse the IAM identity
provider for `https://token.actions.githubusercontent.com` with audience
`sts.amazonaws.com`. Deploy `ecs-pilot.cfn.yaml` as `kishan-saathi-pilot` in
`ap-southeast-2` with the default VPC, public subnets in at least two
Availability Zones, the CloudFront origin-facing managed prefix list, and
the OIDC provider ARN. CloudFormation requires `CAPABILITY_NAMED_IAM`.

The template grants GitHub access to deploy only from
`codex/aws-pilot-1052-build`. The workflow checks the AWS account, tags images
with the Git commit, verifies the ECS task and waits for HTTPS readiness.
It then builds a signed Android APK with that specific backend URL.
The backend build branch must include both the OpenAI transport and the
Realtime voice changes.

## Secrets and pilot enrollment

Populate the `kishan-saathi-pilot/providers` Secrets Manager JSON object
using the AWS console or a secure local script. The expected keys are
`openai`, `mem0`, `tavily`, `openweather`, `elevenlabs`,
`elevenlabs_voice` and `pilot_farmers`. Keep `pilot_farmers` as a
JSON-encoded string containing the enrolled local farmer UUIDs, for example
`"[]"` for no enrollment. The OpenAI project key serves typed chat, vision and
Realtime. The ElevenLabs fields are needed for speech synthesis of reviewed
farm answers and for the older record-and-send voice flow.

ECS reads the secret at task start. After rotating provider keys or changing
enrollment, redeploy the pilot service. RDS manages its own password.
