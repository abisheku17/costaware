# CostAware User Guide

CostAware reads your **Terraform** and your **Python application code** together, finds AWS resources that are
bigger or more expensive than the app actually needs, estimates the monthly savings, and proposes a checked
Terraform change. It runs from the command line, as a GitHub Action on pull requests, or as an HTTP API.

**Contents**
1. [Before you start](#1-before-you-start)
2. [Install](#2-install)
3. [Tutorial: your first run (5 minutes, no API key)](#3-tutorial-your-first-run)
4. [Analyze your own project](#4-analyze-your-own-project)
5. [Reading the results](#5-reading-the-results)
6. [Run it on GitHub pull requests](#6-run-it-on-github-pull-requests)
7. [Run it as an HTTP API](#7-run-it-as-an-http-api)
8. [What CostAware checks](#8-what-costaware-checks)
9. [Current restrictions](#9-current-restrictions)
10. [Command and setting reference](#10-command-and-setting-reference)
11. [Troubleshooting](#11-troubleshooting)
12. [FAQ](#12-faq)

---

## 1. Before you start

### Required

| What | Why | Check |
|---|---|---|
| **Python 3.11 or newer** | CostAware is a Python program | `python --version` |
| **Git** | to download CostAware | `git --version` |
| **An Anthropic API key** | to read *your* application code (not needed for the demo) | get one at console.anthropic.com |

### Optional

| What | What it adds |
|---|---|
| **Terraform CLI** (any recent 1.x) | Patches are checked with `terraform fmt` and `terraform validate`. Without it, patches are marked *unverified* instead of *validated*. |
| **A GitHub repository** | Automatic comments on every pull request. |

### What your project must look like

CostAware gives useful results when your project has:

- **Terraform** files (`.tf`) for **AWS**, in one folder.
- A **Python** backend (FastAPI, Flask, Django, scripts, Lambda handlers...).
- Resources of the supported types: RDS databases, ElastiCache, NAT gateways, ECS services, Lambda functions.

If your backend is written in another language (Node.js, Java, Go...), see [Restrictions](#9-current-restrictions).

---

## 2. Install

Install CostAware in its **own folder**. You do not copy it into the project you want to analyze; you point it at
that project later.

**Windows (PowerShell)**
```powershell
git clone https://github.com/abisheku17/costaware.git
cd costaware
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
```

**macOS / Linux**
```bash
git clone https://github.com/abisheku17/costaware.git
cd costaware
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

**Check the install:**
```bash
pytest
```
You should see 184 tests pass. One more test runs the real Terraform CLI and is skipped unless Terraform is
installed.

**Install without cloning (analysis only).** To analyze your own projects you can install straight from GitHub;
the price list is included in the package:
```bash
pip install git+https://github.com/abisheku17/costaware.git
```
This gives you `analyze`, `resources`, `inspect-code` and the HTTP API. The `demo` command and the tests need
the cloned repository, because `demo-repo/` and `tests/` are not part of the package. Every new terminal needs the
virtual environment activated again (`.venv\Scripts\activate` or `source .venv/bin/activate`).

---

## 3. Tutorial: your first run

CostAware ships with `demo-repo/`, a small orders API with four planted cost problems. The demo uses a saved LLM
answer, so it needs **no API key and no internet**.

### Step 1: run the demo
```bash
python -m costaware demo
```

You will see something like:
```
CostAware: 4 findings, $1,317.03/mo potential savings ($1,621.92 -> $304.89 for flagged resources)

  #  RULE                  RESOURCE                          CONF      CURRENT  PROPOSED      SAVES  PATCH
  1  rds_oversized         aws_db_instance.orders            medium  $1,335.54   $255.14  $1,080.40  unverified
  2  unused_cache          aws_elasticache_cluster.sessions  high      $150.38     $0.00    $150.38  unverified
  3  nonprod_multi_az      aws_db_instance.orders_staging    high       $99.50    $49.75     $49.75  unverified
  4  nat_gateway_unneeded  aws_nat_gateway.main              high       $36.50     $0.00     $36.50  unverified
```
followed by one section per finding with the explanation and the exact `file:line` evidence.

### Step 2: read one finding
Take finding 1. CostAware worked out, from the code:
- `demo-repo/app/db.py:16`: each process keeps up to 5 + 5 = **10** database connections,
- `demo-repo/gunicorn.conf.py:3`: **2** worker processes per container,
- `demo-repo/terraform/ecs.tf`: at most **2** containers (autoscaling max),

so peak demand is 10 x 2 x 2 = **40 connections**. A `db.r6g.2xlarge` allows about 5,000; with 30% headroom
the database needs only 58. The database is tagged `environment = "production"`, so CostAware skips burstable
`db.t*` classes and proposes the cheapest non-burstable class that fits, `db.m6g.large` (~811 connections),
saving $1,080.40/mo. The finding says so:

```
   ... and costs $255.14/mo instead of $1,335.54/mo. Burstable (db.t*) classes were not considered
   because the environment is production (tag environment = "production"); they can be throttled
   when CPU credits run out. ...
   terraform  demo-repo/terraform/rds.tf:24  instance_class = db.r6g.2xlarge (default max_connections ~5000)
   terraform  demo-repo/terraform/ecs.tf:74  aws_ecs_service.api autoscales to max_capacity = 2 tasks
   code       demo-repo/app/db.py:16         create_engine(DATABASE_URL, pool_size=5, max_overflow=5, pool_pre_ping=True)
   code       demo-repo/gunicorn.conf.py:3   workers = 2
```

### Step 3: see the proposed Terraform changes
```bash
python -m costaware demo --diff
```
Each finding now shows a diff, for example:
```diff
-  instance_class         = "db.r6g.2xlarge"
+  instance_class         = "db.m6g.large"
```
Resources that should be removed are **commented out with an explanation**, never deleted, so they are easy to
restore.

### Step 4: produce the pull-request comment
```bash
python -m costaware demo --markdown comment.md
```
Open `comment.md` to see exactly what CostAware would post on a GitHub pull request.

### Step 5: look at the inputs separately (optional)
```bash
python -m costaware resources --tf-dir demo-repo/terraform        # every resource and its monthly cost
python -m costaware inspect-code --code-dir demo-repo --mock-llm  # what was learned from the code (JSON)
```

`demo-repo/README.md` lists the four planted problems and the one correctly sized resource (a Lambda) that
CostAware must **not** flag.

---

## 4. Analyze your own project

### Step 1: set your API key
```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-..."     # Windows PowerShell
```
```bash
export ANTHROPIC_API_KEY="sk-ant-..."     # macOS / Linux
```
The key is read from the environment only; never put it in a file you commit.

### Step 2: find your two folders
- `--tf-dir`: the folder that **directly contains** your `.tf` files (for example `infra/` or `terraform/prod/`).
- `--code-dir`: the root of your **Python** application.

### Step 3: run
```bash
python -m costaware analyze --tf-dir C:\work\my-app\infra --code-dir C:\work\my-app --patch --diff
```

Useful variations:

| Goal | Command |
|---|---|
| Findings only, no patches | `analyze --tf-dir X --code-dir Y` |
| Findings + patches + diffs | `analyze --tf-dir X --code-dir Y --patch --diff` |
| Save the PR comment | add `--markdown comment.md` |
| Full machine-readable report | add `--json` |
| Just the cost of each resource | `resources --tf-dir X` |
| Just what was read from the code | `inspect-code --code-dir Y` |

### Step 4: before applying a suggestion
Read the explanation and evidence of each finding, check your monitoring (CPU, memory, connections) for resized
databases, and apply the change through your normal Terraform review and `terraform plan`. CostAware never runs
`terraform apply` and never touches your AWS account.

---

## 5. Reading the results

### Each finding contains
| Field | Meaning |
|---|---|
| **Rule** | which check found it (see [section 8](#8-what-costaware-checks)) |
| **Resource** | the Terraform address, e.g. `aws_db_instance.orders` |
| **Confidence** | **high**: clear evidence. **medium**: likely, but check before applying. **low**: weak evidence. |
| **Current / Proposed / Saves** | estimated monthly cost in USD from the price snapshot |
| **Evidence** | `terraform  file:line` and `code  file:line` showing *why* |
| **Explanation** | the reasoning in plain English |

### Patch status
| Status | Meaning |
|---|---|
| **validated** | Every check passed, including `terraform fmt` and `terraform validate`. |
| **unverified** | Every check passed except `terraform fmt`/`validate`, which need the Terraform CLI (not installed). |
| **failed** | The patch broke something (the reason is shown). It is reported but not suggested. |

Checks performed on a temporary copy of your Terraform (your files are never modified):
the patch applies cleanly, the result parses, nothing references a removed resource, `terraform fmt -check`,
`terraform init -backend=false` + `terraform validate`, the re-priced savings match, the finding is resolved,
no new findings appear, and no safety rule is newly broken (for example "a database keeps 30% connection headroom").

### About the dollar amounts
Prices come from `costaware/data/pricing.json`, an **approximate us-east-1 snapshot** at 730 hours per month. They exclude
usage-based charges (data transfer, NAT data processing, backups, requests). Treat them as estimates, not a bill.

---

## 6. Run it on GitHub pull requests

The workflow `.github/workflows/costaware.yml` runs on every pull request that changes a `.tf` or `.py` file.
It keeps **one** summary comment up to date and adds one-click "suggestion" review comments on changed lines.

### Setup (in the CostAware repository itself)
1. Push the repository to GitHub.
2. **Settings -> Secrets and variables -> Actions**:

   | Type | Name | Value |
   |---|---|---|
   | Secret | `ANTHROPIC_API_KEY` | your key |
   | Variable (optional) | `COSTAWARE_TF_DIR` | Terraform folder (default `demo-repo/terraform`) |
   | Variable (optional) | `COSTAWARE_CODE_DIR` | code folder (default `demo-repo`) |
   | Variable (optional) | `COSTAWARE_MODEL` | model name (default `claude-opus-5-5`) |
   | Variable (optional) | `COSTAWARE_MOCK_LLM` | `1` = demo without an API key (demo-repo only) |

3. **Settings -> Actions -> General -> Workflow permissions**: allow read and write if your organization defaults
   to read-only.
4. Open a pull request that changes a `.tf` or `.py` file. The comment appears within a few minutes.

### Notes
- Pushing directly to `main` does not trigger it; only pull requests do.
- Pull requests from **forks are skipped** (they cannot read your secret).
- Suggestion comments appear only on lines that are part of the pull request's diff; everything else is in the
  summary comment.
- The workflow installs CostAware from the same repository. Using it on a *different* repository currently means
  copying the workflow there and adding a step that checks out and installs CostAware.

---

## 7. Run it as an HTTP API

```bash
uvicorn api.main:app --port 8000
```
Interactive docs: http://localhost:8000/docs

**Analyze a folder on the server** (must be inside `COSTAWARE_API_ROOT`, default: the current folder):
```bash
curl -X POST http://localhost:8000/analyze -H "Content-Type: application/json" \
     -d '{"repo_path": "demo-repo", "tf_dir": "terraform", "code_dir": ".", "patch": true}'
```

**Upload a zip of a project:**
```bash
curl -X POST http://localhost:8000/analyze -F "file=@my-app.zip" -F "tf_dir=infra" -F "code_dir=."
```

The response is the full report as JSON. Upload limits: 50 MB zip, 200 MB uncompressed, 5,000 files; symlinks
and paths that escape the archive are rejected. The API has **no authentication**; run it only on a trusted
network.

---

## 8. What CostAware checks

| Rule | Flags | How it decides | Never flags when |
|---|---|---|---|
| `rds_oversized` | RDS database far bigger than needed for its connections | (pool_size + max_overflow) x workers per container x max ECS tasks, plus 30% headroom, vs the class's default `max_connections` (PostgreSQL: memory / 9,531,392, max 5,000; MySQL/MariaDB: memory / 12,582,880). Burstable `db.t*` classes are proposed only for dev/staging databases | no cheaper class keeps 30% headroom (production/unknown: no cheaper *non-burstable* class); the DB isn't used by an ECS task definition; pool/worker settings can't be found |
| `unused_cache` | ElastiCache cluster/replication group | no `redis` / `memcached` client imported anywhere in the Python code | any cache client is imported; no Python files were found |
| `nonprod_multi_az` | Multi-AZ or provisioned IOPS (io1/io2) on a database | environment tag (`environment`, `env`, `stage`, `tier`) or name says dev / staging / test / qa / uat / sandbox... | the environment is production or unknown |
| `nat_gateway_unneeded` | NAT gateway (and its Elastic IP) | no HTTP client imports, no calls to public URLs, and every AWS service the code uses has a VPC endpoint | any HTTP client is imported; an AWS service has no VPC endpoint; no Python files were found |
| `lambda_overprovisioned_memory` | Lambda with 1,024 MB or more | the handler's work is classified as lightweight; suggests 512 MB | the handler is moderate/heavy or can't be identified |

**How the code is read:** imports and `boto3.client("...")` calls are found with Python's own parser (no AI), so
"is there a Redis client?" is never an AI guess. The AI (Claude) only extracts settings such as pool sizes, worker
counts and outbound URLs, and every answer must cite a `file:line` that really exists or it is rejected.

---

## 9. Current restrictions

CostAware is a prototype. Know these limits before relying on it.

### Application code
- **Python only.** JavaScript/TypeScript (React, Node.js), Java, Go, .NET and others are not read. On such a
  project the Terraform is still parsed and priced, but the code-based rules stay silent (they refuse to guess).
- **Mixed-language repos:** if the backend is not Python but a few Python scripts exist, point `--code-dir` at a
  folder that contains only the real Python backend, otherwise the cache and NAT rules may judge from the wrong code.
- Skipped automatically: virtual environments, `node_modules`, `tests`/`test` folders, `test_*.py`, migrations,
  `build`/`dist`. Files larger than 200 KB or not UTF-8 are skipped with a warning.
- Total code size is limited to about **600,000 characters**; larger projects are refused (point `--code-dir` at
  the backend folder).
- Connection pools are recognised in SQLAlchemy-style code; workers in gunicorn/uvicorn-style configuration.

### Terraform
- **AWS only**, and prices for **us-east-1 only** (other regions are priced as if us-east-1).
- Only `.tf` files **directly inside** `--tf-dir` are read; **subfolders and `module` blocks are not followed**.
- Values are resolved from literals, `locals`, variable defaults, `terraform.tfvars` and `*.auto.tfvars`. Values
  from modules, remote state, data sources or `-var` flags are unknown and those checks are skipped.
- Flagged resource types: `aws_db_instance` (PostgreSQL, MySQL), `aws_elasticache_cluster`,
  `aws_elasticache_replication_group`, `aws_nat_gateway`, `aws_ecs_service` + `aws_ecs_task_definition`,
  `aws_lambda_function`. Other resources are listed and priced where possible but never flagged.
- Priced instance classes: RDS `db.t3`, `db.t4g`, `db.m5`, `db.m6g`, `db.r5`, `db.r6g` (common sizes) and
  ElastiCache `cache.t3`, `cache.t4g`, `cache.m5`, `cache.m6g`, `cache.r5`, `cache.r6g`. Unknown classes show as
  "unknown" with a warning.

### Decisions and prices
- RDS sizing looks at **connection capacity only**, not CPU, memory or IOPS; check real metrics before applying.
- **Burstable classes** (`db.t3`, `db.t4g`) are proposed **only for dev/staging databases**, recognised from an
  `environment` / `env` / `stage` / `tier` tag or from the name. Production databases, and databases whose
  environment can't be determined, are only moved to non-burstable classes (`db.m*`, `db.r*`), because burstable
  classes are throttled when CPU credits run out. A production database already on a burstable class is not
  flagged, since every allowed alternative costs more. Tag non-production databases to get the cheaper suggestions.
- `max_connections` uses AWS's default formulas (PostgreSQL vs MySQL/MariaDB) applied to 90% of the class's
  memory, so it is slightly conservative. A custom parameter group that sets `max_connections` is not read.
- Aurora, SQL Server and Oracle databases are not supported.
- Prices are an approximate snapshot without usage-based charges.
- Demo mode (`--mock-llm` / `COSTAWARE_MOCK_LLM=1`) only works on `demo-repo`.

### Operation
- Real analysis sends your Python source code to the Anthropic API. Make sure that is allowed for your codebase.
- Never applies changes; it only proposes them.
- The HTTP API has no authentication.

---

## 10. Command and setting reference

### Commands
| Command | Purpose | Options |
|---|---|---|
| `python -m costaware demo` | analyze `demo-repo` offline | `--diff`, `--markdown FILE`, `--live` (use the real AI) |
| `python -m costaware analyze` | analyze a project | `--tf-dir DIR` (required), `--code-dir DIR` (required), `--patch`, `--diff`, `--json`, `--markdown FILE`, `--pricing FILE`, `--mock-llm` |
| `python -m costaware resources` | list resources with monthly cost | `--tf-dir DIR` (required), `--pricing FILE` |
| `python -m costaware inspect-code` | show requirements read from the code | `--code-dir DIR` (required), `--mock-llm` |

`analyze` also has `--review-json`, `--diff-base`, `--head-sha` and `--existing-comments`, used by the GitHub
workflow. Add `--help` to any command for details. Exit code is `0` on success and `1` on error.

### Environment variables
| Variable | Purpose | Default |
|---|---|---|
| `ANTHROPIC_API_KEY` | API key for code analysis | - (required for real analysis) |
| `COSTAWARE_MODEL` | Claude model to use | `claude-opus-5-5` |
| `COSTAWARE_MOCK_LLM` | `1` = use the saved demo answer instead of the API | off |
| `COSTAWARE_MOCK_FIXTURE` | path to a different saved answer | built-in demo fixture |
| `COSTAWARE_PRICING` | path to a different price list | bundled `costaware/data/pricing.json` |
| `COSTAWARE_TERRAFORM` | path to the Terraform binary | `terraform` on PATH |
| `COSTAWARE_TF_PLUGIN_CACHE` | provider download cache for validation | system temp folder |
| `COSTAWARE_API_ROOT` | folder the HTTP API may read `repo_path` from | current folder |

---

## 11. Troubleshooting

| Message | Cause | Fix |
|---|---|---|
| `error: --tf-dir X: directory not found` | wrong path | check the folder exists; use the folder that directly contains the `.tf` files |
| `X.tf:12:5: invalid HCL (...)` | syntax error in that Terraform file | fix the file at that line (`terraform fmt` helps) |
| message about `ANTHROPIC_API_KEY` / authentication | key missing or invalid | set the key in this terminal, or use `--mock-llm` for the demo |
| `mock LLM fixture does not match this code` | mock mode used on a project other than demo-repo | remove `--mock-llm` / unset `COSTAWARE_MOCK_LLM` and use an API key |
| `pricing file not found` | the file given with `--pricing` / `COSTAWARE_PRICING` doesn't exist | check the path, or unset it to use the bundled price list |
| `warning: no Python files found; skipped LLM extraction` | `--code-dir` has no Python code | point it at the Python backend; non-Python code isn't supported |
| code is too large / refused | more than ~600k characters of code | point `--code-dir` at the backend folder only |
| `warning: no RDS pricing for ...` / cost "unknown" | instance class not in the snapshot | add it to a copy of the price list (see FAQ) or ignore |
| patches are all *unverified* | Terraform CLI not installed | install Terraform or set `COSTAWARE_TERRAFORM` |
| no findings on a real project | resources are in modules/subfolders, values come from outside, or the code isn't Python | see [restrictions](#9-current-restrictions); `resources` and `inspect-code` show what was read |
| no comment on the pull request | missing secret, fork PR, read-only workflow token, or the PR changed no `.tf`/`.py` file | check the Actions log of the run |
| `ModuleNotFoundError: costaware` | virtual environment not active | activate `.venv` again |
| `demo-repo not found` | CostAware was installed from GitHub without cloning | clone the repository to run the demo |

---

## 12. FAQ

**Does CostAware change my infrastructure?**
No. It reads files and proposes changes; you decide what to apply.

**Is my code sent anywhere?**
During real analysis, the Python files (after the skips above) are sent to the Anthropic API. Terraform files,
prices and decisions stay local. Demo mode sends nothing.

**Can the AI make up a finding?**
The AI does not decide findings. It only extracts facts, each of which must point to a real `file:line`; the
decisions, prices and safety checks are ordinary Python code covered by tests.

**Why did it skip my database?**
`rds_oversized` only sizes databases it can tie to an ECS task definition and whose connection settings it can
find. When it can't calculate demand, it stays silent rather than guessing. A production (or untagged) database
on a burstable class is also left alone, because every allowed alternative costs more.

**Why `db.m6g.large` and not a cheaper `db.t4g` class?**
The database is production or its environment is unknown, so burstable classes are excluded. Tag a dev or
staging database with `environment = "staging"` (or similar) and burstable classes will be considered.

**Can I change the prices or the region?**
Copy `costaware/data/pricing.json`, edit the numbers and pass `--pricing my-prices.json` (or set `COSTAWARE_PRICING`). The
region label is informational; the rules use whatever prices the file contains.

**How do I add support for another language?**
Only `costaware/code_analyzer.py` is language-specific. The rules read a language-neutral summary
(`AppRequirements`), so a new language needs a new extractor, not new rules.
