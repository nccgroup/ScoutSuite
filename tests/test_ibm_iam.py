import asyncio
import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from ScoutSuite import ERRORS_LIST
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.output.result_encoder import ScoutResultEncoder
from ScoutSuite.providers.base.services import BaseServicesConfig
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.base import IBMFacade
from ScoutSuite.providers.ibm.facade.common import IBMPaginationError, PAGE_SIZE, REQUEST_TIMEOUT_SECONDS, get_query_param
from ScoutSuite.providers.ibm.facade.iam import IAMFacade, PUBLIC_ACCESS_GROUP_ID
from ScoutSuite.providers.ibm.provider import IBMProvider
from ScoutSuite.providers.ibm.resources.iam.base import IAM
from ScoutSuite.providers.ibm.services import IBMServicesConfig

ACCOUNT = 'acct1'
SECRET = 'test-secret-value-that-must-never-be-reported'
API_KEY_VALUE = 'api-key-value-that-must-never-be-in-the-report'
ROLE = 'crn:v1:bluemix:public:iam::::role:'
SERVICE_ROLE = 'crn:v1:bluemix:public:iam::::serviceRole:'
OLD_DATE = '2020-01-01T00:00:00+0000'
DATE_FORMAT = '%Y-%m-%dT%H:%M:%S+0000'


def days_ago(days):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime(DATE_FORMAT)


RECENT_DATE = days_ago(0)


class FakeAuthenticator:
    def __init__(self, api_key):
        self.api_key = api_key


class FakeApiException(Exception):
    def __init__(self, status_code, message=''):
        super().__init__(message)
        self.status_code = status_code


class FakeResponse:
    def __init__(self, result):
        self._result = result

    def get_result(self):
        return self._result


class FakeClient:
    """
    Answers the calls with the handlers. A handler that returns an exception makes the call fail with it.
    """

    def __init__(self):
        self.calls = []
        self.handlers = {}

    def __getattr__(self, name):
        if name.startswith('_') or name not in self.handlers:
            raise AttributeError(name)

        def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            result = self.handlers[name](*args, **kwargs)
            if isinstance(result, Exception):
                raise result
            return FakeResponse(result)

        return method

    def calls_of(self, name):
        return [(args, kwargs) for call_name, args, kwargs in self.calls if call_name == name]


def serve(items_key, pages, token_parameter, next_link):
    """
    A list call: the pages are lists of items (or an exception), and the token of a page is its index. The token of
    the first page is None.
    """

    def handler(*args, **kwargs):
        index = int(kwargs.get(token_parameter) or 0)
        if isinstance(pages[index], Exception):
            return pages[index]
        result = {items_key: pages[index]}
        if index + 1 < len(pages):
            result.update(next_link(index + 1))
        return result

    return handler


def user(iam_id, first_name, state='ACTIVE', realm='IBMid'):
    return {'id': f'profile-{iam_id}', 'iam_id': iam_id, 'realm': realm, 'state': state, 'firstname': first_name,
            'lastname': 'Test', 'email': f'{first_name.lower()}@example.com', 'account_id': ACCOUNT}


def policy(policy_id, subject, roles, resource, policy_type='access'):
    return {'id': policy_id, 'type': policy_type, 'state': 'active', 'description': f'policy {policy_id}',
            'subject': {'attributes': [{'key': key, 'operator': 'stringEquals', 'value': value}
                                       for key, value in subject.items()]},
            'resource': {'attributes': [{'key': key, 'operator': 'stringEquals', 'value': value}
                                        for key, value in resource.items()]},
            'control': {'grant': {'roles': [{'role_id': role} for role in roles]}},
            'created_at': OLD_DATE, 'last_modified_at': OLD_DATE}


def api_key(key_id, created_at, disabled=False):
    return {'id': key_id, 'name': f'name {key_id}', 'iam_id': 'IBMid-1', 'account_id': ACCOUNT, 'created_at': created_at,
            'created_by': 'IBMid-1', 'modified_at': created_at, 'locked': False, 'disabled': disabled,
            'crn': f'crn:v1:bluemix:public:iam-identity::a/{ACCOUNT}::apikey:{key_id}', 'apikey': API_KEY_VALUE,
            'activity': {'last_authn': RECENT_DATE, 'authn_count': 3}}


USERS = [[user('IBMid-1', 'Alice')], [user('IBMid-2', 'Bob')], [user('IBMid-3', 'Carol', state='PENDING')]]
GROUPS = [[{'id': PUBLIC_ACCESS_GROUP_ID, 'name': 'Public Access', 'description': 'Everybody'}],
          [{'id': 'AccessGroupId-1', 'name': 'admins', 'description': 'The admins'}]]
MEMBERS = [[{'iam_id': 'IBMid-1', 'type': 'user', 'name': 'Alice Test'}],
           [{'iam_id': 'iam-ServiceId-1', 'type': 'service', 'name': 'service'}]]
POLICIES = [[policy('policy-1', {'iam_id': 'IBMid-1'}, [ROLE + 'Administrator'], {'accountId': ACCOUNT})],
            [policy('policy-2', {'access_group_id': 'AccessGroupId-1'}, [ROLE + 'Viewer'],
                    {'accountId': ACCOUNT, 'serviceName': 'cloud-object-storage'}),
             policy('policy-3', {'serviceName': 'cloud-object-storage'}, [SERVICE_ROLE + 'Reader'],
                    {'accountId': ACCOUNT, 'serviceName': 'kms'}, policy_type='authorization')]]
PUBLIC_ACCESS_POLICIES = [[policy('public-1', {'access_group_id': PUBLIC_ACCESS_GROUP_ID},
                                  [SERVICE_ROLE + 'ContentReader'],
                                  {'accountId': ACCOUNT, 'serviceName': 'cloud-object-storage'})]]
API_KEYS = {'user': [[api_key('ApiKey-1', OLD_DATE)], [api_key('ApiKey-2', RECENT_DATE)]],
            'serviceid': [[api_key('ApiKey-3', OLD_DATE, disabled=True)]]}
MFA = {'IBMid-1': {'iam_id': 'IBMid-1', 'effective_mfa_type': 'id_based_mfa',
                   'id_based_mfa': {'trait_account_default': 'NONE', 'trait_effective': 'NONE', 'complies': True}},
       'IBMid-2': {'iam_id': 'IBMid-2', 'effective_mfa_type': 'id_based_mfa',
                   'id_based_mfa': {'trait_account_default': 'NONE', 'trait_user_specific': 'TOTP',
                                    'trait_effective': 'TOTP', 'complies': False, 'comply_state': 'NO'}}}
IDENTITY_SETTINGS = {'account_id': ACCOUNT, 'mfa': 'NONE', 'restrict_create_platform_apikey': 'NOT_RESTRICTED',
                     'restrict_create_service_id': 'RESTRICTED', 'session_expiration_in_seconds': '86400',
                     'session_invalidation_in_seconds': '7200', 'max_sessions_per_identity': '-1',
                     'allowed_ip_addresses': '', 'restrict_user_list_visibility': 'NOT_RESTRICTED'}


def methods_status(totp=False, verisign=False, security_questions=False, complies=True):
    """
    The answer of the MFA status of a user whose requirement is the account based MFA.
    """
    return {'effective_mfa_type': 'account_based_mfa',
            'account_based_mfa': {'complies': complies,
                                  'totp': {'required': totp, 'enrolled': False},
                                  'verisign': {'required': verisign, 'enrolled': False},
                                  'security_questions': {'required': security_questions, 'enrolled': False}}}


def with_tags(raw_policy, tags):
    raw_policy['resource']['tags'] = [{'key': key, 'value': value, 'operator': 'stringEquals'} for key, value in tags]
    return raw_policy


# The identity that runs Scout. It can view all the services, so the API returns all the policies
IDENTITY = 'iam-ServiceId-scout'
IDENTITY_POLICIES = [
    [policy('identity-1', {'iam_id': IDENTITY}, [ROLE + 'Viewer'], {'accountId': ACCOUNT, 'serviceType': 'service'})],
    [policy('identity-2', {'iam_id': IDENTITY}, [ROLE + 'Viewer'],
            {'accountId': ACCOUNT, 'serviceType': 'platform_service'})]]
IDENTITY_GROUPS = []
IDENTITY_GROUP_POLICIES = {}


def list_policies(account_id, access_group_id=None, iam_id=None, **kwargs):
    if iam_id == IDENTITY:
        pages = IDENTITY_POLICIES
    elif access_group_id in IDENTITY_GROUP_POLICIES:
        pages = IDENTITY_GROUP_POLICIES[access_group_id]
    else:
        pages = PUBLIC_ACCESS_POLICIES if access_group_id == PUBLIC_ACCESS_GROUP_ID else POLICIES
    return serve('policies', pages, 'start', lambda index: {'next': {'start': str(index)}})(**kwargs)


def list_access_groups(account_id, iam_id=None, **kwargs):
    if iam_id:
        return {'groups': IDENTITY_GROUPS}
    return serve('groups', GROUPS, 'offset',
                 lambda index: {'next': {'href': f'https://iam.cloud.ibm.com/v2/groups?account_id={ACCOUNT}'
                                                 f'&offset={index}'}})(**kwargs)


def policy_listing(policies=(), public_policies=(), identity_policies=IDENTITY_POLICIES):
    """
    The policies that the API returns: those of the account, of the Public Access group, and of the identity that runs
    Scout (they tell if the other ones are all there).
    """

    def handler(account_id, access_group_id=None, iam_id=None, **kwargs):
        if iam_id == IDENTITY:
            return {'policies': [raw_policy for page in identity_policies for raw_policy in page]}
        return {'policies': list(public_policies if access_group_id else policies)}

    return handler


