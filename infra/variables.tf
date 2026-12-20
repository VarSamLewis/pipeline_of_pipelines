variable "project_id" {
  description = "GCP project hosting the application."
  type        = string
}

variable "region" {
  description = "GCP region for regional resources."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment name."
  type        = string
  default     = "dev"
}

variable "project_name" {
  description = "Short, DNS-safe application name."
  type        = string
  default     = "pipeline"
}

variable "artifact_bucket_name" {
  description = "Globally unique Cloud Storage bucket for raw uploads and generated artifacts."
  type        = string
  default     = ""
}

variable "terraform_state_bucket_name" {
  description = "Globally unique Cloud Storage bucket used for this environment's Terraform state."
  type        = string
}

variable "serverless_vpc_subnet_cidr" {
  description = "Unused /26-or-larger subnet reserved for Cloud Run Direct VPC Egress."
  type        = string
}

variable "secret_ids" {
  description = "Secret Manager secret IDs keyed by their application purpose."
  type        = map(string)
  default = {
    "database-url"               = "database-url"
    "session-secret-key"         = "session-secret-key"
    "byok-encryption-key"        = "byok-encryption-key"
    "clerk-secret-key"           = "clerk-secret-key"
    "google-oauth-client-secret" = "google-oauth-client-secret"
  }
}

variable "container_image" {
  description = "Immutable container image URI deployed to Cloud Run."
  type        = string
}

variable "postgres_password" {
  description = "Password for the application Cloud SQL user. Supply outside source control."
  type        = string
  sensitive   = true
}

variable "session_secret_key" {
  description = "Starlette session signing secret. Supply outside source control."
  type        = string
  sensitive   = true
}

variable "byok_encryption_key" {
  description = "Fernet key used to encrypt organization BYOK credentials."
  type        = string
  sensitive   = true
}

variable "clerk_publishable_key" {
  description = "Clerk browser publishable key."
  type        = string
  default     = ""
}

variable "clerk_secret_key" {
  description = "Clerk backend secret key used to send account invitations."
  type        = string
  sensitive   = true
}

variable "google_oauth_client_id" {
  description = "Google OAuth web-client ID for this deployment environment."
  type        = string
  default     = ""
}

variable "google_oauth_client_secret" {
  description = "Google OAuth web-client secret. Supply outside source control."
  type        = string
  sensitive   = true
}

variable "google_oauth_redirect_uri" {
  description = "Exact registered Google OAuth callback URI, ending in /google/callback."
  type        = string
  default     = ""
}

variable "google_picker_api_key" {
  description = "Browser-restricted Google API key used only by Google Picker."
  type        = string
  default     = ""
}

variable "clerk_issuer" {
  description = "Clerk JWT issuer URL."
  type        = string
  default     = ""
}

variable "clerk_audience" {
  description = "Clerk JWT audience configured on the application template."
  type        = string
  default     = ""
}

variable "clerk_cli_oauth_client_id" {
  description = "Public Clerk OAuth client ID permitted for CLI bearer tokens."
  type        = string
  default     = ""
}

variable "clerk_jwks_url" {
  description = "Clerk JWKS endpoint used to verify session JWTs."
  type        = string
  default     = ""
}

variable "clerk_sign_in_url" {
  description = "Clerk hosted sign-in URL returning to the application callback."
  type        = string
  default     = ""
}

variable "clerk_jwt_template" {
  description = "Clerk JWT template name containing verified email claims."
  type        = string
  default     = "pipeline-beta"
}

variable "bootstrap_admin_emails" {
  description = "Verified Clerk emails allowed to bootstrap platform administration."
  type        = list(string)
  default     = []
}

variable "github_repository" {
  description = "GitHub repository allowed to deploy through workload identity, owner/name."
  type        = string
  default     = ""
}

variable "min_instances" {
  description = "Cloud Run minimum API instances."
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Cloud Run maximum API instances."
  type        = number
  default     = 10
}

variable "mapping_model" {
  description = "Organization provider model ID used for mapping proposals."
  type        = string
  default     = "gpt-4o-mini"
}

variable "pipeline_model" {
  description = "Organization provider model ID used for complete Python pipeline generation."
  type        = string
  default     = "gpt-6.2-sol"
}

variable "pipeline_repair_model" {
  description = "Model ID used for pipeline repair attempts. Empty reuses pipeline_model."
  type        = string
  default     = ""
}

variable "pipeline_model_timeout_seconds" {
  description = "Model-call timeout; capped to leave room for three attempts within the API request."
  type        = number
  default     = 90
  validation {
    condition     = var.pipeline_model_timeout_seconds >= 1 && var.pipeline_model_timeout_seconds <= 120 && floor(var.pipeline_model_timeout_seconds) == var.pipeline_model_timeout_seconds
    error_message = "pipeline_model_timeout_seconds must be an integer between 1 and 120."
  }
}

variable "embedding_model" {
  description = "Embedding model ID; changing it requires compatible vector dimensions and re-embedding evidence."
  type        = string
  default     = "text-embedding-3-small"
}

variable "candidate_worker_enabled" {
  description = "Point the API at the existing OpenCode worker. Generated outputs await human result review."
  type        = bool
  default     = false
}

variable "agent_provider_runtime" {
  description = "OpenCode runtime for organization provider endpoints: native OpenAI or Chat-Completions compatible."
  type        = string
  default     = "openai"
  validation {
    condition     = contains(["openai", "openai-compatible"], var.agent_provider_runtime)
    error_message = "agent_provider_runtime must be openai or openai-compatible."
  }
}

variable "db_tier" {
  description = "Cloud SQL machine tier. Shared-core tiers (db-f1-micro, db-g1-small) are flat-rate and meant for development."
  type        = string
  default     = "db-custom-1-3840"
}

variable "db_stop_schedule" {
  description = "Cloud Scheduler cron to stop the Cloud SQL instance (data preserved, compute billing paused). Empty disables scheduling."
  type        = string
  default     = ""
}

variable "db_start_schedule" {
  description = "Cloud Scheduler cron to start the Cloud SQL instance. Empty disables scheduling."
  type        = string
  default     = ""
}
