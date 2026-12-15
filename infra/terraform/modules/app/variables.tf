variable "name" { type = string }
variable "environment" {
  description = "ENVIRONMENT for the app: staging or production."
  type        = string
}
variable "vpc_id" { type = string }
variable "vpc_cidr" { type = string }
variable "public_subnet_ids" { type = list(string) }
variable "private_subnet_ids" { type = list(string) }
variable "app_security_group_id" { type = string }
variable "certificate_arn" {
  description = "ACM certificate for the ALB's HTTPS listener."
  type        = string
}
variable "image_tag" {
  description = "Tag in the ECR repository to run (the deploy pipeline passes the git SHA)."
  type        = string
  default     = "latest"
}
variable "app_url" {
  description = "Public URL of the SPA, e.g. https://app.example.com (FRONTEND_URL, CORS)."
  type        = string
}
variable "documents_bucket" { type = string }
variable "documents_bucket_arn" { type = string }
variable "db_address" { type = string }
variable "redis_address" { type = string }
variable "ai_enabled" {
  type    = bool
  default = false
}
variable "otel_endpoint" {
  description = "OTLP/HTTP collector URL; empty = tracing off."
  type        = string
  default     = ""
}
variable "services" {
  description = "Per-process sizing. Workers listen on the queues in `queues`."
  type = map(object({
    cpu     = number
    memory  = number
    min     = number
    max     = number
    command = list(string)
    port    = optional(number)
    queues  = optional(string)
  }))
  default = {
    api = {
      cpu     = 512, memory = 1024, min = 2, max = 8, port = 8000
      command = ["gunicorn", "-c", "infra/docker/gunicorn.conf.py", "app.main:app"]
    }
    realtime = {
      cpu     = 256, memory = 512, min = 2, max = 6, port = 8001
      command = ["uvicorn", "app.realtime.main:app", "--host", "0.0.0.0", "--port", "8001", "--proxy-headers"]
    }
    worker-pdf = {
      cpu     = 1024, memory = 2048, min = 1, max = 6, queues = "ingest,pdf_ops,default"
      command = ["celery", "-A", "app.worker", "worker", "-Q", "ingest,pdf_ops,default", "-c", "2", "--loglevel", "INFO"]
    }
    worker-ocr = {
      cpu     = 2048, memory = 4096, min = 0, max = 4, queues = "ocr"
      command = ["celery", "-A", "app.worker", "worker", "-Q", "ocr", "-c", "1", "--loglevel", "INFO"]
    }
    worker-ai = {
      cpu     = 512, memory = 1024, min = 1, max = 4, queues = "ai"
      command = ["celery", "-A", "app.worker", "worker", "-Q", "ai", "-c", "4", "--loglevel", "INFO"]
    }
    beat = {
      cpu     = 256, memory = 512, min = 1, max = 1
      command = ["celery", "-A", "app.worker", "beat", "--loglevel", "INFO", "--schedule", "/tmp/celerybeat-schedule"]
    }
  }
}
variable "log_retention_days" {
  type    = number
  default = 30
}
