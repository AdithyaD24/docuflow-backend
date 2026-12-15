# ECS Fargate: one image, one service per process type (api, realtime, workers, beat), behind
# an ALB (HTTPS; /ws goes to the realtime gateway). Secrets come from Secrets Manager.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.70" }
  }
}

data "aws_region" "current" {}

locals {
  image   = "${aws_ecr_repository.this.repository_url}:${var.image_tag}"
  workers = { for k, v in var.services : k => v if v.port == null }
  web     = { for k, v in var.services : k => v if v.port != null }
  environment = [
    { name = "ENVIRONMENT", value = var.environment },
    { name = "LOG_JSON", value = "true" },
    { name = "FRONTEND_URL", value = var.app_url },
    { name = "CORS_ALLOW_ORIGINS", value = var.app_url },
    { name = "REDIS_URL", value = "rediss://${var.redis_address}:6379/0" },
    { name = "CELERY_BROKER_URL", value = "rediss://${var.redis_address}:6379/1?ssl_cert_reqs=required" },
    { name = "CELERY_RESULT_BACKEND", value = "rediss://${var.redis_address}:6379/2?ssl_cert_reqs=required" },
    { name = "S3_BUCKET", value = var.documents_bucket },
    { name = "S3_REGION", value = data.aws_region.current.name },
    # Blank = real S3 with the task role's credentials (D-071).
    { name = "S3_ENDPOINT_URL", value = "" },
    { name = "S3_PUBLIC_ENDPOINT_URL", value = "" },
    { name = "S3_ACCESS_KEY_ID", value = "" },
    { name = "S3_SECRET_ACCESS_KEY", value = "" },
    { name = "CLAMAV_ENABLED", value = "true" },
    { name = "CLAMAV_HOST", value = "localhost" },
    { name = "AI_ENABLED", value = tostring(var.ai_enabled) },
    { name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = var.otel_endpoint },
  ]
  # Keys of the app secret (JSON) set by an operator; see docs/runbooks/deploy.md.
  secret_keys = ["DATABASE_URL", "JWT_SECRET", "METRICS_TOKEN", "ANTHROPIC_API_KEY", "VOYAGE_API_KEY", "SENTRY_DSN", "SMTP_HOST"]
  secrets     = [for k in local.secret_keys : { name = k, valueFrom = "${aws_secretsmanager_secret.app.arn}:${k}::" }]
}

# ------------------------------------------------------------------ registry

resource "aws_ecr_repository" "this" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
  encryption_configuration { encryption_type = "KMS" }
}

resource "aws_ecr_lifecycle_policy" "this" {
  repository = aws_ecr_repository.this.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last 30 images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 30 }
      action       = { type = "expire" }
    }]
  })
}

# ------------------------------------------------------------------- secrets

resource "aws_secretsmanager_secret" "app" {
  name                    = "${var.name}/app"
  description             = "DocuFlow app secrets (JSON). Values are set by an operator, not Terraform."
  recovery_window_in_days = 7
}

# ----------------------------------------------------------------------- IAM

data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "read-app-secret"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [aws_secretsmanager_secret.app.arn]
    }]
  })
}

resource "aws_iam_role" "task" {
  name               = "${var.name}-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "task_s3" {
  name = "documents-bucket"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
        Resource = ["${var.documents_bucket_arn}/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:GetBucketLocation"]
        Resource = [var.documents_bucket_arn]
      },
    ]
  })
}

# ---------------------------------------------------------------------- logs

resource "aws_cloudwatch_log_group" "this" {
  for_each          = toset(concat(keys(var.services), ["migrate"]))
  name              = "/ecs/${var.name}/${each.key}"
  retention_in_days = var.log_retention_days
}

# ----------------------------------------------------------------------- ALB

resource "aws_security_group" "alb" {
  name        = "${var.name}-alb"
  description = "Public HTTPS"
  vpc_id      = var.vpc_id
  ingress {
    from_port        = 443
    to_port          = 443
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }
  ingress {
    from_port        = 80
    to_port          = 80
    protocol         = "tcp"
    cidr_blocks      = ["0.0.0.0/0"]
    ipv6_cidr_blocks = ["::/0"]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = [var.vpc_cidr]
  }
}

resource "aws_vpc_security_group_ingress_rule" "app_from_alb" {
  for_each                     = local.web
  security_group_id            = var.app_security_group_id
  referenced_security_group_id = aws_security_group.alb.id
  from_port                    = each.value.port
  to_port                      = each.value.port
  ip_protocol                  = "tcp"
}

resource "aws_lb" "this" {
  name                       = var.name
  load_balancer_type         = "application"
  security_groups            = [aws_security_group.alb.id]
  subnets                    = var.public_subnet_ids
  idle_timeout               = 330 # SSE answers and WebSockets (with 25 s pings)
  drop_invalid_header_fields = true
  enable_deletion_protection = var.environment == "production"
}

