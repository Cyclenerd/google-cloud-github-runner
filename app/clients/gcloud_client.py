"""
Google Cloud Client for managing GCE instances via Compute Engine REST v1.
"""
from dataclasses import dataclass
import logging
import os
import re
import shlex
import threading
import time
import uuid

import google.auth
from google.auth.transport.requests import AuthorizedSession

logger = logging.getLogger(__name__)

COMPUTE_API_BASE = "https://compute.googleapis.com/compute/v1"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
REQUEST_TIMEOUT = 30
TEMPLATE_CACHE_TTL = 60.0


@dataclass(frozen=True)
class TemplateRef:
    """Lightweight reference to a GCE regional instance template."""

    name: str
    self_link: str
    creation_timestamp: str = ""


class GCEApiError(Exception):
    """Error raised when a Compute Engine REST API call or operation fails."""

    def __init__(self, status_code, reason="", message="", errors=None):
        self.status_code = status_code
        self.reason = reason or ""
        self.message = message or ""
        self.errors = errors or []
        detail = self.message or self.reason or f"HTTP {status_code}"
        super().__init__(f"GCE API error ({status_code}, {self.reason}): {detail}")

    @property
    def is_not_found(self):
        codes = {self.reason} if self.reason else set()
        for err in self.errors:
            if isinstance(err, dict):
                if err.get("code"):
                    codes.add(str(err["code"]))
                if err.get("reason"):
                    codes.add(str(err["reason"]))
        return self.status_code == 404 or "notFound" in codes


def sanitize_label_value(value):
    """Sanitize a string into a valid GCE label value (lowercase [a-z0-9_-], <=63 chars)."""
    cleaned = re.sub(r"[^a-z0-9_-]", "-", str(value).lower())[:63].strip("-")
    return cleaned or "unknown"


def region_from_zone(zone):
    """Extract the GCP region from a zone name (e.g. us-central1-a -> us-central1)."""
    return "-".join(zone.split("-")[:-1])


def _extract_error(response):
    """Build a GCEApiError from an HTTP error response."""
    status = response.status_code
    reason = ""
    message = ""
    errors = []
    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            message = err_obj.get("message", "")
            errors = err_obj.get("errors") or []
            if errors and isinstance(errors[0], dict):
                reason = errors[0].get("reason") or errors[0].get("code") or ""
        elif isinstance(err_obj, str):
            message = err_obj
    if not message:
        message = (response.text or "")[:300]
    return GCEApiError(status_code=status, reason=reason, message=message, errors=errors)


def _extract_operation_error(operation):
    """Return a GCEApiError if a GCE operation payload reports an error, else None."""
    if not isinstance(operation, dict):
        return None
    err_obj = operation.get("error")
    if not isinstance(err_obj, dict):
        return None
    errors = err_obj.get("errors") or []
    if not errors:
        return None
    first = errors[0] if isinstance(errors[0], dict) else {}
    code = first.get("code") or first.get("reason") or "OPERATION_ERROR"
    message = first.get("message") or str(errors)
    status_code = operation.get("httpErrorStatusCode") or 400
    return GCEApiError(status_code=status_code, reason=code, message=message, errors=errors)


