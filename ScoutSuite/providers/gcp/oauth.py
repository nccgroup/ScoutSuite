import base64
import hashlib
import html
import json
import os
import secrets
import shutil
import subprocess
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional, Tuple

import requests

from ScoutSuite.core.console import print_info

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo"

DEFAULT_GCP_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]


def parse_oauth_client_secrets(raw_data: Any) -> Dict[str, str]:
    """
    Parse a Google OAuth 2.0 client secrets payload (dict or JSON string)
    from either 'installed' (Desktop), 'web', or flat format.
    """
    if isinstance(raw_data, str):
        parsed = json.loads(raw_data)
    elif isinstance(raw_data, dict):
        parsed = raw_data
    else:
        raise ValueError("Invalid OAuth client secrets format")

    if "installed" in parsed and isinstance(parsed["installed"], dict):
        section = parsed["installed"]
    elif "web" in parsed and isinstance(parsed["web"], dict):
        section = parsed["web"]
    else:
        section = parsed

    client_id = section.get("client_id")
    client_secret = section.get("client_secret")
    if not client_id or not client_secret:
        raise ValueError("OAuth client secrets must contain 'client_id' and 'client_secret'")

    return {
        "client_id": str(client_id).strip(),
        "client_secret": str(client_secret).strip(),
        "auth_uri": str(section.get("auth_uri") or GOOGLE_AUTH_URI),
        "token_uri": str(section.get("token_uri") or GOOGLE_TOKEN_URI),
    }


def load_oauth_client_config(
    oauth_client_secrets: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """
    Resolve Google OAuth 2.0 client configuration from explicit arguments,
    client secrets file, or environment variables.
    Returns None if no OAuth client configuration is available.
    """
    if client_id and client_secret:
        return {
            "client_id": str(client_id).strip(),
            "client_secret": str(client_secret).strip(),
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
        }

    secrets_source = oauth_client_secrets or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRETS")
    if secrets_source:
        abs_path = os.path.abspath(secrets_source)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"OAuth client secrets file not found: {abs_path}")
        with open(abs_path, "r", encoding="utf-8") as f:
            return parse_oauth_client_secrets(f.read())

    env_client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
    env_client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
    if env_client_id and env_client_secret:
        return {
            "client_id": env_client_id.strip(),
            "client_secret": env_client_secret.strip(),
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
        }

    return None


def generate_pkce_pair() -> Tuple[str, str]:
    """Generate a PKCE (code_verifier, code_challenge) pair using S256."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def build_google_auth_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: Optional[str] = None,
    scopes: Optional[list] = None,
    auth_uri: str = GOOGLE_AUTH_URI,
) -> str:
    """Build the Google OAuth 2.0 authorization URL for GCP access."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes or DEFAULT_GCP_SCOPES),
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
        "state": state,
    }
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"

    return f"{auth_uri}?{urllib.parse.urlencode(params)}"


def exchange_code_for_tokens(
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code_verifier: Optional[str] = None,
    token_uri: str = GOOGLE_TOKEN_URI,
) -> Dict[str, Any]:
    """Exchange an OAuth 2.0 authorization code for access and refresh tokens."""
    payload = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        payload["code_verifier"] = code_verifier

    response = requests.post(token_uri, data=payload, timeout=30)
    try:
        data = response.json()
    except Exception:
        data = {"error": "invalid_response", "error_description": response.text}

    if response.status_code != 200 or "error" in data:
        err_msg = data.get("error_description") or data.get("error") or f"HTTP {response.status_code}"
        raise RuntimeError(f"Failed to exchange Google OAuth code for tokens: {err_msg}")

    return data


def fetch_google_userinfo(access_token: str) -> Dict[str, Any]:
    """Fetch the signed-in Google account's profile info (email, name, etc.)."""
    try:
        response = requests.get(
            GOOGLE_USERINFO_URI,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15,
        )
        if response.status_code == 200:
            return response.json()
    except Exception:
        pass
    return {}


