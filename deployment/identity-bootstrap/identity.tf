provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  name = "ai-proj-git-ai-agent"
  accounts = {
    production-plan = "git-ai-agent-planner"
    production      = "git-ai-agent-deployer"
  }
  planner  = google_service_account.pipeline["production-plan"]
  deployer = google_service_account.pipeline["production"]
}

resource "google_project_service" "federation" {
  for_each           = toset(["iamcredentials.googleapis.com", "sts.googleapis.com"])
  service            = each.key
  disable_on_destroy = false
}

resource "google_service_account" "pipeline" {
  for_each     = local.accounts
  account_id   = each.value
  display_name = "Git AI Agent ${each.key} pipeline"
}

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "git-ai-agent-github"
  display_name              = "Git AI Agent GitHub"
  depends_on                = [google_project_service.federation]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-main"
  attribute_mapping = {
    "google.subject"               = "assertion.repository_owner_id + ':' + assertion.repository_id + ':' + assertion.environment"
    "attribute.deployment_context" = "assertion.environment"
  }

  attribute_condition = join(" && ", [
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository_owner_id == '${var.github_owner_id}'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.event_name == 'workflow_dispatch'",
    "assertion.workflow_ref == '${var.github_repository}/.github/workflows/deploy.yml@refs/heads/main'",
    "assertion.environment in ['production-plan', 'production']",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "federation" {
  for_each           = google_service_account.pipeline
  service_account_id = each.value.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.deployment_context/${each.key}"
}

output "workload_identity_provider" {
  value = google_iam_workload_identity_pool_provider.github.name
}

output "planner_service_account" {
  value = local.planner.email
}

output "deployer_service_account" {
  value = local.deployer.email
}

output "plan_bucket" {
  value = google_storage_bucket.plans.name
}
