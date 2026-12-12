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

variable "image" {
  description = "Approved immutable image. Omission only permits a targeted initial registry plan."
  type        = string
  default     = null
  validation {
    condition     = var.image == null ? true : can(regex("@sha256:[0-9a-f]{64}$", var.image))
    error_message = "Use an immutable SHA-256 image digest."
  }
}

variable "repositories" {
  description = "Approved public GitHub repositories and their base branches, keyed by API alias."
  type        = map(object({ repository = string, base = string }))
  default     = {}
  validation {
    condition = length(jsonencode(var.repositories)) <= 8192 && alltrue([
      for alias, target in var.repositories :
      can(regex("^[a-z0-9][a-z0-9-]{0,62}$", alias)) &&
      can(regex("^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$", target.repository)) &&
      !endswith(lower(target.repository), ".git") &&
      can(regex("^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$", target.base)) &&
      !strcontains(target.base, "..") && !endswith(target.base, ".") &&
      alltrue([for part in split("/", target.base) : part != "" && !startswith(part, ".") && !endswith(part, ".lock")])
    ])
    error_message = "Supply bounded aliases, public owner/repository identifiers and valid base branches."
  }
}

variable "invokers" {
  description = "Explicit Cloud Run caller users, groups or service accounts."
  type        = set(string)
  default     = []
  validation {
    condition     = alltrue([for member in var.invokers : can(regex("^(user|group|serviceAccount):[^@[:space:]]+@[^@[:space:]]+$", member))])
    error_message = "Supply explicit IAM members. Public principals are forbidden."
  }
}

variable "deletion_protection" {
  description = "Keep enabled for operation. Disable explicitly for intentional teardown."
  type        = bool
  default     = true
}

variable "review_max_files" {
  description = "Maximum changed files reviewed per hosted request (within the 48 KiB aggregate budget)."
  type        = number
  default     = 8
  validation {
    condition     = var.review_max_files >= 1 && var.review_max_files <= 24 && floor(var.review_max_files) == var.review_max_files
    error_message = "Set review_max_files to an integer between 1 and 24."
  }
}

variable "review_max_excerpt_chars" {
  description = "Maximum excerpt characters retained per reviewed file (within the 48 KiB aggregate budget)."
  type        = number
  default     = 2048
  validation {
    condition     = var.review_max_excerpt_chars >= 1 && var.review_max_excerpt_chars <= 8192 && floor(var.review_max_excerpt_chars) == var.review_max_excerpt_chars
    error_message = "Set review_max_excerpt_chars to an integer between 1 and 8192."
  }
}
