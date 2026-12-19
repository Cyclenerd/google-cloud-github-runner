"""
GitHub Client for authenticating and interacting with the GitHub API.
"""
from datetime import datetime
import logging
import os
import threading
import time

import jwt
import requests

REQUEST_TIMEOUT = 30  # seconds
DEFAULT_RUNNER_GROUP_ID = 1  # GitHub's built-in "Default" runner group
TOKEN_REFRESH_MARGIN = 300  # refresh 5 minutes before expiry
DEFAULT_TOKEN_TTL = 3300  # 55 minutes when expires_at is absent

logger = logging.getLogger(__name__)


def _parse_iso_timestamp(value):
    """Parse an ISO-8601 UTC timestamp string into a Unix epoch float."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


class GitHubClient:
    """Client for authenticated interactions with the GitHub API as a GitHub App."""

    _token_cache = {}
    _runner_group_cache = {}
    _cache_lock = threading.Lock()

    def __init__(self):
        """Initialize GitHubClient with environment configuration."""
        self.app_id = os.environ.get('GITHUB_APP_ID')
        self.installation_id = os.environ.get('GITHUB_INSTALLATION_ID')
        self.private_key = os.environ.get('GITHUB_PRIVATE_KEY')
        self.private_key_path = os.environ.get('GITHUB_PRIVATE_KEY_PATH')
        self.project_id = os.environ.get('GOOGLE_CLOUD_PROJECT')
        self.runner_group = os.environ.get('GITHUB_RUNNER_GROUP', '').strip()
        self._runner_group_ids = {}

        if not all([self.app_id, self.installation_id]) or not (self.private_key_path or self.private_key):
            logger.warning("GitHub App configuration missing.")

    @classmethod
    def clear_caches(cls):
        """Clear cached installation tokens and runner group IDs (for tests)."""
        with cls._cache_lock:
            cls._token_cache.clear()
            cls._runner_group_cache.clear()

    def _get_private_key(self):
        """
        Retrieve the GitHub App private key.

        Returns:
            str: The private key content.

        Raises:
            ValueError: If no private key source is configured.
        """
        # Return environment variable
        if self.private_key:
            return self.private_key
        # Return file content
        elif self.private_key_path:
            with open(self.private_key_path, 'r') as f:
                return f.read()
        else:
            raise ValueError("No private key source configured.")

    def _generate_jwt(self):
        """Generates a JWT for GitHub App authentication."""
        try:
            private_key = self._get_private_key()

            payload = {
                'iat': int(time.time()),
                'exp': int(time.time()) + (10 * 60),
                'iss': self.app_id
            }

            encoded_jwt = jwt.encode(payload, private_key, algorithm='RS256')
            return encoded_jwt
        except Exception as e:
            logger.error(f"Error generating JWT: {e}")
            raise

    def get_installation_access_token(self):
        """Obtains a cached installation access token, refreshing before expiry."""
        cache_key = (str(self.app_id), str(self.installation_id))
        now = time.time()
        with self._cache_lock:
            cached = self._token_cache.get(cache_key)
            if cached and cached[0] > now + TOKEN_REFRESH_MARGIN:
                return cached[1]

        # https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app
        jwt_token = self._generate_jwt()
        headers = {
            'Authorization': f'Bearer {jwt_token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'
        }
        url = f'https://api.github.com/app/installations/{self.installation_id}/access_tokens'

        response = requests.post(url, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        token = data['token']
        expires_at = _parse_iso_timestamp(data.get('expires_at')) or (now + DEFAULT_TOKEN_TTL)

        with self._cache_lock:
            self._token_cache[cache_key] = (expires_at, token)
        return token

    def _api_headers(self):
        """Return headers authenticated with an installation access token."""
        return {
            'Authorization': f'Bearer {self.get_installation_access_token()}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28'
        }

    @staticmethod
    def _actions_url(org_name=None, repo_name=None):
        """Return the Actions API base URL for an organization or repository."""
        if org_name:
            return f"https://api.github.com/orgs/{org_name}/actions"
        if repo_name:
            return f"https://api.github.com/repos/{repo_name}/actions"
        raise ValueError("Either org_name or repo_name must be provided")

    def _get_runner_group_id(self, org_name, headers):
        """Resolve GITHUB_RUNNER_GROUP to its ID (cached); falls back to the default group."""
        if not self.runner_group:
            return DEFAULT_RUNNER_GROUP_ID
        if not org_name:
            logger.warning("Runner groups only exist for organizations; using the default group.")
            return DEFAULT_RUNNER_GROUP_ID
        cache_key = (str(self.app_id), org_name, self.runner_group)
        if cache_key in self._runner_group_ids:
            return self._runner_group_ids[cache_key]
        with self._cache_lock:
            if cache_key in self._runner_group_cache:
                group_id = self._runner_group_cache[cache_key]
                self._runner_group_ids[cache_key] = group_id
                return group_id

        # https://docs.github.com/en/rest/actions/self-hosted-runner-groups#list-self-hosted-runner-groups-for-an-organization
        url = f"https://api.github.com/orgs/{org_name}/actions/runner-groups"
        page = 1
        while True:
            response = requests.get(
                url, headers=headers, params={'per_page': 100, 'page': page}, timeout=REQUEST_TIMEOUT
            )
            response.raise_for_status()
            groups = response.json().get('runner_groups', [])
            for group in groups:
                if group.get('name') == self.runner_group:
                    group_id = group['id']
                    self._runner_group_ids[cache_key] = group_id
                    with self._cache_lock:
                        self._runner_group_cache[cache_key] = group_id
                    return group_id
            if len(groups) < 100:
                break
            page += 1
        raise ValueError(f"Runner group '{self.runner_group}' not found in organization {org_name}")

    def generate_jit_config(self, runner_name, labels, org_name=None, repo_name=None, delivery_id=None):
        """Create a single-use JIT runner config; returns (encoded_jit_config, runner_id)."""
        # https://docs.github.com/en/rest/actions/self-hosted-runners#create-configuration-for-a-just-in-time-runner-for-an-organization
        headers = self._api_headers()
        url = f"{self._actions_url(org_name, repo_name)}/runners/generate-jitconfig"
        body = {
            'name': runner_name,
            'runner_group_id': self._get_runner_group_id(org_name, headers),
            'labels': labels,
            'work_folder': '_work',
        }
        logger.info(
            "Create JIT config for runner %s in %s, delivery_id: %s",
            runner_name,
            org_name or repo_name,
            delivery_id,
        )
        response = requests.post(url, headers=headers, json=body, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        data = response.json()
        return data['encoded_jit_config'], data['runner']['id']

    def delete_runner(self, runner_id, org_name=None, repo_name=None, delivery_id=None):
        """Delete a registered runner by ID."""
        # https://docs.github.com/en/rest/actions/self-hosted-runners#delete-a-self-hosted-runner-from-an-organization
        url = f"{self._actions_url(org_name, repo_name)}/runners/{runner_id}"
        logger.info("Delete runner %s, delivery_id: %s", runner_id, delivery_id)
        response = requests.delete(url, headers=self._api_headers(), timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