resource "aws_lb_target_group" "web" {
  for_each             = local.web
  name                 = "${var.name}-${each.key}"
  port                 = each.value.port
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = var.vpc_id
  deregistration_delay = 30
  health_check {
    path                = "/health/ready"
    healthy_threshold   = 2
    unhealthy_threshold = 3
    interval            = 15
    matcher             = "200"
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.this.arn
  port              = 80
  protocol          = "HTTP"
  default_action {
    type = "redirect"
    redirect {
      port        = "443"
      protocol    = "HTTPS"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.this.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web["api"].arn
  }
}

resource "aws_lb_listener_rule" "ws" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.web["realtime"].arn
  }
  condition {
    path_pattern { values = ["/ws", "/ws/*"] }
  }
}

# /metrics is for Prometheus inside the VPC, never through the public ALB.
resource "aws_lb_listener_rule" "no_metrics" {
  listener_arn = aws_lb_listener.https.arn
  priority     = 5
  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      status_code  = "404"
    }
  }
  condition {
    path_pattern { values = ["/metrics"] }
  }
}

# ----------------------------------------------------------------------- ECS

resource "aws_ecs_cluster" "this" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "service" {
  for_each                 = var.services
  family                   = "${var.name}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "X86_64"
  }
  container_definitions = jsonencode(concat(
    [{
      name                   = each.key
      image                  = local.image
      essential              = true
      command                = each.value.command
      environment            = local.environment
      secrets                = local.secrets
      portMappings           = each.value.port == null ? [] : [{ containerPort = each.value.port, protocol = "tcp" }]
      readonlyRootFilesystem = false
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.this[each.key].name
          awslogs-region        = data.aws_region.current.name
          awslogs-stream-prefix = each.key
        }
      }
    }],
    # Ingest scans uploads with clamd; it runs as a sidecar of the PDF workers (localhost:3310).
    each.key == "worker-pdf" ? [{
      name      = "clamav"
      image     = "clamav/clamav:stable"
      essential = true
      logConfiguration = {
        logDriver = "awslogs"
        options = {
          awslogs-group         = aws_cloudwatch_log_group.this[each.key].name
          awslogs-region        = data.aws_region.current.name
          awslogs-stream-prefix = "clamav"
        }
      }
    }] : []
  ))
}

resource "aws_ecs_service" "service" {
  for_each               = var.services
  name                   = each.key
  cluster                = aws_ecs_cluster.this.id
  task_definition        = aws_ecs_task_definition.service[each.key].arn
  desired_count          = each.value.min
  launch_type            = "FARGATE"
  enable_execute_command = false
  propagate_tags         = "SERVICE"
  wait_for_steady_state  = false

  deployment_minimum_healthy_percent = each.key == "beat" ? 0 : 100
  deployment_maximum_percent         = each.key == "beat" ? 100 : 200
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [var.app_security_group_id]
    assign_public_ip = false
  }

  dynamic "load_balancer" {
    for_each = each.value.port == null ? [] : [each.value.port]
    content {
      target_group_arn = aws_lb_target_group.web[each.key].arn
      container_name   = each.key
      container_port   = load_balancer.value
    }
  }

  # The deploy pipeline registers new task definitions; don't fight it on the next apply.
  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }
  depends_on = [aws_lb_listener.https]
}

# One-off task the pipeline runs before each rollout: `alembic upgrade head`.
resource "aws_ecs_task_definition" "migrate" {
  family                   = "${var.name}-migrate"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name        = "migrate"
    image       = local.image
    essential   = true
    command     = ["sh", "-c", "alembic upgrade head && python -m app.storage.bootstrap"]
    environment = local.environment
    secrets     = local.secrets
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.this["migrate"].name
        awslogs-region        = data.aws_region.current.name
        awslogs-stream-prefix = "migrate"
      }
    }
  }])
}

# --------------------------------------------------------------- autoscaling

resource "aws_appautoscaling_target" "service" {
  for_each           = { for k, v in var.services : k => v if v.max > v.min }
  service_namespace  = "ecs"
  resource_id        = "service/${aws_ecs_cluster.this.name}/${aws_ecs_service.service[each.key].name}"
  scalable_dimension = "ecs:service:DesiredCount"
  min_capacity       = each.value.min
  max_capacity       = each.value.max
}

resource "aws_appautoscaling_policy" "cpu" {
  for_each           = aws_appautoscaling_target.service
  name               = "${each.key}-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = each.value.service_namespace
  resource_id        = each.value.resource_id
  scalable_dimension = each.value.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value       = 60
    scale_in_cooldown  = 300
    scale_out_cooldown = 60
    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }
  }
}

# Workers also scale on queue depth: a small scheduled Lambda (or the ADOT collector)
# publishes docuflow_queue_depth from /metrics as the custom metric DocuFlow/QueueDepth.
resource "aws_appautoscaling_policy" "queue" {
  for_each           = { for k, v in aws_appautoscaling_target.service : k => v if contains(keys(local.workers), k) }
  name               = "${each.key}-queue-depth"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = each.value.service_namespace
  resource_id        = each.value.resource_id
  scalable_dimension = each.value.scalable_dimension
  target_tracking_scaling_policy_configuration {
    target_value       = 20
    scale_in_cooldown  = 300
    scale_out_cooldown = 60
    customized_metric_specification {
      metric_name = "QueueDepth"
      namespace   = "DocuFlow"
      statistic   = "Average"
      dimensions {
        name  = "Service"
        value = each.key
      }
    }
  }
}
