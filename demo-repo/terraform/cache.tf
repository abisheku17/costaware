resource "aws_elasticache_subnet_group" "main" {
  name       = "${local.app}-cache"
  subnet_ids = aws_subnet.private[*].id
}

# PLANTED ISSUE: a Redis node the application never connects to (there is no
# redis client in requirements.txt or anywhere in the code).
resource "aws_elasticache_cluster" "sessions" {
  cluster_id           = "${local.app}-sessions"
  engine               = "redis"
  engine_version       = "7.1"
  node_type            = "cache.r6g.large"
  num_cache_nodes      = 1
  parameter_group_name = "default.redis7"
  port                 = 6379
  subnet_group_name    = aws_elasticache_subnet_group.main.name

  tags = {
    environment = "production"
  }
}
