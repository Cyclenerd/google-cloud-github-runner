"""
Service for processing webhook events.
"""
from collections import Counter
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from app.clients import GitHubClient, GCloudClient
from app.clients.github_client import match_runner_label

logger = logging.getLogger(__name__)

_reconcile_lock = threading.Lock()


class WebhookService:
    """Service to process GitHub webhook payloads and trigger runner lifecycle actions."""

    def __init__(self):
        """Initialize WebhookService with API clients."""
        self.github_client = GitHubClient()
        self.gcloud_client = GCloudClient()

    def _validate_payload(self, payload):
        """Validate webhook payload structure and content."""
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a dictionary")

        action = payload.get('action')
        if not action or not isinstance(action, str):
            raise ValueError("Invalid or missing action field")

        workflow_job = payload.get('workflow_job', {})
        if not isinstance(workflow_job, dict):
            raise ValueError("Invalid workflow_job field")

        repository = payload.get('repository', {})
        if not isinstance(repository, dict):
            raise ValueError("Invalid repository field")

        # Validate URL formats
        repo_url = repository.get('html_url', '')
        if repo_url and not re.match(r'^https://github\.com/[\w\-\.]+/[\w\-\.]+$', repo_url):
            raise ValueError("Invalid repository URL format")

        return True

    def handle_workflow_job(self, payload, delivery_id=None):
        """Process the workflow_job webhook payload from GitHub.

        Returns:
            dict: A result dict with 'action' and 'runner_name' keys.
        """
        # Validate payload structure
        self._validate_payload(payload)

        # https://docs.github.com/en/webhooks/webhook-events-and-payloads#workflow_job
        action = payload.get('action')
        workflow_job = payload.get('workflow_job', {})
        labels = workflow_job.get('labels', [])
        repo_name = payload.get('repository', {}).get('full_name')
        org_name = payload.get('organization', {}).get('login')

        # Sanitize log output - don't log full payload
        logger.info(
            "Processing workflow_job action: %s for %s, delivery_id: %s",
            action,
            org_name or repo_name,
            delivery_id,
        )

        # https://docs.github.com/en/webhooks/webhook-events-and-payloads?actionType=queued#workflow_job
        if action == 'queued':
            template_name = match_runner_label(labels)
            if template_name:
                logger.info(
                    "Found matching label prefix: %s, delivery_id: %s",
                    template_name,
                    delivery_id,
                )
                instance_name = self._handle_queued_job(
                    template_name,
                    repo_name,
                    org_name,
                    delivery_id=delivery_id,
                )
                return {'action': 'created', 'runner_name': instance_name}
            else:
                logger.warning(
                    "No matching gcp- label prefix found for labels %s. "
                    "Ignoring job. delivery_id: %s",
                    labels,
                    delivery_id,
                )
                return {'action': 'ignored', 'runner_name': None}

        # https://docs.github.com/en/webhooks/webhook-events-and-payloads?actionType=completed#workflow_job
        elif action == 'completed':
            runner_name = self._handle_completed_job(
                workflow_job, delivery_id=delivery_id
            )
            return {'action': 'deleted', 'runner_name': runner_name}

        return {'action': 'ignored', 'runner_name': None}

    def _handle_queued_job(
        self,
        template_name,
        repo_name,
        org_name,
        delivery_id=None,
        wait_for_operation=False,
    ):
        """Handle queued workflow job.

        Returns:
            str or None: The name of the created runner instance.
        """
        if org_name:
            scope = {'org_name': org_name}
        elif repo_name:
            scope = {'repo_name': repo_name}
        else:
            logger.error(
                "Neither repository nor organization found in payload. "
                "Ignoring job. delivery_id: %s",
                delivery_id,
            )
            return None

        try:
            template = self.gcloud_client.find_template(template_name)
            if not template:
                logger.warning(
                    "No matching instance template found for label '%s'. "
                    "Skipping instance creation. delivery_id: %s",
                    template_name,
                    delivery_id,
                )
                return None
            logger.info(
                "Found matching instance template: %s, delivery_id: %s",
                template.name,
                delivery_id,
            )

            instance_name = self.gcloud_client.new_instance_name(template)
            jit_config, runner_id = self.github_client.generate_jit_config(
                instance_name, [template_name], delivery_id=delivery_id, **scope
            )
            try:
                kwargs = {'delivery_id': delivery_id, 'runner_label': template_name}
                if wait_for_operation:
                    kwargs['wait_for_operation'] = True
                return self.gcloud_client.create_runner_instance(
                    jit_config,
                    template,
                    instance_name,
                    repo_name,
                    **kwargs,
                )
            except Exception:
                # Don't leave an orphaned offline runner registration behind.
                try:
                    self.github_client.delete_runner(runner_id, delivery_id=delivery_id, **scope)
                except Exception as cleanup_error:
                    logger.error(
                        "Failed to delete runner registration %s: %s, delivery_id: %s",
                        runner_id,
                        cleanup_error,
                        delivery_id,
                    )
                raise

        except Exception as e:
            logger.error(
                "Failed to spawn runner: %s, delivery_id: %s", str(e), delivery_id
            )
            raise

    def _get_jobs_snapshot(self):
        """Fetch queued jobs and in_progress counts, supporting legacy mocks."""
        snapshot = self.github_client.list_runner_jobs_snapshot()
        if isinstance(snapshot, dict) and 'queued' in snapshot:
            return snapshot
        return {
            'queued': self.github_client.list_queued_gcp_jobs(),
            'in_progress_counts': Counter(),
        }

    def _get_vm_status_counts(self):
        """Read (booting, running) VM counts, supporting legacy mocks."""
        status_counts = self.gcloud_client.list_runner_status_counts()
        if isinstance(status_counts, tuple) and len(status_counts) == 2:
            return status_counts
        return Counter(self.gcloud_client.list_runner_template_counts()), Counter()

    def reconcile_queued_jobs(self):
        """Create runners for queued managed jobs that have no unclaimed runner instance.

        Cloud Scheduler calls this every minute. For each template, only booting VMs
        (PROVISIONING/STAGING) plus idle RUNNING VMs not currently executing an
        in_progress job count as available capacity. Jobs younger than 30 seconds
        are skipped so the normal workflow_job webhook can finish first.
        """
        if not _reconcile_lock.acquire(blocking=False):
            logger.info("Reconcile already running; skipping this tick")
            return []
        try:
            snapshot = self._get_jobs_snapshot()
            jobs = snapshot.get('queued') or []
            in_progress_counts = snapshot.get('in_progress_counts') or Counter()
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=30)
            by_template = {}
            for job in jobs:
                created = job.get('created_at')
                if created and datetime.fromisoformat(created.replace('Z', '+00:00')) > cutoff:
                    continue
                template = job.get('template') or match_runner_label(job.get('labels', []))
                if template:
                    by_template.setdefault(template, []).append(job)
            if not by_template:
                return []
            booting, running = self._get_vm_status_counts()
            created = []
            for template, template_jobs in by_template.items():
                unclaimed_vms = booting.get(template, 0) + max(
                    0, running.get(template, 0) - in_progress_counts.get(template, 0)
                )
                deficit = len(template_jobs) - unclaimed_vms
                for job in template_jobs[:max(0, deficit)]:
                    try:
                        name = self._handle_queued_job(
                            template, job['repo'], job.get('org'), delivery_id='reconcile',
                            wait_for_operation=True,
                        )
                        if name:
                            created.append(name)
                    except Exception as e:
                        logger.error(
                            "Reconcile: failed to create runner for %s: %s", job['repo'], e
                        )
            return created
        finally:
            _reconcile_lock.release()

    def _handle_completed_job(self, workflow_job, delivery_id=None):
        """Handle completed workflow job.

        Returns:
            str or None: The name of the deleted runner instance.
        """
        runner_name = workflow_job.get('runner_name')
        logger.info(
            "Job completed. Cleaning up runner: %s, delivery_id: %s",
            runner_name,
            delivery_id,
        )

        if not runner_name:
            logger.warning(
                "Job completed but no runner_name found in payload. delivery_id: %s",
                delivery_id,
            )
            return None

        if not runner_name.startswith('gcp-runner-'):
            logger.warning("gcp-runner prefix not found in runner name %s. Ignoring job.", runner_name)
            return

        try:
            self.gcloud_client.delete_runner_instance(
                runner_name, delivery_id=delivery_id
            )
            return runner_name
        except Exception as e:
            logger.error(
                "Failed to delete runner %s: %s, delivery_id: %s",
                runner_name,
                str(e),
                delivery_id,
            )
            return runner_name
