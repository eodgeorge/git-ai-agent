variable "project_id" {
  type    = string
  default = "agent-k8s-management-516108"
}

variable "region" {
  type    = string
  default = "europe-west2"
}

variable "github_repository" {
  description = "Exact GitHub owner/repository as emitted in workflow_ref."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "Supply the exact GitHub owner and repository slug."
  }
}

variable "github_repository_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_id))
    error_message = "Supply the immutable numeric repository ID."
  }
}

variable "github_owner_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9]+$", var.github_owner_id))
    error_message = "Supply the immutable numeric repository owner ID."
  }
}

variable "plan_reviewers" {
  description = "Explicit IAM users or groups that review saved plans privately."
  type        = set(string)
  validation {
    condition     = length(var.plan_reviewers) > 0 && alltrue([for member in var.plan_reviewers : can(regex("^(user|group):[^@[:space:]]+@[^@[:space:]]+$", member))])
    error_message = "Supply at least one explicit reviewer user or group."
  }
}
