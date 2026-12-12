#!/usr/bin/env bash
# Use only on trusted main runners. Keep raw cloud and Terraform output private.
set -euo pipefail
umask 077
unset TF_LOG TF_LOG_PATH TF_LOG_CORE TF_LOG_PROVIDER CLOUDSDK_CORE_LOG_HTTP
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

fail() { printf '%s\n' "$1" >&2; exit 1; }
private() {
  local reason=$1
  shift
  "$@" >"$scratch/operation.log" 2>&1 || fail "$reason"
}

if [[ ${1:-} == health ]]; then
  [[ $SERVICE_URL =~ ^https://([a-z0-9-]+\.)+run\.app$ && $HEALTH_TOKEN =~ ^[A-Za-z0-9._-]+$ ]] ||
    fail "Invalid Cloud Run health verification inputs."
  printf 'header = "Authorization: Bearer %s"\n' "$HEALTH_TOKEN" > "$scratch/curl.conf"
  unset HEALTH_TOKEN
  status=$(curl --config "$scratch/curl.conf" --silent --show-error --fail --retry 3 \
    --max-time 20 --output "$scratch/health.json" --write-out '%{http_code}' "$SERVICE_URL/health" \
    2>"$scratch/operation.log") || fail "Authenticated Cloud Run health request failed."
  [[ $status == 200 ]] || fail "Authenticated Cloud Run health request did not return HTTP 200."
  jq -es '. == [{"status":"ok"}]' "$scratch/health.json" >/dev/null 2>&1 ||
    fail "Cloud Run health response did not match."
  status=$(curl --silent --max-time 20 --output /dev/null --write-out '%{http_code}' "$SERVICE_URL/health") ||
    fail "Anonymous Cloud Run health request could not be verified."
  [[ $status == 401 || $status == 403 ]] || fail "Cloud Run did not deny anonymous access."
  echo "Authenticated health and anonymous denial verified."
  exit 0
fi

[[ ${1:-} == plan || ${1:-} == apply ]] || fail "Select plan, apply or health."
[[ ${GITHUB_REF:-} == refs/heads/main && ${GITHUB_EVENT_NAME:-} == workflow_dispatch &&
   $GITHUB_SHA =~ ^[0-9a-f]{40}$ && $GITHUB_RUN_ID =~ ^[0-9]+$ && $GITHUB_RUN_ATTEMPT =~ ^[0-9]+$ &&
   $(git rev-parse HEAD) == "$GITHUB_SHA" ]] || fail "Deployment requires the exact dispatched main commit."
[[ $PROJECT =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ && $REGION =~ ^[a-z]+-[a-z]+[0-9]+$ &&
   $STATE_BUCKET == "$PROJECT-git-ai-production-state" && $PLAN_BUCKET == "$PROJECT-git-ai-production-plans" ]] ||
  fail "Invalid production project, region or bucket configuration."

# Both gcloud and Terraform ADC must use the external-account file from GitHub OIDC.
[[ -n ${GOOGLE_APPLICATION_CREDENTIALS:-} &&
   ${CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE:-} == "$GOOGLE_APPLICATION_CREDENTIALS" ]] ||
  fail "Missing matching keyless gcloud and ADC configuration."
jq -e '.type == "external_account" and
       (.service_account_impersonation_url | startswith("https://iamcredentials.googleapis.com/"))' \
  "$GOOGLE_APPLICATION_CREDENTIALS" >/dev/null 2>&1 || fail "Expected federated external-account credentials."
private "Keyless gcloud authentication failed." gcloud auth print-access-token --quiet
private "Keyless ADC authentication failed." gcloud auth application-default print-access-token --quiet

uri="gs://$PLAN_BUCKET/runs/$GITHUB_RUN_ID/$GITHUB_RUN_ATTEMPT/$GITHUB_SHA.tfplan"
plan="$scratch/deploy.tfplan"
registry="$REGION-docker.pkg.dev"
prefix="$registry/$PROJECT/ai-proj-git-ai-agent/git-ai-agent"
tf=(terraform -chdir=deployment/terraform)
private "Terraform backend initialization failed." "${tf[@]}" init -lockfile=readonly \
  -backend-config="bucket=$STATE_BUCKET" -backend-config=prefix=git-ai-agent/production

verify_plan() {
  "${tf[@]}" show -json "$plan" >"$scratch/plan.json" 2>"$scratch/operation.log" ||
    fail "Saved plan cannot be inspected."
  jq -e --arg image "$1" '
    .errored == false and
    ((.resource_changes // []) | all(
      .change.actions == ["no-op"] or
      (.address == "google_cloud_run_v2_service.review[0]" and .change.actions == ["update"])
    )) and
    ([.planned_values.root_module.resources[]? |
      select(.address == "google_cloud_run_v2_service.review[0]") |
      select(.values.deletion_protection == true and .values.invoker_iam_disabled == false and
             .values.template[0].containers[0].image == $image)] | length == 1)
  ' "$scratch/plan.json" >/dev/null 2>&1 || fail "Plan requires operator action or violates deployment safeguards."
}

if [[ $1 == plan ]]; then
  tag="$prefix:$GITHUB_SHA-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
  export DOCKER_CONFIG="$scratch/docker"
  mkdir "$DOCKER_CONFIG"
  private "Artifact Registry credential configuration failed." gcloud auth configure-docker "$registry" --quiet
  private "Could not tag the smoke-tested image." docker tag git-ai-agent:deploy "$tag"
  private "Artifact Registry image publication failed." docker push "$tag"
  image=$(docker image inspect --format '{{json .RepoDigests}}' "$tag" 2>"$scratch/operation.log" |
    jq -er --arg prefix "$prefix@" 'map(select(startswith($prefix))) | if length == 1 then .[0] else error("digest") end') ||
    fail "Could not resolve the published immutable image."
  [[ $image == "$prefix@"* && ${image##*@} =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Invalid image digest."

  # The read-only planner does not write state locks. Apply locks and rejects stale saved plans.
  if [[ -n ${GIT_AI_REVIEW_MAX_FILES:-} ]]; then
    export TF_VAR_review_max_files="$GIT_AI_REVIEW_MAX_FILES"
  fi
  if [[ -n ${GIT_AI_REVIEW_MAX_EXCERPT_CHARS:-} ]]; then
    export TF_VAR_review_max_excerpt_chars="$GIT_AI_REVIEW_MAX_EXCERPT_CHARS"
  fi
  private "Terraform plan failed. Reproduce privately with operator access." "${tf[@]}" plan -lock=false \
    -var="project_id=$PROJECT" -var="region=$REGION" -var=environment=production \
    -var=deletion_protection=true -var="image=$image" -out="$plan"
  verify_plan "$image"
  checksum=$(sha256sum "$plan")
  checksum=${checksum%% *}
  private "Private plan upload failed." gcloud storage cp --if-generation-match=0 "$plan" "$uri"
  printf 'checksum=%s\nimage=%s\n' "$checksum" "$image" >> "$GITHUB_OUTPUT"
  printf 'Review the saved plan privately before approving production.\n\nCommit `%s`\n\nImage `%s`\n\nPlan `%s`\n\nSHA-256 `%s`\n' \
    "$GITHUB_SHA" "$image" "$uri" "$checksum" >> "$GITHUB_STEP_SUMMARY"
else
  [[ $PLAN_CHECKSUM =~ ^[0-9a-f]{64}$ && $PLANNED_IMAGE == "$prefix@"* &&
     ${PLANNED_IMAGE##*@} =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Missing or invalid approved plan metadata."
  private "Could not retrieve this run attempt's saved plan." gcloud storage cp "$uri" "$plan"
  printf '%s  %s\n' "$PLAN_CHECKSUM" "$plan" | sha256sum --check --status ||
    fail "Saved plan integrity verification failed."
  verify_plan "$PLANNED_IMAGE"
  private "Terraform apply failed. Inspect the private state before starting another deployment." \
    "${tf[@]}" apply -lock-timeout=2m "$plan"
  url=$("${tf[@]}" output -raw url 2>"$scratch/operation.log") || fail "Could not read the deployed URL."
  [[ $url =~ ^https://([a-z0-9-]+\.)+run\.app$ ]] || fail "Invalid deployed service URL."
  printf 'url=%s\n' "$url" >> "$GITHUB_OUTPUT"
fi
