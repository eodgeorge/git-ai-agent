mock_provider "google" {}

variables {
  invokers = ["user:operator@example.invalid"]
  repositories = {
    selected = { repository = "owner/project", base = "main" }
  }
}

run "missing_image_rejects_full_plan" {
  command = plan

  expect_failures = [google_cloud_run_v2_service.review[0]]
}

run "production_addresses_and_bounds" {
  command = plan
  variables {
    image = "europe-west2-docker.pkg.dev/agent-k8s-management-516108/ai-proj-git-ai-agent/git-ai-agent@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }

  assert {
    condition     = google_cloud_run_v2_service.review[0].name == "ai-proj-git-ai-agent"
    error_message = "Production must retain the existing service identity."
  }

  assert {
    condition = (
      google_cloud_run_v2_service.review[0].invoker_iam_disabled == false &&
      google_cloud_run_v2_service.review[0].deletion_protection &&
      google_cloud_run_v2_service_iam_binding.invokers[0].role == "roles/run.invoker" &&
      toset(google_cloud_run_v2_service_iam_binding.invokers[0].members) == var.invokers &&
      google_cloud_run_v2_service.review[0].template[0].scaling[0].min_instance_count == 0 &&
      google_cloud_run_v2_service.review[0].scaling[0].max_instance_count == 1
    )
    error_message = "Keep authenticated access, protection and initial scaling."
  }

  assert {
    condition = (
      google_cloud_run_v2_service.review[0].template[0].containers[0].startup_probe[0].http_get[0].path == "/health" &&
      google_cloud_run_v2_service.review[0].template[0].containers[0].liveness_probe[0].http_get[0].path == "/health" &&
      google_cloud_run_v2_service.review[0].template[0].containers[0].image == var.image &&
      { for entry in google_cloud_run_v2_service.review[0].template[0].containers[0].env : entry.name => entry.value }["GIT_AI_REVIEW_MAX_FILES"] == "8" &&
      { for entry in google_cloud_run_v2_service.review[0].template[0].containers[0].env : entry.name => entry.value }["GIT_AI_REVIEW_MAX_EXCERPT_CHARS"] == "2048"
    )
    error_message = "The revision must pair the immutable image with both corrected health probes and default review limits."
  }
}

run "out_of_bounds_review_limits_fail_validation" {
  command = plan
  variables {
    image                    = "europe-west2-docker.pkg.dev/agent-k8s-management-516108/ai-proj-git-ai-agent/git-ai-agent@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    review_max_files         = 25
    review_max_excerpt_chars = 8193
  }

  expect_failures = [var.review_max_files, var.review_max_excerpt_chars]
}
