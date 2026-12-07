resource "google_project_service" "api" {
  for_each           = toset(["run.googleapis.com", "artifactregistry.googleapis.com", "aiplatform.googleapis.com", "iam.googleapis.com"])
  service            = each.key
  disable_on_destroy = false
}
