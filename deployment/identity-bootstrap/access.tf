# Operator-owned resources must exist before this root is applied.
resource "google_artifact_registry_repository_iam_member" "publish" {
  location   = var.region
  repository = local.name
  role       = "roles/artifactregistry.writer"
  member     = local.planner.member
}

resource "google_artifact_registry_repository_iam_member" "deploy_read" {
  location   = var.region
  repository = local.name
  role       = "roles/artifactregistry.reader"
  member     = local.deployer.member
}

resource "google_service_account_iam_member" "runtime_user" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${local.name}@${var.project_id}.iam.gserviceaccount.com"
  role               = "roles/iam.serviceAccountUser"
  member             = local.deployer.member
}

resource "google_project_iam_custom_role" "inspect" {
  role_id = "gitAiAgentDeploymentRead"
  title   = "Git AI Agent Terraform read access"
  permissions = [
    "artifactregistry.repositories.get",
    "iam.roles.get",
    "iam.serviceAccounts.get",
    "resourcemanager.projects.get",
    "resourcemanager.projects.getIamPolicy",
    "run.operations.get",
    "run.services.get",
    "run.services.getIamPolicy",
    "serviceusage.services.get",
    "serviceusage.services.list",
    "serviceusage.services.use",
  ]
}

resource "google_project_iam_member" "inspect" {
  for_each = google_service_account.pipeline
  project  = var.project_id
  role     = google_project_iam_custom_role.inspect.name
  member   = each.value.member
}

resource "google_project_iam_custom_role" "update" {
  role_id     = "gitAiAgentServiceUpdate"
  title       = "Git AI Agent Cloud Run service update"
  permissions = ["run.services.update"]
}

resource "google_cloud_run_v2_service_iam_member" "update" {
  location = var.region
  name     = local.name
  role     = google_project_iam_custom_role.update.name
  member   = local.deployer.member
}

resource "google_storage_bucket_iam_member" "plan_state_read" {
  bucket = "${var.project_id}-git-ai-production-state"
  role   = "roles/storage.objectViewer"
  member = local.planner.member
}

resource "google_storage_bucket_iam_member" "apply_state_write" {
  bucket = "${var.project_id}-git-ai-production-state"
  role   = "roles/storage.objectAdmin"
  member = local.deployer.member
}

resource "google_storage_bucket" "plans" {
  name                        = "${var.project_id}-git-ai-production-plans"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  retention_policy {
    retention_period = 604800
  }

  lifecycle_rule {
    condition {
      age = 8
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "plan_create" {
  bucket = google_storage_bucket.plans.name
  role   = "roles/storage.objectCreator"
  member = local.planner.member
}

# gcloud checks the upload destination with a list operation.
resource "google_project_iam_custom_role" "list_plans" {
  role_id     = "gitAiAgentPlanObjectList"
  title       = "Git AI Agent saved plan object listing"
  permissions = ["storage.objects.list"]
}

resource "google_storage_bucket_iam_member" "plan_list" {
  bucket = google_storage_bucket.plans.name
  role   = google_project_iam_custom_role.list_plans.name
  member = local.planner.member
}

resource "google_storage_bucket_iam_member" "plan_read" {
  for_each = merge({ for reviewer in var.plan_reviewers : reviewer => reviewer }, { deployer = local.deployer.member })
  bucket   = google_storage_bucket.plans.name
  role     = "roles/storage.objectViewer"
  member   = each.value
}
