output "url" {
  value = google_cloud_run_v2_service.review[0].uri
}

output "image_repository" {
  value = local.image_prefix
}
