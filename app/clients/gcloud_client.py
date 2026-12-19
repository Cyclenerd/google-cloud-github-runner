"""
Google Cloud Client for managing GCE instances.
"""
import logging
import os
from collections import Counter
import re
import uuid
import shlex
import google.cloud.compute_v1 as compute_v1

logger = logging.getLogger(__name__)


class GCloudClient:
    """Client for interacting with Google Cloud Compute Engine API."""

    def __init__(self):
        """Initialize GCloudClient with project and zone configuration."""
        self.project_id = os.environ.get('GOOGLE_CLOUD_PROJECT')
        self.zone = os.environ.get('GOOGLE_CLOUD_ZONE', 'us-central1-a')
        self.region = '-'.join(self.zone.split('-')[:-1])

        if not self.project_id:
            logger.warning("GOOGLE_CLOUD_PROJECT not set. GCloudClient will not work correctly.")

        # https://docs.cloud.google.com/python/docs/reference/compute/latest/google.cloud.compute_v1.services.instances.InstancesClient
        self.instance_client = compute_v1.InstancesClient()
        # Create a RegionInstanceTemplatesClient for retrieving templates in a specific region
        # https://docs.cloud.google.com/python/docs/reference/compute/latest/google.cloud.compute_v1.services.region_instance_templates
        self.instance_templates_client = compute_v1.RegionInstanceTemplatesClient()

    def find_template(self, template_name):
        """
        Find a matching instance template by name prefix.

        Args:
            template_name (str): The name prefix to search for.

        Returns:
            google.cloud.compute_v1.InstanceTemplate or None: The matching template resource.
        """
        # Replace dots with dashes for template name, so gcp-ubuntu-24.04 matches gcp-ubuntu-24-04
        prefix = template_name.replace('.', '-')
        # logger.info(f"Prefix: {prefix}")
        # Create regex pattern: prefix followed by dash, at least 12 digits, and optional alphanumeric characters
        pattern = re.compile(f"^{re.escape(prefix)}-\\d{{14,}}[a-z0-9]*$")
        try:
            # List all templates to find one that matches the pattern
            for template in self.instance_templates_client.list(project=self.project_id, region=self.region):
                # logger.info(f"Template: {template.name}")
                if pattern.match(template.name):
                    return template
            return None
        except Exception:
            return None

    @staticmethod
    def new_instance_name(template):
        """Return a fresh runner/instance name for the given template."""
        # Name must start with a lowercase letter followed by up to 62 lowercase letters,
        # numbers, or hyphens, and cannot end with a hyphen.
        instance_uuid = uuid.uuid4().hex[:16]
        if template.name.startswith("dependabot"):
            return f"gcp-runner-dependabot-{instance_uuid}"
        return f"gcp-runner-{instance_uuid}"

    def create_runner_instance(
        self,
        jit_config,
        template,
        instance_name,
        instance_label=None,
        delivery_id=None,
        runner_label=None,
        wait_for_operation=False,
    ):
        """
        Create a new GCE instance for a GitHub Actions runner.

        Args:
            jit_config (str): The encoded single-use JIT runner configuration.
            template (google.cloud.compute_v1.InstanceTemplate): Template from find_template().
            instance_name (str): Instance name; must equal the runner name in the JIT config.
            instance_label (str): Label to add to the Instance for Cost Tracking.
            delivery_id (str): The GitHub webhook delivery ID for log correlation.
            runner_label (str): The job's gcp-* label, used for the gha-runner cost label.

        Returns:
            str: The name of the created instance.
        """
        logger.info(
            "Creating GCE instance %s with template %s, delivery_id: %s",
            instance_name,
            template.self_link,
            delivery_id,
        )

        # Set instance name
        instance_resource = compute_v1.Instance()  # google.cloud.compute_v1.types.Instance
        instance_resource.name = instance_name

        if instance_label is not None:
            owner, repo = instance_label.split("/")
            instance_resource.labels = {
                "gha-owner": owner.lower(),
                "gha-repo": repo.lower(),
                "gha-runner": runner_label or template.name
            }

        # Set metadata (startup script) - use shlex.quote to prevent command injection.
        # The JIT config registers exactly one ephemeral runner; name, labels and group are baked in.
        startup_script = (
            "cd /actions-runner && "
            f"sudo -u runner ./run.sh --jitconfig {shlex.quote(jit_config)}"
        )
        metadata = compute_v1.Metadata()
        metadata.items = [
            compute_v1.Items(key="startup-script", value=startup_script),
            compute_v1.Items(key="vmDnsSetting", value="ZonalOnly"),
            compute_v1.Items(key="block-project-ssh-keys", value="true"),
        ]
        instance_resource.metadata = metadata

        # Create the request
        # https://docs.cloud.google.com/python/docs/reference/compute/latest/google.cloud.compute_v1.types.InsertInstanceRequest
        request = compute_v1.InsertInstanceRequest(
            project=self.project_id,
            zone=self.zone,
            instance_resource=instance_resource,
            source_instance_template=template.self_link
        )

        try:
            # https://docs.cloud.google.com/compute/docs/reference/rest/v1/instances/insert
            operation = self.instance_client.insert(request=request)
            logger.info(
                "Instance creation operation started: %s, delivery_id: %s",
                operation.name,
                delivery_id,
            )
            if wait_for_operation:
                operation.result(timeout=30)
            return instance_name
        except Exception as e:
            logger.error(
                "Failed to create instance: %s, delivery_id: %s", e, delivery_id
            )
            raise

    def list_runner_status_counts(self):
        """Return (booting, running) Counter maps keyed by gha-runner label."""
        booting = Counter()
        running = Counter()
        for instance in self.instance_client.list(project=self.project_id, zone=self.zone):
            template = (instance.labels or {}).get("gha-runner")
            if not template:
                continue
            if instance.status in ("PROVISIONING", "STAGING"):
                booting[template] += 1
            elif instance.status == "RUNNING":
                running[template] += 1
        return booting, running

    def list_runner_template_counts(self):
        """Count active runner instances by their gha-runner label (template name)."""
        booting, running = self.list_runner_status_counts()
        return booting + running

    def delete_runner_instance(self, instance_name, delivery_id=None):
        """
        Delete a GCE instance.

        Args:
            instance_name (str): The name of the instance to delete.
            delivery_id (str): The GitHub webhook delivery ID for log correlation.
        """
        logger.info(
            "Deleting GCE instance %s, delivery_id: %s", instance_name, delivery_id
        )
        try:
            operation = self.instance_client.delete(
                project=self.project_id,
                zone=self.zone,
                instance=instance_name
            )
            logger.info(
                "Instance deletion operation started: %s, delivery_id: %s",
                operation.name,
                delivery_id,
            )
        except Exception as e:
            logger.error(
                "Failed to delete instance %s: %s, delivery_id: %s",
                instance_name,
                e,
                delivery_id,
            )
            raise
