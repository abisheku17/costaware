variable "db_password" {
  description = "Master password for the orders Postgres databases."
  type        = string
  sensitive   = true
}

variable "api_image" {
  description = "Container image for the orders API."
  type        = string
  default     = "public.ecr.aws/example/orders-api:latest"
}
