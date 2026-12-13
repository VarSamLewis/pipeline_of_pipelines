# GCP Deployment

This Terraform stack deploys the API to Cloud Run with a private-IP Cloud SQL
PostgreSQL database, Cloud Storage for pipeline artifacts, Artifact Registry,
Secret Manager, and a least-privilege Cloud Run service account.

## GitHub Actions OIDC Bootstrap

The deployment workflows authenticate with GitHub OIDC; they do not store a GCP
service-account key. This requires one administrator-performed bootstrap per
environment before the workflows can deploy.

1. Set `terraform_state_bucket_name` in the environment tfvars. Terraform
   creates this versioned bucket in the same GCP project as the application.
2. Edit `environments/dev.tfvars` and `environments/prod.tfvars` with each
   environment's GCP project, artifact bucket name, Secret Manager secret IDs,
   GitHub repository, Clerk configuration, and admin email. These tracked files
   are deliberately non-secret.
3. Edit `environments/dev.backend.hcl` and
   `environments/prod.backend.hcl` with their corresponding Terraform state
   bucket names. Terraform backends must use separate files because Terraform
   initializes the backend before it reads tfvars.
4. Bootstrap each state bucket once with local state, then migrate state:

   Export the required `TF_VAR_postgres_password`, `TF_VAR_session_secret_key`,
   `TF_VAR_byok_encryption_key`, and `TF_VAR_clerk_secret_key` values first.

   ```bash
   terraform -chdir=infra init -backend=false
   terraform -chdir=infra apply -var-file=environments/dev.tfvars \
     -target=google_storage_bucket.terraform_state
   terraform -chdir=infra init -migrate-state \
     -backend-config=environments/dev.backend.hcl
   ```

   Repeat with the production configuration. After migration, normal Terraform
   commands and GitHub Actions use the managed GCS backend.
5. Run the initial full `terraform plan` and `terraform apply` with a
   privileged administrator identity. This creates the Workload Identity Pool,
   OIDC provider, and GitHub deployer service account.
6. Record the `github_workload_identity_provider` and
   `github_deployer_service_account` Terraform outputs.
7. Create GitHub Environments named `development` and `production`. Require
   reviewers for `production` in GitHub Environment protection rules.
8. Configure each environment with these GitHub Variables:

   ```text
   ARTIFACT_REPOSITORY
   BOOTSTRAP_ADMIN_EMAILS       # Terraform list syntax, e.g. ["admin@example.com"]
   GCP_DEPLOYER_SERVICE_ACCOUNT
   GCP_PROJECT_ID
   GCP_REGION
   GCP_WORKLOAD_IDENTITY_PROVIDER
   ```

9. Configure each environment with these GitHub Secrets:

   ```text
   BYOK_ENCRYPTION_KEY
   CLERK_SECRET_KEY
   POSTGRES_PASSWORD
   SESSION_SECRET_KEY
   ```

`develop` triggers `deploy-dev.yml` and deploys the `dev` stack. `main`
triggers `deploy-prod.yml`; GitHub Environment approval gates production before
any cloud command runs.

The workflows use `environments/dev.tfvars` and `environments/prod.tfvars`,
with their matching backend files. The immutable container image is the only
value overridden by the workflow.

## Stage-specific model configuration

Set `mapping_model`, `pipeline_model`, `pipeline_repair_model` and `embedding_model`
in the environment tfvars. These become API environment variables only; the
candidate worker receives neither provider credentials nor model configuration.
An empty repair model reuses the generation model. Pipeline generation/repair
default to `gpt-6.2-sol`, while mapping proposals remain on `gpt-4o-mini` and embeddings
remain on `text-embedding-3-small`. Development pins the code-stage choices
explicitly in `environments/dev.tfvars`.

Model IDs must be supported by the organization-configured OpenAI-compatible
provider and the chat-completions request with JSON response format. GPT-5/6
requests use medium reasoning effort without temperature; other model IDs retain
the existing temperature parameter. `pipeline_model_timeout_seconds` defaults to
90 and accepts integers from 1–120. The API request timeout is 600 seconds and
candidate leases last 900 seconds, leaving room for reasoning, retries and worker
calls. Worker execution limits remain unchanged.
Review model pricing/access before rollout. No live provider access is verified
by Terraform, and no embedding re-index is performed automatically.

## Candidate worker network permissions

The candidate worker runs model-authored transformation code in a
separate Cloud Run service. It uses Direct VPC egress and a targeted firewall
rule which denies all outbound traffic. The denial prevents a candidate script
from sending source data to arbitrary network endpoints; the worker has no app
secrets, Cloud SQL mount, or project IAM roles.

Terraform creates these resources even while `candidate_worker_enabled =
false`; that flag controls whether the API receives `CANDIDATE_WORKER_URL`.
Script-only pipeline execution requires this URL: there is no API-process
execution fallback. Development explicitly enables the flag in
`environments/dev.tfvars`. Production retains the disabled default until its
isolation controls are verified and an operator explicitly enables it. The
deployment smoke check rejects an API whose `/capabilities` response reports
`candidate_review: false`, even if `/health` succeeds.

