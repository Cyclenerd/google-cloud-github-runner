import pytest
import logging
from unittest.mock import patch, MagicMock
from app.clients.github_client import GitHubClient


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Set up mock environment variables for GitHub client."""
    monkeypatch.setenv('GITHUB_APP_ID', '12345')
    monkeypatch.setenv('GITHUB_INSTALLATION_ID', '67890')
    monkeypatch.setenv('GITHUB_PRIVATE_KEY_PATH', 'test-key.pem')
    monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'test-project')
    monkeypatch.setenv('GITHUB_WEBHOOK_SECRET', 'test-secret')


@pytest.fixture
def mock_private_key_file(tmp_path):
    """Create a temporary private key file."""
    key_file = tmp_path / "test-key.pem"
    key_content = """-----BEGIN RSA PRIVATE KEY-----
MIIEpAIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8FqH2XZKbNj8xSNiLnmvlYnxF0s
-----END RSA PRIVATE KEY-----"""
    key_file.write_text(key_content)
    return str(key_file)


class TestGitHubClient:
    def test_init_with_env_vars(self, mock_env_vars):
        """Test GitHubClient initialization with environment variables."""
        client = GitHubClient()

        assert client.app_id == '12345'
        assert client.installation_id == '67890'
        assert client.private_key_path == 'test-key.pem'

    def test_init_missing_config(self):
        """Test GitHubClient initialization with missing configuration."""
        with patch.dict('os.environ', {}, clear=True):
            client = GitHubClient()
            assert client.app_id is None
            assert client.installation_id is None

    @patch('builtins.open', create=True)
    def test_get_private_key_from_file(self, mock_open, mock_env_vars):
        """Test retrieving private key from file."""
        mock_file = MagicMock()
        mock_file.read.return_value = "FAKE_PRIVATE_KEY"
        mock_open.return_value.__enter__.return_value = mock_file

        client = GitHubClient()
        key = client._get_private_key()

        assert key == "FAKE_PRIVATE_KEY"
        mock_open.assert_called_once_with('test-key.pem', 'r')

    def test_get_private_key_from_env_var(self, monkeypatch):
        """Test retrieving private key from environment variable."""
        monkeypatch.setenv('GITHUB_APP_ID', '12345')
        monkeypatch.setenv('GITHUB_INSTALLATION_ID', '67890')
        monkeypatch.setenv('GITHUB_PRIVATE_KEY', 'SECRET_KEY_FROM_ENV')
        monkeypatch.setenv('GOOGLE_CLOUD_PROJECT', 'test-project')
        monkeypatch.setenv('GITHUB_WEBHOOK_SECRET', 'test-secret')

        client = GitHubClient()
        key = client._get_private_key()

        assert key == "SECRET_KEY_FROM_ENV"

    @patch('app.clients.github_client.jwt.encode')
    @patch.object(GitHubClient, '_get_private_key')
    def test_generate_jwt(self, mock_get_key, mock_jwt_encode, mock_env_vars):
        """Test JWT generation."""
        mock_get_key.return_value = "FAKE_KEY"
        mock_jwt_encode.return_value = "FAKE_JWT_TOKEN"

        client = GitHubClient()
        token = client._generate_jwt()

        assert token == "FAKE_JWT_TOKEN"
        mock_jwt_encode.assert_called_once()

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, '_generate_jwt')
    def test_get_installation_access_token(self, mock_jwt, mock_post, mock_env_vars):
        """Test getting installation access token."""
        mock_jwt.return_value = "JWT_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {'token': 'INSTALL_TOKEN'}
        mock_post.return_value = mock_response

        client = GitHubClient()
        token = client.get_installation_access_token()

        assert token == 'INSTALL_TOKEN'
        mock_post.assert_called_once()

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_for_repo(self, mock_install_token, mock_post, mock_env_vars):
        """JIT config for a repository uses the repo endpoint and the default group."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'JIT', 'runner': {'id': 7}}

        client = GitHubClient()
        result = client.generate_jit_config('gcp-runner-abc', ['gcp-ubuntu-24.04'], repo_name='owner/repo')

        assert result == ('JIT', 7)
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.github.com/repos/owner/repo/actions/runners/generate-jitconfig'
        assert kwargs['json'] == {
            'name': 'gcp-runner-abc',
            'runner_group_id': 1,
            'labels': ['gcp-ubuntu-24.04'],
            'work_folder': '_work',
        }

    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_for_org(self, mock_install_token, mock_post, mock_env_vars):
        """JIT config for an organization uses the org endpoint."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'ORG_JIT', 'runner': {'id': 8}}

        client = GitHubClient()
        result = client.generate_jit_config('gcp-runner-abc', ['gcp-ubuntu-24.04'], org_name='my-org')

        assert result == ('ORG_JIT', 8)
        args, kwargs = mock_post.call_args
        assert args[0] == 'https://api.github.com/orgs/my-org/actions/runners/generate-jitconfig'
        assert kwargs['json']['runner_group_id'] == 1

    @patch('app.clients.github_client.requests.get')
    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_resolves_runner_group(
        self, mock_install_token, mock_post, mock_get, mock_env_vars, monkeypatch
    ):
        """GITHUB_RUNNER_GROUP is resolved to its ID once and cached."""
        monkeypatch.setenv('GITHUB_RUNNER_GROUP', 'platform-runners')
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_get.return_value.json.return_value = {
            'runner_groups': [{'id': 1, 'name': 'Default'}, {'id': 5, 'name': 'platform-runners'}]
        }
        mock_post.return_value.json.return_value = {'encoded_jit_config': 'JIT', 'runner': {'id': 9}}

        client = GitHubClient()
        client.generate_jit_config('gcp-runner-a', ['gcp-x'], org_name='my-org')
        client.generate_jit_config('gcp-runner-b', ['gcp-x'], org_name='my-org')

        assert mock_post.call_args.kwargs['json']['runner_group_id'] == 5
        mock_get.assert_called_once()
        assert mock_get.call_args.args[0] == 'https://api.github.com/orgs/my-org/actions/runner-groups'

    @patch('app.clients.github_client.requests.get')
    @patch('app.clients.github_client.requests.post')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_unknown_runner_group(
        self, mock_install_token, mock_post, mock_get, mock_env_vars, monkeypatch
    ):
        """An unknown runner group fails before any runner is registered."""
        monkeypatch.setenv('GITHUB_RUNNER_GROUP', 'missing')
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_get.return_value.json.return_value = {'runner_groups': [{'id': 1, 'name': 'Default'}]}

        client = GitHubClient()
        with pytest.raises(ValueError, match="Runner group 'missing' not found"):
            client.generate_jit_config('gcp-runner-a', ['gcp-x'], org_name='my-org')
        mock_post.assert_not_called()

    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_generate_jit_config_no_params(self, mock_install_token, mock_env_vars):
        """Test that ValueError is raised when neither org nor repo is provided."""
        mock_install_token.return_value = "FAKE_TOKEN"
        client = GitHubClient()

        with pytest.raises(ValueError, match="Either org_name or repo_name must be provided"):
            client.generate_jit_config('gcp-runner-a', ['gcp-x'])

    @patch('app.clients.github_client.requests.delete')
    @patch.object(GitHubClient, 'get_installation_access_token')
    def test_delete_runner(self, mock_install_token, mock_delete, mock_env_vars):
        """Test deleting a runner registration by ID."""
        mock_install_token.return_value = "INSTALL_TOKEN"

        client = GitHubClient()
        client.delete_runner(7, org_name='my-org')

        assert mock_delete.call_args.args[0] == 'https://api.github.com/orgs/my-org/actions/runners/7'

    def test_get_private_key_no_source(self):
        """Test that ValueError is raised when no private key source is configured."""
        with patch.dict('os.environ', {'GITHUB_APP_ID': '12345', 'GITHUB_INSTALLATION_ID': '67890'}, clear=True):
            client = GitHubClient()
            with pytest.raises(ValueError, match="No private key source configured"):
                client._get_private_key()

    @patch.object(GitHubClient, '_get_private_key')
    @patch('app.clients.github_client.jwt.encode')
    def test_generate_jwt_error(self, mock_jwt, mock_get_key, mock_env_vars):
        """Test JWT generation error handling."""
        mock_get_key.side_effect = Exception("Key error")

        client = GitHubClient()
        with pytest.raises(Exception, match="Key error"):
            client._generate_jwt()


class TestGitHubClientDeliveryIdLogging:
    """Tests to verify that delivery_id is logged in GitHubClient methods."""

    @patch("app.clients.github_client.requests.post")
    @patch.object(GitHubClient, "get_installation_access_token")
    def test_jit_config_for_repo_logs_delivery_id(
        self, mock_install_token, mock_post, mock_env_vars, caplog
    ):
        """Test that delivery_id is logged when generating a JIT config for a repo."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {"encoded_jit_config": "JIT", "runner": {"id": 1}}
        mock_post.return_value = mock_response

        client = GitHubClient()

        with caplog.at_level(logging.INFO, logger="app.clients.github_client"):
            client.generate_jit_config(
                "gcp-runner-a", ["gcp-x"], repo_name="owner/repo", delivery_id="gh-repo-delivery-001"
            )

        assert any(
            "gh-repo-delivery-001" in r.message for r in caplog.records
        ), "delivery_id not found in log for repo JIT config"

    @patch("app.clients.github_client.requests.post")
    @patch.object(GitHubClient, "get_installation_access_token")
    def test_jit_config_for_org_logs_delivery_id(
        self, mock_install_token, mock_post, mock_env_vars, caplog
    ):
        """Test that delivery_id is logged when generating a JIT config for an org."""
        mock_install_token.return_value = "INSTALL_TOKEN"
        mock_response = MagicMock()
        mock_response.json.return_value = {"encoded_jit_config": "JIT", "runner": {"id": 1}}
        mock_post.return_value = mock_response

        client = GitHubClient()

        with caplog.at_level(logging.INFO, logger="app.clients.github_client"):
            client.generate_jit_config(
                "gcp-runner-a", ["gcp-x"], org_name="my-org", delivery_id="gh-org-delivery-001"
            )

        assert any(
            "gh-org-delivery-001" in r.message for r in caplog.records
        ), "delivery_id not found in log for org JIT config"


