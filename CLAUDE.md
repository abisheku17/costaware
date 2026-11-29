# CostAware: Application-Aware IaC Cost-Refactoring Engine

## What it does
A tool that runs on GitHub Pull Requests. It analyzes Terraform configs AND the
application source code together, finds AWS resources that are over-provisioned
relative to what the app actually needs, estimates the monthly savings, generates
a validated Terraform patch, and posts it as a PR comment.

## Core design principle
The LLM extracts and explains; deterministic code decides and verifies.
- The LLM reads application code and outputs STRUCTURED JSON of app requirements.
- Python rules (not the LLM) compare requirements against Terraform resources.
- Python (not the LLM) does all cost arithmetic from a local pricing dataset.
- The LLM drafts patches and explanations; Python validates every patch.

## Tech stack
Python 3.11, FastAPI, python-hcl2 (Terraform parsing), Anthropic Python SDK
(model name from env var COSTAWARE_MODEL), pydantic for all data models,
pytest, Terraform CLI for validation, GitHub Actions.

## Project structure
```
costaware/            core package
  models.py           pydantic models (Resource, AppRequirements, Finding, Patch, Report)
  terraform_parser.py parse .tf files into Resource models
  code_analyzer.py    LLM-based extraction of AppRequirements from Python code
  pricing.py          monthly cost lookup from costaware/data/pricing.json
  rules/              one module per detection rule
  patcher.py          generate Terraform patches for findings
  validator.py        terraform fmt/validate on patched copy + re-check rules
  reporter.py         render Markdown PR comment
  github.py           PR diff lines + review comments with suggestion blocks
  pipeline.py         run_analysis(): parse -> analyze -> rules -> patch -> validate
  cli.py              `python -m costaware analyze --tf-dir X --code-dir Y` (also demo, resources, inspect-code)
api/main.py           FastAPI app exposing the same analysis over HTTP
costaware/data/pricing.json  controlled AWS pricing snapshot, us-east-1 only
demo-repo/            sample app + Terraform with planted mismatches
tests/
```

## Scope (hackathon prototype)
- Python application code only.
- Resource types: aws_db_instance, aws_elasticache_cluster /
  aws_elasticache_replication_group, aws_nat_gateway, aws_ecs_service +
  aws_ecs_task_definition, aws_lambda_function.
- Region: us-east-1 only.

## Detection rules
1. **unused_cache**: ElastiCache provisioned but no redis/memcached client in code.
2. **rds_oversized**: compute total peak DB connections =
   pool_size + max_overflow, times workers per container, times ECS max task count.
   Compare to the instance's default max_connections (Postgres default is
   derived from instance memory). Suggest the cheapest smaller class that still
   leaves 30% headroom. NEVER suggest a class below the computed demand.
   Burstable classes (db.t*) only for dev/staging, never for production or unknown environments.
3. **nonprod_multi_az**: Multi-AZ or provisioned IOPS in an environment whose
   name/tags indicate dev/staging.
4. **nat_gateway_unneeded**: NAT gateway exists but code makes no outbound
   internet calls (only AWS services reachable via VPC endpoints, or none).
5. **lambda_overprovisioned_memory**: Lambda memory >= 1024 MB for a handler
   doing lightweight work.

## Every Finding must include
rule id, resource address, confidence (high/medium/low), current monthly cost,
proposed monthly cost, savings, evidence from Terraform (file:line), evidence
from code (file:line), and a plain-English explanation.

## Conventions
- Type hints everywhere, pydantic models for all data crossing module boundaries.
- Each rule is a pure function: (resources, requirements, pricing) -> list[Finding].
- LLM calls are isolated in code_analyzer.py and patcher.py, with a mock mode
  (COSTAWARE_MOCK_LLM=1) that returns fixtures so tests run offline.
- Pricing values in costaware/data/pricing.json are an approximate snapshot for the
  prototype; label them as such in the PR comment.
- Write tests for every rule.
- Patches are generated deterministically from Finding.proposed_change (no LLM); the
  validator marks them validated / failed / unverified (Terraform CLI unavailable).
