# OpenCode generation and human result review

The application delegates generation, execution, and internal repairs to OpenCode:
**one harness run per application attempt**, not an outer custom repair loop.
Mapping proposals, human result approval, artifacts and publication
remain application-owned. This implements step 3 of the
[runner contract](agent-runner-contract.md).

OpenCode is the default backend; Terraform selects it for the existing worker.
The legacy backend
remains available explicitly during migration, but requires its old worker runtime;
switching the application flag alone is not a deployment rollback. The OpenCode
path never silently falls back. No cloud deployment was performed in these changes.

## Services and trust

1. **Application:** organization authorization and database/storage credentials.
2. **Existing worker service:** `agent_worker:app`, using the shared `Dockerfile` image. Selected
   source snapshots, approved mapping and one organization model credential only.
   Ordinary shell/filesystem access and provider egress; no application secrets,
   database/storage mounts, Docker socket, or other tenants' files.

There is no verification service or automatic rerun. OpenCode runs and tests its
own script. The application retains the Python file and CSV outputs for a human to
inspect and accept or reject through the existing result-review UI.
Missing values, including required fields, do not block output generation or
human review. The agent must not add data-quality acceptance gates or write reports.

OpenCode may send source values to the provider, and can read its injected key.
Use appropriate provider data terms, key scope and account budgets. Diagnostic
logs may contain tenant data and are not public telemetry.

## Build and application configuration

From the repository root:

```bash
docker build -t pipeline-of-pipelines:opencode .
```

The image pins OpenCode 2.1.4, runs as UID 1000, and uses the project's locked
Python dependencies. The API and existing worker use the same image, with different
entrypoints. Record its digest for deployment.
Set `AGENT_IMAGE_DIGEST` on the worker to retain that digest in candidate metadata;
otherwise it is recorded as unknown. Change OpenCode versions only after
interoperability tests.

Application environment (not worker environment):

```dotenv
PIPELINE_GENERATOR=opencode
CANDIDATE_WORKER_URL=https://your-existing-worker.run.app
AGENT_TIMEOUT_SECONDS=240
AGENT_PROVIDER_RUNTIME=openai
PIPELINE_MODEL=gpt-6.1-sol
```

`AGENT_PROVIDER_RUNTIME=openai` selects native OpenAI; choose `openai-compatible`
for a Chat-Completions-only gateway. The global setting must match your
organization endpoints. `PIPELINE_MODEL` is the upstream model ID (bare or with an
`openai/` prefix). `PIPELINE_REPAIR_MODEL` does not apply to this backend.

Configure each organization's endpoint and API key through existing Settings/BYOK.
They are passed per request, not baked into the image or task. The worker writes
fresh V2 configuration explicitly registering the runtime, model and tool support.
The config references `OPENAI_API_KEY` and `OPENAI_BASE_URL`; the actual key stays
in the child environment. No interactive `/connect` or host auth-directory mount
is required. Registration does not guarantee upstream access or interoperability.

Before reserving a candidate, the same worker service makes a short **paid**
model preflight. Failed setup returns HTTP 503 without consuming an attempt.
Preflight releases the worker's request lock without shutting it down, so the
instance remains available for generation. Each preflight has its own temporary
workspace and CLI process; it does not share an OpenCode session with generation.
The adapter retries only connection setup or explicit HTTP 409 rejection while a fresh
instance starts. It does not retry ambiguous dispatched requests or model work.

For local development only, `AUTH_BYPASS_LOCAL=true` permits worker URLs at
`http://127.0.0.1:<port>`. Never expose the workers publicly without authentication.
HTTPS calls use Google identity tokens; enforce service IAM
invoker permissions, not merely an HTTPS listener.

## Updating the existing worker — not applied automatically

- Update the existing service's image and entrypoint to `agent_worker:app`, with no
  project IAM roles, application secrets, database mounts, or host-directory mounts.
  Terraform reuses the existing resource; it does not add a verification service.
  The worker has no VPC attachment: it uses Cloud Run's default internet egress
  for provider calls. The legacy VPC firewall resource is retained but does not
  apply to this unattached worker. Application networking is unchanged. Verify
  provider access after deployment; do not rely on a manual `--clear-network`
  override that Terraform would restore on the next deployment.
- Enforce request concurrency **one** and replace/restart containers after each
  candidate run, not after preflight. Once a candidate run starts, the worker
  refuses reuse and exits after replying. Account for restart/cold-start latency.
- Grant invoker access only to the application service account. Limit egress to
  approved providers where supported; block access to production/internal systems
  and metadata credentials with useful permissions.
- Allocate at least 2 CPUs / 4 GiB RAM and enforce ephemeral-disk and process
  limits where supported. No privileged mode or host access.
- Terraform sets the request timeout to 420s and wraps the worker process in a
  480s `timeout` command, independently of the CLI's 30–300s run deadline. A proxy
  request timeout alone would not terminate a container. Preflight is 45s plus
  startup; the API budget remains 600s and the candidate lease 900s. The outer
  timeout starts at container startup, not request arrival; an idle instance may
  expire earlier during a request and require a fresh attempt.
- Containers share the host kernel. Process-group cleanup and the Python timeout
  are operational controls, not tamper-proof boundaries against a hostile agent
  running as the same user. Use stronger isolation for adversarial workloads.

Review the deployment plan before applying it to the provisioned worker. Finish or
safely expire in-flight work before changing its runtime. No `terraform apply`,
image push or service update is performed by the implementation tests.

## Acceptance and observability

Candidates retain harness status, observed session ID, OpenCode/model identity,
step count, raw reported token/cost records, return code and duration when
available, including successful preflight metadata for reserved attempts. Unknown
cost is not zero. Bounded `events.jsonl` and `runner.log` artifacts are retained
with known provider credentials redacted. No agent-authored report is required
or collected.
Reported cost is not an invoice: a zero may reflect absent catalog prices for a
custom model rather than free inference. Check provider billing independently.

The collector rejects symlinks, unsafe names, oversized files, missing CSV/script
artifacts, and failed/incomplete CLI streams. These are artifact
transport checks, not verification of business correctness. The API does not rerun
the script, compare outputs, or gate results on schema/data-quality tests. Existing
artifact hashes remain for integrity and reproducibility, not semantic approval.

A completed candidate is `ready`, not "passed validation." Its artifacts are
retained as an execution with result review `pending`. The app exposes code and
CSVs. Only a person's accept/reject action changes
the result-review decision; agent assertions do not approve results.

A lost/malformed run response leaves its candidate `running` until the 900-second
lease safely expires, beyond the external worker lifetime. It blocks another run
for that mapping. There is no event replay or session recovery. Confirmed failures
before dispatch release the unused reservation; completed failures are retained
without an outer repair loop.

## General acceptance

Verification is human in the loop. Review the output against the job's approved
mapping, target schema and business requirements. Successful execution is not
approval of result correctness or data quality. Example datasets exercise
the general harness; they do not define production validation rules.
