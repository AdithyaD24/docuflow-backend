output "ecr_repository_url" { value = aws_ecr_repository.this.repository_url }
output "cluster_name" { value = aws_ecs_cluster.this.name }
output "service_names" { value = [for s in aws_ecs_service.service : s.name] }
output "migrate_task_definition" { value = aws_ecs_task_definition.migrate.family }
output "alb_dns_name" { value = aws_lb.this.dns_name }
output "alb_arn_suffix" { value = aws_lb.this.arn_suffix }
output "target_group_arn_suffixes" { value = { for k, tg in aws_lb_target_group.web : k => tg.arn_suffix } }
output "app_secret_arn" { value = aws_secretsmanager_secret.app.arn }
output "private_subnet_ids" { value = var.private_subnet_ids }
output "app_security_group_id" { value = var.app_security_group_id }
