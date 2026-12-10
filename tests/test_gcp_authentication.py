import collections
collections.Callable = collections.abc.Callable

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from google.auth.exceptions import DefaultCredentialsError

from ScoutSuite.core.cli_parser import ScoutSuiteArgumentParser
from ScoutSuite.providers.base.authentication_strategy import AuthenticationException
from ScoutSuite.providers.base.authentication_strategy_factory import get_authentication_strategy
from ScoutSuite.providers.gcp.oauth import (
    build_authorized_user_info,
    build_google_auth_url,
    discover_gcp_resources,
    exchange_code_for_tokens,
    generate_pkce_pair,
    load_oauth_client_config,
    parse_oauth_client_secrets,
)


class TestGCPOAuthHelpers(unittest.TestCase):

    def test_parse_oauth_client_secrets_installed_and_web(self):
        installed_json = json.dumps({
            "installed": {
                "client_id": "test-client-id.apps.googleusercontent.com",
                "client_secret": "test-secret",
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        })
        parsed = parse_oauth_client_secrets(installed_json)
        self.assertEqual(parsed["client_id"], "test-client-id.apps.googleusercontent.com")
        self.assertEqual(parsed["client_secret"], "test-secret")

        web_json = json.dumps({
            "web": {
                "client_id": "web-client-id",
                "client_secret": "web-secret",
            }
        })
        parsed_web = parse_oauth_client_secrets(web_json)
        self.assertEqual(parsed_web["client_id"], "web-client-id")
        self.assertEqual(parsed_web["client_secret"], "web-secret")

        with self.assertRaises(ValueError):
            parse_oauth_client_secrets(json.dumps({"installed": {"client_id": "only-id"}}))

    def test_load_oauth_client_config_priority(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(load_oauth_client_config())

            cfg = load_oauth_client_config(client_id="cid", client_secret="csec")
            self.assertEqual(cfg["client_id"], "cid")
            self.assertEqual(cfg["client_secret"], "csec")

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({"web": {"client_id": "file-cid", "client_secret": "file-csec"}}, tf)
            path = tf.name
        try:
            cfg = load_oauth_client_config(oauth_client_secrets=path)
            self.assertEqual(cfg["client_id"], "file-cid")
            self.assertEqual(cfg["client_secret"], "file-csec")
        finally:
            os.remove(path)

    def test_pkce_and_auth_url(self):
        verifier, challenge = generate_pkce_pair()
        self.assertTrue(len(verifier) >= 43)
        self.assertNotIn("=", challenge)

        url = build_google_auth_url(
            client_id="my-cid",
            redirect_uri="http://localhost:8000/api/gcp/oauth/callback",
            state="state-123",
            code_challenge=challenge,
        )
        self.assertIn("client_id=my-cid", url)
        self.assertIn("access_type=offline", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn("cloud-platform", url)

    @mock.patch("ScoutSuite.providers.gcp.oauth.requests.post")
    def test_exchange_code_for_tokens(self, mock_post):
        mock_resp = mock.MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "ya29.test",
            "refresh_token": "1//refresh-test",
        }
        mock_post.return_value = mock_resp

        tokens = exchange_code_for_tokens(
            code="auth-code",
            client_id="cid",
            client_secret="csec",
            redirect_uri="http://127.0.0.1:1234/callback",
            code_verifier="verif",
        )
        self.assertEqual(tokens["refresh_token"], "1//refresh-test")

        info = build_authorized_user_info("cid", "csec", tokens["refresh_token"])
        self.assertEqual(info["type"], "authorized_user")
        self.assertEqual(info["refresh_token"], "1//refresh-test")

    @mock.patch("ScoutSuite.providers.gcp.oauth.requests.post")
    @mock.patch("ScoutSuite.providers.gcp.oauth.requests.get")
    def test_discover_gcp_resources(self, mock_get, mock_post):
        proj_resp = mock.MagicMock(status_code=200)
        proj_resp.json.return_value = {
            "projects": [{"projectId": "proj-a", "name": "Project Alpha", "projectNumber": "111"}]
        }
        folder_resp = mock.MagicMock(status_code=200)
        folder_resp.json.return_value = {
            "folders": [{"name": "folders/999", "displayName": "Prod Folder", "parent": "organizations/123"}]
        }
        mock_get.side_effect = [proj_resp, folder_resp]

        org_resp = mock.MagicMock(status_code=200)
        org_resp.json.return_value = {
            "organizations": [{"name": "organizations/123", "displayName": "example.com"}]
        }
        mock_post.return_value = org_resp

        res = discover_gcp_resources("fake-token")
        self.assertEqual(res["projects"][0]["projectId"], "proj-a")
        self.assertEqual(res["organizations"][0]["organizationId"], "123")
        self.assertEqual(res["folders"][0]["folderId"], "999")
        self.assertEqual(res["warnings"], [])


class TestGCPCLIAndAuthenticationStrategy(unittest.TestCase):

    def test_cli_parser_gcp_google_account_args(self):
        parser = ScoutSuiteArgumentParser()

        args_browser = parser.parse_args([
            "gcp", "--user-account-browser", "--client-id", "cid", "--client-secret", "csec"
        ])
        self.assertTrue(args_browser.user_account_browser)
        self.assertEqual(args_browser.client_id, "cid")
        self.assertEqual(args_browser.client_secret, "csec")

        args_cred_file = parser.parse_args([
            "gcp", "--user-account", "--user-credentials-file", "/tmp/creds.json"
        ])
        self.assertTrue(args_cred_file.user_account)
        self.assertEqual(args_cred_file.user_credentials_file, "/tmp/creds.json")

        with mock.patch("sys.stderr", return_value=mock.MagicMock()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["gcp", "--service-account", "sa.json", "--user-account-browser"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["gcp", "--user-account-browser", "--client-id", "only-id"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["gcp", "--service-account", "sa.json", "--user-credentials-file", "u.json"])

    @mock.patch("ScoutSuite.providers.gcp.authentication_strategy.auth.default")
    def test_authenticate_user_credentials_file(self, mock_auth_default):
        mock_creds = mock.MagicMock()
        mock_auth_default.return_value = (mock_creds, "proj-123")

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            }, tf)
            creds_path = tf.name

        try:
            strategy = get_authentication_strategy("gcp")
            creds = strategy.authenticate(user_account=True, user_credentials_file=creds_path)
            self.assertFalse(creds.is_service_account)
            self.assertEqual(creds.default_project_id, "proj-123")
            self.assertEqual(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"), os.path.abspath(creds_path))
        finally:
            os.remove(creds_path)

    @mock.patch("ScoutSuite.providers.gcp.authentication_strategy.auth.default")
    @mock.patch("ScoutSuite.providers.gcp.authentication_strategy.run_local_browser_oauth")
    def test_authenticate_user_account_browser_oauth(self, mock_browser_oauth, mock_auth_default):
        mock_browser_oauth.return_value = (
            {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "rtok",
            },
            {"email": "alice@example.com"},
        )
        mock_creds = mock.MagicMock()
        mock_auth_default.return_value = (mock_creds, None)

        with tempfile.TemporaryDirectory() as tmpdir:
            target_file = os.path.join(tmpdir, "saved_user.json")
            strategy = get_authentication_strategy("gcp")
            creds = strategy.authenticate(
                user_account_browser=True,
                user_credentials_file=target_file,
                client_id="cid",
                client_secret="csec",
            )
            self.assertTrue(os.path.isfile(target_file))
            self.assertFalse(creds.is_service_account)
            self.assertEqual(creds.user_email, "alice@example.com")

    @mock.patch("ScoutSuite.providers.gcp.authentication_strategy.get_gcloud_executable", return_value=None)
    @mock.patch("ScoutSuite.providers.gcp.authentication_strategy.auth.default")
    def test_authenticate_user_account_missing_adc_raises(self, mock_auth_default, _mock_gcloud):
        mock_auth_default.side_effect = DefaultCredentialsError("ADC not found")
        strategy = get_authentication_strategy("gcp")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AuthenticationException):
                strategy.authenticate(user_account=True)

    def test_provider_account_id_uses_user_email(self):
        class FakeGCPServicesConfig:
            def __init__(self, credentials=None, *args, **kwargs):
                self.credentials = credentials

        fake_services_mod = mock.MagicMock()
        fake_services_mod.GCPServicesConfig = FakeGCPServicesConfig
        with mock.patch.dict(sys.modules, {"ScoutSuite.providers.gcp.services": fake_services_mod}):
            from ScoutSuite.providers.gcp.provider import GCPProvider
            fake_creds = mock.MagicMock()
            fake_creds.is_service_account = False
            fake_creds.default_project_id = None
            fake_creds.user_email = "bob@example.com"

            provider = GCPProvider(all_projects=True, credentials=fake_creds)
            self.assertEqual(provider.account_id, "bob@example.com")
