resource "google_service_account" "runtime" {
  account_id   = local.name
  display_name = "Git AI Agent review runtime"
  depends_on   = [google_project_service.api]
}

resource "google_project_iam_custom_role" "predict" {
  role_id     = local.predict_role_id
  title       = "Git AI Agent model inference"
  permissions = ["aiplatform.endpoints.predict"]
  depends_on  = [google_project_service.api]
}

resource "google_project_iam_member" "predict" {
  project = local.project
  role    = google_project_iam_custom_role.predict.name
  member  = google_service_account.runtime.member
}

resource "google_cloud_run_v2_service_iam_binding" "invokers" {
  count    = 1
  location = local.region
  name     = google_cloud_run_v2_service.review[0].name
  role     = "roles/run.invoker"
  members  = var.invokers
}
