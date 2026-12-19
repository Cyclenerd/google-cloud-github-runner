import logging
from unittest.mock import MagicMock, patch

import pytest

from app.clients.gcloud_client import (
    COMPUTE_API_BASE,
    GCEApiError,
    GCloudClient,
    TemplateRef,
    sanitize_label_value,
)


def _mock_response(status_code=200, json_data=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    if json_data is None:
        resp.content = b""
        resp.json.return_value = {}
    else:
        resp.content = b"{}"
        resp.json.return_value = json_data
    return resp


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Set up mock environment variables for GCloud client."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GOOGLE_CLOUD_ZONE", "us-central1-a")


@pytest.fixture
def mock_session():
    """Patch GCloudClient._get_session to return a mock AuthorizedSession."""
    session = MagicMock()
    with patch.object(GCloudClient, "_get_session", return_value=session):
        yield session


class TestGCloudClient:
    def test_init_with_env_vars(self, mock_env_vars):
        """GCloudClient reads default project/zone without touching ADC eagerly."""
        client = GCloudClient()

        assert client.project_id == "test-project"
        assert client.zone == "us-central1-a"
        assert client.region == "us-central1"

    def test_init_default_zone(self, monkeypatch):
        """GCloudClient defaults to us-central1-a when GOOGLE_CLOUD_ZONE is unset."""
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
        monkeypatch.delenv("GOOGLE_CLOUD_ZONE", raising=False)

        client = GCloudClient()

        assert client.zone == "us-central1-a"
        assert client.region == "us-central1"

    def test_init_missing_project_id(self):
        """GCloudClient allows missing GOOGLE_CLOUD_PROJECT on init."""
        with patch.dict("os.environ", {}, clear=True):
            client = GCloudClient()
            assert client.project_id is None

    def test_sanitize_label_value(self):
        """Dots and uppercase characters are sanitized for GCE label compatibility."""
        assert sanitize_label_value("MyOrg/site.github.io") == "myorg-site-github-io"
        assert sanitize_label_value("gcp-ubuntu-24.04") == "gcp-ubuntu-24-04"
        assert sanitize_label_value("...") == "unknown"

    def test_find_template_picks_newest_and_caches(self, mock_env_vars, mock_session):
        """Multiple timestamped templates are sorted newest-first and cached."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "items": [
                    {"name": "other-template", "selfLink": "https://example/other"},
                    {
                        "name": "gcp-ubuntu-24-04-20260101000001",
                        "selfLink": f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/instanceTemplates/old",
                        "creationTimestamp": "2026-01-01T00:00:01Z",
                    },
                    {
                        "name": "gcp-ubuntu-24-04-20260102000002",
                        "selfLink": f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/instanceTemplates/new",
                        "creationTimestamp": "2026-01-02T00:00:02Z",
                    },
                ]
            },
        )

        client = GCloudClient()
        first = client.find_template("gcp-ubuntu-24.04")
        second = client.find_template("gcp-ubuntu-24.04")

        assert first == second
        assert first.name == "gcp-ubuntu-24-04-20260102000002"
        assert first.self_link.endswith("/new")
        mock_session.request.assert_called_once()

    def test_find_template_not_found(self, mock_env_vars, mock_session):
        """Returns None when template list succeeds with no matching name."""
        mock_session.request.return_value = _mock_response(
            200, {"items": [{"name": "other-template", "selfLink": "https://example/other"}]}
        )

        client = GCloudClient()
        assert client.find_template("non-existent") is None

    def test_find_template_propagates_permission_error(self, mock_env_vars, mock_session):
        """403 permission errors are raised instead of swallowed into None."""
        mock_session.request.return_value = _mock_response(
            403,
            {
                "error": {
                    "message": "Required compute.instanceTemplates.list permission",
                    "errors": [{"reason": "forbidden"}],
                }
            },
        )

        client = GCloudClient()
        with pytest.raises(GCEApiError) as exc_info:
            client.find_template("gcp-mid")
        assert exc_info.value.status_code == 403
        assert exc_info.value.reason == "forbidden"

    def test_new_instance_name_regular_and_dependabot(self):
        regular = GCloudClient.new_instance_name(TemplateRef("gcp-mid-20260101000000", "https://t"))
        dep = GCloudClient.new_instance_name(TemplateRef("dependabot-20260101000000", "https://t"))

        assert regular.startswith("gcp-runner-")
        assert not regular.startswith("gcp-runner-dependabot-")
        assert dep.startswith("gcp-runner-dependabot-")

    def test_create_runner_instance_rest_payload_and_query_param(self, mock_env_vars, mock_session):
        """sourceInstanceTemplate is passed as a REST query param and dotted labels are sanitized."""
        mock_session.request.return_value = _mock_response(200, {"name": "operation-123"})
        template = TemplateRef(
            name="gcp-ubuntu-24-04-20260101000000",
            self_link=f"{COMPUTE_API_BASE}/projects/test-project/regions/us-central1/instanceTemplates/t1",
        )

        client = GCloudClient()
        result = client.create_runner_instance(
            "jit; $(rm -rf /)",
            template,
            "gcp-runner-1234567890abcdef",
            instance_label="MyOrg/my.repo.io",
            delivery_id="deliv-1",
            runner_label="gcp-ubuntu-24.04",
        )

        assert result == "gcp-runner-1234567890abcdef"
        call = mock_session.request.call_args
        assert call.args[0] == "POST"
        assert call.args[1] == f"{COMPUTE_API_BASE}/projects/test-project/zones/us-central1-a/instances"
        assert call.kwargs["params"] == {"sourceInstanceTemplate": template.self_link}

        body = call.kwargs["json"]
        assert body["name"] == "gcp-runner-1234567890abcdef"
        assert body["labels"] == {
            "gha-owner": "myorg",
            "gha-repo": "my-repo-io",
            "gha-runner": "gcp-ubuntu-24-04",
        }
        items = {item["key"]: item["value"] for item in body["metadata"]["items"]}
        assert items["vmDnsSetting"] == "ZonalOnly"
        assert items["block-project-ssh-keys"] == "true"
        assert "'jit; $(rm -rf /)'" in items["startup-script"]

    def test_create_runner_instance_raises_on_operation_error(self, mock_env_vars, mock_session):
        """Inline GCE operation errors raise GCEApiError."""
        mock_session.request.return_value = _mock_response(
            200,
            {
                "name": "operation-err",
                "httpErrorStatusCode": 403,
                "error": {"errors": [{"code": "QUOTA_EXCEEDED", "message": "Quota CPUS exceeded"}]},
            },
        )
        template = TemplateRef(name="gcp-mid-20260101000000", self_link="https://t")

        client = GCloudClient()
        with pytest.raises(GCEApiError) as exc_info:
            client.create_runner_instance("jit-cfg", template, "gcp-runner-abcdef0123456789")
        assert exc_info.value.reason == "QUOTA_EXCEEDED"

    def test_delete_runner_instance_success_and_idempotent_404(self, mock_env_vars, mock_session):
        """DELETE calls the zonal instance endpoint and treats 404 as clean success."""
        mock_session.request.side_effect = [
            _mock_response(200, {"name": "op-delete-1"}),
            _mock_response(404, {"error": {"message": "Not found", "errors": [{"reason": "notFound"}]}}),
        ]

        client = GCloudClient()
        client.delete_runner_instance("gcp-runner-1", delivery_id="deliv-del-1")
        client.delete_runner_instance("gcp-runner-gone", delivery_id="deliv-del-2")

        assert mock_session.request.call_count == 2
        assert mock_session.request.call_args_list[0].args[0] == "DELETE"
        assert mock_session.request.call_args_list[0].args[1].endswith(
            "/projects/test-project/zones/us-central1-a/instances/gcp-runner-1"
        )

    def test_delete_runner_instance_raises_on_non_404(self, mock_env_vars, mock_session):
        """Non-404 errors on delete are still propagated."""
        mock_session.request.return_value = _mock_response(
            500, {"error": {"message": "Internal error", "errors": [{"reason": "backendError"}]}}
        )

        client = GCloudClient()
        with pytest.raises(GCEApiError) as exc_info:
            client.delete_runner_instance("gcp-runner-1")
        assert exc_info.value.status_code == 500


class TestGCloudClientDeliveryIdLogging:
    def test_create_and_delete_log_delivery_id(self, mock_env_vars, mock_session, caplog):
        mock_session.request.return_value = _mock_response(200, {"name": "op-log"})
        template = TemplateRef(name="gcp-mid-20260101000000", self_link="https://t")
        client = GCloudClient()

        with caplog.at_level(logging.INFO, logger="app.clients.gcloud_client"):
            client.create_runner_instance("jit", template, "gcp-runner-1", delivery_id="gce-create-001")
            client.delete_runner_instance("gcp-runner-1", delivery_id="gce-delete-002")

        assert any("gce-create-001" in r.message for r in caplog.records)
        assert any("gce-delete-002" in r.message for r in caplog.records)
