#!/bin/bash
# Run database migrations on AWS
# Uses ECS to run migrations task against Aurora database
#
# The migration task reuses the API service's task definition and overrides
# the container command with `alembic upgrade head`. This assumes the image
# working directory contains alembic.ini and migrations/ — true for both
# the locally-built stardag-api image and the prebuilt public server image
# (ghcr.io/stardag-dev/stardag-server:X.Y.Z), which keep the same layout.
# For images with a different layout, override with e.g.:
#   MIGRATION_COMMAND="alembic -c /path/to/alembic.ini upgrade head" ./scripts/run-migrations.sh
#
# Environment variables for the migration run only (not the API service's)
# go in MIGRATION_ENV, a comma- or space-separated list of NAME=VALUE pairs,
# added to the container override. Unset, the override carries no
# environment. The registry v2 migration, on a database holding v1 rows:
#   MIGRATION_ENV="STARDAG_ACCEPT_V2_DATA_LOSS=1" ./scripts/run-migrations.sh
set -e

# Command to run inside the container (split into argv with shell-style
# quoting, so arguments containing spaces can be quoted)
MIGRATION_COMMAND="${MIGRATION_COMMAND:-alembic upgrade head}"
# Extra NAME=VALUE pairs for the migration container (see header comment)
# Handed to the helper alone (not exported, not argv): values stay out of
# the process list and out of the AWS CLI's environment.
MIGRATION_ENV="${MIGRATION_ENV:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CDK_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

cd "$CDK_DIR"

# Load config
if [ -f .env.deploy ]; then
    export $(grep -v '^#' .env.deploy | xargs)
fi

AWS_REGION="${AWS_REGION:-us-east-1}"

# Only use AWS_PROFILE if credentials aren't already set (CI uses OIDC env vars)
if [ -z "$AWS_ACCESS_KEY_ID" ]; then
    AWS_PROFILE="${AWS_PROFILE:-stardag}"
    AWS_CMD="aws --profile $AWS_PROFILE"
    echo "=== Running Database Migrations ==="
    echo "AWS Profile: $AWS_PROFILE"
else
    AWS_CMD="aws"
    echo "=== Running Database Migrations ==="
    echo "Using environment credentials (CI mode)"
fi
echo "Region: $AWS_REGION"
echo ""

# Get stack exports
echo "=== Getting stack exports ==="
ECR_URI=$($AWS_CMD cloudformation list-exports \
    --query "Exports[?Name=='StardagEcrRepositoryUri'].Value" \
    --output text \
    --region $AWS_REGION)

CLUSTER_NAME=$($AWS_CMD cloudformation list-exports \
    --query "Exports[?Name=='StardagApiClusterName'].Value" \
    --output text \
    --region $AWS_REGION)

if [ -z "$ECR_URI" ] || [ "$ECR_URI" == "None" ]; then
    echo "ERROR: Could not find ECR repository. Have you deployed the infrastructure and API?"
    exit 1
fi

echo "ECR Repository: $ECR_URI"
echo "ECS Cluster: $CLUSTER_NAME"
echo ""

# Get the task definition ARN for the API service
TASK_DEF_ARN=$($AWS_CMD ecs describe-services \
    --cluster $CLUSTER_NAME \
    --services stardag-api \
    --query "services[0].taskDefinition" \
    --output text \
    --region $AWS_REGION)

echo "Task Definition: $TASK_DEF_ARN"

