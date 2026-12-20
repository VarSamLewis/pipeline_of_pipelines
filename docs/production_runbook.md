# Production Runbook

## Local Validation

Run these commands before opening a pull request or building a deployment
image:

```bash
uv sync --extra dev
docker compose up -d postgres
uv run ruff check backend/src tests scripts
uv run mypy backend/src
uv run pytest
git diff --check
docker build --tag pipeline-of-pipelines:test .
terraform -chdir=infra init -backend=false
terraform -chdir=infra fmt -check -recursive
terraform -chdir=infra validate
```

The API integration tests are skipped if PostgreSQL is unavailable. Start the
Compose database first to run all tests. The test suite uses mocked LLM calls,
so it does not require an OpenAI key.

## Before Deploying

1. Create a dedicated GCP project and use an encrypted, access-restricted
   remote Terraform state backend.
2. Set `project_id`, `region`, `container_image`, Clerk values, and
   `bootstrap_admin_emails` in `infra/terraform.tfvars`.
3. Provide `TF_VAR_postgres_password`, `TF_VAR_session_secret_key`,
   `TF_VAR_byok_encryption_key` and `TF_VAR_clerk_secret_key` through the CI
   secret store. Do not put those values in `terraform.tfvars` or source control.
4. Create a Clerk JWT template named by `CLERK_JWT_TEMPLATE`. It must include
   a verified `email` claim and use `CLERK_AUDIENCE`.
5. Configure the Clerk hosted sign-in return URL as
   `https://<service-host>/auth/callback` after the Cloud Run URL is known.
6. Complete the GitHub OIDC bootstrap in `infra/README.md`, then configure
   protected `development` and `production` GitHub Environments. Production
   deployments require GitHub Environment reviewer approval.

## Deploy

1. Bootstrap Artifact Registry and Cloud Build writer access as described in
   `infra/README.md`.
2. Build and push an immutable image with `cloudbuild.yaml` using a Git SHA
   tag. Set that immutable URI in `container_image`.
3. Run `terraform plan` and review all infrastructure and IAM changes.
4. Run `terraform apply`.
5. Confirm `GET /health` returns `{"status":"ok"}` from Cloud Run.
6. Thereafter, merge to `develop` for development deployment or `main` for a
   production deployment through the GitHub Actions OIDC workflows.

## Bootstrap Access

1. Sign in to Clerk using an email in `bootstrap_admin_emails`.
2. The verified Clerk identity is provisioned as a platform admin without an
   invitation.
3. Create an organization, save its API key in Settings, and use Settings to
   invite each reviewer. Clerk sends the account email invitation.
4. Remove bootstrap emails from Terraform after durable administrators have
   been provisioned if the initial bootstrap access is no longer required.

## Required Controls

- Set `APP_ENVIRONMENT=production`; startup rejects missing session and Clerk
  secrets, insecure cookies, auth bypass, and an empty bootstrap-admin allowlist.
- Keep `AUTH_BYPASS_LOCAL=false` and `SESSION_COOKIE_SECURE=true`.
- Verify the Cloud Run service account has only the Terraform-assigned GCS,
  Cloud SQL, Secret Manager, logging, monitoring, and Vertex permissions.
- Client memberships limit tenant data access; audit-log access is admin-only.
- Organizations save their own provider key through Settings. The platform only
  stores `BYOK_ENCRYPTION_KEY` in Secret Manager, which encrypts organization
  keys held in PostgreSQL. API clients can use request-scoped BYOK by supplying
  both `X-OpenAI-Api-Key` and `X-OpenAI-Base-Url`.

## Verification

1. Confirm Clerk login returns to `/auth/callback` and `/auth/me` returns the
   expected user.
2. Confirm an uninvited, non-bootstrap Clerk identity receives `403`.
3. Confirm an invited operator can access only their assigned client.
4. Upload a small source file, generate a mapping, execute it, and verify the
   generated artifacts appear in the GCS bucket.
5. Confirm Cloud Logging receives application logs and Cloud Monitoring emits
   Cloud Run metrics.

## GCP Smoke Test

After `terraform apply`, replace `<service-url>` with the `cloud_run_url`
output and run:

```bash
curl --fail --show-error https://<service-url>/health
```

Expected response:

```json
{"status":"ok"}
```

Then complete this browser smoke test:

1. Navigate to `https://<service-url>/login` with a bootstrap admin Clerk
   identity and confirm the redirect to Clerk.
2. Confirm the return to `/auth/callback` reaches the upload page.
3. Request `https://<service-url>/auth/me` in the signed-in browser session
   and confirm the expected admin email and role.
4. Create a client, invite a non-admin operator, and confirm that operator
   receives `403` for another client's mapping-spec or raw-file URL.
