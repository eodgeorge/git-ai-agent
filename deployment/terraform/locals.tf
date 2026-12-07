locals {
  project         = var.project_id
  region          = var.region
  suffix          = var.environment == "production" ? "" : "-${var.environment}"
  name            = "ai-proj-git-ai-agent${local.suffix}"
  predict_role_id = "gitAiAgentPredict${replace(local.suffix, "-", "_")}"
  image_prefix    = "${local.region}-docker.pkg.dev/${local.project}/${local.name}/git-ai-agent"
}
