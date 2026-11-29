# CostAware

Finds AWS resources that are over-provisioned **relative to what the application code actually needs**, prices the
waste, and proposes a validated Terraform patch as a pull-request comment.

New here? Read the **[User Guide](docs/USER_GUIDE.md)**: prerequisites, a step-by-step tutorial, every command,
current restrictions and troubleshooting.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"                             # the one setup command
python -m costaware demo                            # offline demo on demo-repo/ (mock LLM)
pytest                                              # 180+ tests, fully offline
```

Real analysis: set `ANTHROPIC_API_KEY` (model from `COSTAWARE_MODEL`, default `claude-opus-5-5`) and run
`python -m costaware analyze --tf-dir infra/ --code-dir . --patch [--diff] [--markdown comment.md]`.
Install the Terraform CLI to enable `fmt`/`validate` checks; without it patches are reported as *unverified*.

## Architecture

```
.tf files  ─► terraform_parser ─► Resources ───────┐
                                                   ├─► rules/ (5 pure functions) ─► Findings
app code   ─► code_analyzer ─► AppRequirements ────┘          ▲                        │
              ├ AST pre-pass: imports, boto3 clients   pricing.py + data/pricing.json  ▼
              └ LLM: pools, workers, endpoints (JSON)                       patcher ─► validator ─► reporter
                                                                   (temp copy: terraform fmt/validate,
                                                                    re-price, re-run rules + safety checks)
```

**The LLM extracts and explains; deterministic code decides and verifies.**

- `code_analyzer` sends line-numbered source to the LLM and accepts only JSON that validates against a pydantic
  schema *and* whose every `file:line` exists; otherwise it retries once. Imports are scanned with `ast`, so
  "is there a redis/HTTP client?" never depends on the LLM.
- `rules/` compare requirements with resources; all money comes from `pricing.py`. Every finding carries
  Terraform and code evidence, a confidence level and a machine-readable `proposed_change`.
- `patcher` turns that into a minimal edit (attribute change, or the resource commented out with an explanation).
  `validator` applies it to a temp copy and checks: parse, no dangling references, `terraform fmt -check`,
  `init -backend=false` + `validate`, re-priced savings match, finding resolved, no new findings, and no rule's
  safety invariant (e.g. "DB keeps 30% connection headroom") newly violated.
- `reporter` renders the PR comment; `pipeline.run_analysis` is shared by the CLI and the API.

| Rule | Flags | Never flags when |
|---|---|---|
| `rds_oversized` | DB class far above (pool_size + max_overflow) × workers × ECS max tasks; burstable `db.t*` only for dev/staging | no cheaper class keeps ≥30% headroom |
| `unused_cache` | ElastiCache with no redis/memcached import | any cache client is imported |
| `nonprod_multi_az` | Multi-AZ / provisioned IOPS on dev/staging DBs | environment is production |
| `nat_gateway_unneeded` | NAT gateway when code makes no internet calls | an HTTP client is imported or an AWS service lacks a VPC endpoint |
| `lambda_overprovisioned_memory` | ≥1024 MB Lambda with a lightweight handler | handler is moderate/heavy or unknown |

## Interfaces

- **CLI** — `demo`, `analyze`, `resources` (every resource with its cost), `inspect-code` (extracted requirements).
- **GitHub Action** — `.github/workflows/costaware.yml` runs on PRs touching `.tf`/`.py`, keeps one summary comment
  up to date and posts one-click suggestion review comments on lines in the PR diff. Needs the
  `ANTHROPIC_API_KEY` secret; set `COSTAWARE_TF_DIR` / `COSTAWARE_CODE_DIR` repository variables for your layout.
- **HTTP** — `uvicorn api.main:app`, then `POST /analyze` with JSON `{"repo_path": ...}` (inside
  `COSTAWARE_API_ROOT`) or a multipart `.zip` upload; returns the report JSON. Docs at `/docs`.

## Limits (prototype)

Python apps only; us-east-1 only; prices are an **approximate snapshot** and exclude usage-based charges. RDS
sizing looks at connection capacity only — check CPU/memory metrics before applying. `demo-repo/README.md` lists the
planted issues the demo should find.
