# AGENTS.md

Guidance for AI coding agents working in `google-cloud-github-runner` — a self-hosted GitHub Actions Runners manager that provisions ephemeral Google Compute Engine (GCE) VMs via a Flask app on Cloud Run.

## Repository Layout

- `run.py`: Application entry point (`gunicorn run:app` in production, `Dockerfile` uses Python 3.14-alpine).
- `app/`: Flask application (`create_app()` factory in `app/__init__.py`).
  - `app/routes/webhook.py`: `POST /webhook` handler (`ping` and `workflow_job` events).
  - `app/routes/setup.py`: `/setup` GitHub App Manifest setup routes (`/`, `/callback`, `/complete`, `/trigger-restart`) protected by HTTP Basic Auth (`SETUP_USERNAME` / `SETUP_PASSWORD`, defaulting to `cloud` / `GOOGLE_CLOUD_PROJECT`).
  - `app/services/webhook_service.py`: Validates payloads and orchestrates runner creation (with GitHub registration rollback on GCE failure) and cleanup.
  - `app/services/config_service.py`: Reads/writes GitHub App credentials via GCP Secret Manager on Cloud Run (`K_SERVICE` set) or local `.env` + `github-private-key.pem`.
  - `app/services/github_service.py`: GitHub App manifest generation and OAuth manifest code exchange.
  - `app/clients/gcloud_client.py`: Regional GCE instance template discovery, VM creation, and VM deletion.
  - `app/clients/github_client.py`: GitHub App JWT/installation token auth, org runner group resolution (`GITHUB_RUNNER_GROUP`), JIT runner config generation, and runner deletion.
  - `app/utils/security.py`: HMAC-SHA256 `X-Hub-Signature-256` webhook verification.
  - `app/templates/`, `app/static/`: Jinja2 HTML templates (with minimal inline JS) and static assets.
- `gcp/`: Terraform IaC (`>= 1.13.0`, Cloud Foundation Fabric modules) for Cloud Run, Compute Engine templates/images, Secret Manager (`github-app-id`, `github-installation-id`, `github-private-key`, `github-webhook-secret`), Cloud Build, Artifact Registry, VPC/Cloud NAT/Firewall, GCS, and IAM. Contains `gcp/startup/install.sh` and `*.template.*` files.
- `tests/`: Pytest suite split into `tests/unit/`, `tests/integration/`, and shared `tests/conftest.py`.
- `tools/`: Local developer/admin utilities (`gce.py`, `assign-iam-roles.sh`, `build-podman.sh`).

## Core Workflows & Invariants

### Runner Lifecycle
1. **`workflow_job.queued`**: Signature is verified, payload is validated, and job labels are scanned for the first `gcp-*` label or `dependabot` (case-insensitive).
2. **Template lookup**: `GCloudClient.find_template()` replaces `.` with `-` and matches regional GCE instance templates against `^<prefix>-\d{14,}[a-z0-9]*$`.
3. **JIT registration & VM creation**: `GitHubClient.generate_jit_config()` registers one ephemeral runner (org-scoped when `organization.login` is present, otherwise repo-scoped) using `instance_name` (`gcp-runner-<16-hex>` or `gcp-runner-dependabot-<16-hex>`). `GCloudClient.create_runner_instance()` boots the VM with `run.sh --jitconfig <quoted-config>`. If VM creation raises, `WebhookService` deletes the GitHub runner registration to prevent orphans.
4. **`workflow_job.completed`**: `WebhookService` deletes the GCE instance by `workflow_job.runner_name` only when it starts with `gcp-runner-`.

### Guardrails
- **Cloud Run (`gcp/cloud-run.tf`)**: Keep `memory = "512Mi"` (required by Gen2), `min_instance_count >= 1` (avoids GitHub webhook timeouts), and explicit `cpu_idle = true` inside `resources` (omitting `cpu_idle` when `resources` is set implicitly enables instance-based billing).
- **Security**: Keep `debug=False`, use `shlex.quote` for startup script arguments, use `hmac.compare_digest` / `secrets.compare_digest` for secret comparisons, never log raw webhook payloads or secrets, and never commit `.env` or `*.pem` files.
- **Scope (`CONTRIBUTING.md`)**: Keep changes small, focused, and simple — avoid unrelated refactors, reformatting, or new dependencies unless requested.
- **Formatting (`.editorconfig`)**: LF line endings, UTF-8, no trailing whitespace, 4 spaces for `.py`/`.html`, 2 spaces for `.tf`/`.tfvars`/`.yml`/`.md`, tabs for `.sh`.

## Verification & Checks

Run the checks matching `.github/workflows/ci.yml` after making changes.

### Python (3.14)
```bash
# Install dependencies (if needed)
pip install -r requirements.txt -r requirements-dev.txt

# Lint (max line length 127, W292 and W503 ignored)
flake8 --ignore=W292,W503 --max-line-length=127 --show-source --statistics \
  *.py app/*.py app/routes/*.py app/services/*.py app/clients/*.py app/utils/*.py \
  tests/*.py tests/integration/*.py tests/unit/*.py

# Run all tests (pytest.ini already enables -v and --cov=app)
python -m pytest tests/

# Run a targeted test suite or file
python -m pytest tests/unit/test_routes_webhook.py
python -m pytest tests/integration/
```
Add or update unit/integration tests in `tests/` for new behavior or bug fixes.

### Terraform (`gcp/`)
```bash
terraform fmt -recursive -check -diff gcp
terraform -chdir=gcp init -backend=false && terraform -chdir=gcp validate
tflint --chdir gcp
tfsec gcp
```

### Bash / Shell Scripts
```bash
shellcheck tools/*.sh && shellcheck gcp/*.sh && shellcheck gcp/startup/*.sh
```

### Docker
```bash
docker build -t google-cloud-github-runner .
```
