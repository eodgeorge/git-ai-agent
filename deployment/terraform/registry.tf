resource "google_artifact_registry_repository" "image" {
  location      = local.region
  repository_id = local.name
  format        = "DOCKER"
  depends_on    = [google_project_service.api]
}
