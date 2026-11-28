resource "aws_db_subnet_group" "main" {
  name       = "${local.app}-db"
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_security_group" "db" {
  name   = "${local.app}-db"
  vpc_id = aws_vpc.main.id

  ingress {
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.api.id]
  }
}

# PLANTED ISSUE: db.r6g.2xlarge (8 vCPU, 64 GiB) for an app whose peak demand
# is 40 connections: (pool_size 5 + max_overflow 5) x 2 workers x 2 tasks.
resource "aws_db_instance" "orders" {
  identifier             = "${local.app}-prod"
  engine                 = "postgres"
  engine_version         = "16.3"
  instance_class         = "db.r6g.2xlarge"
  allocated_storage      = 100
  storage_type           = "gp3"
  db_name                = "orders"
  username               = "orders_admin"
  password               = var.db_password
  multi_az               = true
  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  skip_final_snapshot    = false

  tags = {
    environment = "production"
  }
}

# PLANTED ISSUE: Multi-AZ on a staging database. The instance class is
# reasonable; only the standby replica is wasted spend.
resource "aws_db_instance" "orders_staging" {
  identifier             = "${local.app}-staging"
  engine                 = "postgres"
  engine_version         = "16.3"
  instance_class         = "db.t4g.medium"
  allocated_storage      = 20
  storage_type           = "gp3"
  db_name                = "orders"
  username               = "orders_admin"
  password               = var.db_password
  multi_az               = true
  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  skip_final_snapshot    = true

  tags = {
    environment = "staging"
  }
}