def list_api_keys(**kwargs):
    return serve('apikeys', API_KEYS[kwargs['type']], 'pagetoken',
                 lambda index: {'next': f'https://iam.cloud.ibm.com/v1/apikeys?pagesize=1&pagetoken={index}'})(**kwargs)


def build_clients(overrides=None):
    handlers = {
        ('users', 'list_users'): serve(
            'resources', USERS, 'start',
            lambda index: {'next_url': f'https://user-management.cloud.ibm.com/v2/accounts/{ACCOUNT}/users'
                                       f'?limit=1&_start={index}'}),
        ('identity', 'get_mfa_status'): lambda account_id, iam_id: MFA[iam_id],
        ('identity', 'list_api_keys'): list_api_keys,
        ('identity', 'get_account_settings'): lambda account_id: IDENTITY_SETTINGS,
        ('access_groups', 'list_access_groups'): list_access_groups,
        ('access_groups', 'list_access_group_members'): serve(
            'members', MEMBERS, 'offset',
            lambda index: {'next': {'href': f'https://iam.cloud.ibm.com/v2/groups/x/members?offset={index}'}}),
        ('access_groups', 'get_account_settings'): lambda account_id: {'public_access_enabled': True},
        ('policies', 'list_v2_policies'): list_policies,
    }
    handlers.update(overrides or {})
    clients = {}
    for (client_name, method), handler in handlers.items():
        clients.setdefault(client_name, FakeClient()).handlers[method] = handler
    return clients


def denied(*args, **kwargs):
    return FakeApiException(403, f'forbidden {SECRET}')


async def run_directly(function, backoff_seconds=15):
    """
    Replaces run_concurrently, which needs the throttler that Scout creates when it runs.
    """
    return function()


class IAMFixtures:

    def setUp(self):
        ERRORS_LIST.clear()
        self.addCleanup(ERRORS_LIST.clear)
        self.credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT, iam_id=IDENTITY)

    def make_facade(self, overrides=None, credentials=None):
        self.clients = build_clients(overrides)
        return IAMFacade(credentials or self.credentials, clients=self.clients)


class AsyncIAMTestCase(IAMFixtures, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def fetch_provider(self, overrides=None, account_id=ACCOUNT):
        """
        Fetches the IAM service of a provider whose SDK clients are fake, like Scout does.
        """
        clients = build_clients(overrides)
        self.clients = clients
        provider = IBMProvider(credentials=IBMCredentials(FakeAuthenticator(SECRET), account_id=account_id,
                                                          iam_id=IDENTITY), skipped_services=['vpc', 'cos'])
        with mock.patch.object(IAMFacade, '_client', lambda facade, name: clients[name]):
            await provider.fetch()
        return provider

    @staticmethod
    def analyze(provider):
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        return {name: finding['items'] for name, finding in provider.services['iam']['findings'].items()}


class TestQueryParameter(unittest.TestCase):

    def test_no_link(self):
        self.assertIsNone(get_query_param(None, 'offset'))
        self.assertIsNone(get_query_param('', 'offset'))

    def test_parameter_of_the_link(self):
        self.assertEqual(get_query_param('https://iam.cloud.ibm.com/v2/groups?limit=1&offset=50', 'offset'), '50')

    def test_link_without_the_parameter_is_an_error(self):
        with self.assertRaises(IBMPaginationError):
            get_query_param('https://iam.cloud.ibm.com/v2/groups?limit=1', 'offset')


class TestPagination(AsyncIAMTestCase):
    """
    Every list call must follow all the pages. Each one has its own way to paginate.
    """

    def assert_tokens(self, client_name, method, parameter, tokens):
        calls = self.clients[client_name].calls_of(method)
        self.assertEqual([kwargs.get(parameter) for _, kwargs in calls], tokens)
        for _, kwargs in calls:
            self.assertEqual(kwargs.get('limit', kwargs.get('pagesize')), PAGE_SIZE)

    async def test_users(self):
        facade = self.make_facade()
        users = await facade.get_users()
        self.assertEqual([u['iam_id'] for u in users], ['IBMid-1', 'IBMid-2', 'IBMid-3'])
        self.assert_tokens('users', 'list_users', 'start', [None, '1', '2'])
        self.assertEqual(facade.errors, {})

    async def test_access_groups(self):
        facade = self.make_facade()
        groups = await facade.get_access_groups()
        self.assertEqual([g['id'] for g in groups], [PUBLIC_ACCESS_GROUP_ID, 'AccessGroupId-1'])
        self.assert_tokens('access_groups', 'list_access_groups', 'offset', [None, '1'])
        self.assertEqual(facade.errors, {})

    async def test_access_group_members(self):
        facade = self.make_facade()
        members = await facade.get_access_group_members('AccessGroupId-1')
        self.assertEqual([m['iam_id'] for m in members], ['IBMid-1', 'iam-ServiceId-1'])
        self.assert_tokens('access_groups', 'list_access_group_members', 'offset', [None, '1'])
        self.assertEqual(facade.errors, {})

    async def test_policies(self):
        facade = self.make_facade()
        policies = await facade.get_policies()
        self.assertEqual([p['id'] for p in policies], ['policy-1', 'policy-2', 'policy-3'])
        self.assert_tokens('policies', 'list_v2_policies', 'start', [None, '1'])
        self.assertEqual(facade.errors, {})

    async def test_policies_of_the_public_access_group_are_requested_by_group(self):
        facade = self.make_facade()
        policies = await facade.get_policies('public_access_policies', access_group_id=PUBLIC_ACCESS_GROUP_ID)
        self.assertEqual([p['id'] for p in policies], ['public-1'])
        [(args, kwargs)] = self.clients['policies'].calls_of('list_v2_policies')
        self.assertEqual(args, (ACCOUNT,))
        self.assertEqual(kwargs['access_group_id'], PUBLIC_ACCESS_GROUP_ID)

    async def test_api_keys_of_both_types(self):
        facade = self.make_facade()
        user_keys = await facade.get_api_keys('user')
        service_id_keys = await facade.get_api_keys('serviceid')
        self.assertEqual([k['id'] for k in user_keys], ['ApiKey-1', 'ApiKey-2'])
        self.assertEqual([k['id'] for k in service_id_keys], ['ApiKey-3'])
        calls = self.clients['identity'].calls_of('list_api_keys')
        self.assertEqual([kwargs['pagetoken'] for _, kwargs in calls], [None, '1', None])
        self.assertEqual([kwargs['type'] for _, kwargs in calls], ['user', 'user', 'serviceid'])
        self.assertEqual({kwargs['scope'] for _, kwargs in calls}, {'account'})
        self.assertEqual({kwargs['account_id'] for _, kwargs in calls}, {ACCOUNT})
        self.assertEqual(facade.errors, {})

    async def test_a_page_that_repeats_is_an_error_and_ends(self):
        # Every page links to the page 1, forever
        loop = serve('resources', [[user('IBMid-1', 'Alice')]] * 5, 'start',
                     lambda index: {'next_url': 'https://user-management.cloud.ibm.com/v2/users?_start=1'})
        facade = self.make_facade({('users', 'list_users'): loop})
        users = await facade.get_users()
        self.assertEqual(len(users), 2)  # The page 0, and the page 1 once
        self.assertEqual(len(self.clients['users'].calls_of('list_users')), 2)
        self.assertEqual(facade.errors['users'],
                         {'reason': 'error', 'http_status': None, 'failures': 1, 'partial': True})

    async def test_a_link_without_a_token_is_an_error(self):
        pages = serve('resources', USERS, 'start',
                      lambda index: {'next_url': 'https://user-management.cloud.ibm.com/v2'})
        facade = self.make_facade({('users', 'list_users'): pages})
        users = await facade.get_users()
        self.assertEqual([u['iam_id'] for u in users], ['IBMid-1'])
        self.assertTrue(facade.errors['users']['partial'])

    async def test_access_denied_on_the_first_page(self):
        facade = self.make_facade({('identity', 'list_api_keys'): denied})
        self.assertEqual(await facade.get_api_keys('user'), [])
        self.assertEqual(facade.errors['user_api_keys'],
                         {'reason': 'access_denied', 'http_status': 403, 'failures': 1, 'partial': False})
        self.assertNotIn('serviceid_api_keys', facade.errors)

    async def test_failure_on_a_later_page_keeps_the_pages_and_says_it_is_partial(self):
        pages = serve('resources', [USERS[0], FakeApiException(500), USERS[2]], 'start',
                      lambda index: {'next_url': f'https://user-management.cloud.ibm.com/v2/users?_start={index}'})
        facade = self.make_facade({('users', 'list_users'): pages})
        users = await facade.get_users()
        self.assertEqual([u['iam_id'] for u in users], ['IBMid-1'])
        self.assertEqual(facade.errors['users'],
                         {'reason': 'error', 'http_status': 500, 'failures': 1, 'partial': True})

    async def test_the_failure_is_logged_once_and_counted(self):
        facade = self.make_facade({('identity', 'get_mfa_status'): lambda *args: FakeApiException(500)})
        with self.assertLogs('scout', level='ERROR') as logs:
            for iam_id in ('IBMid-1', 'IBMid-2', 'IBMid-3'):
                self.assertIsNone(await facade.get_user_mfa_status(iam_id))
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(len(ERRORS_LIST), 1)
        self.assertEqual(facade.errors['user_mfa_status']['failures'], 3)
        self.assertEqual(len(self.clients['identity'].calls_of('get_mfa_status')), 3)

    async def test_the_mfa_status_is_not_requested_again_after_it_is_denied(self):
        for status in (401, 403):
            with self.subTest(status):
                facade = self.make_facade({('identity', 'get_mfa_status'): lambda *args: FakeApiException(status)})
                for iam_id in ('IBMid-1', 'IBMid-2', 'IBMid-3'):
                    self.assertIsNone(await facade.get_user_mfa_status(iam_id))
                self.assertEqual(len(self.clients['identity'].calls_of('get_mfa_status')), 1)
                self.assertEqual(facade.errors['user_mfa_status']['failures'], 1)
                self.assertEqual(facade.errors['user_mfa_status']['reason'], 'access_denied')

    async def test_the_mfa_status_of_the_other_users_is_requested_after_another_error(self):
        answers = [FakeApiException(500), MFA['IBMid-1'], FakeApiException(404)]
        facade = self.make_facade({('identity', 'get_mfa_status'): lambda *args: answers.pop(0)})
        results = [await facade.get_user_mfa_status(iam_id) for iam_id in ('IBMid-1', 'IBMid-2', 'IBMid-3')]
        self.assertEqual([result is not None for result in results], [False, True, False])
        self.assertEqual(len(self.clients['identity'].calls_of('get_mfa_status')), 3)
        self.assertEqual(facade.errors['user_mfa_status']['failures'], 2)

    async def test_the_message_of_the_exception_is_not_logged(self):
        facade = self.make_facade({('identity', 'get_mfa_status'): denied})
        with self.assertLogs('scout', level='ERROR') as logs:
            await facade.get_user_mfa_status('IBMid-1')
        self.assertIn('HTTP 403', logs.output[0])
        self.assertNotIn(SECRET, logs.output[0])
        # Neither is the traceback, which has the message, saved to be shown in the report
        self.assertNotIn(SECRET, json.dumps(ERRORS_LIST))
        self.assertEqual(ERRORS_LIST[0]['traceback'], 'None')

    async def test_an_answer_without_the_expected_data_is_an_error(self):
        facade = self.make_facade({('identity', 'get_account_settings'): lambda account_id: {},
                                   ('identity', 'get_mfa_status'): lambda account_id, iam_id: {'iam_id': iam_id}})
        self.assertIsNone(await facade.get_identity_account_settings())
        self.assertIsNone(await facade.get_user_mfa_status('IBMid-1'))
        self.assertEqual(set(facade.errors), {'account_settings', 'user_mfa_status'})

    async def test_public_access_setting_false_is_a_value(self):
        facade = self.make_facade({('access_groups', 'get_account_settings'):
                                   lambda account_id: {'public_access_enabled': False}})
        self.assertEqual(await facade.get_access_groups_account_settings(), {'public_access_enabled': False})
        self.assertEqual(facade.errors, {})


class TestSDKClients(unittest.TestCase):

    def test_creating_the_facade_does_not_import_the_sdk(self):
        facade = IBMFacade(IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT))
        self.assertIsInstance(facade.iam, IAMFacade)
        self.assertEqual(facade.iam.account_id, ACCOUNT)

    def test_clients_have_a_timeout_retries_and_the_authenticator(self):
        try:
            import ibm_platform_services
        except ImportError:
            self.skipTest('The IBM Cloud SDK requires Python 3.11 or later')
        classes = {'identity': 'IamIdentityV1', 'access_groups': 'IamAccessGroupsV2',
                   'policies': 'IamPolicyManagementV1', 'users': 'UserManagementV1'}
        clients = {name: mock.MagicMock() for name in classes}
        for name, class_name in classes.items():
            patcher = mock.patch.object(ibm_platform_services, class_name, autospec=True,
                                        return_value=clients[name])
            patcher.start()
            self.addCleanup(patcher.stop)
        authenticator = FakeAuthenticator(SECRET)
        facade = IAMFacade(IBMCredentials(authenticator, account_id=ACCOUNT))
        for name, class_name in classes.items():
            self.assertIs(facade._client(name), clients[name])
            getattr(ibm_platform_services, class_name).assert_called_once_with(authenticator=authenticator)
            clients[name].set_http_config.assert_called_once_with({'timeout': REQUEST_TIMEOUT_SECONDS})
            clients[name].enable_retries.assert_called_once_with()
        # The clients are created once
        self.assertIs(facade._client('identity'), clients['identity'])
        ibm_platform_services.IamIdentityV1.assert_called_once()


