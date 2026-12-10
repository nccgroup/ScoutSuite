import asyncio
import html
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .auth import get_current_user
from .config import BASE_DIR
from .credentials_manager import get_credential
from .db import get_db_connection

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from ScoutSuite.providers.gcp.oauth import (
    GOOGLE_AUTH_URI,
    GOOGLE_TOKEN_URI,
    build_authorized_user_info,
    build_google_auth_url,
    discover_gcp_resources,
    exchange_code_for_tokens,
    fetch_google_userinfo,
    get_access_token_from_credentials_info,
    get_gcloud_executable,
    inspect_gcloud_environment,
    load_oauth_client_config,
    parse_oauth_client_secrets,
)

logger = logging.getLogger("scoutsuite_gui.gcp_auth")

router = APIRouter(prefix="/api/gcp", tags=["gcp-auth"])

SETTINGS_KEY_OAUTH_CLIENT = "gcp_oauth_client"
SESSION_TTL_SECONDS = 1800  # 30 minutes

# In-memory store for OAuth 2.0 and gcloud interactive sign-in sessions.
# Credentials are kept server-side and never returned in status responses.
gcp_auth_sessions: Dict[str, Dict[str, Any]] = {}

URL_REGEX = re.compile(r"https://accounts\.google\.com/[^\s\"'<>]+")


class OAuthConfigRequest(BaseModel):
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    client_secrets_content: Optional[str] = None


class OAuthStartRequest(BaseModel):
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    client_secrets_content: Optional[str] = None
    save_as_default: bool = False
    redirect_uri: Optional[str] = None


class GcloudCodeRequest(BaseModel):
    code: str


def _cleanup_expired_sessions():
    now = time.time()
    expired = [
        sid
        for sid, sess in gcp_auth_sessions.items()
        if now - sess.get("created_at", now) > SESSION_TTL_SECONDS
    ]
    for sid in expired:
        sess = gcp_auth_sessions.pop(sid, None)
        if sess and sess.get("process") and sess["process"].returncode is None:
            try:
                sess["process"].terminate()
            except Exception:
                pass


def _mask_client_id(client_id: Optional[str]) -> Optional[str]:
    if not client_id:
        return None
    if len(client_id) <= 16:
        return client_id[:4] + "****"
    return f"{client_id[:8]}...{client_id[-16:]}"


def _get_db_oauth_config() -> Optional[Dict[str, str]]:
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (SETTINGS_KEY_OAUTH_CLIENT,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    try:
        return parse_oauth_client_secrets(row["value"])
    except Exception:
        return None


def _save_db_oauth_config(config: Dict[str, str]):
    now = datetime.utcnow().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT INTO settings (key, value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (SETTINGS_KEY_OAUTH_CLIENT, json.dumps(config), now),
    )
    conn.commit()
    conn.close()


def _delete_db_oauth_config():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM settings WHERE key = ?", (SETTINGS_KEY_OAUTH_CLIENT,))
    conn.commit()
    conn.close()


def _resolve_oauth_config(
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    client_secrets_content: Optional[str] = None,
) -> tuple[Optional[Dict[str, str]], str]:
    """
    Resolve OAuth client config from:
    1) explicit request input (client_secrets_content or client_id + client_secret)
    2) DB settings table
    3) environment variables
    Returns (config_dict, source).
    """
    if client_secrets_content:
        return parse_oauth_client_secrets(client_secrets_content), "request"

    if client_id and client_secret:
        return {
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
        }, "request"

    db_cfg = _get_db_oauth_config()
    if db_cfg:
        return db_cfg, "db"

    env_cfg = load_oauth_client_config()
    if env_cfg:
        return env_cfg, "env"

    return None, "none"


def get_completed_gcp_session(session_id: str, user_id: Optional[int] = None) -> Dict[str, Any]:
    """Retrieve a completed Google Account sign-in session (used by credential & scan endpoints)."""
    _cleanup_expired_sessions()
    sess = gcp_auth_sessions.get(session_id)
    if not sess:
        raise HTTPException(
            status_code=400,
            detail="Google sign-in session expired or not found. Please sign in with Google again.",
        )
    if user_id is not None and sess.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="Unauthorized access to Google sign-in session")
    if sess.get("status") != "completed" or not sess.get("authorized_user_json"):
        raise HTTPException(
            status_code=400,
            detail="Google sign-in has not completed yet. Please finish signing in first.",
        )
    return sess


