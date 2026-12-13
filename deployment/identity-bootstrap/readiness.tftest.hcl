mock_provider "google" {}

variables {
  github_repository    = "example/git-ai-agent"
  github_repository_id = "12345"
  github_owner_id      = "67890"
  plan_reviewers       = ["group:reviewers@example.invalid"]
}

run "restricted_main_workflow_and_environment" {
  command = plan

  assert {
    condition = alltrue([
      for claim in [
        "assertion.repository_id == '12345'",
        "assertion.repository_owner_id == '67890'",
        "assertion.ref == 'refs/heads/main'",
        "assertion.event_name == 'workflow_dispatch'",
        "assertion.workflow_ref == 'example/git-ai-agent/.github/workflows/deploy.yml@refs/heads/main'",
        "assertion.environment in ['production-plan', 'production']",
      ] : strcontains(google_iam_workload_identity_pool_provider.github.attribute_condition, claim)
    ])
    error_message = "Federation must restrict the exact repository IDs, workflow, branch, trigger and GitHub environments."
  }

  assert {
    condition = (
      google_storage_bucket.plans.public_access_prevention == "enforced" &&
      google_storage_bucket.plans.uniform_bucket_level_access &&
      google_storage_bucket.plans.retention_policy[0].retention_period == "604800" &&
      google_storage_bucket_iam_member.plan_create.role == "roles/storage.objectCreator" &&
      google_storage_bucket_iam_member.plan_read["deployer"].role == "roles/storage.objectViewer" &&
      google_storage_bucket_iam_member.plan_state_read.role == "roles/storage.objectViewer" &&
      toset(google_project_iam_custom_role.update.permissions) == toset(["run.services.update"])
    )
    error_message = "Plan storage must be private and retained, with separate read/write privileges and tightly scoped rollout permissions."
  }
}

run "reject_shared_repository_id" {
  command = plan
  variables {
    github_owner_id      = "129409230"
    github_repository_id = "1477146406"
  }
  expect_failures = [google_iam_workload_identity_pool_provider.k8s_review]
}