class TestIAMResources(AsyncIAMTestCase):

    async def fetch(self, overrides=None, credentials=None):
        facade = IBMFacade(credentials or self.credentials)
        facade.iam = self.make_facade(overrides, credentials)
        iam = IAM(facade)
        await iam.fetch_all(regions=['us-south'], excluded_regions=[])
        await iam.finalize()
        return iam

    async def test_resources(self):
        iam = await self.fetch()
        self.assertEqual(set(iam['users']), {'IBMid-1', 'IBMid-2', 'IBMid-3'})
        self.assertEqual(iam['users_count'], 3)
        self.assertEqual(iam['users']['IBMid-1']['name'], 'Alice Test')
        self.assertEqual(iam['users']['IBMid-1']['groups'], [{'id': 'AccessGroupId-1', 'name': 'admins'}])
        self.assertEqual(iam['users']['IBMid-2']['groups'], [])
        self.assertEqual(set(iam['access_groups']), {PUBLIC_ACCESS_GROUP_ID, 'AccessGroupId-1'})
        self.assertTrue(iam['access_groups'][PUBLIC_ACCESS_GROUP_ID]['is_public'])
        self.assertEqual(iam['access_groups']['AccessGroupId-1']['members_count'], 2)
        self.assertEqual(iam['access_groups']['AccessGroupId-1']['members'][0]['name'], 'Alice Test')
        self.assertEqual(set(iam['policies']), {'policy-1', 'policy-2', 'policy-3'})
        self.assertEqual(set(iam['public_access_policies']), {'public-1'})
        self.assertEqual(set(iam['api_keys']), {'ApiKey-1', 'ApiKey-2', 'ApiKey-3'})
        self.assertEqual(iam['api_keys']['ApiKey-1']['type'], 'user')
        self.assertEqual(iam['api_keys']['ApiKey-3']['type'], 'serviceid')
        self.assertEqual(iam['account_settings']['mfa'], 'NONE')
        self.assertIs(iam['account_settings']['public_access_enabled'], True)
        self.assertEqual(iam['account_settings_count'], 0)
        self.assertEqual(iam['access_errors'], {})

    async def test_mfa_status(self):
        iam = await self.fetch()
        self.assertEqual(iam['users']['IBMid-1']['mfa'],
                         {'available': True, 'type': 'id_based_mfa', 'enforced': False, 'required_methods': [],
                          'effective_trait': 'NONE', 'user_specific_trait': None, 'security_questions_required': None,
                          'complies': True, 'comply_state': None})
        self.assertEqual(iam['users']['IBMid-2']['mfa']['effective_trait'], 'TOTP')
        self.assertEqual(iam['users']['IBMid-2']['mfa']['required_methods'], ['TOTP'])
        self.assertIs(iam['users']['IBMid-2']['mfa']['enforced'], True)
        self.assertIs(iam['users']['IBMid-2']['mfa']['complies'], False)
        # Only the active users can be asked for it, the others do not have a status, which is not "no MFA"
        self.assertEqual(iam['users']['IBMid-3']['mfa']['available'], False)
        self.assertIsNone(iam['users']['IBMid-3']['mfa']['effective_trait'])
        asked = [args[1] for args, _ in self.clients['identity'].calls_of('get_mfa_status')]
        self.assertEqual(sorted(asked), ['IBMid-1', 'IBMid-2'])

    async def test_only_the_users_whose_mfa_status_was_read_are_checked(self):
        iam = await self.fetch()
        self.assertEqual(set(iam['user_mfa']), {'IBMid-1', 'IBMid-2'})
        self.assertEqual(iam['user_mfa_count'], 2)
        self.assertEqual(iam['user_mfa']['IBMid-2'],
                         {'id': 'IBMid-2', 'name': 'Bob Test', 'email': 'bob@example.com', 'type': 'id_based_mfa',
                          'enforced': True, 'required_methods': ['TOTP'], 'effective_trait': 'TOTP',
                          'security_questions_required': None, 'complies': False, 'comply_state': 'NO'})

    async def test_users_that_are_not_active_or_not_ibmid_are_not_checked(self):
        users = {'resources': [user('IBMid-1', 'Alice'), user('IBMid-2', 'Bob', state='PENDING'),
                               user('IBMid-3', 'Carol', state='INACTIVE'),
                               user('2000000-4', 'Dave', realm='SL'), user('IBMid-5', 'Erin', realm='SL')]}
        iam = await self.fetch({('users', 'list_users'): lambda account_id, **kwargs: users})
        self.assertEqual(iam['users_count'], 5)
        self.assertEqual(set(iam['user_mfa']), {'IBMid-1'})
        asked = [args[1] for args, _ in self.clients['identity'].calls_of('get_mfa_status')]
        self.assertEqual(asked, ['IBMid-1'])

    async def test_users_whose_mfa_status_could_not_be_read_are_not_checked(self):
        iam = await self.fetch({('identity', 'get_mfa_status'): denied})
        self.assertEqual(iam['user_mfa'], {})
        self.assertEqual(iam['user_mfa_count'], 0)
        self.assertEqual(iam['access_errors']['user_mfa_status']['reason'], 'access_denied')

    async def test_account_based_mfa(self):
        cases = {
            'a multifactor method is required': (methods_status(totp=True, complies=False), True, ['totp'], False),
            'both are required': (methods_status(totp=True, verisign=True), True, ['totp', 'verisign'], True),
            'no method is required': (methods_status(), False, [], True),
            # The security questions are not a MFA
            'only the security questions are required': (methods_status(security_questions=True), False, [], True),
        }
        for name, (status, enforced, required_methods, complies) in cases.items():
            with self.subTest(name):
                iam = await self.fetch({('identity', 'get_mfa_status'): lambda account_id, iam_id: status})
                mfa = iam['users']['IBMid-1']['mfa']
                self.assertEqual((mfa['available'], mfa['type'], mfa['enforced'], mfa['required_methods']),
                                 (True, 'account_based_mfa', enforced, required_methods))
                self.assertIs(mfa['complies'], complies)
                self.assertIsNone(mfa['effective_trait'])
                self.assertEqual(iam['user_mfa']['IBMid-1']['type'], 'account_based_mfa')
                self.assertEqual(iam['user_mfa']['IBMid-1']['enforced'], enforced)
        self.assertIs(iam['users']['IBMid-1']['mfa']['security_questions_required'], True)

    async def test_a_mfa_status_that_does_not_say_what_is_required_is_missing_data(self):
        for name, status in {'no flag': {'effective_mfa_type': 'account_based_mfa',
                                         'account_based_mfa': {'complies': True}},
                             'no trait': {'effective_mfa_type': 'id_based_mfa', 'id_based_mfa': {'complies': True}},
                             'unknown type': {'effective_mfa_type': 'other', 'other': {'complies': True}}}.items():
            with self.subTest(name):
                ERRORS_LIST.clear()
                iam = await self.fetch({('identity', 'get_mfa_status'): lambda account_id, iam_id: dict(status)})
                self.assertEqual(iam['user_mfa'], {})
                self.assertFalse(iam['users']['IBMid-1']['mfa']['available'])
                self.assertIsNone(iam['users']['IBMid-1']['mfa']['enforced'])
                self.assertEqual(iam['access_errors']['user_mfa_status']['failures'], 2)

    async def test_policies(self):
        iam = await self.fetch()
        admin, group, authorization = (iam['policies'][name] for name in ('policy-1', 'policy-2', 'policy-3'))
        self.assertEqual((admin['subject_type'], admin['subject_id'], admin['subject_name']),
                         ('user', 'IBMid-1', 'Alice Test'))
        self.assertEqual(admin['roles'], ['Administrator'])
        self.assertTrue(admin['administrator'])
        self.assertTrue(admin['all_resources'])
        self.assertEqual((group['subject_type'], group['subject_name']), ('access_group', 'admins'))
        self.assertFalse(group['administrator'])
        self.assertFalse(group['all_resources'])
        self.assertEqual(authorization['type'], 'authorization')
        self.assertEqual(authorization['subject_type'], 'service')
        self.assertEqual(iam['public_access_policies']['public-1']['subject_type'], 'access_group')

    async def test_api_key_value_is_never_kept(self):
        iam = await self.fetch()
        self.assertNotIn(API_KEY_VALUE, json.dumps(iam))
        self.assertNotIn('apikey', iam['api_keys']['ApiKey-1'])
        self.assertEqual(set(iam['api_keys']['ApiKey-1']),
                         {'id', 'name', 'iam_id', 'type', 'created_at', 'created_by', 'modified_at', 'locked',
                          'disabled', 'expires_at', 'expired'})

    async def test_fetch_all_accepts_the_arguments_of_the_services(self):
        iam = IAM(IBMFacade(self.credentials))
        iam.facade.iam = self.make_facade()
        await iam.fetch_all(regions=['us-south'], excluded_regions=['eu-de'], partition_name=None)
        self.assertEqual(iam['users_count'], 3)

    async def test_without_an_account_id_nothing_is_read_and_it_is_reported(self):
        iam = await self.fetch(credentials=IBMCredentials(FakeAuthenticator(SECRET)))
        self.assertEqual(iam['users'], {})
        self.assertEqual(self.clients['users'].calls, [])
        self.assertEqual(list(iam['access_errors']), ['account'])
        self.assertIn('--account-id', iam['access_errors']['account']['required_access'])
        self.assertEqual(len(ERRORS_LIST), 1)

    async def test_public_access_policies_are_not_read_when_public_access_is_disabled(self):
        iam = await self.fetch({('access_groups', 'get_account_settings'):
                                lambda account_id: {'public_access_enabled': False}})
        self.assertEqual(iam['public_access_policies'], {})
        calls = self.clients['policies'].calls_of('list_v2_policies')
        self.assertNotIn(PUBLIC_ACCESS_GROUP_ID, [kwargs.get('access_group_id') for _, kwargs in calls])
        self.assertEqual(iam['access_errors'], {})

    async def test_public_access_policies_are_read_when_the_setting_is_unknown(self):
        iam = await self.fetch({('access_groups', 'get_account_settings'): denied})
        self.assertEqual(set(iam['public_access_policies']), {'public-1'})
        self.assertEqual(set(iam['access_errors']), {'public_access_settings'})

    async def test_errors_are_in_the_resources(self):
        iam = await self.fetch({('identity', 'list_api_keys'): denied, ('identity', 'get_mfa_status'): denied})
        self.assertEqual(iam['api_keys'], {})
        self.assertEqual(set(iam['access_errors']), {'user_api_keys', 'serviceid_api_keys', 'user_mfa_status'})
        self.assertEqual(iam['access_errors_count'], 3)
        error = iam['access_errors']['user_api_keys']
        self.assertEqual(error['reason'], 'access_denied')
        self.assertEqual(error['http_status'], 403)
        self.assertIn('Administrator, Editor or Operator', error['required_access'])
        self.assertEqual(iam['access_errors']['user_mfa_status']['failures'], 1)
        # The users could be read, only their MFA status is unknown
        self.assertEqual(iam['users_count'], 3)
        self.assertEqual(iam['users']['IBMid-1']['mfa']['available'], False)

    async def test_the_credentials_and_the_api_keys_are_not_in_the_fetched_provider(self):
        provider = await self.fetch_provider()
        self.assertNotIn(SECRET, json.dumps(provider.services))
        self.assertNotIn(API_KEY_VALUE, json.dumps(provider.services))
        self.assertNotIn('facade', provider.services['iam'])

    async def test_policy_tags(self):
        tagged = with_tags(policy('policy-t', {'iam_id': 'IBMid-1'}, [ROLE + 'Administrator'],
                                  {'accountId': ACCOUNT}), [('project', 'blue')])
        untagged = policy('policy-u', {'iam_id': 'IBMid-1'}, [ROLE + 'Administrator'], {'accountId': ACCOUNT})
        iam = await self.fetch({('policies', 'list_v2_policies'): policy_listing([tagged, untagged])})
        self.assertEqual(iam['policies']['policy-t']['resource_tags'],
                         [{'key': 'project', 'operator': 'stringEquals', 'value': 'blue'}])
        self.assertIs(iam['policies']['policy-t']['all_resources'], False)
        self.assertEqual(iam['policies']['policy-u']['resource_tags'], [])
        self.assertIs(iam['policies']['policy-u']['all_resources'], True)

    async def test_names(self):
        iam = await self.fetch()
        self.assertEqual(iam['policies']['policy-1']['name'], 'Alice Test: Administrator')
        self.assertEqual(iam['policies']['policy-2']['name'], 'admins: Viewer on cloud-object-storage')
        self.assertEqual(iam['policies']['policy-3']['name'], 'service: Reader on kms')
        self.assertEqual(iam['public_access_policies']['public-1']['name'],
                         'Public Access: ContentReader on cloud-object-storage')
        iam = await self.fetch({('identity', 'list_api_keys'): denied, ('policies', 'list_v2_policies'): denied})
        self.assertGreaterEqual(len(iam['access_errors']), 3)
        for collection in ('policies', 'public_access_policies', 'access_errors', 'user_mfa'):
            for key, item in iam[collection].items():
                self.assertTrue(item['name'], (collection, key))

    def test_a_parsed_policy_has_a_name(self):
        from ScoutSuite.providers.ibm.resources.iam.policies import parse_policy
        parsed = parse_policy(policy('policy-9', {'iam_id': 'IBMid-9'}, [ROLE + 'Viewer'], {'accountId': ACCOUNT}))
        self.assertEqual(parsed['name'], 'IBMid-9: Viewer')

    async def test_names_of_the_access_errors(self):
        iam = await self.fetch({('identity', 'list_api_keys'): denied})
        self.assertEqual(iam['access_errors']['user_api_keys']['name'], 'API keys of the users')
        self.assertEqual(iam['access_errors']['serviceid_api_keys']['name'], 'API keys of the service IDs')

    async def test_the_expiration_of_the_api_keys(self):
        keys = {'apikeys': [dict(api_key('ApiKey-1', OLD_DATE), expires_at=days_ago(1)),
                            dict(api_key('ApiKey-2', OLD_DATE), expires_at=days_ago(-30)),
                            dict(api_key('ApiKey-3', OLD_DATE), expires_at=None),
                            dict(api_key('ApiKey-4', OLD_DATE), expires_at='not a date')]}
        iam = await self.fetch({('identity', 'list_api_keys'): lambda **kwargs: keys})
        self.assertEqual({key_id: key['expired'] for key_id, key in iam['api_keys'].items()},
                         {'ApiKey-1': True, 'ApiKey-2': False, 'ApiKey-3': False, 'ApiKey-4': False})

    def assert_possibly_incomplete(self, iam, names):
        self.assertEqual(set(iam['access_errors']), set(names))
        for name in names:
            error = iam['access_errors'][name]
            self.assertEqual(error['reason'], 'possibly_incomplete')
            self.assertEqual((error['http_status'], error['failures'], error['partial']), (None, 0, False))
            self.assertTrue(error['name'] and error['missing'] and error['required_access'], name)
        self.assertEqual(iam['access_errors_count'], len(names))
        # It is not an error of a call
        self.assertEqual(ERRORS_LIST, [])

    async def test_no_policy_is_possibly_incomplete(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): policy_listing([], PUBLIC_ACCESS_POLICIES[0])})
        self.assertEqual(iam['policies'], {})
        self.assert_possibly_incomplete(iam, ['policies'])

    async def test_one_user_or_none_is_possibly_incomplete(self):
        for users in ([user('IBMid-1', 'Alice')], []):
            with self.subTest(len(users)):
                iam = await self.fetch({('users', 'list_users'): lambda account_id, **kwargs: {'resources': users}})
                self.assertEqual(iam['users_count'], len(users))
                self.assert_possibly_incomplete(iam, ['users'])

    async def test_only_the_public_access_group_is_possibly_incomplete(self):
        for groups in ([{'id': PUBLIC_ACCESS_GROUP_ID, 'name': 'Public Access'}], []):
            with self.subTest(len(groups)):
                iam = await self.fetch({('access_groups', 'list_access_groups'):
                                        lambda account_id, **kwargs: {'groups': groups}})
                self.assertEqual(len(iam['access_groups']), len(groups))
                self.assert_possibly_incomplete(iam, ['access_groups'])

    async def test_no_policy_at_all_with_public_access_is_possibly_incomplete(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): policy_listing()})
        self.assert_possibly_incomplete(iam, ['policies', 'public_access_policies'])

    async def test_no_public_access_policy_is_normal_unless_there_is_no_policy(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): policy_listing(POLICIES[0])})
        self.assertEqual(iam['public_access_policies'], {})
        self.assertEqual(iam['access_errors'], {})

    async def test_no_policy_without_public_access_is_only_flagged_for_the_policies(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): policy_listing(),
                                ('access_groups', 'get_account_settings'):
                                    lambda account_id: {'public_access_enabled': False}})
        self.assert_possibly_incomplete(iam, ['policies'])

    async def test_a_failure_is_not_replaced_by_possibly_incomplete(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): denied, ('users', 'list_users'): denied})
        self.assertEqual({name: error['reason'] for name, error in iam['access_errors'].items()},
                         {'users': 'access_denied', 'policies': 'access_denied',
                          'public_access_policies': 'access_denied'})

    def group_policy(self, policy_id, service_type, role='Viewer'):
        return policy(policy_id, {'access_group_id': 'AccessGroupId-9'}, [ROLE + role],
                      {'accountId': ACCOUNT, 'serviceType': service_type})

    def identity_policy(self, policy_id, service_type, role='Viewer', **resource):
        resource = dict({'accountId': ACCOUNT, 'serviceType': service_type} if service_type else {'accountId': ACCOUNT},
                        **resource)
        return policy(policy_id, {'iam_id': IDENTITY}, [ROLE + role], resource)

    async def fetch_with_identity_policies(self, own_policies, groups=(), group_policies=(), overrides=None):
        handlers = {('policies', 'list_v2_policies'): self.list_policies_of_identity(own_policies, group_policies),
                    ('access_groups', 'list_access_groups'):
                        lambda account_id, iam_id=None, **kwargs: {'groups': list(groups) if iam_id else GROUPS[1]}}
        handlers.update(overrides or {})
        return await self.fetch(handlers)

    @staticmethod
    def list_policies_of_identity(own_policies, group_policies):
        def handler(account_id, access_group_id=None, iam_id=None, **kwargs):
            if iam_id:
                return {'policies': list(own_policies)}
            if access_group_id == 'AccessGroupId-9':
                return {'policies': list(group_policies)}
            return {'policies': POLICIES[0] if not access_group_id else PUBLIC_ACCESS_POLICIES[0]}
        return handler

    async def test_the_identity_that_can_view_all_the_services_is_enough(self):
        iam = await self.fetch()
        self.assertEqual(iam['access_errors'], {})
        # Its policies were looked up: its own, and those of its groups (none)
        calls = self.clients['policies'].calls_of('list_v2_policies')
        self.assertIn(IDENTITY, [kwargs.get('iam_id') for _, kwargs in calls])
        group_calls = self.clients['access_groups'].calls_of('list_access_groups')
        self.assertEqual([kwargs.get('iam_id') for _, kwargs in group_calls].count(IDENTITY), 1)

    async def test_a_policy_on_the_account_without_a_type_of_service_covers_neither_group_of_services(self):
        # IBM documents one policy for each type of service: what a policy on the account alone covers is not confirmed
        for role in ('Viewer', 'Operator', 'Editor', 'Administrator'):
            with self.subTest(role):
                iam = await self.fetch_with_identity_policies([self.identity_policy('p', None, role)])
                self.assert_possibly_incomplete(iam, ['policies', 'public_access_policies'])
                missing = iam['access_errors']['policies']['missing']
                self.assertIn('All Identity and Access enabled services', missing)
                self.assertIn('All Account Management services', missing)

    async def test_narrow_roles_are_possibly_incomplete(self):
        narrow = {
            'one service': [self.identity_policy('p1', 'service', serviceName='cloud-object-storage'),
                            self.identity_policy('p2', 'platform_service', serviceName='iam-identity')],
            'only the service roles': [policy('p', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Reader'],
                                              {'accountId': ACCOUNT, 'serviceType': 'service'}),
                                       policy('q', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Reader'],
                                              {'accountId': ACCOUNT, 'serviceType': 'platform_service'})],
            'the four documented roles': [policy('p', {'iam_id': IDENTITY}, [ROLE + 'Viewer'],
                                                 {'accountId': ACCOUNT, 'serviceName': name})
                                          for name in ('iam-access-groups', 'iam-identity', 'user-management',
                                                       'iam-am')],
            'no policy': [],
            'limited by tags': [with_tags(self.identity_policy('p', None), [('project', 'blue')])],
            'conditional': [dict(self.identity_policy('p', None), rule={'key': 'k', 'operator': 'o', 'value': 'v'})],
            'a resource group': [self.identity_policy('p', None, resourceGroupId='group-1')],
            'an authorization policy': [dict(self.identity_policy('p', None), type='authorization')],
        }
        for name, own_policies in narrow.items():
            with self.subTest(name):
                iam = await self.fetch_with_identity_policies(own_policies)
                self.assert_possibly_incomplete(iam, ['policies', 'public_access_policies'])
                missing = iam['access_errors']['policies']['missing']
                self.assertIn('All Identity and Access enabled services', missing)
                self.assertIn('All Account Management services', missing)
                required_access = iam['access_errors']['policies']['required_access']
                self.assertIn('All Account Management services', required_access)
                self.assertIn('All Identity and Access enabled services', required_access)
                # The policies that were returned are there
                self.assertEqual(set(iam['policies']), {'policy-1'})

    async def test_only_one_of_the_two_groups_of_services_is_possibly_incomplete(self):
        # The policies of the Public Access group are on the services: they need the Viewer role on 'service'
        for service_type, other, flagged in (
                ('service', 'All Account Management services', ['policies']),
                ('platform_service', 'All Identity and Access enabled services',
                 ['policies', 'public_access_policies'])):
            with self.subTest(service_type):
                iam = await self.fetch_with_identity_policies([self.identity_policy('p', service_type)])
                self.assert_possibly_incomplete(iam, flagged)
                missing = iam['access_errors']['policies']['missing']
                self.assertIn(other, missing)
                self.assertEqual(missing.count('All '), 1)

    async def test_both_groups_of_services_in_one_or_two_policies_are_enough(self):
        iam = await self.fetch_with_identity_policies([self.identity_policy('p1', 'service'),
                                                       self.identity_policy('p2', 'platform_service', 'Editor')])
        self.assertEqual(iam['access_errors'], {})

    async def test_the_access_of_the_groups_of_the_identity_counts(self):
        groups = [{'id': 'AccessGroupId-9', 'name': 'scanners'}]
        iam = await self.fetch_with_identity_policies(
            [self.identity_policy('p1', 'service')], groups,
            [self.group_policy('g1', 'platform_service')])
        self.assertEqual(iam['access_errors'], {})
        calls = self.clients['policies'].calls_of('list_v2_policies')
        self.assertIn('AccessGroupId-9', [kwargs.get('access_group_id') for _, kwargs in calls])
        # The groups are not enough when they do not give the missing access
        iam = await self.fetch_with_identity_policies(
            [self.identity_policy('p1', 'service')], groups,
            [self.group_policy('g1', 'service'), self.group_policy('g2', 'platform_service', 'Reader')])
        self.assert_possibly_incomplete(iam, ['policies'])
        # Only the groups
        iam = await self.fetch_with_identity_policies(
            [], groups, [self.group_policy('g1', 'service'), self.group_policy('g2', 'platform_service')])
        self.assertEqual(iam['access_errors'], {})

    async def test_the_access_groups_of_the_identity_are_requested_with_all_the_membership_types(self):
        await self.fetch()
        calls = [kwargs for _, kwargs in self.clients['access_groups'].calls_of('list_access_groups')
                 if kwargs.get('iam_id') == IDENTITY]
        self.assertEqual(len(calls), 1)
        # Required with the IAM ID; without it, the groups of the dynamic rules may be missed
        self.assertEqual(calls[0]['membership_type'], 'all')

    async def test_public_access_policies_are_possibly_incomplete_without_viewer_on_the_services(self):
        # Even if some policies were returned
        iam = await self.fetch_with_identity_policies([self.identity_policy('p', 'platform_service')])
        self.assertTrue(iam['policies'])
        self.assertTrue(iam['public_access_policies'])
        self.assert_possibly_incomplete(iam, ['policies', 'public_access_policies'])
        missing = iam['access_errors']['public_access_policies']['missing']
        self.assertIn('All Identity and Access enabled services', missing)
        self.assertNotIn('All Account Management services', missing)
        self.assertIn('Viewer', iam['access_errors']['public_access_policies']['required_access'])

    async def test_public_access_policies_are_complete_with_viewer_on_the_services(self):
        # Only the other policies need the access to the account management services
        iam = await self.fetch_with_identity_policies([self.identity_policy('p', 'service')])
        self.assert_possibly_incomplete(iam, ['policies'])

    async def test_public_access_policies_are_not_flagged_when_public_access_is_disabled(self):
        iam = await self.fetch_with_identity_policies(
            [], overrides={('access_groups', 'get_account_settings'): lambda account_id: {'public_access_enabled': False}})
        self.assertEqual(iam['public_access_policies'], {})
        self.assert_possibly_incomplete(iam, ['policies'])

    async def test_public_access_policies_are_possibly_incomplete_when_public_access_is_unknown(self):
        iam = await self.fetch_with_identity_policies(
            [self.identity_policy('p', 'platform_service')],
            overrides={('access_groups', 'get_account_settings'): denied})
        self.assertEqual(set(iam['access_errors']), {'public_access_settings', 'policies', 'public_access_policies'})
        self.assertEqual(iam['access_errors']['public_access_settings']['reason'], 'access_denied')
        self.assertEqual(iam['access_errors']['public_access_policies']['reason'], 'possibly_incomplete')

    async def test_a_failure_of_the_public_access_policies_is_not_replaced(self):
        own_policies = [self.identity_policy('p', 'platform_service')]
        handler = self.list_policies_of_identity(own_policies, [])

        def list_v2_policies(account_id, access_group_id=None, iam_id=None, **kwargs):
            if access_group_id == PUBLIC_ACCESS_GROUP_ID:
                return FakeApiException(403)
            return handler(account_id, access_group_id=access_group_id, iam_id=iam_id)
        iam = await self.fetch({('policies', 'list_v2_policies'): list_v2_policies})
        self.assertEqual({name: error['reason'] for name, error in iam['access_errors'].items()},
                         {'policies': 'possibly_incomplete', 'public_access_policies': 'access_denied'})

    async def test_the_coverage_unknown_is_possibly_incomplete(self):
        unknown = 'could not be determined'
        # The IAM ID of the identity is not known
        credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT)
        iam = await self.fetch(credentials=credentials)
        self.assert_possibly_incomplete(iam, ['policies', 'public_access_policies'])
        self.assertIn(unknown, iam['access_errors']['policies']['missing'])
        self.assertIn(unknown, iam['access_errors']['public_access_policies']['missing'])
        group_calls = self.clients['access_groups'].calls_of('list_access_groups')
        self.assertEqual([kwargs.get('iam_id') for _, kwargs in group_calls], [None, None])
        policy_calls = self.clients['policies'].calls_of('list_v2_policies')
        self.assertNotIn('iam_id', {key for _, kwargs in policy_calls for key, value in kwargs.items() if value})

    async def test_the_coverage_is_unknown_if_the_policies_of_the_identity_cannot_be_read(self):
        def policies_denied_for_the_identity(account_id, access_group_id=None, iam_id=None, **kwargs):
            if iam_id:
                return FakeApiException(403, f'forbidden {SECRET}')
            return list_policies(account_id, access_group_id=access_group_id, **kwargs)
        iam = await self.fetch({('policies', 'list_v2_policies'): policies_denied_for_the_identity})
        self.assertEqual(set(iam['access_errors']), {'policies', 'identity_policies', 'public_access_policies'})
        self.assertEqual(iam['access_errors']['policies']['reason'], 'possibly_incomplete')
        self.assertIn('could not be determined', iam['access_errors']['policies']['missing'])
        self.assertEqual(iam['access_errors']['identity_policies']['reason'], 'access_denied')
        self.assertEqual(iam['access_errors']['identity_policies']['http_status'], 403)
        self.assertNotIn(SECRET, json.dumps(ERRORS_LIST))

    async def test_the_coverage_is_unknown_if_the_groups_of_the_identity_cannot_be_read(self):
        def groups_denied_for_the_identity(account_id, iam_id=None, **kwargs):
            if iam_id:
                return FakeApiException(500)
            return list_access_groups(account_id, **kwargs)
        iam = await self.fetch({('access_groups', 'list_access_groups'): groups_denied_for_the_identity})
        self.assertEqual(set(iam['access_errors']), {'policies', 'identity_access_groups', 'public_access_policies'})
        self.assertEqual(iam['access_errors']['identity_access_groups']['reason'], 'error')
        self.assertIn('could not be determined', iam['access_errors']['policies']['missing'])

    async def test_the_coverage_is_unknown_if_the_policies_of_a_group_cannot_be_read(self):
        groups = [{'id': 'AccessGroupId-9', 'name': 'scanners'}]
        iam = await self.fetch_with_identity_policies(
            [self.identity_policy('p1', None)], groups, overrides={
                ('policies', 'list_v2_policies'): lambda account_id, access_group_id=None, iam_id=None, **kwargs: (
                    FakeApiException(500) if access_group_id == 'AccessGroupId-9' else
                    self.list_policies_of_identity([self.identity_policy('p1', None)], [])(
                        account_id, access_group_id=access_group_id, iam_id=iam_id))})
        self.assertEqual(set(iam['access_errors']), {'policies', 'identity_policies', 'public_access_policies'})
        self.assertIn('could not be determined', iam['access_errors']['policies']['missing'])

    async def test_the_policies_of_the_identity_are_all_the_pages(self):
        await self.fetch()
        calls = [kwargs for _, kwargs in self.clients['policies'].calls_of('list_v2_policies')
                 if kwargs.get('iam_id') == IDENTITY]
        self.assertEqual([call.get('start') for call in calls], [None, '1'])

    async def test_the_policies_of_the_identity_are_not_looked_up_if_the_policies_failed(self):
        iam = await self.fetch({('policies', 'list_v2_policies'): denied})
        self.assertEqual(set(iam['access_errors']), {'policies', 'public_access_policies'})
        self.assertEqual(iam['access_errors']['policies']['reason'], 'access_denied')
        group_calls = self.clients['access_groups'].calls_of('list_access_groups')
        self.assertNotIn(IDENTITY, [kwargs.get('iam_id') for _, kwargs in group_calls])

    async def test_nothing_is_possibly_incomplete_without_an_account_id(self):
        iam = await self.fetch(credentials=IBMCredentials(FakeAuthenticator(SECRET)))
        self.assertEqual(list(iam['access_errors']), ['account'])