class TestGitHubClientReconcileSnapshot:
    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "list_installation_repositories")
    @patch.object(GitHubClient, "get_installation_access_token", return_value="INSTALL_TOKEN")
    def test_snapshot_collects_queued_and_in_progress_counts(
        self, _mock_token, mock_repos, mock_get, mock_env_vars
    ):
        mock_repos.return_value = [{"name": "owner/repo", "org": None}]
        runs_queued = MagicMock()
        runs_queued.json.return_value = {"workflow_runs": [{"id": 10}]}
        runs_in_progress = MagicMock()
        runs_in_progress.json.return_value = {"workflow_runs": [{"id": 10}]}
        jobs_resp = MagicMock()
        jobs_resp.json.return_value = {
            "jobs": [
                {"id": 1, "status": "queued", "labels": ["Dependabot"], "created_at": "2020-01-01T00:00:00Z"},
                {"id": 2, "status": "queued", "labels": ["gcp-std"], "created_at": "2020-01-01T00:00:00Z"},
                {"id": 3, "status": "in_progress", "labels": ["gcp-std"], "created_at": "2020-01-01T00:00:00Z"},
            ]
        }
        mock_get.side_effect = [runs_queued, jobs_resp, runs_in_progress]

        snapshot = GitHubClient().list_runner_jobs_snapshot()
        assert [j["template"] for j in snapshot["queued"]] == ["dependabot", "gcp-std"]
        assert snapshot["in_progress_counts"]["gcp-std"] == 1

    @patch("app.clients.github_client.requests.get")
    @patch.object(GitHubClient, "list_installation_repositories")
    @patch.object(GitHubClient, "get_installation_access_token", return_value="INSTALL_TOKEN")
    def test_snapshot_propagates_rate_limit_error(
        self, _mock_token, mock_repos, mock_get, mock_env_vars
    ):
        import requests as req_lib

        mock_repos.return_value = [{"name": "owner/repo", "org": None}]
        err_resp = MagicMock()
        err_resp.status_code = 429
        http_err = req_lib.HTTPError("rate limited", response=err_resp)
        bad_resp = MagicMock()
        bad_resp.raise_for_status.side_effect = http_err
        mock_get.return_value = bad_resp

        with pytest.raises(req_lib.HTTPError):
            GitHubClient().list_runner_jobs_snapshot()