def _validate_redirect_uri(redirect_uri: str) -> str:
    parsed = urllib.parse.urlparse(redirect_uri)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid OAuth redirect URI")
    if parsed.path != "/api/gcp/oauth/callback":
        raise HTTPException(status_code=400, detail="OAuth redirect URI must point to /api/gcp/oauth/callback")
    return redirect_uri


def _oauth_callback_html(success: bool, title: str, message: str, payload: Dict[str, Any]) -> str:
    accent = "#10b981" if success else "#ef4444"
    payload_json = json.dumps(payload)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(title)} - ScoutSuite</title>
  <style>
    body {{
      font-family: system-ui, -apple-system, sans-serif;
      background: #0b1120;
      color: #e2e8f0;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
    }}
    .card {{
      background: #111827;
      border: 1px solid #1f2937;
      border-radius: 16px;
      padding: 32px;
      max-width: 440px;
      text-align: center;
      box-shadow: 0 25px 50px -12px rgba(0,0,0,.5);
    }}
    h2 {{ margin: 0 0 12px; color: {accent}; font-size: 20px; }}
    p {{ margin: 0 0 16px; color: #94a3b8; font-size: 14px; line-height: 1.5; }}
    .hint {{ font-size: 12px; color: #64748b; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>{html.escape(title)}</h2>
    <p>{html.escape(message)}</p>
    <div class="hint">This window will close automatically...</div>
  </div>
  <script>
    (function() {{
      try {{
        if (window.opener && !window.opener.closed) {{
          window.opener.postMessage({payload_json}, window.location.origin);
        }}
      }} catch (e) {{}}
      setTimeout(function() {{ window.close(); }}, 1200);
    }})();
  </script>
</body>
</html>"""


# ---------------- OAuth Client Config Endpoints ----------------

@router.get("/oauth/config")
async def get_oauth_config(request: Request, current_user: dict = Depends(get_current_user)):
    cfg, source = _resolve_oauth_config()
    origin = str(request.base_url).rstrip("/")
    return {
        "configured": cfg is not None,
        "source": source,
        "client_id_masked": _mask_client_id(cfg.get("client_id")) if cfg else None,
        "redirect_uri_hint": f"{origin}/api/gcp/oauth/callback",
    }


@router.post("/oauth/config")
async def save_oauth_config(body: OAuthConfigRequest, current_user: dict = Depends(get_current_user)):
    try:
        cfg, source = _resolve_oauth_config(
            client_id=body.client_id,
            client_secret=body.client_secret,
            client_secrets_content=body.client_secrets_content,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if source != "request" or not cfg:
        raise HTTPException(
            status_code=400,
            detail="Provide either client_secrets_content JSON or both client_id and client_secret",
        )

    _save_db_oauth_config(cfg)
    return {
        "configured": True,
        "source": "db",
        "client_id_masked": _mask_client_id(cfg["client_id"]),
    }


@router.delete("/oauth/config")
async def clear_oauth_config(current_user: dict = Depends(get_current_user)):
    _delete_db_oauth_config()
    return {"configured": False, "message": "Saved OAuth client configuration cleared"}


# ---------------- Google OAuth 2.0 Web Sign-In Flow ----------------

@router.post("/oauth/start")
async def start_google_oauth(
    body: OAuthStartRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    _cleanup_expired_sessions()
    try:
        cfg, source = _resolve_oauth_config(
            client_id=body.client_id,
            client_secret=body.client_secret,
            client_secrets_content=body.client_secrets_content,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not cfg:
        raise HTTPException(
            status_code=400,
            detail="Google OAuth Client ID and Client Secret are not configured. "
                   "Provide client_id & client_secret or upload client_secret.json.",
        )

    if body.save_as_default and source == "request":
        _save_db_oauth_config(cfg)

    if body.redirect_uri:
        redirect_uri = _validate_redirect_uri(body.redirect_uri)
    else:
        origin = str(request.base_url).rstrip("/")
        redirect_uri = f"{origin}/api/gcp/oauth/callback"

    state = secrets.token_urlsafe(32)
    code_verifier, code_challenge = _generate_pkce()
    auth_url = build_google_auth_url(
        client_id=cfg["client_id"],
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=code_challenge,
        auth_uri=cfg.get("auth_uri", GOOGLE_AUTH_URI),
    )

    gcp_auth_sessions[state] = {
        "kind": "oauth",
        "user_id": current_user["id"],
        "status": "pending",
        "created_at": time.time(),
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "token_uri": cfg.get("token_uri", GOOGLE_TOKEN_URI),
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "email": None,
        "name": None,
        "authorized_user_json": None,
        "error": None,
    }

    return {"state": state, "auth_url": auth_url, "redirect_uri": redirect_uri}


def _generate_pkce():
    from ScoutSuite.providers.gcp.oauth import generate_pkce_pair
    return generate_pkce_pair()


@router.get("/oauth/callback", response_class=HTMLResponse)
async def google_oauth_callback(
    state: Optional[str] = None,
    code: Optional[str] = None,
    error: Optional[str] = None,
    error_description: Optional[str] = None,
):
    _cleanup_expired_sessions()
    if not state or state not in gcp_auth_sessions:
        msg = "Invalid or expired Google sign-in session."
        return HTMLResponse(
            content=_oauth_callback_html(
                False, "Sign-In Expired", msg, {"type": "SCOUTSUITE_GCP_OAUTH", "status": "failed", "error": msg}
            ),
            status_code=400,
        )

    sess = gcp_auth_sessions[state]
    if sess.get("status") != "pending":
        msg = "This Google sign-in session has already been processed."
        return HTMLResponse(
            content=_oauth_callback_html(
                False, "Session Already Used", msg, {"type": "SCOUTSUITE_GCP_OAUTH", "state": state, "status": sess.get("status")}
            ),
            status_code=400,
        )

    if error:
        err_msg = error_description or error
        sess["status"] = "failed"
        sess["error"] = err_msg
        return HTMLResponse(
            content=_oauth_callback_html(
                False,
                "Google Sign-In Cancelled",
                err_msg,
                {"type": "SCOUTSUITE_GCP_OAUTH", "state": state, "status": "failed", "error": err_msg},
            ),
            status_code=400,
        )

    if not code:
        err_msg = "Missing authorization code from Google."
        sess["status"] = "failed"
        sess["error"] = err_msg
        return HTMLResponse(
            content=_oauth_callback_html(
                False,
                "Google Sign-In Failed",
                err_msg,
                {"type": "SCOUTSUITE_GCP_OAUTH", "state": state, "status": "failed", "error": err_msg},
            ),
            status_code=400,
        )

    try:
        tokens = await asyncio.to_thread(
            exchange_code_for_tokens,
            code=code,
            client_id=sess["client_id"],
            client_secret=sess["client_secret"],
            redirect_uri=sess["redirect_uri"],
            code_verifier=sess["code_verifier"],
            token_uri=sess["token_uri"],
        )
        refresh_token = tokens.get("refresh_token")
        access_token = tokens.get("access_token")
        if not refresh_token:
            raise RuntimeError(
                "Google did not return a refresh token. Revoke prior app permissions in your Google Account and retry."
            )

        userinfo = await asyncio.to_thread(fetch_google_userinfo, access_token) if access_token else {}
        email = userinfo.get("email")
        name = userinfo.get("name")

        authorized_user = build_authorized_user_info(
            client_id=sess["client_id"],
            client_secret=sess["client_secret"],
            refresh_token=refresh_token,
            token=access_token,
        )

        sess["status"] = "completed"
        sess["email"] = email
        sess["name"] = name
        sess["authorized_user_json"] = authorized_user
        # Clear single-use verifier/secret fields from active session lookup if not needed
        sess.pop("code_verifier", None)

        display_acct = email or "your Google Account"
        return HTMLResponse(
            content=_oauth_callback_html(
                True,
                "Google Account Connected",
                f"Signed in as {display_acct}. You can return to ScoutSuite.",
                {"type": "SCOUTSUITE_GCP_OAUTH", "state": state, "status": "completed", "email": email},
            ),
            status_code=200,
        )
    except Exception as e:
        err_msg = str(e)
        sess["status"] = "failed"
        sess["error"] = err_msg
        return HTMLResponse(
            content=_oauth_callback_html(
                False,
                "Google Sign-In Failed",
                err_msg,
                {"type": "SCOUTSUITE_GCP_OAUTH", "state": state, "status": "failed", "error": err_msg},
            ),
            status_code=400,
        )


@router.get("/oauth/status/{state}")
async def get_google_oauth_status(state: str, current_user: dict = Depends(get_current_user)):
    _cleanup_expired_sessions()
    sess = gcp_auth_sessions.get(state)
    if not sess:
        raise HTTPException(status_code=404, detail="OAuth session not found or expired")
    if sess.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")
    return {
        "state": state,
        "status": sess["status"],
        "email": sess.get("email"),
        "name": sess.get("name"),
        "error": sess.get("error"),
    }


# ---------------- gcloud Interactive Sign-In Flow ----------------

@router.get("/gcloud/status")
async def get_gcloud_status(current_user: dict = Depends(get_current_user)):
    return await asyncio.to_thread(inspect_gcloud_environment)


async def _monitor_gcloud_login(
    session_id: str,
    process: asyncio.subprocess.Process,
    temp_dir: str,
    gcloud_bin: str,
):
    sess = gcp_auth_sessions.get(session_id)
    if not sess:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return

    buffer = ""
    try:
        while True:
            chunk = await process.stdout.read(1024)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            buffer += text

            for match in URL_REGEX.finditer(buffer):
                url = match.group(0).rstrip(".,;)")
                if not sess.get("auth_url"):
                    sess["auth_url"] = url
                    if sess["status"] == "starting":
                        sess["status"] = "awaiting_browser"

            # Record complete lines for UI diagnostics (redact nothing sensitive; these are CLI prompts)
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                cleaned = line.strip()
                if cleaned:
                    sess["output_lines"].append(cleaned)
                    sess["output_lines"] = sess["output_lines"][-30:]

            lower_buf = buffer.lower()
            if "enter authorization code" in lower_buf or "enter verification code" in lower_buf:
                sess["status"] = "needs_code"

        if buffer.strip():
            sess["output_lines"].append(buffer.strip())

        rc = await process.wait()
        if rc == 0:
            adc_path = os.path.join(temp_dir, "application_default_credentials.json")
            if not os.path.isfile(adc_path):
                raise RuntimeError("gcloud completed but did not generate application_default_credentials.json")

            with open(adc_path, "r", encoding="utf-8") as f:
                adc_json = json.load(f)

            # Attempt to determine the signed-in Google account email
            email = None
            try:
                env = os.environ.copy()
                env["CLOUDSDK_CONFIG"] = temp_dir
                acct_proc = await asyncio.create_subprocess_exec(
                    gcloud_bin,
                    "auth",
                    "list",
                    "--filter=status:ACTIVE",
                    "--format=value(account)",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                acct_out, _ = await asyncio.wait_for(acct_proc.communicate(), timeout=10)
                if acct_proc.returncode == 0 and acct_out:
                    email = acct_out.decode("utf-8", errors="replace").strip().splitlines()[0].strip()
            except Exception:
                pass

            if not email:
                try:
                    from google.auth.transport.requests import Request as GoogleAuthRequest
                    from google.oauth2.credentials import Credentials as GoogleUserCredentials

                    creds = GoogleUserCredentials.from_authorized_user_info(adc_json)
                    await asyncio.to_thread(creds.refresh, GoogleAuthRequest())
                    if creds.token:
                        userinfo = await asyncio.to_thread(fetch_google_userinfo, creds.token)
                        email = userinfo.get("email")
                except Exception:
                    pass

            sess["authorized_user_json"] = adc_json
            sess["email"] = email
            sess["status"] = "completed"
        else:
            if sess.get("status") != "cancelled":
                err_tail = " | ".join(sess["output_lines"][-4:]) if sess["output_lines"] else f"Exit code {rc}"
                sess["status"] = "failed"
                sess["error"] = f"gcloud sign-in failed: {err_tail}"
    except Exception as e:
        if sess.get("status") != "cancelled":
            sess["status"] = "failed"
            sess["error"] = str(e)
    finally:
        sess["process"] = None
        shutil.rmtree(temp_dir, ignore_errors=True)


@router.post("/gcloud/login/start")
async def start_gcloud_login(current_user: dict = Depends(get_current_user)):
    _cleanup_expired_sessions()
    gcloud_bin = get_gcloud_executable()
    if not gcloud_bin:
        raise HTTPException(
            status_code=400,
            detail="gcloud CLI is not installed in this environment. Use Google OAuth 2.0 Sign-In instead.",
        )

    temp_dir = tempfile.mkdtemp(prefix="scout_gcloud_")
    session_id = f"gcloud_{secrets.token_urlsafe(24)}"
    env = os.environ.copy()
    env["CLOUDSDK_CONFIG"] = temp_dir
    # Prevent gcloud from blocking/opening a broken WSL browser; print the auth URL cleanly instead
    env["BROWSER"] = "echo"

    try:
        process = await asyncio.create_subprocess_exec(
            gcloud_bin,
            "auth",
            "application-default",
            "login",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
    except Exception as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Failed to start gcloud login: {e}")

    gcp_auth_sessions[session_id] = {
        "kind": "gcloud",
        "user_id": current_user["id"],
        "status": "starting",
        "created_at": time.time(),
        "auth_url": None,
        "email": None,
        "authorized_user_json": None,
        "output_lines": [],
        "error": None,
        "process": process,
    }

    asyncio.create_task(_monitor_gcloud_login(session_id, process, temp_dir, gcloud_bin))
    return {"session_id": session_id, "status": "starting"}


@router.get("/gcloud/login/status/{session_id}")
async def get_gcloud_login_status(session_id: str, current_user: dict = Depends(get_current_user)):
    _cleanup_expired_sessions()
    sess = gcp_auth_sessions.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="gcloud login session not found or expired")
    if sess.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")
    return {
        "session_id": session_id,
        "status": sess["status"],
        "auth_url": sess.get("auth_url"),
        "email": sess.get("email"),
        "output_lines": sess.get("output_lines", []),
        "error": sess.get("error"),
    }


@router.post("/gcloud/login/code/{session_id}")
async def submit_gcloud_login_code(
    session_id: str,
    body: GcloudCodeRequest,
    current_user: dict = Depends(get_current_user),
):
    sess = gcp_auth_sessions.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="gcloud login session not found or expired")
    if sess.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")
    proc = sess.get("process")
    if not proc or proc.returncode is not None or not proc.stdin:
        raise HTTPException(status_code=400, detail="gcloud login process is not awaiting input")

    try:
        proc.stdin.write((body.code.strip() + "\n").encode("utf-8"))
        await proc.stdin.drain()
        sess["status"] = "awaiting_browser"
        return {"status": "submitted"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to submit code to gcloud: {e}")


@router.post("/gcloud/login/cancel/{session_id}")
async def cancel_gcloud_login(session_id: str, current_user: dict = Depends(get_current_user)):
    sess = gcp_auth_sessions.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="gcloud login session not found")
    if sess.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    sess["status"] = "cancelled"
    proc = sess.get("process")
    if proc and proc.returncode is None:
        try:
            proc.terminate()
        except Exception:
            pass
    return {"status": "cancelled"}


# ---------------- GCP Resource Discovery (Projects / Orgs / Folders) ----------------

@router.get("/resources")
async def list_accessible_gcp_resources(
    session_id: Optional[str] = None,
    credential_id: Optional[str] = None,
    use_env_adc: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """
    List accessible GCP Projects, Organizations, and Folders for a signed-in
    Google Account session, saved Vault credential, or environment ADC.
    """
    creds_info = None
    if session_id:
        sess = get_completed_gcp_session(session_id, current_user["id"])
        creds_info = sess["authorized_user_json"]
    elif credential_id:
        cred = get_credential(credential_id)
        if not cred or cred.get("provider") != "gcp":
            raise HTTPException(status_code=404, detail="GCP credential not found")
        file_path = cred.get("file_path") or cred.get("data", {}).get("service_account_file")
        if file_path and os.path.isfile(file_path):
            with open(file_path, "r", encoding="utf-8") as f:
                creds_info = json.load(f)
        elif cred.get("auth_type") == "user_account":
            use_env_adc = True
        else:
            raise HTTPException(status_code=400, detail="No credential file associated with this profile")

    def _fetch():
        if creds_info is not None:
            token = get_access_token_from_credentials_info(creds_info)
        elif use_env_adc:
            from google import auth as g_auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
            creds, _ = g_auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            if not creds.valid or not creds.token:
                creds.refresh(GoogleAuthRequest())
            token = creds.token
        else:
            raise ValueError("Provide session_id, credential_id, or use_env_adc=true")
        return discover_gcp_resources(token)

    try:
        return await asyncio.to_thread(_fetch)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to discover GCP projects/organizations: {e}")
