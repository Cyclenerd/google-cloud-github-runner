# Tools for local development

## build-podman.sh

Builds the GitHub Actions Runners manager container image using Podman.

```bash
./build-podman.sh
```

## gce.py

CLI script to manually create and delete runner instances on Google Cloud Platform.
This tool is useful for testing instance creation and deletion logic without triggering the full webhook flow.

**Prerequisites:**
- Install Python dependencies: `pip install -r requirements.txt` (from the project root)
- Set environment variables: `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_ZONE`
- Ensure you have proper GCP credentials configured (e.g., via `gcloud auth application-default login`)

**Usage:**

Create a runner instance:
```bash
./gce.py create --jit-config [encoded-jit-config] --name [runner-name] --template [template-name]
```

Example:
```bash
JIT=$(gh api -X POST orgs/myorg/actions/runners/generate-jitconfig \
  -f name=gcp-runner-manual01 -F runner_group_id=1 -f 'labels[]=gcp-ubuntu-24.04' --jq .encoded_jit_config)
./gce.py create --jit-config "$JIT" --name gcp-runner-manual01 --template gcp-ubuntu-24.04
```

Delete a runner instance:
```bash
./gce.py delete --instance [instance-name]
```

Example:
```bash
./gce.py delete --instance runner-a1b2c3d4
```