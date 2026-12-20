# Development deployment configuration. Replace every placeholder before use.
# Secrets belong in the development GitHub Environment, not this file.

project_id                  = "pipelinesdev-512107"
region                      = "europe-west2"
environment                 = "dev"
project_name                = "pipelinesdev"
github_repository           = "VarSamLewis/pipeline_of_pipelines"
artifact_bucket_name        = "pipelinesdev-512107-pipeline-dev-artifacts"
terraform_state_bucket_name = "pipelinesdev-512107-pipeline-dev-tf-state"
serverless_vpc_subnet_cidr  = "10.8.0.0/26"

secret_ids = {
  "database-url"               = "pipeline-dev-database-url"
  "session-secret-key"         = "pipeline-dev-session-secret-key"
  "byok-encryption-key"        = "pipeline-dev-byok-encryption-key"
  "clerk-secret-key"           = "pipeline-dev-clerk-secret-key"
  "google-oauth-client-secret" = "pipeline-dev-google-oauth-client-secret"
}

# GitHub Actions replaces this with the immutable image built for each commit.
container_image = "europe-west2-docker.pkg.dev/pipelinesdev-512107/pipelinesdev-dev/app:placeholder"

clerk_publishable_key     = "pk_test_cG9zc2libGUtdGFwaXItMjU4Ni5jbGVyay5hY2NvdW50cy5kZXYk"
clerk_issuer              = "https://possible-tapir-2586.clerk.accounts.dev"
clerk_audience            = "pipeline-dev-api"
clerk_cli_oauth_client_id = "74oy7ave0BOKjJh4"
clerk_jwks_url            = "https://possible-tapir-2586.clerk.accounts.dev/.well-known/jwks.json"
clerk_sign_in_url         = "https://possible-tapir-2586.accounts.dev/sign-in"
clerk_jwt_template        = "pipeline-beta"
bootstrap_admin_emails    = ["samlewis1999.sl@gmail.com"]

min_instances = 0
max_instances = 3

# Script-only execution requires the isolated worker; never fall back to the API.
candidate_worker_enabled = true

# Keep mapping proposals inexpensive; use OpenCode for code generation and repairs.
mapping_model         = "gpt-4o-mini"
pipeline_model        = "gpt-6.1-sol"
pipeline_repair_model = ""

# Native OpenAI runtime; use "openai-compatible" for a Chat-Completions-only gateway.
agent_provider_runtime = "openai"

# Pause the dev database outside working hours (00:00-07:00 UTC). Stopping
# preserves all data, backups, and settings; only compute billing pauses.
db_stop_schedule  = "0 0 * * *"
db_start_schedule = "0 7 * * *"

# One level down from db-custom-1-3840: shared core, 1.7 GB RAM, ~50-connection
# cap (3 Cloud Run instances x 15 pooled connections). ~$26/mo vs ~$51/mo.
db_tier = "db-g1-small"
