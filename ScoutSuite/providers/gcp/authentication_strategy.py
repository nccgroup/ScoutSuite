import json
import logging
import os
import subprocess
import sys
import warnings

from google import auth
from google.auth.exceptions import DefaultCredentialsError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials as GoogleUserCredentials

from ScoutSuite.providers.base.authentication_strategy import AuthenticationStrategy, AuthenticationException
from ScoutSuite.providers.gcp.oauth import (
    fetch_google_userinfo,
    get_gcloud_executable,
    load_oauth_client_config,
    run_local_browser_oauth,
)

DEFAULT_SCOUTSUITE_GCP_USER_CREDS = os.path.expanduser("~/.config/scoutsuite/gcp_user_credentials.json")


def _save_authorized_user_file(authorized_user: dict, target_path: str) -> str:
    abs_path = os.path.abspath(target_path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(abs_path, "w", encoding="utf-8") as f:
        json.dump(authorized_user, f, indent=2)
    try:
        os.chmod(abs_path, 0o600)
    except OSError:
        pass
    return abs_path


class GCPAuthenticationStrategy(AuthenticationStrategy):

    def authenticate(
        self,
        user_account=None,
        user_account_browser=None,
        service_account=None,
        user_credentials_file=None,
        oauth_client_secrets=None,
        client_id=None,
        client_secret=None,
        programmatic_execution=True,
        **kwargs
    ):
        """
        Implements authentication for the GCP provider.
        Refer to https://google-auth.readthedocs.io/en/stable/reference/google.auth.html.
        """

        try:
            # Set logging level to error for libraries as otherwise generates a lot of warnings
            logging.getLogger('googleapiclient').setLevel(logging.ERROR)
            logging.getLogger('google.auth').setLevel(logging.ERROR)
            logging.getLogger('google_auth_httplib2').setLevel(logging.ERROR)
            logging.getLogger('urllib3').setLevel(logging.ERROR)

            user_email = None

            if service_account:
                client_secrets_path = os.path.abspath(service_account)
                os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = client_secrets_path
                credentials, default_project_id = auth.default()

            elif user_credentials_file and not user_account_browser:
                creds_path = os.path.abspath(user_credentials_file)
                if not os.path.isfile(creds_path):
                    raise AuthenticationException(f'Google user credentials file not found: {creds_path}')
                warnings.filterwarnings("ignore", "Your application has authenticated using end user credentials")
                os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = creds_path
                credentials, default_project_id = auth.default()

            elif user_account_browser:
                warnings.filterwarnings("ignore", "Your application has authenticated using end user credentials")
                credentials, default_project_id, user_email = self._authenticate_via_browser(
                    user_credentials_file=user_credentials_file,
                    oauth_client_secrets=oauth_client_secrets,
                    client_id=client_id,
                    client_secret=client_secret,
                )

            elif user_account:
                # disable GCP warning about using User Accounts
                warnings.filterwarnings("ignore", "Your application has authenticated using end user credentials")
                try:
                    credentials, default_project_id = auth.default()
                except DefaultCredentialsError as adc_err:
                    oauth_config = load_oauth_client_config(
                        oauth_client_secrets=oauth_client_secrets,
                        client_id=client_id,
                        client_secret=client_secret,
                    )
                    if oauth_config:
                        credentials, default_project_id, user_email = self._authenticate_via_browser(
                            user_credentials_file=user_credentials_file,
                            oauth_client_secrets=oauth_client_secrets,
                            client_id=client_id,
                            client_secret=client_secret,
                        )
                    elif not programmatic_execution and sys.stdin.isatty() and get_gcloud_executable():
                        credentials, default_project_id, user_email = self._authenticate_via_gcloud()
                    else:
                        raise AuthenticationException(
                            f'No Google Account credentials found ({adc_err}). '
                            'Sign in using --user-account-browser, provide --user-credentials-file, '
                            'or run "gcloud auth application-default login".'
                        )
            else:
                raise AuthenticationException('Failed to authenticate to GCP - no supported account type')

            if not credentials:
                raise AuthenticationException('No credentials')

            # Refresh OAuth user credentials up front so revoked/expired tokens fail immediately
            if isinstance(credentials, GoogleUserCredentials):
                if (not credentials.valid or credentials.expired) and credentials.refresh_token:
                    credentials.refresh(GoogleAuthRequest())
                if not user_email and credentials.token:
                    userinfo = fetch_google_userinfo(credentials.token)
                    user_email = userinfo.get("email")

            credentials.is_service_account = service_account is not None
            credentials.default_project_id = default_project_id
            if user_email:
                credentials.user_email = user_email

            return credentials

        except AuthenticationException:
            raise
        except Exception as e:
            raise AuthenticationException(e)

    def _authenticate_via_browser(
        self,
        user_credentials_file=None,
        oauth_client_secrets=None,
        client_id=None,
        client_secret=None,
    ):
        oauth_config = load_oauth_client_config(
            oauth_client_secrets=oauth_client_secrets,
            client_id=client_id,
            client_secret=client_secret,
        )
        if oauth_config:
            authorized_user, userinfo = run_local_browser_oauth(
                client_id=oauth_config["client_id"],
                client_secret=oauth_config["client_secret"],
                auth_uri=oauth_config["auth_uri"],
                token_uri=oauth_config["token_uri"],
            )
            target_path = user_credentials_file or DEFAULT_SCOUTSUITE_GCP_USER_CREDS
            saved_path = _save_authorized_user_file(authorized_user, target_path)
            os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = saved_path
            credentials, default_project_id = auth.default()
            return credentials, default_project_id, userinfo.get("email")

        if get_gcloud_executable():
            return self._authenticate_via_gcloud()

        raise AuthenticationException(
            'Interactive Google Account browser login requires either OAuth client credentials '
            '(--oauth-client-secrets or --client-id/--client-secret, or GOOGLE_OAUTH_CLIENT_ID/'
            'GOOGLE_OAUTH_CLIENT_SECRET env vars) or the gcloud CLI installed.'
        )

    def _authenticate_via_gcloud(self):
        gcloud_bin = get_gcloud_executable()
        if not gcloud_bin:
            raise AuthenticationException('gcloud CLI is not installed')
        proc = subprocess.run([gcloud_bin, 'auth', 'application-default', 'login'])
        if proc.returncode != 0:
            raise AuthenticationException('gcloud auth application-default login failed or was cancelled')
        credentials, default_project_id = auth.default()
        return credentials, default_project_id, None