def build_authorized_user_info(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    quota_project_id: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a Google Application Default Credentials 'authorized_user' dictionary."""
    info: Dict[str, Any] = {
        "type": "authorized_user",
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
    }
    if quota_project_id:
        info["quota_project_id"] = quota_project_id
    if token:
        info["token"] = token
    return info


def run_local_browser_oauth(
    client_id: str,
    client_secret: str,
    auth_uri: str = GOOGLE_AUTH_URI,
    token_uri: str = GOOGLE_TOKEN_URI,
    open_browser: bool = True,
    timeout: int = 300,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Perform an interactive OAuth 2.0 Authorization Code flow with PKCE via a local
    loopback HTTP server and the user's web browser.
    Returns (authorized_user_info, userinfo).
    """
    expected_state = secrets.token_urlsafe(32)
    code_verifier, code_challenge = generate_pkce_pair()
    result: Dict[str, Any] = {}
    done_event = threading.Event()

    class OAuthCallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return

            params = urllib.parse.parse_qs(parsed.query)
            state = params.get("state", [None])[0]
            error = params.get("error", [None])[0]
            code = params.get("code", [None])[0]

            if state != expected_state:
                result["error"] = "Invalid OAuth state parameter"
                self._send_html(400, "Authentication Failed", "Invalid OAuth state. Please try again.")
                done_event.set()
                return

            if error:
                desc = params.get("error_description", [error])[0]
                result["error"] = desc
                self._send_html(400, "Authentication Cancelled", f"Google sign-in failed: {html.escape(desc)}")
                done_event.set()
                return

            if not code:
                result["error"] = "Missing authorization code"
                self._send_html(400, "Authentication Failed", "No authorization code was returned.")
                done_event.set()
                return

            result["code"] = code
            self._send_html(
                200,
                "Signed in to Google",
                "Authentication successful! You can close this browser window and return to ScoutSuite.",
            )
            done_event.set()

        def _send_html(self, status_code: int, title: str, message: str):
            body = (
                "<!DOCTYPE html><html><head><meta charset='utf-8'>"
                f"<title>{html.escape(title)}</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;"
                "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}"
                ".card{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:32px;"
                "max-width:440px;text-align:center;box-shadow:0 20px 40px rgba(0,0,0,.4);}"
                "h2{margin-top:0;color:#38bdf8;}</style></head>"
                f"<body><div class='card'><h2>{html.escape(title)}</h2><p>{message}</p></div>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            # Suppress noisy HTTPServer stderr logging
            return

    server = HTTPServer(("127.0.0.1", 0), OAuthCallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    auth_url = build_google_auth_url(
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=expected_state,
        code_challenge=code_challenge,
        auth_uri=auth_uri,
    )

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        print_info(f"Opening browser to sign in with Google Account:\n  {auth_url}")
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass

        completed = done_event.wait(timeout=timeout)
        if not completed:
            raise TimeoutError("Timed out waiting for Google Account sign-in in browser")
        if "error" in result:
            raise RuntimeError(result["error"])

        tokens = exchange_code_for_tokens(
            code=result["code"],
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
            token_uri=token_uri,
        )
        refresh_token = tokens.get("refresh_token")
        access_token = tokens.get("access_token")
        if not refresh_token:
            raise RuntimeError(
                "Google did not return a refresh_token. Try revoking prior access for this OAuth app and signing in again."
            )

        userinfo = fetch_google_userinfo(access_token) if access_token else {}
        authorized_user = build_authorized_user_info(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            token=access_token,
        )
        return authorized_user, userinfo
    finally:
        server.shutdown()
        server.server_close()


def get_gcloud_executable() -> Optional[str]:
    """Return the path to the gcloud CLI executable if installed."""
    return shutil.which("gcloud")


def get_gcloud_adc_paths() -> list:
    """Return candidate paths for gcloud Application Default Credentials JSON."""
    paths = []
    cloudsdk_config = os.environ.get("CLOUDSDK_CONFIG")
    if cloudsdk_config:
        paths.append(os.path.join(cloudsdk_config, "application_default_credentials.json"))
    paths.append(os.path.expanduser("~/.config/gcloud/application_default_credentials.json"))
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.append(os.path.join(appdata, "gcloud", "application_default_credentials.json"))
    return paths


def inspect_gcloud_environment() -> Dict[str, Any]:
    """Inspect whether gcloud CLI and Application Default Credentials are available."""
    gcloud_bin = get_gcloud_executable()
    active_account = None

    if gcloud_bin:
        try:
            proc = subprocess.run(
                [gcloud_bin, "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                active_account = proc.stdout.strip().splitlines()[0].strip()
        except Exception:
            pass

    adc_path = None
    explicit_creds = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit_creds and os.path.isfile(explicit_creds):
        adc_path = explicit_creds
    else:
        for candidate in get_gcloud_adc_paths():
            if os.path.isfile(candidate):
                adc_path = candidate
                break

    return {
        "gcloud_installed": bool(gcloud_bin),
        "active_account": active_account,
        "has_adc": bool(adc_path),
        "adc_path": adc_path,
    }


def get_access_token_from_credentials_info(creds_info: Dict[str, Any]) -> str:
    """
    Obtain a fresh OAuth2 access token from either an 'authorized_user'
    or 'service_account' credentials dictionary.
    """
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials as GoogleUserCredentials

    cred_type = creds_info.get("type")
    if cred_type == "service_account":
        creds = service_account.Credentials.from_service_account_info(
            creds_info,
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        creds.refresh(GoogleAuthRequest())
        return creds.token

    creds = GoogleUserCredentials.from_authorized_user_info(creds_info)
    if not creds.valid or not creds.token:
        creds.refresh(GoogleAuthRequest())
    return creds.token


def discover_gcp_resources(access_token: str) -> Dict[str, Any]:
    """
    Query Cloud Resource Manager API to list accessible active GCP Projects,
    Organizations, and top-level Folders for the signed-in account.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    projects = []
    organizations = []
    folders = []
    warnings = []

    # 1. Projects
    try:
        next_token = None
        for _ in range(3):
            params = {"filter": "lifecycleState:ACTIVE", "pageSize": 200}
            if next_token:
                params["pageToken"] = next_token
            resp = requests.get(
                "https://cloudresourcemanager.googleapis.com/v1/projects",
                headers=headers,
                params=params,
                timeout=15,
            )
            if resp.status_code != 200:
                err_detail = resp.json().get("error", {}).get("message", resp.text) if resp.text else f"HTTP {resp.status_code}"
                warnings.append(f"Could not list projects: {err_detail}")
                break
            data = resp.json()
            for p in data.get("projects", []):
                projects.append({
                    "projectId": p.get("projectId"),
                    "name": p.get("name") or p.get("projectId"),
                    "projectNumber": p.get("projectNumber"),
                    "parent": p.get("parent"),
                })
            next_token = data.get("nextPageToken")
            if not next_token:
                break
    except Exception as e:
        warnings.append(f"Could not list projects: {e}")

    # 2. Organizations
    try:
        resp = requests.post(
            "https://cloudresourcemanager.googleapis.com/v1/organizations:search",
            headers=headers,
            json={"pageSize": 100},
            timeout=15,
        )
        if resp.status_code == 200:
            for org in resp.json().get("organizations", []):
                org_name = org.get("name", "")
                org_id = org_name.split("/")[-1] if org_name else ""
                if org_id:
                    organizations.append({
                        "organizationId": org_id,
                        "name": org_name,
                        "displayName": org.get("displayName") or org_name,
                    })
        else:
            err_detail = resp.json().get("error", {}).get("message", resp.text) if resp.text else f"HTTP {resp.status_code}"
            warnings.append(f"Could not list organizations: {err_detail}")
    except Exception as e:
        warnings.append(f"Could not list organizations: {e}")

    # 3. Top-level Folders inside discovered Organizations
    for org in organizations[:5]:
        try:
            resp = requests.get(
                "https://cloudresourcemanager.googleapis.com/v2/folders",
                headers=headers,
                params={"parent": org["name"], "pageSize": 100},
                timeout=10,
            )
            if resp.status_code == 200:
                for fld in resp.json().get("folders", []):
                    fld_name = fld.get("name", "")
                    fld_id = fld_name.split("/")[-1] if fld_name else ""
                    if fld_id:
                        folders.append({
                            "folderId": fld_id,
                            "name": fld_name,
                            "displayName": fld.get("displayName") or fld_name,
                            "parent": fld.get("parent"),
                        })
        except Exception:
            pass

    projects.sort(key=lambda item: (item.get("name") or "").lower())
    organizations.sort(key=lambda item: (item.get("displayName") or "").lower())
    folders.sort(key=lambda item: (item.get("displayName") or "").lower())

    return {
        "projects": projects,
        "organizations": organizations,
        "folders": folders,
        "warnings": warnings,
    }
