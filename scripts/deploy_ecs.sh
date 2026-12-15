#!/usr/bin/env bash
# Roll an image out to ECS (runbook: docs/runbooks/deploy.md). Used by .github/workflows/deploy.yml.
#
#   IMAGE=123.dkr.ecr.eu-west-1.amazonaws.com/docuflow-staging:<sha> \
#   CLUSTER=docuflow-staging SERVICES="api realtime worker-pdf worker-ocr worker-ai beat" \
#   MIGRATE_TASK=docuflow-staging-migrate SUBNETS=subnet-a,subnet-b SECURITY_GROUP=sg-123 \
#   scripts/deploy_ecs.sh
#
# 1. Registers a copy of each task definition with the new image (app containers only;
#    sidecars such as clamav keep theirs).
# 2. Runs migrations as a one-off task and stops if it fails: old code keeps serving.
#    Migrations are backwards compatible with the previous release (expand -> contract).
# 3. Updates every service; the ECS circuit breaker rolls back a release that can't get healthy.
set -euo pipefail
: "${IMAGE:?}" "${CLUSTER:?}" "${SERVICES:?}" "${MIGRATE_TASK:?}" "${SUBNETS:?}" "${SECURITY_GROUP:?}"

register() {  # family -> new task definition ARN using $IMAGE
  local family="$1" containers
  aws ecs describe-task-definition --task-definition "$family" --query taskDefinition > td.json
  jq --arg image "$IMAGE" --arg family "$family" '
    .containerDefinitions |= map(if (.image | test("clamav")) then . else .image = $image end)
    | {family, taskRoleArn, executionRoleArn, networkMode, containerDefinitions, volumes,
       requiresCompatibilities, cpu, memory, runtimePlatform}
    | with_entries(select(.value != null))' td.json > td-new.json
  aws ecs register-task-definition --cli-input-json file://td-new.json \
    --query taskDefinition.taskDefinitionArn --output text
}

echo "::group::migrate"
migrate_td=$(register "$MIGRATE_TASK")
task=$(aws ecs run-task --cluster "$CLUSTER" --launch-type FARGATE --task-definition "$migrate_td" \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SECURITY_GROUP],assignPublicIp=DISABLED}" \
  --query 'tasks[0].taskArn' --output text)
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$task"
code=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" --query 'tasks[0].containers[0].exitCode' --output text)
if [[ "$code" != "0" ]]; then
  echo "::error::migration task exited with $code; nothing was rolled out"
  exit 1
fi
echo "::endgroup::"

for service in $SERVICES; do
  echo "::group::$service"
  family=$(aws ecs describe-services --cluster "$CLUSTER" --services "$service" \
    --query 'services[0].taskDefinition' --output text | sed 's#.*/##; s#:[0-9]*$##')
  td=$(register "$family")
  aws ecs update-service --cluster "$CLUSTER" --service "$service" --task-definition "$td" \
    --query 'service.serviceName' --output text
  echo "::endgroup::"
done

# shellcheck disable=SC2086
aws ecs wait services-stable --cluster "$CLUSTER" --services $SERVICES
echo "deployed $IMAGE to $CLUSTER"
