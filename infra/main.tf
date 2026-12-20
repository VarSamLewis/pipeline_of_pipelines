locals {
  name = "${var.project_name}-${var.environment}"
  labels = {
    application = var.project_name
    environment = var.environment
    managed-by  = "terraform"
  }
  required_apis = toset([
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "cloudscheduler.googleapis.com",
    "storage.googleapis.com",
    "aiplatform.googleapis.com",
    "drive.googleapis.com",
    "sheets.googleapis.com",
  ])
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "runtime" {
  account_id   = "${local.name}-runtime"
  display_name = "${local.name} Cloud Run runtime"
}

resource "google_service_account" "candidate_worker" {
  account_id   = "${local.name}-candidate"
  display_name = "${local.name} unprivileged candidate worker"
}

# Candidate scripts must not reach provider or user-controlled exfiltration
# endpoints. The worker has no project IAM roles and receives no Cloud SQL
# mount or application secrets. Cloud metadata is protected by the unprivileged
# service account rather than the VPC egress rule.
resource "google_compute_firewall" "candidate_deny_egress" {
  name      = "${local.name}-candidate-deny-egress"
  network   = google_compute_network.main.name
  direction = "EGRESS"
  priority  = 900

  destination_ranges = ["0.0.0.0/0"]
  target_tags        = ["${local.name}-candidate"]

  deny {
    protocol = "all"
  }
}

resource "google_cloud_run_v2_service" "candidate_worker" {
  name     = "${local.name}-candidate"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"
  labels   = local.labels

  template {
    service_account                  = google_service_account.candidate_worker.email
    timeout                          = "420s"
    max_instance_request_concurrency = 1

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    vpc_access {
      egress = "ALL_TRAFFIC"
      network_interfaces {
        network    = google_compute_network.main.id
        subnetwork = google_compute_subnetwork.serverless.id
        tags       = ["${local.name}-candidate"]
      }
    }

    containers {
      image = var.container_image
      # Bound container lifetime as well as the individual OpenCode subprocess.
      command = ["timeout"]
      args    = ["--signal=TERM", "--kill-after=10s", "480s", "python", "-m", "uvicorn", "agent_worker:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

      ports {
        container_port = 8000
      }
      resources {
        limits = { cpu = "2", memory = "4Gi" }
      }
      env {
        name  = "AGENT_WORKER"
        value = "true"
      }
    }
  }

  depends_on = [google_compute_firewall.candidate_deny_egress]
}

resource "google_cloud_run_v2_service_iam_member" "candidate_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.candidate_worker.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_service_account" "github_deployer" {
  count = var.github_repository == "" ? 0 : 1

  account_id   = "${var.project_name}-${var.environment}-gh"
  display_name = "${local.name} GitHub Actions deployer"
}

resource "google_iam_workload_identity_pool" "github" {
  count = var.github_repository == "" ? 0 : 1

  workload_identity_pool_id = "${local.name}-github"
  display_name              = "${local.name} GitHub Actions"
  description               = "GitHub Actions identities permitted to deploy ${local.name}"
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count = var.github_repository == "" ? 0 : 1

  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub Actions OIDC"
  attribute_condition                = "assertion.repository == '${var.github_repository}'"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
    "attribute.ref"        = "assertion.ref"
  }
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "github_deployer" {
  count = var.github_repository == "" ? 0 : 1

  service_account_id = google_service_account.github_deployer[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/attribute.repository/${var.github_repository}"
}

resource "google_project_iam_member" "github_deployer" {
  for_each = var.github_repository == "" ? toset([]) : toset([
    "roles/artifactregistry.admin",
    "roles/cloudbuild.builds.editor",
    "roles/compute.networkAdmin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/iam.workloadIdentityPoolAdmin",
    "roles/logging.configWriter",
    "roles/resourcemanager.projectIamAdmin",
    "roles/run.admin",
    "roles/secretmanager.admin",
    "roles/servicenetworking.networksAdmin",
    "roles/serviceusage.serviceUsageAdmin",
    "roles/cloudsql.admin",
    "roles/cloudscheduler.admin",
    "roles/storage.admin",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.github_deployer[0].email}"
}

resource "google_artifact_registry_repository" "app" {
  location      = var.region
  repository_id = local.name
  description   = "Container images for ${local.name}"
  format        = "DOCKER"
  labels        = local.labels

  depends_on = [google_project_service.required]
}

resource "google_storage_bucket" "artifacts" {
  name                        = var.artifact_bucket_name != "" ? var.artifact_bucket_name : "${var.project_id}-${local.name}-artifacts"
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = false
  labels                      = local.labels

  versioning {
    enabled = true
  }

  lifecycle_rule {
    action { type = "Delete" }
    condition {
      age            = 90
      with_state     = "ARCHIVED"
      matches_prefix = ["raw-files/", "output-folders/", "target-schemas/"]
    }
  }
}

resource "google_storage_bucket" "terraform_state" {
  name                        = var.terraform_state_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  force_destroy               = false
  labels                      = local.labels

  versioning {
    enabled = true
  }
}

resource "google_compute_network" "main" {
  name                    = "${local.name}-vpc"
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "serverless" {
  name                     = "${local.name}-serverless"
  region                   = var.region
  network                  = google_compute_network.main.id
  ip_cidr_range            = var.serverless_vpc_subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_global_address" "private_services" {
  name          = "${local.name}-private-services"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 16
  network       = google_compute_network.main.id
}

resource "google_service_networking_connection" "private_services" {
  network                 = google_compute_network.main.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.private_services.name]
}

resource "google_sql_database_instance" "main" {
  name                = "${local.name}-postgres"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = true

  settings {
    edition           = "ENTERPRISE"
    tier              = var.db_tier
    availability_type = var.environment == "prod" ? "REGIONAL" : "ZONAL"
    disk_type         = "PD_SSD"
    disk_size         = 20
    disk_autoresize   = true
    user_labels       = local.labels

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = var.environment == "prod"
      # Automated backups only run while the instance is up; keep the window
      # inside the scheduled on-hours so nightly stop/start cannot skip them.
      start_time = "12:00"
    }

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = google_compute_network.main.id
      enable_private_path_for_google_cloud_services = true
    }

    database_flags {
      name  = "cloudsql.enable_pgaudit"
      value = "on"
    }
  }

  depends_on = [google_service_networking_connection.private_services]
}

resource "google_sql_database" "app" {
  name     = "pipeline"
  instance = google_sql_database_instance.main.name
}

resource "google_sql_user" "app" {
  name     = "pipeline"
  instance = google_sql_database_instance.main.name
  password = var.postgres_password
}

# Scheduled stop/start keeps dev database data intact; only compute billing
# pauses. Storage and backups continue to be charged while stopped.
locals {
  db_scheduler_enabled = var.db_stop_schedule != "" || var.db_start_schedule != ""
}

resource "google_service_account" "db_scheduler" {
  count = local.db_scheduler_enabled ? 1 : 0

  account_id   = "${local.name}-db-scheduler"
  display_name = "${local.name} Cloud SQL stop/start scheduler"
}

resource "google_project_iam_member" "db_scheduler" {
  count = local.db_scheduler_enabled ? 1 : 0

  project = var.project_id
  role    = "roles/cloudsql.admin"
  member  = "serviceAccount:${google_service_account.db_scheduler[0].email}"
}

resource "google_cloud_scheduler_job" "db_stop" {
  count = var.db_stop_schedule != "" ? 1 : 0

  name             = "${local.name}-db-stop"
  region           = var.region
  description      = "Stop ${local.name} Cloud SQL instance (compute billing paused, data preserved)"
  schedule         = var.db_stop_schedule
  time_zone        = "UTC"
  attempt_deadline = "320s"
  paused           = false

  retry_config {
    retry_count = 2
  }

  http_target {
    http_method = "PATCH"
    uri         = "https://sqladmin.googleapis.com/sql/v1beta4/projects/${var.project_id}/instances/${google_sql_database_instance.main.name}"
    body        = base64encode(jsonencode({ settings = { activationPolicy = "NEVER" } }))

    headers = {
      "Content-Type" = "application/json"
    }

    oauth_token {
      service_account_email = google_service_account.db_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/sqlservice.admin"
    }
  }

  depends_on = [
    google_project_service.required,
    google_project_iam_member.db_scheduler,
  ]
}

resource "google_cloud_scheduler_job" "db_start" {
  count = var.db_start_schedule != "" ? 1 : 0

  name             = "${local.name}-db-start"
  region           = var.region
  description      = "Start ${local.name} Cloud SQL instance"
  schedule         = var.db_start_schedule
  time_zone        = "UTC"
  attempt_deadline = "320s"
  paused           = false

  retry_config {
    retry_count = 2
  }

  http_target {
    http_method = "PATCH"
    uri         = "https://sqladmin.googleapis.com/sql/v1beta4/projects/${var.project_id}/instances/${google_sql_database_instance.main.name}"
    body        = base64encode(jsonencode({ settings = { activationPolicy = "ALWAYS" } }))

    headers = {
      "Content-Type" = "application/json"
    }

    oauth_token {
      service_account_email = google_service_account.db_scheduler[0].email
      scope                 = "https://www.googleapis.com/auth/sqlservice.admin"
    }
  }

  depends_on = [
    google_project_service.required,
    google_project_iam_member.db_scheduler,
  ]
}

resource "google_secret_manager_secret" "runtime" {
  for_each = var.secret_ids

  secret_id = each.value
  replication {
    auto {}
  }
  labels = local.labels
}

resource "google_secret_manager_secret_version" "database_url" {
  secret      = google_secret_manager_secret.runtime["database-url"].id
  secret_data = "postgresql+psycopg://${google_sql_user.app.name}:${urlencode(var.postgres_password)}@/${google_sql_database.app.name}?host=/cloudsql/${google_sql_database_instance.main.connection_name}"
}

resource "google_secret_manager_secret_version" "session_secret_key" {
  secret      = google_secret_manager_secret.runtime["session-secret-key"].id
  secret_data = var.session_secret_key
}

resource "google_secret_manager_secret_version" "byok_encryption_key" {
  secret      = google_secret_manager_secret.runtime["byok-encryption-key"].id
  secret_data = var.byok_encryption_key
}

resource "google_secret_manager_secret_version" "clerk_secret_key" {
  secret      = google_secret_manager_secret.runtime["clerk-secret-key"].id
  secret_data = var.clerk_secret_key
}

# OAuth client credentials are supplied per environment. Google OAuth brands
# and consent screens are organization-level resources and must be reviewed
# before provisioning; they are not Cloud Run service-account credentials.
resource "google_secret_manager_secret_version" "google_oauth_client_secret" {
  secret      = google_secret_manager_secret.runtime["google-oauth-client-secret"].id
  secret_data = var.google_oauth_client_secret
}

resource "google_project_iam_member" "runtime" {
  for_each = toset([
    "roles/aiplatform.user",
    "roles/cloudsql.client",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# Google redirects OAuth callbacks with a short-lived authorization code in the
# query string. Cloud Run request logs include full URLs, so exclude this one
# endpoint rather than retaining authorization codes in Cloud Logging.
resource "google_logging_project_exclusion" "google_oauth_callback" {
  name        = "${local.name}-google-oauth-callback"
  description = "Exclude Google OAuth callback URLs containing authorization codes"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "httpRequest.requestUrl=~\".*/google/callback([?].*)?$\"",
  ])

  depends_on = [
    google_project_iam_member.github_deployer["roles/logging.configWriter"],
  ]
}

data "google_project" "current" {}

resource "google_artifact_registry_repository_iam_member" "cloud_build" {
  location   = google_artifact_registry_repository.app.location
  repository = google_artifact_registry_repository.app.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

resource "google_artifact_registry_repository_iam_member" "cloud_run" {
  location   = google_artifact_registry_repository.app.location
  repository = google_artifact_registry_repository.app.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:service-${data.google_project.current.number}@serverless-robot-prod.iam.gserviceaccount.com"
}

resource "google_artifact_registry_repository_iam_member" "runtime" {
  location   = google_artifact_registry_repository.app.location
  repository = google_artifact_registry_repository.app.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_project_iam_member" "cloud_build" {
  project = var.project_id
  role    = "roles/cloudbuild.builds.builder"
  member  = "serviceAccount:${data.google_project.current.number}-compute@developer.gserviceaccount.com"
}

resource "google_project_iam_member" "cloud_run_vpc_access" {
  project = var.project_id
  role    = "roles/compute.networkUser"
  member  = "serviceAccount:service-${data.google_project.current.number}@serverless-robot-prod.iam.gserviceaccount.com"
}

resource "google_storage_bucket_iam_member" "runtime" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each = google_secret_manager_secret.runtime

  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_cloud_run_v2_service" "app" {
  name     = local.name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"
  labels   = local.labels

  template {
    service_account = google_service_account.runtime.email
    timeout         = "600s"
    labels          = local.labels

    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.main.id
        subnetwork = google_compute_subnetwork.serverless.id
      }
    }

    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.main.connection_name]
      }
    }

    containers {
      image = var.container_image

      ports {
        container_port = 8000
      }

      resources {
        limits = { cpu = "1", memory = "1Gi" }
      }

      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }

      env {
        name  = "AUTH_BYPASS_LOCAL"
        value = "false"
      }
      env {
        name  = "APP_ENVIRONMENT"
        value = var.environment == "prod" ? "production" : var.environment
      }
      env {
        name  = "SESSION_COOKIE_SECURE"
        value = "true"
      }
      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "GCS_BUCKET"
        value = google_storage_bucket.artifacts.name
      }
      env {
        name  = "MAPPING_MODEL"
        value = var.mapping_model
      }
      env {
        name  = "PIPELINE_MODEL"
        value = var.pipeline_model
      }
      env {
        name  = "PIPELINE_GENERATOR"
        value = "opencode"
      }
      env {
        name  = "AGENT_TIMEOUT_SECONDS"
        value = "240"
      }
      env {
        name  = "AGENT_PROVIDER_RUNTIME"
        value = var.agent_provider_runtime
      }
      env {
        name  = "PIPELINE_REPAIR_MODEL"
        value = var.pipeline_repair_model
      }
      env {
        name  = "PIPELINE_MODEL_TIMEOUT_SECONDS"
        value = tostring(var.pipeline_model_timeout_seconds)
      }
      env {
        name  = "EMBEDDING_MODEL"
        value = var.embedding_model
      }
      env {
        name = "CANDIDATE_WORKER_URL"
        # The existing OpenCode worker uses this URL. Leaving it empty disables
        # pipeline execution; the deployment smoke check rejects that state.
        value = var.candidate_worker_enabled ? google_cloud_run_v2_service.candidate_worker.uri : ""
      }
      env {
        name  = "PIPELINE_EXECUTION_TIMEOUT_SECONDS"
        value = "240"
      }
      env {
        name  = "MAX_UPLOAD_SIZE_BYTES"
        value = "52428800"
      }
      env {
        name  = "MAX_SOURCE_FILES"
        value = "10"
      }
      env {
        name  = "MAX_TOTAL_UPLOAD_SIZE_BYTES"
        value = "104857600"
      }
      env {
        name  = "CLERK_PUBLISHABLE_KEY"
        value = var.clerk_publishable_key
      }
      env {
        name  = "CLERK_ISSUER"
        value = var.clerk_issuer
      }
      env {
        name  = "CLERK_AUDIENCE"
        value = var.clerk_audience
      }
      env {
        name  = "CLERK_CLI_OAUTH_CLIENT_ID"
        value = var.clerk_cli_oauth_client_id
      }
      env {
        name  = "CLERK_JWKS_URL"
        value = var.clerk_jwks_url
      }
      env {
        name  = "CLERK_SIGN_IN_URL"
        value = var.clerk_sign_in_url
      }
      env {
        name  = "CLERK_JWT_TEMPLATE"
        value = var.clerk_jwt_template
      }
      env {
        name  = "GOOGLE_OAUTH_CLIENT_ID"
        value = var.google_oauth_client_id
      }
      env {
        name  = "GOOGLE_OAUTH_REDIRECT_URI"
        value = var.google_oauth_redirect_uri
      }
      env {
        name  = "GOOGLE_PICKER_API_KEY"
        value = var.google_picker_api_key
      }
      env {
        name  = "GOOGLE_PICKER_APP_ID"
        value = data.google_project.current.number
      }
      env {
        name  = "BOOTSTRAP_ADMIN_EMAILS"
        value = join(",", var.bootstrap_admin_emails)
      }

      dynamic "env" {
        for_each = {
          DATABASE_URL               = google_secret_manager_secret.runtime["database-url"].secret_id
          SESSION_SECRET_KEY         = google_secret_manager_secret.runtime["session-secret-key"].secret_id
          BYOK_ENCRYPTION_KEY        = google_secret_manager_secret.runtime["byok-encryption-key"].secret_id
          CLERK_SECRET_KEY           = google_secret_manager_secret.runtime["clerk-secret-key"].secret_id
          GOOGLE_OAUTH_CLIENT_SECRET = google_secret_manager_secret.runtime["google-oauth-client-secret"].secret_id
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value
              version = "latest"
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_project_iam_member.runtime,
    google_secret_manager_secret_iam_member.runtime,
    google_project_iam_member.cloud_run_vpc_access,
    google_artifact_registry_repository_iam_member.cloud_run,
    google_artifact_registry_repository_iam_member.runtime,
    google_cloud_run_v2_service_iam_member.candidate_invoker,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "public_invoker" {
  project  = var.project_id
  location = google_cloud_run_v2_service.app.location
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