5. Upload a small CSV and target schema, propose a mapping, approve it, run it,
   and confirm its `pipeline.py`, `mapping.json`, and `results.csv` objects are
   present under `output-folders/<spec-id>/` in GCS.

## Diagnosing failed pipeline attempts

Execution errors identify the failed stage rather than assuming the model is too
weak or the output is invalid. HTML confirmation and JSON execution endpoints
return real failure statuses; HTMX still displays the server's error fragment.

| Status | Meaning |
| --- | --- |
| 422 | Invalid generated script or failed output checks |
| 409 | Conflicting or superseded candidate state |
| 502 | Model-provider call or response decoding failed |
| 503 | Missing/unavailable worker or artifact-storage failure |
| 504 | Model-provider timeout |
| 500 | Unexpected application or candidate-recording failure |

Search Cloud Logging using the mapping reference shown in the error:

```bash
gcloud logging read \
  'resource.type="cloud_run_revision" AND jsonPayload.message="pipeline_candidate_failed" AND jsonPayload.mapping_spec_id="<mapping-id>"' \
  --project=<project-id> --freshness=1h --limit=20 --format=json
```

### OpenCode worker (default)

The existing worker runs OpenCode with provider access. `agent_execution` errors
refer to the harness run; candidate artifacts retain its events, usage and report.
The application does not rerun scripts or apply automatic business/schema checks.
Completed artifacts are presented with result review `pending`; a person inspects
the code, CSVs and agent report and accepts or rejects them. See
[OpenCode worker and human review](agent-runner.md) for deployment settings.

### Legacy backend diagnostics

The remaining notes describe the explicitly selected legacy runtime, not the
default OpenCode worker.

Each attempt logs its candidate ID, attempt number, stage, error type, credential-redacted
diagnostic, intended HTTP status and whether worker dispatch was reached. A
`model_generation`, `script_validation` or `script_storage` failure happens
before any generated script reaches the worker. Provider/storage configuration
errors should be investigated before changing models.

Bounded script drafts are retained in candidate storage before Python syntax
validation, including rejected drafts. Syntax failures log the line/column and
reason, without logging code. The next model attempt receives that location and
a short, credential-redacted excerpt of its own previous code.

The main app uses Python compilation solely as a syntax check: generated scripts
are never executed or imported there. There are no Ruff/mypy/ty execution gates.
The isolated worker makes no model calls and receives no provider credentials.
It returns an exception type/message, script line, execution phase and exit code;
the main app forwards the complete worker error and traceback to its repair call,
with credentials redacted. There is no message allowlist or token-saving truncation.
Worker stderr remains bounded by the existing process file-size resource limit.
Multi-line exception messages, missing/available columns and filenames are retained.
Errors may include source values rendered by libraries; those values can consequently
appear in model requests, exception-message logs and authorized error responses.
API-side output checks use trusted `not_null`, `unique` and `positive` operations;
custom Python test strings fail validation instead of being evaluated.

For `FileNotFoundError`, inspect `worker_error.frames` and the retained draft's
caller lines, not just the deepest helper line. Each candidate mapping includes
`runtime_source_manifest` derived from the actual snapshot keys, with runtime
filename, original filename, raw-file ID and file type. It is supplied to every
generation/repair call, the worker's `mapping.json` and the published mapping.
Input paths must join `--source-folder` with `runtime_filename`; uploading a
workbook does not create CSV copies. Missing-file repair feedback includes the
actual worker error and filename, rather than replacing it with generic guidance.

The limit is three **generation attempts**, not three worker executions. Syntax
failures consume no worker execution. Repeating an identical script and identical
failure stops repair early; `stop_reason: duplicate_failure` and `duplicate_of`
identify the repeated attempt. Subsequent requests cannot restart that stopped
mapping version. A changed script or different failure can still use the remaining
budget. Script hashes and failure fingerprints support this comparison.

`pipeline_worker_unavailable` records transport errors without consuming the
attempt budget. `pipeline_request_failed` links UI failures to the request ID;
request-audit logs now contain the actual non-200 status.

Logs redact credentials but preserve actual exception messages. Authorized
reviewers can inspect the retained complete worker error/traceback using
`GET /mapping-specs/<mapping-id>/candidates`. Older attempts have no stage
metadata: do not guess their failure stage. Once a mapping's three attempts are
exhausted, create a new mapping version to generate fresh diagnostics; deploying
this change does not reset the budget or retroactively log previous exceptions.

## Rollback

1. Set `container_image` to the preceding immutable Artifact Registry tag.
2. Run `terraform apply` and verify `/health` plus Clerk login.
3. Do not delete the Cloud SQL instance, GCS bucket, or Secret Manager secrets
   as part of an application rollback.

The application creates its schema directly at startup. This deployment model
assumes a fresh database, per the rebuild decision; do not apply it to a
database that must preserve an older schema.