class TestIAMFindings(AsyncIAMTestCase):

    async def test_findings(self):
        findings = self.analyze(await self.fetch_provider())
        self.assertEqual(findings, {
            'iam-account-mfa-not-enforced': ['iam.account_settings.mfa'],
            'iam-user-mfa-not-enforced': ['iam.user_mfa.IBMid-1.enforced'],
            'iam-user-mfa-not-compliant': ['iam.user_mfa.IBMid-2.complies'],
            # The key that is old and enabled. The other one is recent, the service ID key is disabled
            'iam-api-key-not-rotated': ['iam.api_keys.ApiKey-1.created_at'],
            'iam-api-key-creation-not-restricted': ['iam.account_settings.restrict_create_platform_apikey'],
            'iam-policy-attached-to-user': ['iam.policies.policy-1.subject'],
            'iam-policy-account-wide-administrator': ['iam.policies.policy-1.roles'],
            'iam-policy-account-wide-administrator-access-group': [],
            'iam-public-access-enabled': ['iam.account_settings.public_access_enabled'],
            'iam-public-access-group-has-policy': ['iam.public_access_policies.public-1.policy'],
            'iam-incomplete-data': []
        })
        self.assertEqual(ERRORS_LIST, [])

    async def test_levels(self):
        provider = await self.fetch_provider()
        self.analyze(provider)
        levels = {name: finding['level'] for name, finding in provider.services['iam']['findings'].items()}
        self.assertEqual({name for name, level in levels.items() if level == 'danger'},
                         {'iam-account-mfa-not-enforced', 'iam-user-mfa-not-enforced',
                          'iam-policy-account-wide-administrator', 'iam-public-access-group-has-policy'})
        self.assertEqual({name for name, level in levels.items() if level == 'warning'},
                         {'iam-user-mfa-not-compliant', 'iam-api-key-not-rotated',
                          'iam-api-key-creation-not-restricted', 'iam-policy-attached-to-user',
                          'iam-policy-account-wide-administrator-access-group',
                          'iam-public-access-enabled', 'iam-incomplete-data'})

    async def test_a_secure_account_has_no_findings(self):
        secure_settings = dict(IDENTITY_SETTINGS, mfa='LEVEL2', restrict_create_platform_apikey='RESTRICTED')
        overrides = {
            ('identity', 'get_account_settings'): lambda account_id: secure_settings,
            ('identity', 'get_mfa_status'): lambda account_id, iam_id: {
                'iam_id': iam_id, 'effective_mfa_type': 'id_based_mfa',
                'id_based_mfa': {'trait_account_default': 'LEVEL2', 'trait_effective': 'LEVEL2', 'complies': True}},
            ('identity', 'list_api_keys'): lambda **kwargs: {'apikeys': [api_key('ApiKey-9', RECENT_DATE)]},
            ('access_groups', 'get_account_settings'): lambda account_id: {'public_access_enabled': False},
            ('policies', 'list_v2_policies'): policy_listing([POLICIES[1][0]]),
        }
        findings = self.analyze(await self.fetch_provider(overrides))
        self.assertEqual({name: items for name, items in findings.items() if items}, {})
        self.assertEqual(len(findings), 11)
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_age_of_the_api_keys_is_the_argument_of_the_rule(self):
        keys = {'apikeys': [api_key('ApiKey-80', days_ago(80)), api_key('ApiKey-100', days_ago(100))]}
        provider = await self.fetch_provider({('identity', 'list_api_keys'): lambda **kwargs: keys})
        findings = self.analyze(provider)
        self.assertEqual(findings['iam-api-key-not-rotated'], ['iam.api_keys.ApiKey-100.created_at'])
        self.assertEqual(provider.services['iam']['findings']['iam-api-key-not-rotated']['description'],
                         'API Key Not Rotated for 90 Days')

    async def test_missing_data_is_reported_and_not_passed(self):
        provider = await self.fetch_provider({
            ('identity', 'list_api_keys'): denied,
            ('identity', 'get_mfa_status'): denied,
            ('identity', 'get_account_settings'): denied,
            ('policies', 'list_v2_policies'): lambda *args, **kwargs: FakeApiException(500)})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-incomplete-data']),
                         ['iam.access_errors.account_settings.reason', 'iam.access_errors.policies.reason',
                          'iam.access_errors.public_access_policies.reason',
                          'iam.access_errors.serviceid_api_keys.reason',
                          'iam.access_errors.user_api_keys.reason', 'iam.access_errors.user_mfa_status.reason'])
        # What could not be read is not flagged, but it is not hidden: it is in the incomplete data. What could be
        # read is checked
        for name in ('iam-api-key-not-rotated', 'iam-user-mfa-not-enforced', 'iam-user-mfa-not-compliant',
                     'iam-account-mfa-not-enforced', 'iam-api-key-creation-not-restricted',
                     'iam-policy-attached-to-user', 'iam-policy-account-wide-administrator',
                     'iam-public-access-group-has-policy'):
            self.assertEqual(findings[name], [], name)
        self.assertEqual(findings['iam-public-access-enabled'], ['iam.account_settings.public_access_enabled'])
        errors = provider.services['iam']['access_errors']
        self.assertEqual(errors['policies']['reason'], 'error')
        # Nobody was checked
        for name in ('iam-user-mfa-not-enforced', 'iam-user-mfa-not-compliant'):
            self.assertEqual(provider.services['iam']['findings'][name]['checked_items'], 0, name)
        self.assertEqual(errors['user_api_keys']['reason'], 'access_denied')
        # What the SDK said is not in the errors of the report
        self.assertNotIn(SECRET, json.dumps(ERRORS_LIST))
        self.assertGreaterEqual(len(ERRORS_LIST), 6)

    async def test_the_mfa_rules_check_the_users_whose_status_was_read(self):
        provider = await self.fetch_provider()
        findings = self.analyze(provider)
        for name in ('iam-user-mfa-not-enforced', 'iam-user-mfa-not-compliant'):
            self.assertEqual(provider.services['iam']['findings'][name]['checked_items'], 2, name)
        self.assertEqual(len(findings['iam-user-mfa-not-enforced']), 1)

    async def test_without_mfa_data_the_mfa_rules_check_nobody(self):
        provider = await self.fetch_provider({('identity', 'get_mfa_status'): denied})
        findings = self.analyze(provider)
        for name in ('iam-user-mfa-not-enforced', 'iam-user-mfa-not-compliant'):
            finding = provider.services['iam']['findings'][name]
            self.assertEqual((finding['checked_items'], finding['flagged_items']), (0, 0), name)
        self.assertEqual(findings['iam-incomplete-data'], ['iam.access_errors.user_mfa_status.reason'])

    async def test_users_that_are_not_active_or_not_ibmid_are_not_counted_as_checked(self):
        users = {'resources': [user('IBMid-1', 'Alice'), user('IBMid-2', 'Bob', state='PENDING'),
                               user('2000000-4', 'Dave', realm='SL')]}
        provider = await self.fetch_provider({('users', 'list_users'): lambda account_id, **kwargs: users})
        findings = self.analyze(provider)
        for name in ('iam-user-mfa-not-enforced', 'iam-user-mfa-not-compliant'):
            self.assertEqual(provider.services['iam']['findings'][name]['checked_items'], 1, name)
        self.assertEqual(findings['iam-user-mfa-not-enforced'], ['iam.user_mfa.IBMid-1.enforced'])

    async def test_account_based_mfa_that_is_not_required_is_flagged(self):
        statuses = {'IBMid-1': methods_status(), 'IBMid-2': methods_status(security_questions=True)}
        provider = await self.fetch_provider({('identity', 'get_mfa_status'): lambda account_id, iam_id: statuses[iam_id]})
        self.assertEqual(self.analyze(provider)['iam-user-mfa-not-enforced'],
                         ['iam.user_mfa.IBMid-1.enforced', 'iam.user_mfa.IBMid-2.enforced'])
        self.assertEqual(provider.services['iam']['user_mfa']['IBMid-2']['type'], 'account_based_mfa')

    async def test_account_based_mfa_that_is_required_is_not_flagged_if_the_user_complies(self):
        statuses = {'IBMid-1': methods_status(totp=True), 'IBMid-2': methods_status(verisign=True, complies=False)}
        provider = await self.fetch_provider({('identity', 'get_mfa_status'): lambda account_id, iam_id: statuses[iam_id]})
        findings = self.analyze(provider)
        self.assertEqual(findings['iam-user-mfa-not-enforced'], [])
        self.assertEqual(findings['iam-user-mfa-not-compliant'], ['iam.user_mfa.IBMid-2.complies'])

    async def test_administrator_policies_by_subject(self):
        def admin(policy_id, subject, **kwargs):
            return policy(policy_id, subject, [ROLE + 'Administrator'], {'accountId': ACCOUNT}, **kwargs)
        policies = {'policies': [
            admin('p-user', {'iam_id': 'IBMid-1'}),
            admin('p-service-id', {'iam_id': 'iam-ServiceId-1'}),
            admin('p-profile', {'iam_id': 'iam-Profile-1'}),
            admin('p-unknown', {'iam_id': 'something-1'}),
            admin('p-group', {'access_group_id': 'AccessGroupId-1'}),
            # Narrower than all the resources, or not an access policy
            policy('p-service', {'iam_id': 'IBMid-1'}, [ROLE + 'Administrator'],
                   {'accountId': ACCOUNT, 'serviceName': 'kms'}),
            admin('p-authorization', {'serviceName': 'kms'}, policy_type='authorization'),
            with_tags(admin('p-tags', {'iam_id': 'IBMid-1'}), [('project', 'blue')])]}
        provider = await self.fetch_provider({
            ('policies', 'list_v2_policies'): policy_listing(policies['policies'])})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-policy-account-wide-administrator']),
                         ['iam.policies.p-profile.roles', 'iam.policies.p-service-id.roles',
                          'iam.policies.p-unknown.roles', 'iam.policies.p-user.roles'])
        self.assertEqual(findings['iam-policy-account-wide-administrator-access-group'],
                         ['iam.policies.p-group.roles'])
        levels = {name: finding['level'] for name, finding in provider.services['iam']['findings'].items()}
        self.assertEqual(levels['iam-policy-account-wide-administrator'], 'danger')
        self.assertEqual(levels['iam-policy-account-wide-administrator-access-group'], 'warning')

    async def test_administrator_on_all_the_iam_services_is_flagged_like_on_all_the_resources(self):
        iam_services = {'accountId': ACCOUNT, 'service_group_id': 'IAM'}

        def admin(policy_id, subject, resource, role='Administrator'):
            return policy(policy_id, subject, [ROLE + role], resource)
        policies = {'policies': [
            admin('i-user', {'iam_id': 'IBMid-1'}, iam_services),
            admin('i-service-id', {'iam_id': 'iam-ServiceId-1'}, iam_services),
            admin('i-group', {'access_group_id': 'AccessGroupId-1'}, iam_services),
            # Not Administrator, or not on all the IAM services
            admin('i-viewer', {'iam_id': 'IBMid-1'}, iam_services, 'Viewer'),
            admin('i-other-group', {'iam_id': 'IBMid-1'}, {'accountId': ACCOUNT, 'service_group_id': 'OTHER'}),
            admin('i-one-service', {'iam_id': 'IBMid-1'}, {'accountId': ACCOUNT, 'serviceName': 'iam-identity'}),
            admin('i-resource-group', {'iam_id': 'IBMid-1'}, dict(iam_services, resourceGroupId='group-1')),
            with_tags(admin('i-tags', {'iam_id': 'IBMid-1'}, iam_services), [('project', 'blue')]),
            # All the account management services
            admin('p-platform', {'iam_id': 'IBMid-1'}, {'accountId': ACCOUNT, 'serviceType': 'platform_service'})]}
        provider = await self.fetch_provider({('policies', 'list_v2_policies'): policy_listing(policies['policies'])})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-policy-account-wide-administrator']),
                         ['iam.policies.i-service-id.roles', 'iam.policies.i-user.roles',
                          'iam.policies.p-platform.roles'])
        self.assertEqual(findings['iam-policy-account-wide-administrator-access-group'],
                         ['iam.policies.i-group.roles'])
        iam = provider.services['iam']
        self.assertTrue(iam['policies']['i-user']['all_iam_services'])
        self.assertFalse(iam['policies']['i-user']['all_resources'])
        self.assertFalse(iam['policies']['i-other-group']['all_iam_services'])
        self.assertFalse(iam['policies']['i-tags']['all_iam_services'])
        levels = {name: finding['level'] for name, finding in iam['findings'].items()}
        self.assertEqual(levels['iam-policy-account-wide-administrator'], 'danger')
        self.assertEqual(levels['iam-policy-account-wide-administrator-access-group'], 'warning')

    def test_the_page_of_the_access_errors_does_not_say_that_the_checks_were_not_done_for_partial_data(self):
        path = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'output', 'data', 'html', 'partials', 'ibm',
                            'services.iam.access_errors.html')
        with open(path) as partial:
            text = partial.read()
        self.assertIn("{{#ifEqual reason 'possibly_incomplete'}}Possibly incomplete data", text)
        self.assertIn('their results may be incomplete', text)
        # "not done" is only for the data that could not be read
        self.assertEqual(text.count('were not done'), 1)
        self.assertLess(text.index('{{else}}Missing data'), text.index('were not done'))

    def test_the_page_of_the_api_keys_does_not_show_a_last_use(self):
        path = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'output', 'data', 'html', 'partials', 'ibm',
                            'services.iam.api_keys.html')
        with open(path) as partial:
            self.assertNotIn('last_authn', partial.read())

    async def test_expired_api_keys_are_not_flagged_as_not_rotated(self):
        keys = {'apikeys': [dict(api_key('ApiKey-expired', OLD_DATE), expires_at=days_ago(1)),
                            dict(api_key('ApiKey-valid', OLD_DATE), expires_at=days_ago(-30)),
                            api_key('ApiKey-forever', OLD_DATE)]}
        provider = await self.fetch_provider({('identity', 'list_api_keys'): lambda **kwargs: keys})
        self.assertEqual(sorted(self.analyze(provider)['iam-api-key-not-rotated']),
                         ['iam.api_keys.ApiKey-forever.created_at', 'iam.api_keys.ApiKey-valid.created_at'])

    async def test_the_problems_of_the_policies_that_were_returned_are_still_reported(self):
        narrow = [policy('p', {'iam_id': IDENTITY}, [ROLE + 'Viewer'],
                         {'accountId': ACCOUNT, 'serviceName': 'iam-identity'})]
        listing = policy_listing(POLICIES[0], (), [narrow])
        provider = await self.fetch_provider({('policies', 'list_v2_policies'): listing})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-incomplete-data']),
                         ['iam.access_errors.policies.reason', 'iam.access_errors.public_access_policies.reason'])
        self.assertEqual(findings['iam-policy-account-wide-administrator'], ['iam.policies.policy-1.roles'])
        self.assertEqual(findings['iam-policy-attached-to-user'], ['iam.policies.policy-1.subject'])

    async def test_public_access_policies_that_may_be_incomplete_are_flagged(self):
        own_policies = [policy('p', {'iam_id': IDENTITY}, [ROLE + 'Viewer'],
                               {'accountId': ACCOUNT, 'serviceType': 'platform_service'})]
        provider = await self.fetch_provider({
            ('policies', 'list_v2_policies'): policy_listing(POLICIES[0], PUBLIC_ACCESS_POLICIES[0], [own_policies])})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-incomplete-data']),
                         ['iam.access_errors.policies.reason', 'iam.access_errors.public_access_policies.reason'])
        # The public access policy that was returned is still reported
        self.assertEqual(findings['iam-public-access-group-has-policy'], ['iam.public_access_policies.public-1.policy'])

    async def test_possibly_incomplete_data_is_flagged(self):
        provider = await self.fetch_provider({
            ('users', 'list_users'): lambda account_id, **kwargs: {'resources': [user('IBMid-1', 'Alice')]},
            ('access_groups', 'list_access_groups'):
                lambda account_id, **kwargs: {'groups': [{'id': PUBLIC_ACCESS_GROUP_ID, 'name': 'Public Access'}]},
            ('policies', 'list_v2_policies'): policy_listing()})
        findings = self.analyze(provider)
        self.assertEqual(sorted(findings['iam-incomplete-data']),
                         ['iam.access_errors.access_groups.reason', 'iam.access_errors.policies.reason',
                          'iam.access_errors.public_access_policies.reason', 'iam.access_errors.users.reason'])
        errors = provider.services['iam']['access_errors']
        self.assertEqual({error['reason'] for error in errors.values()}, {'possibly_incomplete'})
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_summary_of_the_run(self):
        provider = await self.fetch_provider()
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        provider.preprocessing()
        provider.postprocessing(datetime.datetime.now(), ruleset, {})
        summary = provider.last_run['summary']['iam']
        self.assertEqual(summary['rules_count'], 11)
        self.assertEqual(summary['max_level'], 'danger')
        self.assertGreater(summary['flagged_items'], 0)
        resources = provider.metadata['security']['iam']['resources']
        self.assertEqual(resources['users']['count'], 3)
        self.assertEqual(resources['user_mfa']['count'], 2)
        self.assertEqual(resources['api_keys']['count'], 3)
        self.assertEqual(resources['access_errors']['count'], 0)