run "review_and_deployment_permissions" {
  command = apply

  variables {
    github_repository    = "eodgeorge/git-ai-agent"
    github_owner_id      = "129409230"
    github_repository_id = "1476446214"
  }

  override_resource {
    target = google_iam_workload_identity_pool.review
    values = { name = "projects/123456789/locations/global/workloadIdentityPools/git-ai-agent-review" }
  }

  override_resource {
    target = google_iam_workload_identity_pool.github
    values = { name = "projects/123456789/locations/global/workloadIdentityPools/git-ai-agent-github" }
  }

  assert {
    condition = (
      google_iam_workload_identity_pool.review.workload_identity_pool_id == "git-ai-agent-review" &&
      google_service_account.reviewer.account_id == "git-ai-agent-reviewer" &&
      output.review_workload_identity_provider == google_iam_workload_identity_pool_provider.review.name &&
      output.k8s_review_workload_identity_provider == google_iam_workload_identity_pool_provider.k8s_review.name &&
      alltrue([
        for repo, trust in {
          git-ai-agent = {
            provider_id = "github-pr-main"
            id          = "1476446214"
            wif         = google_iam_workload_identity_pool_provider.review
            grant       = google_service_account_iam_member.review_federation
          }
          k8s-ai-agent = {
            provider_id = "github-k8s-pr-main"
            id          = "1477146406"
            wif         = google_iam_workload_identity_pool_provider.k8s_review
            grant       = google_service_account_iam_member.k8s_review_federation
          }
          } : (
          trust.wif.workload_identity_pool_id == "git-ai-agent-review" &&
          trust.wif.workload_identity_pool_provider_id == trust.provider_id &&
          trust.wif.oidc[0].issuer_uri == "https://token.actions.githubusercontent.com" &&
          trust.wif.attribute_mapping == tomap({ "google.subject" = "assertion.repository_owner_id + ':' + assertion.repository_id" }) &&
          trust.wif.attribute_condition == join(" && ", [
            "assertion.repository_owner_id == '129409230'",
            "assertion.repository_id == '${trust.id}'",
            "assertion.event_name == 'pull_request_target'",
            "assertion.ref == 'refs/heads/main'",
            "assertion.base_ref == 'main'",
            "assertion.workflow_ref == 'eodgeorge/${repo}/.github/workflows/pr-review.yml@refs/heads/main'",
          ]) &&
          trust.grant.service_account_id == google_service_account.reviewer.name &&
          trust.grant.role == "roles/iam.workloadIdentityUser" &&
          trust.grant.member == "principal://iam.googleapis.com/projects/123456789/locations/global/workloadIdentityPools/git-ai-agent-review/subject/129409230:${trust.id}"
        )
      ])
    )
    error_message = "Each reviewer provider must accept only its trusted main workflow and grant its exact pool subject access to the reviewer."
  }

  assert {
    condition = (
      google_iam_workload_identity_pool_provider.github.workload_identity_pool_id == "git-ai-agent-github" &&
      alltrue([
        for env, grant in google_service_account_iam_member.federation : (
          grant.role == "roles/iam.workloadIdentityUser" &&
          grant.service_account_id == google_service_account.pipeline[env].name &&
          grant.member == "principalSet://iam.googleapis.com/projects/123456789/locations/global/workloadIdentityPools/git-ai-agent-github/attribute.deployment_context/${env}"
        )
      ])
    )
    error_message = "Planner and deployer impersonation must remain restricted to their own deployment pool environments."
  }

  override_resource {
    target = google_service_account.pipeline["production"]
    values = {
      name   = "projects/agent-k8s-management-516108/serviceAccounts/git-ai-agent-deployer@agent-k8s-management-516108.iam.gserviceaccount.com"
      member = "serviceAccount:git-ai-agent-deployer@agent-k8s-management-516108.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target = google_service_account.pipeline["production-plan"]
    values = {
      name   = "projects/agent-k8s-management-516108/serviceAccounts/git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com"
      member = "serviceAccount:git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target = google_service_account.reviewer
    values = {
      name = "projects/agent-k8s-management-516108/serviceAccounts/git-ai-agent-reviewer@agent-k8s-management-516108.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target = google_project_iam_custom_role.list_plans
    values = { name = "projects/agent-k8s-management-516108/roles/gitAiAgentPlanObjectList" }
  }

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.deploy_read.repository == "ai-proj-git-ai-agent" &&
      google_artifact_registry_repository_iam_member.deploy_read.location == var.region &&
      google_artifact_registry_repository_iam_member.deploy_read.role == "roles/artifactregistry.reader" &&
      google_artifact_registry_repository_iam_member.deploy_read.member == "serviceAccount:git-ai-agent-deployer@agent-k8s-management-516108.iam.gserviceaccount.com" &&
      google_artifact_registry_repository_iam_member.publish.role == "roles/artifactregistry.writer" &&
      google_artifact_registry_repository_iam_member.publish.member == "serviceAccount:git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com"
    )
    error_message = "The deployer must only read the application registry. The planner publishes images."
  }

  assert {
    condition = (
      toset(google_project_iam_custom_role.list_plans.permissions) == toset(["storage.objects.list"]) &&
      google_storage_bucket_iam_member.plan_list.role == google_project_iam_custom_role.list_plans.name &&
      google_storage_bucket_iam_member.plan_list.bucket == google_storage_bucket.plans.name &&
      google_storage_bucket_iam_member.plan_create.bucket == google_storage_bucket.plans.name &&
      google_storage_bucket_iam_member.plan_list.member == "serviceAccount:git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com" &&
      google_storage_bucket_iam_member.plan_create.member == "serviceAccount:git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com" &&
      alltrue([for binding in google_storage_bucket_iam_member.plan_read : binding.member != "serviceAccount:git-ai-agent-planner@agent-k8s-management-516108.iam.gserviceaccount.com"])
    )
    error_message = "The planner must be able to create plans and list the plan bucket without access to read plan contents."
  }
}
