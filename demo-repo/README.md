# demo-repo: planted cost issues for CostAware

This is a small **orders API** with its AWS Terraform. The Terraform contains
deliberate over-provisioning so CostAware has something to find. It is demo
input only and is **not meant to be applied**.

## The application

| Piece | Where | Relevant facts |
|---|---|---|
| FastAPI service | `app/main.py` | Orders CRUD + receipt upload |
| DB access | `app/db.py` | SQLAlchemy `create_engine(pool_size=5, max_overflow=5)` |
| Object storage | `app/storage.py` | `boto3` S3 client only |
| Process model | `gunicorn.conf.py`, `Dockerfile` | gunicorn, `workers = 2` |
| Deployment | `terraform/ecs.tf` | ECS Fargate, autoscaling `max_capacity = 2` |
| Lambda | `lambda/receipt_indexer.py` | Parses S3 events, logs one line per object |
| Dependencies | `requirements.txt` | No redis/memcached client, no HTTP client |

### Peak database connection demand

```
(pool_size 5 + max_overflow 5) x 2 gunicorn workers x 2 ECS tasks = 40 connections
```

## Planted issues

| # | Resource | File | Expected rule | Why it's waste |
|---|---|---|---|---|
| 1 | `aws_db_instance.orders` | `terraform/rds.tf` | `rds_oversized` | `db.r6g.2xlarge` (64 GiB) gets a Postgres default `max_connections` at the 5000 cap. Peak demand is 40. Even with 30% headroom (≥ 58 connections), a much smaller class is enough. |
| 2 | `aws_elasticache_cluster.sessions` | `terraform/cache.tf` | `unused_cache` | A `cache.r6g.large` Redis node, but no redis/memcached client appears in the code or `requirements.txt`. |
| 3 | `aws_db_instance.orders_staging` | `terraform/rds.tf` | `nonprod_multi_az` | `multi_az = true` on a DB tagged `environment = "staging"`. Its class (`db.t4g.medium`) is deliberately reasonable, so only this rule should fire. |
| 4 | `aws_nat_gateway.main` (+ `aws_eip.nat`) | `terraform/network.tf` | `nat_gateway_unneeded` | The app only talks to RDS (in the VPC) and S3, which is reachable through the `aws_vpc_endpoint.s3` gateway endpoint. Nothing in the code calls the public internet. |

## Correctly sized: must NOT be flagged

| Resource | File | Why it's fine |
|---|---|---|
| `aws_lambda_function.receipt_indexer` | `terraform/lambda.tf` | `memory_size = 256` for a handler that only parses S3 event JSON and logs. It is under the 1024 MB threshold of `lambda_overprovisioned_memory` and fits the workload. Its use of `urllib.parse` is string decoding, not a network call. |

Things that look like issues but aren't:

- `aws_db_instance.orders` has `multi_az = true`, but it is tagged
  `production`, so `nonprod_multi_az` must not fire for it. Only `rds_oversized`
  applies.

## Notes for the analyzer

- The ECS max task count comes from `aws_appautoscaling_target.api.max_capacity`,
  not `aws_ecs_service.api.desired_count` (which is 1).
- The gunicorn worker count comes from `gunicorn.conf.py`.