# Run the task with the API service's own network configuration (subnets,
# security groups, public IP). It needs the same reach as the API: the image
# registry, Secrets Manager and the database. Copying the service keeps the
# two in step whether the API runs in private subnets behind a NAT gateway
# or in public subnets (STARDAG_API_PUBLIC_SUBNETS / STARDAG_NAT_GATEWAYS=0).
NETWORK_CONFIG=$($AWS_CMD ecs describe-services \
    --cluster $CLUSTER_NAME \
    --services stardag-api \
    --query "services[0].networkConfiguration.awsvpcConfiguration" \
    --output json \
    --region $AWS_REGION | python3 -c "
import json, sys
c = json.load(sys.stdin)
if not c or not c.get('subnets'):
    sys.exit('ERROR: could not read the stardag-api service network configuration')
print('awsvpcConfiguration={subnets=[%s],securityGroups=[%s],assignPublicIp=%s}' % (
    ','.join(c['subnets']), ','.join(c['securityGroups']), c.get('assignPublicIp', 'DISABLED')))
")

echo "Network: $NETWORK_CONFIG"
echo ""

# Run migrations as a one-off ECS task with admin credentials
echo "=== Running migrations task ==="

# Get the admin secret ARN
ADMIN_SECRET_ARN=$($AWS_CMD secretsmanager list-secrets \
    --filters Key=name,Values=stardag/db/admin \
    --query "SecretList[0].ARN" \
    --output text \
    --region $AWS_REGION)

echo "Admin Secret: $ADMIN_SECRET_ARN"

# Run a one-off task from the API service's task definition, overriding
# the command to run alembic instead of the API server. The command is
# configurable via MIGRATION_COMMAND, and MIGRATION_ENV adds environment
# variables for this run only (see header comment).
echo "Migration command: $MIGRATION_COMMAND"
OVERRIDES=$(MIGRATION_ENV="$MIGRATION_ENV" python3 -c "
import json, os, re, shlex, sys
command = shlex.split(sys.argv[1])
override = {'name': 'Api', 'command': command}
environment = []
for pair in re.split(r'[,\s]+', os.environ.get('MIGRATION_ENV', '').strip()):
    if not pair:
        continue
    name, sep, value = pair.partition('=')
    if not sep or not name:
        sys.exit(f'MIGRATION_ENV: expected NAME=VALUE, got {pair!r}')
    environment.append({'name': name, 'value': value})
if environment:
    override['environment'] = environment
print(json.dumps({'containerOverrides': [override]}))
" "$MIGRATION_COMMAND")
if [ -n "$MIGRATION_ENV" ]; then
    # Names only: a value may be sensitive.
    echo "Migration environment: $(echo "$OVERRIDES" | python3 -c "import json, sys; print(' '.join(e['name'] for e in json.load(sys.stdin)['containerOverrides'][0]['environment']))")"
fi

# The overrides JSON carries every MIGRATION_ENV value, so it goes to the AWS
# CLI through a private temp file rather than as an argument, keeping values
# out of the process list. Removed when this script exits.
OVERRIDES_FILE=$(mktemp)
chmod 600 "$OVERRIDES_FILE"
trap 'rm -f "$OVERRIDES_FILE"' EXIT
printf '%s' "$OVERRIDES" > "$OVERRIDES_FILE"
TASK_RUN_RESULT=$($AWS_CMD ecs run-task \
    --cluster $CLUSTER_NAME \
    --task-definition $TASK_DEF_ARN \
    --launch-type FARGATE \
    --network-configuration "$NETWORK_CONFIG" \
    --overrides "file://$OVERRIDES_FILE" \
    --region $AWS_REGION \
    --output json)

TASK_ARN=$(echo $TASK_RUN_RESULT | python3 -c "import sys, json; print(json.load(sys.stdin)['tasks'][0]['taskArn'])")

echo "Migration task started: $TASK_ARN"
echo ""
echo "=== Waiting for migration to complete ==="

# Wait for task to complete
$AWS_CMD ecs wait tasks-stopped \
    --cluster $CLUSTER_NAME \
    --tasks $TASK_ARN \
    --region $AWS_REGION

# Check exit code
EXIT_CODE=$($AWS_CMD ecs describe-tasks \
    --cluster $CLUSTER_NAME \
    --tasks $TASK_ARN \
    --query "tasks[0].containers[0].exitCode" \
    --output text \
    --region $AWS_REGION)

if [ "$EXIT_CODE" == "0" ]; then
    echo ""
    echo "=== Migrations completed successfully ==="
else
    echo ""
    echo "ERROR: Migrations failed with exit code $EXIT_CODE"
    echo ""
    echo "Check logs with:"
    echo "  $AWS_CMD logs tail /stardag/api --region $AWS_REGION"
    exit 1
fi
