resource "google_cloud_run_v2_service" "review" {
  count                = 1
  name                 = local.name
  location             = local.region
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = false
  deletion_protection  = var.deletion_protection

  lifecycle {
    precondition {
      condition     = var.image == null ? false : startswith(var.image, "${local.image_prefix}@")
      error_message = "An approved image digest from this deployment registry is required."
    }
    precondition {
      condition     = length(var.repositories) > 0
      error_message = "At least one public repository alias is required."
    }
    precondition {
      condition     = length(var.invokers) > 0
      error_message = "At least one explicit invoker is required when deploying the service."
    }
  }

  scaling {
    max_instance_count = 1
  }

  template {
    service_account                  = google_service_account.runtime.email
    timeout                          = "130s"
    max_instance_request_concurrency = 1
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }
    containers {
      image = var.image
      ports {
        container_port = 8080
      }
      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }
      startup_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        period_seconds    = 5
        failure_threshold = 12
      }
      liveness_probe {
        http_get {
          path = "/health"
          port = 8080
        }
        period_seconds = 15
      }
      env {
        name  = "GIT_AI_REPOSITORIES"
        value = jsonencode(var.repositories)
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = local.project
      }
      env {
        name  = "GIT_AI_REVIEW_MAX_FILES"
        value = tostring(var.review_max_files)
      }
      env {
        name  = "GIT_AI_REVIEW_MAX_EXCERPT_CHARS"
        value = tostring(var.review_max_excerpt_chars)
      }
    }
  }

  depends_on = [google_project_iam_member.predict, google_artifact_registry_repository.image]
}