class TestIAMSecrets(IAMFixtures, unittest.TestCase):

    def test_the_services_do_not_have_the_facade(self):
        services = IBMServicesConfig(self.credentials)
        self.assertFalse(hasattr(services, 'facade'))
        self.assertEqual(set(vars(services)), {'credentials', 'iam', 'cos', 'vpc'})
        self.assertIsInstance(services.iam, IAM)

    def test_the_facade_would_leak_if_it_were_an_attribute(self):
        # Control of the next test: the credentials of a facade that is an attribute are saved in the report
        class Leaking(BaseServicesConfig):
            def __init__(self, credentials):
                super().__init__(credentials)
                self.facade = IBMFacade(credentials)

        self.assertIn(SECRET, json.dumps(ScoutResultEncoder.to_dict(Leaking(self.credentials))))

    def test_the_credentials_are_not_in_the_encoded_services(self):
        encoded = json.dumps(ScoutResultEncoder.to_dict(IBMServicesConfig(self.credentials)))
        self.assertNotIn(SECRET, encoded)


class TestIAMReport(IAMFixtures, unittest.TestCase):
    """
    Runs Scout, with the fake clients, to the report.
    """

    @staticmethod
    def run_scout(clients, report_dir):
        from ScoutSuite.__main__ import run
        # run() closes its event loop, and other tests can leave none set
        asyncio.set_event_loop(asyncio.new_event_loop())
        strategy = mock.MagicMock()
        strategy.authenticate.return_value = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT, iam_id=IDENTITY)
        with mock.patch('ScoutSuite.__main__.get_authentication_strategy', return_value=strategy):
            with mock.patch.object(IAMFacade, '_client', lambda facade, name: clients[name]):
                return run(provider='ibm', ibm_api_key=SECRET, report_dir=report_dir, no_browser=True,
                           force_write=True, quiet=True, skipped_services=['vpc', 'cos'])

    def read_report(self, report_dir):
        files = [os.path.join(root, name) for root, _, names in os.walk(report_dir) for name in names]
        [results_path] = [path for path in files if os.path.basename(path).startswith('scoutsuite_results')]
        with open(results_path) as results_file:
            text = results_file.read()
        results = json.JSONDecoder().raw_decode(text[text.index('{'):])[0]
        for path in files:
            with open(path, 'rb') as report_file:
                content = report_file.read()
            for secret in (SECRET, API_KEY_VALUE):
                self.assertNotIn(secret.encode(), content, path)
        return results, files

    def test_report(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(build_clients(), report_dir)
            results, files = self.read_report(report_dir)
        self.assertEqual(code, 0)
        self.assertEqual(results['service_list'], ['iam'])
        iam = results['services']['iam']
        self.assertEqual(iam['findings']['iam-user-mfa-not-enforced']['items'], ['iam.user_mfa.IBMid-1.enforced'])
        self.assertEqual(iam['findings']['iam-user-mfa-not-enforced']['level'], 'danger')
        self.assertEqual(iam['account_settings']['mfa'], 'NONE')
        self.assertEqual(iam['users']['IBMid-1']['groups'], [{'id': 'AccessGroupId-1', 'name': 'admins'}])
        self.assertTrue(any(name.endswith('.html') for name in files))

    def test_report_with_missing_data(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(build_clients({('identity', 'list_api_keys'): denied}), report_dir)
            results, _ = self.read_report(report_dir)
        # The run says that errors were handled, and the report says what is missing
        self.assertEqual(code, 200)
        iam = results['services']['iam']
        self.assertEqual(sorted(iam['findings']['iam-incomplete-data']['items']),
                         ['iam.access_errors.serviceid_api_keys.reason', 'iam.access_errors.user_api_keys.reason'])
        self.assertEqual(iam['findings']['iam-api-key-not-rotated']['items'], [])
        self.assertEqual(iam['api_keys'], {})
        self.assertNotIn(SECRET, json.dumps(ERRORS_LIST))


if __name__ == '__main__':
    unittest.main()
