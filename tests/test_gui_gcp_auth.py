import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from gui.backend import app as gui_app
from gui.backend import config as gui_config
from gui.backend import credentials_manager as cm
from gui.backend import db as gui_db
from gui.backend import gcp_auth
from gui.backend import scout_runner as sr


class TestGUIGoogleAccountSignIn(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmpdir.name)

        self.orig_db_path = gui_config.DB_PATH
        self.orig_creds_dir = gui_config.CREDENTIALS_DIR
        self.orig_reports_dir = gui_config.REPORTS_DIR

        gui_config.DB_PATH = tmp_path / "test_gui.db"
        gui_db.DB_PATH = tmp_path / "test_gui.db"
        gui_config.CREDENTIALS_DIR = tmp_path / "credentials"
        gui_config.CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
        gui_config.REPORTS_DIR = tmp_path / "reports"
        gui_config.REPORTS_DIR.mkdir(parents=True, exist_ok=True)

        cm.CREDENTIALS_DIR = gui_config.CREDENTIALS_DIR
        sr.REPORTS_DIR = gui_config.REPORTS_DIR

        gcp_auth.gcp_auth_sessions.clear()
        gui_db.init_db()

        self.user = {"id": 1, "username": "admin"}
        self.request = SimpleNamespace(base_url="http://localhost:8000/")

    def tearDown(self):
        gcp_auth.gcp_auth_sessions.clear()
        gui_config.DB_PATH = self.orig_db_path
        gui_db.DB_PATH = self.orig_db_path
        gui_config.CREDENTIALS_DIR = self.orig_creds_dir
        gui_config.REPORTS_DIR = self.orig_reports_dir
        self.tmpdir.cleanup()

    async def test_oauth_config_crud_masks_secret(self):
        cfg = await gcp_auth.get_oauth_config(self.request, self.user)
        self.assertFalse(cfg["configured"])

        saved = await gcp_auth.save_oauth_config(
            gcp_auth.OAuthConfigRequest(
                client_id="1234567890-testclient.apps.googleusercontent.com",
                client_secret="GOCSPX-super-secret-value",
            ),
            self.user,
        )
        self.assertTrue(saved["configured"])
        self.assertNotIn("GOCSPX-super-secret-value", json.dumps(saved))

        loaded = await gcp_auth.get_oauth_config(self.request, self.user)
        self.assertTrue(loaded["configured"])
        self.assertEqual(loaded["source"], "db")
        self.assertNotIn("GOCSPX-super-secret-value", json.dumps(loaded))

        await gcp_auth.clear_oauth_config(self.user)
        after = await gcp_auth.get_oauth_config(self.request, self.user)
        self.assertFalse(after["configured"])

    @mock.patch("gui.backend.gcp_auth.fetch_google_userinfo")
    @mock.patch("gui.backend.gcp_auth.exchange_code_for_tokens")
    async def test_oauth_flow_save_credential_and_build_command(self, mock_exchange, mock_userinfo):
        mock_exchange.return_value = {
            "access_token": "ya29.access",
            "refresh_token": "1//my-refresh-token",
        }
        mock_userinfo.return_value = {
            "email": "secops@example.com",
            "name": "SecOps User",
        }

        start = await gcp_auth.start_google_oauth(
            gcp_auth.OAuthStartRequest(
                client_id="test-cid.apps.googleusercontent.com",
                client_secret="GOCSPX-test-secret",
                redirect_uri="http://localhost:8000/api/gcp/oauth/callback",
                save_as_default=True,
            ),
            self.request,
            self.user,
        )
        state = start["state"]
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", start["auth_url"])

        cb_resp = await gcp_auth.google_oauth_callback(state=state, code="google-auth-code")
        self.assertEqual(cb_resp.status_code, 200)
        self.assertIn("secops@example.com", cb_resp.body.decode("utf-8"))

        # Replay callback with same state must be rejected
        replay_resp = await gcp_auth.google_oauth_callback(state=state, code="google-auth-code")
        self.assertEqual(replay_resp.status_code, 400)

        status = await gcp_auth.get_google_oauth_status(state, self.user)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["email"], "secops@example.com")
        self.assertNotIn("1//my-refresh-token", json.dumps(status))
        self.assertNotIn("GOCSPX-test-secret", json.dumps(status))

        # Save credential to vault using oauth_session_id
        cred_resp = await gui_app.create_new_credential(
            cm.CredentialCreate(
                name="Google Corp Account",
                provider="gcp",
                auth_type="user_account_oauth",
                data={"all_projects": True},
                oauth_session_id=state,
            ),
            self.user,
        )
        cred_id = cred_resp["id"]

        listed = cm.list_credentials("gcp")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["data_summary"]["email"], "secops@example.com")
        self.assertTrue(listed[0]["has_file"])

        # Build Scout command for saved credential
        cmd, _env, _report_dir = sr.build_scout_command("scan12345", {
            "provider": "gcp",
            "credential_id": cred_id,
        })
        self.assertIn("--user-account", cmd)
        self.assertIn("--user-credentials-file", cmd)
        self.assertIn("--all-projects", cmd)
        self.assertNotIn("--service-account", cmd)

        cred_file_idx = cmd.index("--user-credentials-file") + 1
        with open(cmd[cred_file_idx], "r", encoding="utf-8") as f:
            saved_adc = json.load(f)
        self.assertEqual(saved_adc["type"], "authorized_user")
        self.assertEqual(saved_adc["refresh_token"], "1//my-refresh-token")

    @mock.patch("gui.backend.app.run_scan_task")
    async def test_inline_scan_does_not_persist_refresh_token_in_db(self, _mock_run_scan):
        gcp_auth.gcp_auth_sessions["sess-inline"] = {
            "kind": "oauth",
            "user_id": 1,
            "status": "completed",
            "created_at": 9999999999.0,
            "email": "inline@example.com",
            "authorized_user_json": {
                "type": "authorized_user",
                "client_id": "cid",
                "client_secret": "csec",
                "refresh_token": "1//secret-inline-refresh",
            },
        }

        scan_resp = await gui_app.start_scan(
            gui_app.ScanCreateRequest(
                provider="gcp",
                auth_type="user_account_oauth",
                inline_credentials={
                    "auth_type": "user_account_oauth",
                    "oauth_session_id": "sess-inline",
                    "project_id": "my-proj",
                },
            ),
            self.user,
        )
        scan_id = scan_resp["scan_id"]

        details = await gui_app.get_scan_details(scan_id, self.user)
        self.assertNotIn("1//secret-inline-refresh", json.dumps(details))
        self.assertEqual(details["params"]["inline_credentials"]["email"], "inline@example.com")

    @mock.patch("gui.backend.gcp_auth.get_gcloud_executable", return_value=None)
    async def test_gcloud_login_without_cli_returns_400(self, _mock_gcloud):
        with self.assertRaises(HTTPException) as ctx:
            await gcp_auth.start_gcloud_login(self.user)
        self.assertEqual(ctx.exception.status_code, 400)

    @mock.patch("gui.backend.gcp_auth.discover_gcp_resources")
    @mock.patch("gui.backend.gcp_auth.get_access_token_from_credentials_info", return_value="tok-123")
    async def test_list_accessible_gcp_resources_for_session(self, _mock_tok, mock_discover):
        mock_discover.return_value = {
            "projects": [{"projectId": "p1", "name": "Proj 1"}],
            "organizations": [{"organizationId": "987", "displayName": "Acme"}],
            "folders": [],
            "warnings": [],
        }
        gcp_auth.gcp_auth_sessions["sess-res"] = {
            "kind": "oauth",
            "user_id": 1,
            "status": "completed",
            "created_at": 9999999999.0,
            "email": "user@acme.com",
            "authorized_user_json": {"type": "authorized_user", "client_id": "c", "client_secret": "s", "refresh_token": "r"},
        }

        res = await gcp_auth.list_accessible_gcp_resources(session_id="sess-res", current_user=self.user)
        self.assertEqual(res["projects"][0]["projectId"], "p1")
        self.assertEqual(res["organizations"][0]["organizationId"], "987")
