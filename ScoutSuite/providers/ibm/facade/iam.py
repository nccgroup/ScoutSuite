import asyncio
import urllib.parse

from ScoutSuite.core.console import print_debug, print_exception
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.utils import run_concurrently

# ID of the group that every account has, once public access is enabled. See "Managing public access to resources"
# in the IBM Cloud IAM documentation.
PUBLIC_ACCESS_GROUP_ID = 'AccessGroupId-PublicAccess'

# The SDK default is also 60 seconds, it is set explicitly so that it does not depend on the SDK
REQUEST_TIMEOUT_SECONDS = 60

# Safety net: a (buggy) API that keeps returning a next page must not make the scan run forever
MAX_PAGES = 1000

PAGE_SIZE = 100

ACCESS_DENIED_STATUSES = (401, 403)


class IBMPaginationError(Exception):
    pass


class IBMUnexpectedResponseError(Exception):
    pass


def get_query_param(link, name):
    """
    Returns the value of a query parameter of a link, None if there is no link. A link without the parameter is an
    error: ignoring it would silently drop the next pages.
    """
    if not link:
        return None
    values = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get(name)
    if not values:
        raise IBMPaginationError(f'The link to the next page has no "{name}" parameter')
    return values[0]


class IAMFacade:
    """
    Reads the IBM Cloud IAM services: IAM Identity (API keys, account settings, MFA), IAM Access Groups, IAM Policy
    Management and User Management.

    Every list method follows all the pages. A call that fails (for example because the identity running Scout lacks
    the access) is logged once, remembered in 'errors' and does not stop the scan: the data it would have returned is
    missing, so it must never be reported as a passed check. 'errors' is copied to the report by the IAM resources.
    """

    def __init__(self, credentials: IBMCredentials, clients=None):
        # The SDK clients hold the authenticator, hence the credentials: they are only kept in this object, which must
        # never be an attribute of something that is saved in the report (see IBMServicesConfig).
        self._credentials = credentials
        self._clients = {} if clients is None else clients
        self.account_id = credentials.account_id
        self.iam_id = getattr(credentials, 'iam_id', None)
        self._mfa_status_denied = False
        self.errors = {}

    def _client(self, name):
        if name not in self._clients:
            # The SDK requires Python >= 3.11 and is only imported when it is used
            from ibm_platform_services import IamAccessGroupsV2, IamIdentityV1, IamPolicyManagementV1, UserManagementV1
            client_class = {'identity': IamIdentityV1,
                            'access_groups': IamAccessGroupsV2,
                            'policies': IamPolicyManagementV1,
                            'users': UserManagementV1}[name]
            client = client_class(authenticator=self._credentials.authenticator)
            client.set_http_config({'timeout': REQUEST_TIMEOUT_SECONDS})
            client.enable_retries()
            self._clients[name] = client
        return self._clients[name]

    def _record_error(self, collection, exception, partial=False):
        """
        Remembers that a call failed, and logs it the first time. It must be called after the 'except' block, not in
        it: the log would then include the traceback, which contains the message of the exception. The type of the
        exception and the HTTP status are enough, and the message is not known to be free of secrets.
        """
        status = getattr(exception, 'status_code', None)
        if collection in self.errors:
            self.errors[collection]['failures'] += 1
            self.errors[collection]['partial'] = self.errors[collection]['partial'] or partial
            print_debug(f'Failed again to retrieve IAM {collection}: {type(exception).__name__}, HTTP {status}')
            return
        reason = 'access_denied' if status in ACCESS_DENIED_STATUSES else 'error'
        self.errors[collection] = {'reason': reason, 'http_status': status, 'failures': 1, 'partial': partial}
        print_exception(f'Failed to retrieve IAM {collection} ({reason}, {type(exception).__name__}, '
                        f'HTTP {status}){": the data is incomplete" if partial else ""}')

    def record_unexpected_response(self, collection):
        """
        Records that the answer of a call is not usable: it does not have the data that Scout needs.
        """
        self._record_error(collection, IBMUnexpectedResponseError())

    async def _list_all(self, collection, request, items_key, next_token):
        """
        Follows all the pages of a list call.

        :param collection:  name used to report a failure
        :param request:     function that takes the token of the page (None for the first one) and returns the result
        :param items_key:   key of the items in a page
        :param next_token:  function that takes a page and returns the token of the next one (None for the last one)
        :return:            the items. If a call fails, the items of the previous pages (none if it is the first)
        """
        items = []
        token = None
        seen_tokens = set()
        pages_read = 0
        try:
            for _ in range(MAX_PAGES):
                page = await run_concurrently(lambda token=token: request(token))
                pages_read += 1
                items.extend(page.get(items_key) or [])
                token = next_token(page)
                if token is None:
                    return items
                if token in seen_tokens:
                    raise IBMPaginationError('The next page is a page that was already received')
                seen_tokens.add(token)
            raise IBMPaginationError(f'More than {MAX_PAGES} pages')
        except Exception as e:
            error = e
        self._record_error(collection, error, partial=pages_read > 0)
        return items

    async def _get(self, collection, request):
        try:
            return await run_concurrently(request)
        except Exception as e:
            error = e
        self._record_error(collection, error)
        return None

    async def get_users(self):
        client = self._client('users')
        return await self._list_all(
            'users',
            lambda token: client.list_users(self.account_id, limit=PAGE_SIZE, start=token).get_result(),
            'resources',
            lambda page: get_query_param(page.get('next_url'), '_start'))

    async def _get_result(self, collection, request, required_keys):
        """
        Returns the result of a call that returns one object. A result that lacks all the keys that Scout needs is an
        error: it would otherwise be seen as a setting that has no value, and not as missing data.
        """
        response = await self._get(collection, request)
        if response is None:
            return None
        result = response.get_result()
        if not isinstance(result, dict) or not any(result.get(key) is not None for key in required_keys):
            self.record_unexpected_response(collection)
            return None
        return result

    async def get_user_mfa_status(self, iam_id):
        client = self._client('identity')

        def request():
            # The access is not per user: when it is denied for one user, it is denied for all of them. The other
            # failures are not known to be the same for every user, they are retried
            if self._mfa_status_denied:
                return None
            try:
                return client.get_mfa_status(self.account_id, iam_id)
            except Exception as e:
                if getattr(e, 'status_code', None) in ACCESS_DENIED_STATUSES:
                    self._mfa_status_denied = True
                raise

        return await self._get_result('user_mfa_status', request, ('id_based_mfa', 'account_based_mfa'))

    async def get_access_groups(self):
        client = self._client('access_groups')
        return await self._list_all(
            'access_groups',
            lambda token: client.list_access_groups(self.account_id, limit=PAGE_SIZE, offset=token).get_result(),
            'groups',
            lambda page: get_query_param((page.get('next') or {}).get('href'), 'offset'))

    async def get_access_group_members(self, access_group_id):
        client = self._client('access_groups')
        return await self._list_all(
            'access_group_members',
            lambda token: client.list_access_group_members(access_group_id, limit=PAGE_SIZE,
                                                           offset=token).get_result(),
            'members',
            lambda page: get_query_param((page.get('next') or {}).get('href'), 'offset'))

    async def get_policies(self, collection='policies', access_group_id=None, iam_id=None):
        """
        Returns the policies in the format of the v2 API, which can also express the policies created with the v1 API.

        The API only returns the policies whose target service the identity can view, without an error: what is
        missing is not known. See get_identity_policies.
        """
        client = self._client('policies')
        return await self._list_all(
            collection,
            lambda token: client.list_v2_policies(self.account_id, iam_id=iam_id, access_group_id=access_group_id,
                                                  state='active', limit=PAGE_SIZE, start=token).get_result(),
            'policies',
            lambda page: (page.get('next') or {}).get('start'))

    async def get_identity_policies(self):
        """
        Returns the policies of the identity that runs Scout: its own and those of its access groups. They tell what
        the identity can view, and so whether the list of policies is complete.

        Returns None if they cannot be determined: the IAM ID is unknown, or a call failed.
        """
        if not self.iam_id:
            return None
        client = self._client('access_groups')
        groups = await self._list_all(
            'identity_access_groups',
            # The membership type is required with the IAM ID. Without 'all', the groups that the identity is in
            # through dynamic rules may be missed
            lambda token: client.list_access_groups(self.account_id, iam_id=self.iam_id, membership_type='all',
                                                    hide_public_access=True, limit=PAGE_SIZE,
                                                    offset=token).get_result(),
            'groups',
            lambda page: get_query_param((page.get('next') or {}).get('href'), 'offset'))
        policies = await self.get_policies('identity_policies', iam_id=self.iam_id)
        group_policies = await asyncio.gather(
            *(self.get_policies('identity_policies', access_group_id=group['id']) for group in groups if group.get('id')))
        if 'identity_access_groups' in self.errors or 'identity_policies' in self.errors:
            return None
        return policies + [policy for group in group_policies for policy in group]

    async def get_api_keys(self, key_type):
        """
        Returns all the API keys of the account of a type, 'user' or 'serviceid'.
        """
        client = self._client('identity')
        return await self._list_all(
            f'{key_type}_api_keys',
            lambda token: client.list_api_keys(account_id=self.account_id, scope='account', type=key_type,
                                               pagesize=PAGE_SIZE, pagetoken=token).get_result(),
            'apikeys',
            lambda page: get_query_param(page.get('next'), 'pagetoken'))

    async def get_identity_account_settings(self):
        client = self._client('identity')
        return await self._get_result('account_settings', lambda: client.get_account_settings(self.account_id),
                                      ('mfa',))

    async def get_access_groups_account_settings(self):
        client = self._client('access_groups')
        return await self._get_result('public_access_settings', lambda: client.get_account_settings(self.account_id),
                                      ('public_access_enabled',))
