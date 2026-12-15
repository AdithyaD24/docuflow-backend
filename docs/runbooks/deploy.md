# Deploy

The target is AWS: ECS Fargate, RDS, ElastiCache, S3 and CloudFront, built by
[`infra/terraform`](../../infra/terraform) and rolled out by
[`.github/workflows/deploy.yml`](../../.github/workflows/deploy.yml). A cheaper single-host
path for demos is at the end.

## One-time setup (per AWS account)

1. **Terraform state.** Create an S3 bucket (versioning on) and a DynamoDB table with the
   partition key `LockID`. Copy `envs/<env>/backend.hcl.example` to `backend.hcl` and fill it
   in.
2. **GitHub OIDC provider.** Create it once per account:
   ```bash
   aws iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com \
     --client-id-list sts.amazonaws.com
   ```
3. **Certificates.** You need two ACM certificates:
   - the API certificate, in the deployment region, for the ALB;
   - the SPA certificate, in `us-east-1`, for CloudFront.
4. **Apply:**
   ```bash
   cd infra/terraform/envs/staging
   cp terraform.tfvars.example terraform.tfvars   # fill in
   terraform init -backend-config=backend.hcl
   terraform apply
   ```
5. **App secret.** Fill `docuflow-<env>/app` in Secrets Manager. It is a JSON object with:
   - `DATABASE_URL`: `postgresql+psycopg://docuflow:<password>@<db_address>:5432/docuflow?sslmode=require`. Take the password from the RDS-managed secret in the `db_master_secret_arn` output.
   - `JWT_SECRET`: `openssl rand -base64 48`.
   - `METRICS_TOKEN`.
   - `ANTHROPIC_API_KEY` and `VOYAGE_API_KEY`: only if `ai_enabled`.
   - `SENTRY_DSN` and `SMTP_HOST`.

   Empty strings are fine for anything unused.
6. **DNS.** Point the API name at `alb_dns_name`, and the app name at `cloudfront_domain`.
7. **GitHub environment.** Create `staging` (and `production`, with required reviewers) in
   **both** repositories, with these variables taken from the Terraform output:

| Variable | From |
| --- | --- |
| `AWS_DEPLOY_ROLE_ARN` | `deploy_role_arn` |
| `AWS_REGION` | your region |
| `APP_URL` | e.g. `https://staging.docuflow.example.com` |
| `ECR_REPOSITORY_URL` | `ecr_repository_url` (backend) |
| `ECS_CLUSTER` | `ecs_cluster` (backend) |
| `ECS_SERVICES` | `ecs_services`, space-separated (backend) |
| `MIGRATE_TASK_DEFINITION` | `migrate_task_definition` (backend) |
| `PRIVATE_SUBNET_IDS` | `private_subnet_ids`, comma-separated (backend) |
| `APP_SECURITY_GROUP_ID` | `app_security_group_id` (backend) |
| `FRONTEND_BUCKET` | `frontend_bucket` (frontend) |
| `CLOUDFRONT_DISTRIBUTION_ID` | `cloudfront_distribution_id` (frontend) |

Until `AWS_DEPLOY_ROLE_ARN` is set, the Deploy workflows skip with a notice.

## Every release

- **Merging to `main`** runs CI. When CI passes, `Deploy`:
  1. builds the image tagged with the commit SHA and pushes it to ECR;
  2. runs `alembic upgrade head` as a one-off task (a failure stops the rollout);
  3. updates every ECS service and waits for it to be stable;
  4. checks `/health/ready`.
- **The frontend repository** deploys the SPA the same way: S3 sync, a CloudFront
  invalidation, then a Playwright smoke test against `APP_URL`.
- **Production:** run *Deploy* by hand with `environment: production` and the SHA that
  passed on staging.

## Rolling back

- **A failed rollout** is rolled back automatically by the ECS circuit breaker.
- **By hand:** run *Deploy* with `ref` set to the previous good SHA. The image is already in
  ECR, so it only re-points the services.
- **Migrations are expand → contract.** A release never drops what the previous release still
  reads, so running the previous code on the new schema is safe. To go back, use
  `alembic downgrade` (every migration is reversible) as a one-off task, and only after
  reading what the downgrade drops.

## Single server (`docker-compose.prod.yml`)

The whole app runs on one Linux server with Docker. A free-tier VM works; 4 vCPU and 8 GB of
RAM or more is recommended. Caddy is the only service with public ports, and it gets HTTPS
certificates from Let's Encrypt automatically. CI starts this same stack on every push: the
`Single-server stack` job checks the SPA and its CSP, register and login over HTTPS, and
browser-upload CORS on the storage host.

1. **DNS:** point two names at the server's public IP, for example `docuflow.example.com`
   for the app and `files.docuflow.example.com` for storage. Open ports 80 and 443 in the
   firewall.
2. **Install and start:**
   ```bash
   git clone https://github.com/AdithyaD24/docuflow-backend.git
   git clone https://github.com/AdithyaD24/docuflow-frontend.git
   cd docuflow-backend
   cp .env.production.example .env.production   # fill in domains, passwords, SMTP
   docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
   ```
3. **Check it:** open `https://<DOMAIN>` and register. The verification email goes through
   your SMTP provider (`SMTP_SECURITY=starttls` with a username and password for SendGrid,
   SES, Mailgun and similar).
4. **Update:**
   ```bash
   git pull                            # in both repositories
   docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
   ```
   Migrations run automatically, in the `migrate` service, before the API starts.
5. **Backups:** from cron, run `scripts/backup.sh` against the database. The script needs the
   Postgres 16 client tools, for example
   `docker compose -f docker-compose.prod.yml exec postgres pg_dump ...`. Also copy the
   `s3data` volume, or sync the bucket, somewhere off the server.