class GCloudClient:
    """Client for interacting with Google Cloud Compute Engine REST v1 API."""

    _session = None
    _session_lock = threading.Lock()
    _template_cache = {}
    _cache_lock = threading.Lock()

    def __init__(self):
        """Initialize GCloudClient with project and zone configuration."""
        self.project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
        self.zone = os.environ.get("GOOGLE_CLOUD_ZONE", "us-central1-a")
        self.region = region_from_zone(self.zone)

        if not self.project_id:
            logger.warning("GOOGLE_CLOUD_PROJECT not set. GCloudClient will not work correctly.")

    @classmethod
    def clear_caches(cls):
        """Reset shared AuthorizedSession and template lookup caches (for tests)."""
        with cls._session_lock:
            cls._session = None
        with cls._cache_lock:
            cls._template_cache.clear()

    @classmethod
    def _get_session(cls):
        """Lazily create a shared AuthorizedSession backed by Application Default Credentials."""
        if cls._session is not None:
            return cls._session
        with cls._session_lock:
            if cls._session is None:
                credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
                cls._session = AuthorizedSession(credentials)
        return cls._session

    def _request(self, method, path, params=None, json_body=None, timeout=REQUEST_TIMEOUT):
        url = f"{COMPUTE_API_BASE}{path}"
        session = self._get_session()
        response = session.request(method, url, params=params, json=json_body, timeout=timeout)
        if response.status_code >= 400:
            raise _extract_error(response)
        if not response.content:
            return {}
        return response.json()

    def list_templates(self):
        """List all regional instance templates in the configured project and region."""
        items = []
        page_token = None
        while True:
            params = {}
            if page_token:
                params["pageToken"] = page_token
            data = self._request(
                "GET",
                f"/projects/{self.project_id}/regions/{self.region}/instanceTemplates",
                params=params,
            )
            items.extend(data.get("items") or [])
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return items

    def find_template(self, template_name):
        """
        Find the newest matching regional instance template by name prefix.

        Args:
            template_name (str): The runner label / template prefix to search for.

        Returns:
            TemplateRef or None: The matching template reference, or None if not found.
        """
        cache_key = (self.project_id, self.region, template_name)
        now = time.monotonic()

        with self._cache_lock:
            cached = self._template_cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]

        prefix = template_name.replace(".", "-")
        pattern = re.compile(f"^{re.escape(prefix)}-\\d{{14,}}[a-z0-9]*$")

        items = self.list_templates()
        matches = [
            item for item in items
            if item.get("name") == prefix or pattern.match(item.get("name", ""))
        ]
        if not matches:
            return None

        matches.sort(key=lambda item: (item.get("creationTimestamp", ""), item.get("name", "")), reverse=True)
        newest = matches[0]
        ref = TemplateRef(
            name=newest["name"],
            self_link=newest["selfLink"],
            creation_timestamp=newest.get("creationTimestamp", ""),
        )

        with self._cache_lock:
            self._template_cache[cache_key] = (now + TEMPLATE_CACHE_TTL, ref)
        return ref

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
    ):
        """
        Create a new GCE instance for a GitHub Actions runner.

        Args:
            jit_config (str): The encoded single-use JIT runner configuration.
            template (TemplateRef): Template from find_template().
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

        body = {"name": instance_name}

        if instance_label is not None:
            owner, repo = instance_label.split("/", 1)
            body["labels"] = {
                "gha-owner": sanitize_label_value(owner),
                "gha-repo": sanitize_label_value(repo),
                "gha-runner": sanitize_label_value(runner_label or template.name),
            }

        # Set metadata (startup script) - use shlex.quote to prevent command injection.
        # The JIT config registers exactly one ephemeral runner; name, labels and group are baked in.
        startup_script = (
            "cd /actions-runner && "
            f"sudo -u runner ./run.sh --jitconfig {shlex.quote(jit_config)}"
        )
        body["metadata"] = {
            "items": [
                {"key": "startup-script", "value": startup_script},
                {"key": "vmDnsSetting", "value": "ZonalOnly"},
                {"key": "block-project-ssh-keys", "value": "true"},
            ]
        }

        try:
            # https://cloud.google.com/compute/docs/reference/rest/v1/instances/insert
            operation = self._request(
                "POST",
                f"/projects/{self.project_id}/zones/{self.zone}/instances",
                params={"sourceInstanceTemplate": template.self_link},
                json_body=body,
            )
            logger.info(
                "Instance creation operation started: %s, delivery_id: %s",
                operation.get("name", ""),
                delivery_id,
            )
            sync_err = _extract_operation_error(operation)
            if sync_err is not None:
                raise sync_err
            return instance_name
        except Exception as e:
            logger.error(
                "Failed to create instance: %s, delivery_id: %s", e, delivery_id
            )
            raise

    def delete_runner_instance(self, instance_name, delivery_id=None):
        """
        Delete a GCE instance (treating 404 Not Found as already deleted).

        Args:
            instance_name (str): The name of the instance to delete.
            delivery_id (str): The GitHub webhook delivery ID for log correlation.
        """
        logger.info(
            "Deleting GCE instance %s, delivery_id: %s", instance_name, delivery_id
        )
        try:
            operation = self._request(
                "DELETE",
                f"/projects/{self.project_id}/zones/{self.zone}/instances/{instance_name}",
            )
            logger.info(
                "Instance deletion operation started: %s, delivery_id: %s",
                operation.get("name", ""),
                delivery_id,
            )
        except GCEApiError as e:
            if e.is_not_found:
                logger.info(
                    "GCE instance %s already deleted (404), delivery_id: %s",
                    instance_name,
                    delivery_id,
                )
                return
            logger.error(
                "Failed to delete instance %s: %s, delivery_id: %s",
                instance_name,
                e,
                delivery_id,
            )
            raise
        except Exception as e:
            logger.error(
                "Failed to delete instance %s: %s, delivery_id: %s",
                instance_name,
                e,
                delivery_id,
            )
            raise
