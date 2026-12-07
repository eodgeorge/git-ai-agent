variable "project_id" {
  type    = string
  default = "agent-k8s-management-516108"
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "Use a valid Google Cloud project ID."
  }
}

variable "region" {
  type    = string
  default = "europe-west2"
  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "Use a Google Cloud region."
  }
}

variable "environment" {
  type    = string
  default = "production"
  validation {
    condition     = var.environment == "production" || can(regex("^[a-z][a-z0-9]{0,7}$", var.environment))
    error_message = "Use production or a short lowercase environment name."
  }
}

variable "state_writers" {
  description = "Deployment identities with access to state objects and lock objects."
  type        = set(string)
  validation {
    condition = length(var.state_writers) > 0 && alltrue([
      for member in var.state_writers : can(regex("^(user|group|serviceAccount):[^@[:space:]]+@[^@[:space:]]+$", member))
    ])
    error_message = "Supply explicit IAM state writers; public principals are forbidden."
  }
}
