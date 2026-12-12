resource "google_service_account" "reviewer" {
  account_id   = "git-ai-agent-reviewer"
  display_name = "Git AI Agent advisory PR reviewer"
}

# A separate pool keeps deployment principals outside the reviewer trust.
resource "google_iam_workload_identity_pool" "review" {
  workload_identity_pool_id = "git-ai-agent-review"
  display_name              = "Git AI Agent PR review"
  depends_on                = [google_project_service.federation]
}

resource "google_iam_workload_identity_pool_provider" "review" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.review.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-pr-main"
  attribute_mapping = {
    "google.subject" = "assertion.repository_owner_id + ':' + assertion.repository_id"
  }
  attribute_condition = join(" && ", [
    "assertion.repository_owner_id == '${var.github_owner_id}'",
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.event_name == 'pull_request_target'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.base_ref == 'main'",
    "assertion.workflow_ref == '${var.github_repository}/.github/workflows/pr-review.yml@refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "review_federation" {
  service_account_id = google_service_account.reviewer.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principal://iam.googleapis.com/${google_iam_workload_identity_pool.review.name}/subject/${var.github_owner_id}:${var.github_repository_id}"
}

output "review_workload_identity_provider" {
  value = google_iam_workload_identity_pool_provider.review.name
}

output "reviewer_service_account" {
  value = google_service_account.reviewer.email
}
