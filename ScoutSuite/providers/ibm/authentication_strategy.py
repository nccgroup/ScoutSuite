import base64
import json
import os

from ScoutSuite.core.console import print_debug
from ScoutSuite.providers.base.authentication_strategy import AuthenticationStrategy, AuthenticationException

API_KEY_ENV_VAR = 'IBMCLOUD_API_KEY'


class IBMCredentials:
    """
    Holds the IBM Cloud authenticator.

    Secrets (API keys, tokens) must only ever live in this object: it is stored in the provider's "credentials"
    attribute, which ScoutJsonEncoder removes by name before the report is written. Never copy them to a facade,
    a resource or any other attribute.
    """

    def __init__(self, authenticator, account_id=None, iam_id=None):
        self.authenticator = authenticator
        self.account_id = account_id
        # The IAM ID of the identity that runs Scout: it is not a secret
        self.iam_id = iam_id


class IBMAuthenticationStrategy(AuthenticationStrategy):
    """
    Implements authentication for the IBM Cloud provider, using either an IAM API key or a trusted profile
    (compute resource token).
    """

    def authenticate(self, ibm_api_key=None, ibm_trusted_profile_id=None, ibm_trusted_profile_name=None,
                     ibm_cr_token_file=None, ibm_vpc_instance=False, ibm_account_id=None, **kwargs):
        try:
            # The IBM SDKs require Python >= 3.11 and are only imported when this provider is used
            try:
                from ibm_cloud_sdk_core.authenticators import ContainerAuthenticator, IAMAuthenticator, \
                    VPCInstanceAuthenticator
            except ImportError:
                raise AuthenticationException('The IBM Cloud provider requires Python 3.11 or later and the IBM '
                                              'Cloud SDK packages listed in requirements.txt')

            use_trusted_profile = bool(ibm_trusted_profile_id or ibm_trusted_profile_name)

            if use_trusted_profile:
                if ibm_api_key:
                    raise AuthenticationException('Use either an API key or a trusted profile, not both')
                if ibm_trusted_profile_id and ibm_trusted_profile_name:
                    raise AuthenticationException('Use either a trusted profile ID or a trusted profile name, '
                                                  'not both')
                if ibm_vpc_instance:
                    authenticator = VPCInstanceAuthenticator(iam_profile_id=ibm_trusted_profile_id,
                                                             iam_profile_name=ibm_trusted_profile_name)
                else:
                    self._check_cr_token_files(ibm_cr_token_file)
                    authenticator = ContainerAuthenticator(cr_token_filename=ibm_cr_token_file,
                                                           iam_profile_id=ibm_trusted_profile_id,
                                                           iam_profile_name=ibm_trusted_profile_name)
            else:
                api_key = ibm_api_key or os.environ.get(API_KEY_ENV_VAR)
                if not api_key:
                    raise AuthenticationException(f'No credentials provided: set the {API_KEY_ENV_VAR} environment '
                                                  f'variable, use --api-key, or use a trusted profile')
                authenticator = IAMAuthenticator(api_key)

            # Requesting an IAM token proves that the credentials are valid
            token = authenticator.token_manager.get_token()

            # The account ID of the token is authoritative: --account-id may only fill it in when the token has none
            token_account_id = self._get_account_id(token)
            if token_account_id and ibm_account_id and token_account_id != ibm_account_id:
                raise AuthenticationException(f'--account-id {ibm_account_id} does not match the account of the '
                                              f'credentials ({token_account_id})')

            return IBMCredentials(authenticator, token_account_id or ibm_account_id, self._get_iam_id(token))

        except AuthenticationException:
            raise
        except Exception as e:
            # Only the exception type and the HTTP status (if any) are reported, to avoid leaking sensitive data.
            # "from None" keeps the original exception, which may contain secrets, out of --debug tracebacks.
            details = type(e).__name__
            if getattr(e, 'status_code', None):
                details += f', HTTP {e.status_code}'
            print_debug(f'IBM Cloud authentication failure: {details}')
            raise AuthenticationException(f'IBM Cloud authentication failed ({details})') from None

    @staticmethod
    def _check_cr_token_files(cr_token_file):
        """
        Reports a missing or unreadable compute resource token file by path. When no file is given, the SDK tries its
        default locations, which are all reported if none of them is readable.
        """
        from ibm_cloud_sdk_core.token_managers.container_token_manager import ContainerTokenManager
        candidates = [cr_token_file] if cr_token_file else [ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME1,
                                                            ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME2,
                                                            ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME3]
        if not any(os.path.isfile(path) and os.access(path, os.R_OK) for path in candidates):
            paths = ', '.join(candidates)
            raise AuthenticationException(f'Compute resource token file not found or not readable: {paths}')

    @staticmethod
    def _get_claims(token):
        try:
            payload = token.split('.')[1]
            return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        except (AttributeError, IndexError, TypeError, ValueError):
            return {}

    @classmethod
    def _get_account_id(cls, token):
        """
        Reads the account ID from the claims of an IAM access token. The token has just been issued by IAM over TLS,
        so its signature is not verified. The value is used to name the report and to check --account-id: it is not
        used for any authorization decision.
        """
        try:
            return cls._get_claims(token)['account']['bss']
        except (KeyError, TypeError):
            return None

    @classmethod
    def _get_iam_id(cls, token):
        """
        Reads the IAM ID of the identity from the claims of the token. It is only used to look up the policies of that
        identity, to tell if the access it has is enough to see all the policies: not for any authorization decision.
        """
        iam_id = cls._get_claims(token).get('iam_id')
        return iam_id if isinstance(iam_id, str) else None