Before using real client data, verify the deployed worker has:

- The dedicated candidate service account, with no project IAM roles.
- No application secrets or Cloud SQL mounts.
- Direct VPC egress set to `ALL_TRAFFIC`, the candidate network tag and the
  matching deny-all outbound firewall rule; test blocked outbound access using
  synthetic data in the non-production deployment.
- Authenticated invocation only, with the API service account allowed to invoke.
- One request per instance and container termination after execution; test
  response delivery and a subsequent request against synthetic inputs.

The smoke check verifies API wiring and rejection of anonymous worker requests;
it does not prove outbound isolation or one-shot container behavior. Those live
checks must still be completed before real data is processed. The worker has
`min_instance_count = 0`, so it has no idle Cloud Run instance cost.

Creating and maintaining the targeted denial rule requires these Compute API
permissions for the identity that runs Terraform:

```text
compute.firewalls.create
compute.firewalls.delete
compute.firewalls.get
compute.firewalls.list
compute.firewalls.update
compute.networks.get
```

The Terraform-managed GitHub deployer is currently assigned the broader
`roles/compute.networkAdmin` role, which includes the required firewall
permissions. A `403 Required 'compute.firewalls.create' permission` therefore
usually means that the workflow is authenticating as a *different* service
account than the one configured by Terraform, or that its IAM change has not
yet propagated. Check that the GitHub Environment variable
`GCP_DEPLOYER_SERVICE_ACCOUNT` exactly equals the
`github_deployer_service_account` Terraform output for that environment.

For an externally managed least-privilege role, an administrator can create a
custom role and bind it to the actual deployment service account:

```bash
gcloud iam roles create candidateFirewallDeployer \
  --project=<project-id> \
  --title="Candidate firewall deployer" \
  --description="Manages the isolated candidate worker firewall rule" \
  --permissions=compute.firewalls.create,compute.firewalls.delete,compute.firewalls.get,compute.firewalls.list,compute.firewalls.update,compute.networks.get \
  --stage=GA

gcloud projects add-iam-policy-binding <project-id> \
  --member="serviceAccount:<actual-deployer-service-account>" \
  --role="projects/<project-id>/roles/candidateFirewallDeployer"
```

Do not grant these permissions to the candidate worker service account. It is
intentionally unprivileged. Also, because this Terraform stack currently grants
`roles/compute.networkAdmin` to its GitHub deployer, replacing that broad grant
with the custom role requires a corresponding Terraform change; otherwise a
later apply can restore the broad role.

To test the deployer's effective permissions locally, an administrator must
also grant the operator `roles/iam.serviceAccountTokenCreator` **on that one
deployer service account**. This is a diagnostic permission, distinct from the
firewall permission, and may be removed after testing. A failure to impersonate
the deployer only means the local operator lacks token-creation access; it does
not indicate that the deployer lacks firewall access.

## Cloud SQL Stop/Start Schedule

`db_stop_schedule` and `db_start_schedule` accept Cloud Scheduler cron
expressions in UTC. The dev environment stops its database at 00:00 and starts
it at 07:00, pausing compute billing for the off window. Stopping preserves all
data, backups, and settings; storage and backup charges continue. Keep the
instance's backup window (`start_time` on the backup configuration) inside the
on-hours because automated backups only run while the instance is up. Omit both
variables to leave the instance always on. `db_tier` selects the machine tier;
the default `db-custom-1-3840` is a dedicated-core machine, while shared-core
tiers such as `db-g1-small` cost roughly half and suit development workloads
(their 50-connection cap bounds Cloud Run instance count and pool overflow).

## Manual Deploy

1. Authenticate Terraform to the target GCP project and ensure the deploying
   principal can enable APIs, administer Cloud SQL and Secret Manager, create
   IAM bindings, and deploy Cloud Run.
2. Bootstrap the Artifact Registry repository with:
   `terraform apply -target=google_artifact_registry_repository.app -target=google_artifact_registry_repository_iam_member.cloud_build`.
3. Build and publish an immutable image with Cloud Build:
   `gcloud builds submit --config cloudbuild.yaml --substitutions=_REGION=<region>,_REPOSITORY=<repository>,_IMAGE_TAG=<git-sha>`.
   Set `container_image` to the resulting Artifact Registry URI.
4. Copy `terraform.tfvars.example` to `terraform.tfvars` and set non-secret
   values. Supply secret inputs as `TF_VAR_postgres_password`,
   `TF_VAR_session_secret_key`, `TF_VAR_byok_encryption_key`,
   `TF_VAR_clerk_secret_key` through a secure CI secret store.
5. Run `terraform init`, `terraform plan`, then `terraform apply` from this
   directory.
6. Configure Clerk to return from hosted sign-in to
   `<cloud_run_url>/auth/callback`. Create the configured JWT template with a
   verified `email` claim and the configured audience before authenticating
   users.

Terraform necessarily tracks the secret versions it creates. Use a protected,
encrypted remote Terraform state backend with restricted access. For production,
prefer creating secret versions through a separate approved secret-delivery
process and remove the version resources from Terraform.

See `../docs/production_runbook.md` for the Clerk bootstrap and production
verification procedure.
