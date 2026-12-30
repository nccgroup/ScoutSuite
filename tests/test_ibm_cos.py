import asyncio
import datetime
import glob
import json
import os
import tempfile
import types
import unittest
import urllib.parse
from unittest import mock

from ScoutSuite import ERRORS_LIST
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.output.result_encoder import ScoutResultEncoder
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.cos import (COS_CATALOG_ID, COSFacade, LISTING_LOCATION, LOCATIONS,
                                                 RESOURCE_CONFIGURATION_URL, STORAGE_CLASSES, get_endpoint,
                                                 get_location)
from ScoutSuite.providers.ibm.facade.common import PAGE_SIZE
from ScoutSuite.providers.ibm.facade.iam import IAMFacade, PUBLIC_ACCESS_GROUP_ID
from ScoutSuite.providers.ibm.provider import IBMProvider
from ScoutSuite.providers.ibm.resources.cos.access import has_bucket_access
from ScoutSuite.providers.ibm.resources.cos.base import covers_all_addresses, get_bucket_settings, get_firewall
from ScoutSuite.providers.ibm.resources.cos.public_access import (evaluate_bucket, match_wildcard,
                                                                  parse_public_access_policies)
from ScoutSuite.providers.utils import get_non_provider_id
from test_ibm_iam import (ACCOUNT, IDENTITY, ROLE, SECRET, SERVICE_ROLE, FakeApiException, FakeAuthenticator, FakeClient,
                          build_clients, denied, policy, run_directly, serve, with_tags)

try:
    import ibm_boto3
except ImportError:
    ibm_boto3 = None

PARTIALS_DIR = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'output', 'data', 'html', 'partials', 'ibm')
FINDINGS_DIR = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'providers', 'ibm', 'rules', 'findings')

# What an instance has in its parameters, which may be credentials: it must never be in the report
HMAC_SECRET = 'hmac-secret-that-must-never-be-in-the-report'
TOKEN = 'iam-token-that-must-never-be-in-the-report'
KEY_CRN = 'crn:v1:bluemix:public:kms:us-south:a/acct1:instance:key:key-1'
COS = 'cloud-object-storage'

# What the identity that runs Scout can do: view all of Object Storage, and read all its buckets
ACCESS = [
    policy('access-view', {'iam_id': IDENTITY}, [ROLE + 'Viewer'], {'accountId': ACCOUNT, 'serviceName': COS}),
    policy('access-read', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Reader'], {'accountId': ACCOUNT, 'serviceName': COS}),
]

# The same, with the Manager role, which the firewall and the public access block of a bucket need
MANAGER_ACCESS = ACCESS + [policy('access-manage', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Manager'],
                                  {'accountId': ACCOUNT, 'serviceName': COS})]

# The ID of the role Object Writer, which can upload objects but not read them (confirmed on a real account)
OBJECT_WRITER = 'crn:v1:bluemix:public:cloud-object-storage::::serviceRole:ObjectWriter'

INSTANCE_1 = {'id': 'guid-1', 'name': 'cos-1', 'resource_group_id': 'rg-1'}


def instance_crn(guid):
    return f'crn:v1:bluemix:public:cloud-object-storage:global:a/{ACCOUNT}:{guid}::'


def raw_instance(guid='guid-1', name='cos-1', resource_group_id='rg-1', **extra):
    return {'id': instance_crn(guid), 'guid': guid, 'name': name, 'crn': instance_crn(guid), 'region_id': 'global',
            'resource_group_id': resource_group_id, 'state': 'active', 'created_at': '2020-01-01T00:00:00.000Z',
            'account_id': ACCOUNT, 'resource_id': COS_CATALOG_ID,
            'parameters': {'HMAC': True, 'secret_access_key': HMAC_SECRET}, **extra}


def raw_bucket(name, constraint='us-south-standard'):
    return {'Name': name, 'CreationDate': datetime.datetime(2020, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc),
            'LocationConstraint': constraint}


def head(customer_managed=False, spelling='true', key_crn=KEY_CRN):
    """
    The answer to HEAD bucket. The API writes 'true'. The CRN of the root key is in 'ibm-sse-kp-customer-root-key-crn',
    which only the Manager role receives (key_crn None is the answer to a Reader).
    """
    headers = {'x-amz-request-id': 'r1'}
    if customer_managed:
        headers['ibm-sse-kp-enabled'] = spelling
        if key_crn:
            headers['ibm-sse-kp-customer-root-key-crn'] = key_crn
    return {'ResponseMetadata': {'HTTPStatusCode': 200, 'HTTPHeaders': headers}}


def configuration(name, allowed_ip=(), network_types=('public', 'private', 'direct'), data_events=True, denied_ip=(),
                  firewall=True, **extra):
    """
    What the Resource Configuration API returns for a bucket. It leaves out 'firewall' when the bucket has none, and when
    the caller does not have the Manager role (firewall False), and 'activity_tracking' when it was never configured
    (data_events None).
    """
    config = {'name': name,
              'crn': f'crn:v1:bluemix:public:cloud-object-storage:global:a/{ACCOUNT}:guid-1:bucket:{name}',
              'metrics_monitoring': {'usage_metrics_enabled': True, 'request_metrics_enabled': False,
                                     'metrics_monitoring_crn': 'crn:metrics'}, **extra}
    if firewall:
        config['firewall'] = {'allowed_ip': list(allowed_ip), 'denied_ip': list(denied_ip),
                              'allowed_network_type': list(network_types)}
    if data_events is not None:
        config['activity_tracking'] = {'read_data_events': data_events, 'write_data_events': data_events,
                                       'management_events': True}
    return config


def access_block(block=True, ignore=True):
    return {'PublicAccessBlockConfiguration': {'BlockPublicAcls': block, 'IgnorePublicAcls': ignore},
            'ResponseMetadata': {'HTTPStatusCode': 200}}


def public_policy(policy_id, roles, **resource):
    return policy(policy_id, {'access_group_id': PUBLIC_ACCESS_GROUP_ID}, roles, {'accountId': ACCOUNT, **resource})


def bucket_scope(name, instance='guid-1'):
    return {'serviceName': COS, 'serviceInstance': instance, 'resourceType': 'bucket', 'resource': name}


def world():
    """
    Two instances, and the buckets of the first one.
    """
    names = ['open.bucket', 'firewalled-bucket', 'private-bucket', 'blind-bucket']
    return {
        'instances': [[raw_instance(), raw_instance('guid-2', 'cos-2', 'rg-2')]],
        'buckets': {'guid-1': [[raw_bucket('open.bucket'), raw_bucket('firewalled-bucket', 'eu-de-smart')],
                               [raw_bucket('private-bucket', 'us-east-vault'), raw_bucket('blind-bucket', 'us-standard')]],
                    'guid-2': [[]]},
        'heads': {'open.bucket': head(), 'firewalled-bucket': head(True), 'private-bucket': head(True),
                  'blind-bucket': FakeBotoError(403)},
        'public_access_blocks': {
            # The error of the S3 API for a bucket that has none
            'open.bucket': FakeBotoError(404, 'NoSuchPublicAccessBlockConfiguration'),
            'firewalled-bucket': access_block(True, True),
            # Blocks the new ACLs, does not ignore the ones that exist
            'private-bucket': access_block(True, False),
            'blind-bucket': FakeBotoError(403)},
        'configurations': {
            'open.bucket': configuration('open.bucket'),
            'firewalled-bucket': configuration('firewalled-bucket', allowed_ip=['192.0.2.0/24'], data_events=False),
            'private-bucket': configuration('private-bucket'),
            'blind-bucket': FakeApiException(403, f'forbidden {SECRET}')},
        'public_policies': [
            public_policy('public-1', [SERVICE_ROLE + 'ContentReader'], **bucket_scope('open.bucket')),
            public_policy('public-2', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('firewalled-bucket')),
            # Another bucket
            public_policy('public-3', [SERVICE_ROLE + 'Writer'], **bucket_scope('other-bucket'))],
        'names': names,
    }


class FakeBotoError(Exception):
    """
    The error of ibm-cos-sdk: the HTTP status is in the response.
    """

    def __init__(self, status, code=None):
        super().__init__(f'error {SECRET}')
        self.response = {'ResponseMetadata': {'HTTPStatusCode': status}}
        if code:
            self.response['Error'] = {'Code': code}


class FakeS3:
    """
    The client of ibm-cos-sdk. It only answers what Scout needs: asking for anything else (the objects, for
    example) fails the test.
    """

    def __init__(self, data):
        self.data = data
        self.calls = []

    def list_buckets_extended(self, IBMServiceInstanceId, Marker=None):
        self.calls.append(('list_buckets_extended', IBMServiceInstanceId, Marker))
        guid = IBMServiceInstanceId.split(':')[-3]
        pages = self.data['buckets'][guid]
        if isinstance(pages, Exception):
            raise pages
        index = int(Marker or 0)
        if isinstance(pages[index], Exception):
            raise pages[index]
        return {'Buckets': pages[index], 'IsTruncated': index + 1 < len(pages), 'NextMarker': str(index + 1)}

    def head_bucket(self, Bucket):
        self.calls.append(('head_bucket', Bucket))
        result = self.data['heads'][Bucket]
        if isinstance(result, Exception):
            raise result
        return result

    def get_public_access_block(self, Bucket):
        self.calls.append(('get_public_access_block', Bucket))
        result = self.data['public_access_blocks'][Bucket]
        if isinstance(result, Exception):
            raise result
        return result


class FakeConfigurationClient:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def prepare_request(self, method, url, headers=None):
        return {'method': method, 'url': url, 'headers': headers}

    def send(self, request):
        self.calls.append(request)
        name = urllib.parse.unquote(request['url'][len('/b/'):])
        result = self.data['configurations'][name]
        if isinstance(result, Exception):
            raise result
        return types.SimpleNamespace(get_result=lambda: result)


class COSFixtures:
    """
    The SDKs, and what the identity can see, are replaced.
    """

    def setUp(self):
        super().setUp()
        ERRORS_LIST.clear()
        self.addCleanup(ERRORS_LIST.clear)
        self.credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT, iam_id=IDENTITY)
        self.data = world()
        self.policies = MANAGER_ACCESS
        self.public_enabled = True
        self.s3 = FakeS3(self.data)
        self.configuration = FakeConfigurationClient(self.data)
        self.locations = []
        self.controller = FakeClient()
        self.controller.handlers['list_resource_instances'] = self.list_instances
        self.public_overrides = {}

        def client_of(facade, name):
            return {'resource_controller': self.controller, 'configuration': self.configuration}[name]

        def s3_client_of(facade, location):
            self.locations.append(location)
            return self.s3

        async def identity_policies(facade):
            return self.policies

        def iam_client_of(facade, name):
            handlers = {
                ('access_groups', 'get_account_settings'): lambda account_id: {'public_access_enabled': self.public_enabled},
                ('policies', 'list_v2_policies'): lambda account_id, access_group_id=None, **kwargs: {
                    'policies': self.data['public_policies']}}
            handlers.update(self.public_overrides)
            return build_clients(handlers)[name]

        for target, name, replacement in ((COSFacade, '_client', client_of), (COSFacade, '_s3_client', s3_client_of),
                                          (IAMFacade, '_client', iam_client_of),
                                          (IAMFacade, 'get_identity_policies', identity_policies)):
            patcher = mock.patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def list_instances(self, **kwargs):
        pages = self.data['instances']
        return serve('resources', pages, 'start', lambda index: {
            'next_url': f'/v2/resource_instances?limit={PAGE_SIZE}&start={index}'})(**kwargs)


class AsyncCOSTestCase(COSFixtures, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def fetch_provider(self, credentials=None):
        provider = IBMProvider(credentials=credentials or self.credentials, skipped_services=['iam', 'vpc'])
        await provider.fetch()
        return provider

    async def fetch_cos(self, **kwargs):
        return (await self.fetch_provider(**kwargs)).services['cos']

    @staticmethod
    def analyze(provider):
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        cos = provider.services['cos']
        result = {}
        for name, finding in cos['findings'].items():
            items = []
            for item in finding['items']:
                parts = item.split('.')
                resource = cos[parts[1]][parts[2]]
                items.append(resource['name'])
            result[name] = sorted(items)
        return result


def bucket_of(cos, name):
    return cos['buckets'][get_non_provider_id(name)]


class TestLocations(unittest.TestCase):

    def test_the_location_and_the_class_of_a_bucket(self):
        for constraint, expected in (('us-south-standard', ('us-south', 'standard')),
                                     ('us-standard', ('us', 'standard')),
                                     ('eu-de-smart', ('eu-de', 'smart')),
                                     ('ams03-vault', ('ams03', 'vault')),
                                     ('jp-tok-cold', ('jp-tok', 'cold')),
                                     ('us-east-onerate_active', ('us-east', 'onerate_active')),
                                     ('au-syd-flex', ('au-syd', 'flex'))):
            with self.subTest(constraint):
                self.assertEqual(get_location(constraint), expected)

    def test_what_is_not_known_has_no_location(self):
        for constraint in ('mars-standard', 'us-south-premium', 'us-south', 'standard', '', None, 5,
                           'evil.example.com-standard', 'us-south/../x-standard', '-standard', 'US-SOUTH-standard'):
            with self.subTest(constraint):
                self.assertEqual(get_location(constraint), (None, None))

    def test_the_endpoint_is_built_from_the_location_that_is_known(self):
        for location in LOCATIONS:
            with self.subTest(location):
                self.assertRegex(get_endpoint(location),
                                 r'^https://s3\.[a-z0-9-]+\.cloud-object-storage\.appdomain\.cloud$')
        self.assertEqual(get_endpoint('us-south'), 'https://s3.us-south.cloud-object-storage.appdomain.cloud')
        self.assertIn(LISTING_LOCATION, LOCATIONS)
        # The ones of the table of provisioning codes ("Storage classes")
        for location in ('br-sao', 'us', 'us-east', 'us-south', 'eu', 'eu-gb', 'eu-de', 'eu-es', 'ap', 'jp-tok', 'jp-osa',
                         'au-syd', 'ca-tor', 'ams03', 'che01', 'mon01', 'par01', 'sjc04', 'sng01'):
            self.assertIn(location, LOCATIONS)
        self.assertEqual(STORAGE_CLASSES, {'standard', 'vault', 'cold', 'smart', 'flex', 'onerate_active'})

    def test_the_catalog_id_of_object_storage(self):
        # Read from the Global Catalog: the ID that is easy to remember (dff97f5c-bc5e-4455-b6e4-0aa30cb2dc18) does not
        # exist in it
        self.assertEqual(COS_CATALOG_ID, 'dff97f5c-bc5e-4455-b470-411c3edbe49c')

    def test_the_configuration_endpoint_is_https(self):
        self.assertEqual(RESOURCE_CONFIGURATION_URL, 'https://config.cloud-object-storage.cloud.ibm.com/v1')


class TestBucketSettings(unittest.TestCase):

    def test_the_firewall(self):
        everything = ['public', 'private', 'direct']
        for firewall, expected in (
                ({'allowed_ip': [], 'allowed_network_type': everything}, 'none'),
                ({'allowed_ip': ['192.0.2.0/24'], 'allowed_network_type': everything}, 'restricted'),
                ({'allowed_ip': [], 'allowed_network_type': ['private']}, 'restricted'),
                ({'allowed_ip': [], 'allowed_network_type': ['private', 'direct']}, 'restricted'),
                # The API only returns the lists that were set: they are not all needed
                ({'allowed_ip': ['0.0.0.0/0']}, 'none'),
                ({'allowed_ip': ['192.0.2.0/24']}, 'restricted'),
                ({'allowed_network_type': ['private']}, 'restricted'),
                ({'allowed_network_type': everything}, 'none'),
                ({'denied_ip': ['198.51.100.0/24']}, 'none'),
                ({'allowed_ip': []}, 'none'), ({}, 'none'),
                # What is not a list is not understood: it is not "none"
                ({'allowed_ip': 'x', 'allowed_network_type': everything}, 'unknown'),
                ({'allowed_ip': ['0.0.0.0/0'], 'denied_ip': 'x'}, 'unknown'),
                ({'allowed_network_type': 'public'}, 'unknown'),
                ('x', 'unknown'), (5, 'unknown')):
            with self.subTest(firewall):
                for manager in (False, True):
                    self.assertEqual(get_firewall({'firewall': firewall}, manager)['state'], expected)
                    self.assertFalse(get_firewall({'firewall': firewall}, manager)['needs_manager'])

    def test_a_firewall_that_is_not_returned_is_none_only_for_the_manager_role(self):
        # The API leaves it out when the bucket has none, and when the caller does not have the Manager role
        for config in ({}, {'name': 'b'}, {'firewall': None}):
            with self.subTest(config):
                self.assertEqual({key: get_firewall(config, True)[key] for key in ('state', 'needs_manager')},
                                 {'state': 'none', 'needs_manager': False})
                self.assertEqual({key: get_firewall(config, False)[key] for key in ('state', 'needs_manager')},
                                 {'state': 'unknown', 'needs_manager': True})
                self.assertEqual(get_firewall(config)['state'], 'unknown')
        # A configuration that was not read tells nothing, whatever the role
        for manager in (False, True):
            self.assertEqual({key: get_firewall(None, manager)[key] for key in ('state', 'needs_manager')},
                             {'state': 'unknown', 'needs_manager': False})
            settings = get_bucket_settings(None, manager)
            self.assertEqual((settings['firewall_state'], settings['firewall_needs_manager']), ('unknown', False))
        settings = get_bucket_settings({'name': 'b'}, True)
        self.assertEqual((settings['firewall_state'], settings['firewall_needs_manager']), ('none', False))
        settings = get_bucket_settings({'name': 'b'})
        self.assertEqual((settings['firewall_state'], settings['firewall_needs_manager']), ('unknown', True))

    def test_addresses_that_cover_all_of_ipv4_or_ipv6_restrict_nothing(self):
        everything = ['public', 'private', 'direct']
        for allowed_ip in (['0.0.0.0/0'], ['::/0'], ['0.0.0.0/1', '128.0.0.0/1'], ['128.0.0.0/1', '0.0.0.0/1'],
                           ['0.0.0.0/2', '64.0.0.0/2', '128.0.0.0/1'], ['10.0.0.0/8', '0.0.0.0/0'],
                           ['0.0.0.0/1', '128.0.0.0/1', 'not an address'], ['::/1', '8000::/1'],
                           # One family is enough: the bucket is reachable from the Internet over it
                           ['::/0', '10.0.0.0/8'], ['0.0.0.0/0', '2001:db8::/32'], ['0.0.0.1/0']):
            with self.subTest(allowed_ip):
                firewall = get_firewall({'firewall': {'allowed_ip': allowed_ip, 'allowed_network_type': everything}})
                self.assertEqual((firewall['state'], firewall['allowed_ips_cover_all']), ('none', True))
                self.assertEqual(firewall['allowed_ips'], allowed_ip)

    def test_addresses_that_do_not_cover_a_family_restrict(self):
        everything = ['public', 'private', 'direct']
        for allowed_ip in (['0.0.0.0/1'], ['0.0.0.0/1', '128.0.0.0/2'], ['10.0.0.0/8', '192.0.2.0/24'], ['1.2.3.4'],
                           # Both families are needed to cover one of them
                           ['0.0.0.0/1', '::/1'], ['0.0.0.0/1', '8000::/1'], ['::/1']):
            with self.subTest(allowed_ip):
                firewall = get_firewall({'firewall': {'allowed_ip': allowed_ip, 'allowed_network_type': everything}})
                self.assertEqual((firewall['state'], firewall['allowed_ips_cover_all']), ('restricted', False))

    def test_an_entry_that_cannot_be_parsed_never_covers_everything(self):
        everything = ['public', 'private', 'direct']
        for allowed_ip in (['*'], ['any'], ['all'], ['0.0.0.0/0/0'], ['0.0.0.0/33'], ['::/129'], ['0.0.0.0/0 '],
                           [' 0.0.0.0/0'],
                           ['0.0.0.0'], ['0/0'], [None], [0], [['0.0.0.0/0']], [{'cidr': '0.0.0.0/0'}], [True],
                           ['0.0.0.0/1', 'x'], ['0.0.0.0/0x'], ['', '0.0.0.0/1']):
            with self.subTest(allowed_ip):
                firewall = get_firewall({'firewall': {'allowed_ip': allowed_ip, 'allowed_network_type': everything}})
                self.assertEqual((firewall['state'], firewall['allowed_ips_cover_all']), ('restricted', False))
        self.assertFalse(covers_all_addresses([]))
        self.assertFalse(covers_all_addresses(['0.0.0.0/0x']))

    def test_the_network_types_restrict_even_if_the_addresses_cover_everything(self):
        for network_types in (['private'], ['direct'], ['private', 'direct']):
            with self.subTest(network_types):
                firewall = get_firewall({'firewall': {'allowed_ip': ['0.0.0.0/0'], 'allowed_network_type': network_types}})
                self.assertEqual((firewall['state'], firewall['allowed_ips_cover_all']), ('restricted', True))
        # All the network types, or none: nothing is restricted
        for network_types in (['public'], ['public', 'private'], []):
            with self.subTest(network_types):
                firewall = get_firewall({'firewall': {'allowed_ip': ['0.0.0.0/0'], 'allowed_network_type': network_types}})
                self.assertEqual(firewall['state'], 'none')

    def test_the_denied_addresses_are_returned_and_do_not_decide(self):
        everything = ['public', 'private', 'direct']
        firewall = get_firewall({'firewall': {'allowed_ip': [], 'denied_ip': ['198.51.100.0/24'],
                                              'allowed_network_type': everything}})
        self.assertEqual((firewall['state'], firewall['denied_ips']), ('none', ['198.51.100.0/24']))
        # Not returned, or not a list: nothing is denied that is known
        for denied_ip in (None, 'x', {}):
            self.assertEqual(get_firewall({'firewall': {'allowed_ip': [], 'denied_ip': denied_ip,
                                                        'allowed_network_type': everything}})['denied_ips'], [])
        self.assertEqual(get_firewall({'firewall': {'allowed_ip': [], 'allowed_network_type': everything}})['denied_ips'], [])
        settings = get_bucket_settings({'firewall': {'allowed_ip': ['0.0.0.0/0'], 'denied_ip': ['198.51.100.0/24'],
                                                     'allowed_network_type': everything}})
        self.assertEqual((settings['firewall_state'], settings['firewall_allowed_ips'], settings['firewall_denied_ips'],
                          settings['firewall_allowed_ips_cover_all'], settings['firewall_allowed_network_types']),
                         ('none', ['0.0.0.0/0'], ['198.51.100.0/24'], True, everything))

    def test_the_activity_tracking(self):
        for tracking, expected in (({'read_data_events': True, 'write_data_events': False}, True),
                                   ({'read_data_events': False, 'write_data_events': True}, True),
                                   ({'read_data_events': False, 'write_data_events': False}, False),
                                   # One of them was not returned: it is not "off"
                                   ({'read_data_events': False}, None),
                                   ({'write_data_events': False}, None),
                                   ({'read_data_events': True}, True),
                                   ({'management_events': True}, None),
                                   ({'read_data_events': 'false', 'write_data_events': 'false'}, None),
                                   ({}, None)):
            with self.subTest(tracking):
                self.assertIs(get_bucket_settings({'activity_tracking': tracking})['data_events_tracked'], expected)

    def test_a_configuration_without_activity_tracking_tracks_no_data_event(self):
        # The API leaves it out when it was never configured, also for the Manager role (confirmed on a real account)
        for config in ({'name': 'b'}, {'name': 'b', 'activity_tracking': None}):
            for manager in (False, True):
                with self.subTest((config, manager)):
                    settings = get_bucket_settings(config, manager)
                    self.assertEqual((settings['data_events_tracked'], settings['read_data_events'],
                                      settings['write_data_events']), (False, False, False))
        # Unless the configuration was not read: then it is not known
        settings = get_bucket_settings(None)
        self.assertEqual((settings['configuration_read'], settings['data_events_tracked'], settings['read_data_events']),
                         (False, None, None))
        # What is not a section is not "never configured"
        self.assertIsNone(get_bucket_settings({'activity_tracking': 'x'})['data_events_tracked'])

    def test_what_is_not_returned_is_unknown(self):
        settings = get_bucket_settings({'name': 'b'})
        self.assertTrue(settings['configuration_read'])
        self.assertEqual(settings['firewall_state'], 'unknown')
        for name in ('management_events', 'usage_metrics_enabled', 'request_metrics_enabled', 'activity_tracker_crn'):
            self.assertIsNone(settings[name], name)
        unread = get_bucket_settings(None)
        self.assertFalse(unread['configuration_read'])
        self.assertEqual(unread['firewall_state'], 'unknown')
        self.assertIsNone(unread['data_events_tracked'])


INSTANCE = {'id': 'guid-1', 'resource_group_id': 'rg-1'}
BUCKET = {'name': 'b1'}


def evaluate(raw_policies, bucket=BUCKET, instance=INSTANCE, enabled=True, source_complete=True, account_id=ACCOUNT):
    return evaluate_bucket(parse_public_access_policies(raw_policies), bucket, instance, account_id, enabled,
                           source_complete)


class TestPublicAccessScopes(unittest.TestCase):

    def test_every_scope_of_a_policy(self):
        # What the policy is on: the bucket, its instance, its resource group, all of Object Storage, all the Identity and
        # Access enabled services, and the whole account
        for scope, resource in (
                ('bucket', bucket_scope('b1')),
                ('instance', {'serviceName': COS, 'serviceInstance': 'guid-1'}),
                ('resource group', {'serviceName': COS, 'resourceGroupId': 'rg-1'}),
                ('all of Object Storage', {'serviceName': COS}),
                ('all the services', {'serviceType': 'service'}),
                ('the account', {})):
            with self.subTest(scope):
                result = evaluate([public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **resource)])
                self.assertEqual(result['public_access_iam'], 'public')
                self.assertEqual([item['id'] for item in result['public_access_policies']], ['p'])
                self.assertEqual(result['public_access_not_evaluated'], [])

    def test_a_policy_that_is_for_something_else_does_not_apply(self):
        for scope, resource in (
                ('another bucket', bucket_scope('b2')),
                ('a bucket of another instance', bucket_scope('b1', 'guid-2')),
                ('another instance', {'serviceName': COS, 'serviceInstance': 'guid-2'}),
                ('another resource group', {'serviceName': COS, 'resourceGroupId': 'rg-2'}),
                ('another service', {'serviceName': 'kms'}),
                ('another account', {'serviceName': COS})):
            with self.subTest(scope):
                raw = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **resource)
                if scope == 'another account':
                    raw['resource']['attributes'][0]['value'] = 'other-account'
                result = evaluate([raw])
                self.assertEqual(result['public_access_iam'], 'not_public')
                self.assertEqual(result['public_access_policies'], [])
                self.assertEqual(result['public_access_not_evaluated'], [])

    def test_the_roles(self):
        for role, public, write in ((ROLE + 'Administrator', True, False),
                                    (SERVICE_ROLE + 'ContentReader', True, False),
                                    (SERVICE_ROLE + 'ObjectReader', True, False),
                                    (SERVICE_ROLE + 'Reader', True, False),
                                    (SERVICE_ROLE + 'Writer', True, True),
                                    (SERVICE_ROLE + 'Manager', True, True),
                                    # Can upload, cannot read: public, and anybody can write
                                    (OBJECT_WRITER, True, True),
                                    # Platform roles that manage the instance, not the objects
                                    (ROLE + 'Viewer', False, False), (ROLE + 'Editor', False, False),
                                    (ROLE + 'Operator', False, False)):
            with self.subTest(role):
                result = evaluate([public_policy('p', [role], **bucket_scope('b1'))])
                self.assertEqual(result['public_access_iam'], 'public' if public else 'not_public')
                self.assertEqual(result['public_write'], write)

    def test_the_object_writer_role_lets_anybody_write(self):
        raw = public_policy('p', [OBJECT_WRITER], **bucket_scope('b1'))
        (policy_parsed,) = parse_public_access_policies([raw])
        self.assertEqual((policy_parsed['reads'], policy_parsed['writes'], policy_parsed['reasons']), (False, True, []))
        result = evaluate([raw])
        self.assertEqual((result['public_access_iam'], result['public_write']), ('public', True))
        self.assertEqual([item['id'] for item in result['public_access_policies']], ['p'])
        self.assertEqual(result['public_access_not_evaluated'], [])
        # For another bucket, it is not
        self.assertEqual(evaluate([public_policy('p', [OBJECT_WRITER], **bucket_scope('b2'))])['public_access_iam'],
                         'not_public')

    def test_a_role_that_is_not_known_is_not_evaluated(self):
        result = evaluate([public_policy('p', [SERVICE_ROLE + 'Mystery'], **bucket_scope('b1'))])
        self.assertEqual(result['public_access_iam'], 'unknown')
        self.assertEqual([item['id'] for item in result['public_access_not_evaluated']], ['p'])
        self.assertIn('role that Scout does not know', result['public_access_not_evaluated'][0]['reason'])
        # It does not hide the roles that are known
        result = evaluate([public_policy('p', [SERVICE_ROLE + 'Mystery', SERVICE_ROLE + 'ObjectReader'],
                                         **bucket_scope('b1'))])
        self.assertEqual(result['public_access_iam'], 'public')
        # A policy without roles
        self.assertEqual(evaluate([public_policy('p', [], **bucket_scope('b1'))])['public_access_iam'], 'unknown')

    def test_what_is_not_understood_is_not_evaluated_not_safe(self):
        conditional = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b1'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        timed = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b1'))
        timed['pattern'] = 'time-based-conditions:weekly:custom-hours'
        tagged = with_tags(public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS), [('env', 'prod')])
        # stringMatch is only evaluated on the name of the bucket
        wildcard = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS, serviceInstance='*')
        wildcard['resource']['attributes'][-1]['operator'] = 'stringMatch'
        unknown_attribute = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS, region='us-south')
        objects = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS, resourceType='object')
        other_type = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceType='platform_service')
        for name, raw in (('conditions', conditional), ('pattern', timed), ('tags', tagged), ('operator', wildcard),
                          ('attribute', unknown_attribute), ('resource type', objects), ('service type', other_type)):
            with self.subTest(name):
                result = evaluate([raw])
                self.assertEqual(result['public_access_iam'], 'unknown')
                self.assertEqual(result['public_access_policies'], [])
                self.assertEqual([item['id'] for item in result['public_access_not_evaluated']], ['p'])
                self.assertTrue(result['public_access_not_evaluated'][0]['reason'])

    def test_the_wildcards_of_the_operator_string_match(self):
        # "Using wildcards": case-sensitive, '*' is any sequence of characters (or none), '?' is any one character, and
        # {{*}} and {{?}} are the characters themselves
        for pattern, value, expected in (
                ('*', 'b1', True), ('*', '', True), ('b1', 'b1', True), ('b1', 'b2', False), ('b1', 'b10', False),
                ('dev*', 'dev', True), ('dev*', 'dev-1', True), ('dev*', 'xdev', False), ('*dev', 'prod-dev', True),
                ('*dev', 'dev-1', False), ('*dev*', 'my-dev-1', True), ('*dev*', 'prod', False),
                ('*??81', 'abc81', True), ('*??81', '81', False), ('*??81', 'a81', False), ('*??81', 'ab81', True),
                ('a*b*c', 'a1b2c', True), ('a*b*c', 'a1b2', False), ('a*a', 'a', False), ('a*a', 'aa', True),
                ('**', 'x', True), ('?', 'x', True), ('?', '', False), ('?', 'xy', False),
                # Case-sensitive
                ('Dev*', 'dev-1', False), ('dev*', 'Dev-1', False), ('DEV', 'dev', False),
                # The characters themselves
                ('dev{{*}}', 'dev*', True), ('dev{{*}}', 'dev-1', False), ('dev{{*}}', 'dev', False),
                ('{{?}}', '?', True), ('{{?}}', 'x', False), ('a{{*}}*', 'a*zz', True), ('a{{*}}*', 'azz', False),
                # Nothing is matched by an empty pattern, except nothing
                ('', '', True), ('', 'b1', False)):
            with self.subTest((pattern, value)):
                self.assertIs(match_wildcard(pattern, value), expected)

    def test_a_pattern_that_is_not_documented_is_not_understood(self):
        for pattern in ('{{', '}}', 'a{{b', 'a}}b', '{{*', '{*}}', '{{**}}', '{{x}}', '{{*}', 'dev{{', '{{{*}}}'):
            with self.subTest(pattern):
                self.assertIsNone(match_wildcard(pattern, 'dev'))
        for pattern, value in ((None, 'b1'), (5, 'b1'), (['b1'], 'b1'), ('b1', None), ('b1', 5)):
            with self.subTest((pattern, value)):
                self.assertIsNone(match_wildcard(pattern, value))

    def test_a_long_pattern_is_matched_in_polynomial_time(self):
        self.assertFalse(match_wildcard('*a' * 40 + 'b', 'a' * 63))

    @staticmethod
    def string_match(pattern, key='resource', operator='stringMatch', **resource):
        raw = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS, **resource)
        raw['resource']['attributes'].append({'key': key, 'value': pattern, 'operator': operator})
        return raw

    def test_a_policy_with_a_pattern_on_the_name_of_the_bucket_is_evaluated(self):
        for pattern, status in (('b*', 'public'), ('*', 'public'), ('b?', 'public'), ('b1', 'public'),
                                ('B*', 'not_public'), ('x*', 'not_public'), ('b', 'not_public'), ('b{{?}}', 'not_public'),
                                # Not documented
                                ('b{{1', 'unknown'), ('{{b}}', 'unknown')):
            with self.subTest(pattern):
                result = evaluate([self.string_match(pattern)])
                self.assertEqual(result['public_access_iam'], status)
                if status == 'public':
                    self.assertEqual([item['id'] for item in result['public_access_policies']], ['p'])
                    self.assertEqual(result['public_access_not_evaluated'], [])
                elif status == 'unknown':
                    self.assertEqual([item['id'] for item in result['public_access_not_evaluated']], ['p'])
                    self.assertIn('stringMatch', result['public_access_not_evaluated'][0]['reason'])
                else:
                    self.assertEqual(result['public_access_policies'], [])
                    self.assertEqual(result['public_access_not_evaluated'], [])

    def test_a_pattern_on_the_name_of_the_bucket_is_for_the_buckets_of_its_scope(self):
        # The pattern is one attribute of the scope: the others still apply
        raw = self.string_match('b*', serviceInstance='guid-2')
        self.assertEqual(evaluate([raw])['public_access_iam'], 'not_public')
        raw = self.string_match('b*', serviceInstance='guid-1', resourceType='bucket')
        self.assertEqual(evaluate([raw])['public_access_iam'], 'public')

    def test_what_is_not_documented_for_the_operators_is_not_evaluated(self):
        for name, raw in (('stringMatch on the instance', self.string_match('*', 'serviceInstance')),
                          ('stringMatch on the resource type', self.string_match('*', 'resourceType')),
                          ('stringMatch on the account', self.string_match('*', 'accountId')),
                          # A pattern that does not match is not "no": the attribute is not documented to support it
                          ('stringMatch on the instance, no match', self.string_match('x*', 'serviceInstance')),
                          ('stringMatchAnyOf', self.string_match(['b*'], operator='stringMatchAnyOf')),
                          ('stringMatchAnyOf with a string', self.string_match('b*', operator='stringMatchAnyOf')),
                          ('stringEqualsAnyOf', self.string_match(['b1'], operator='stringEqualsAnyOf')),
                          ('stringExists', self.string_match(True, operator='stringExists')),
                          ('stringMatch with a list', self.string_match(['b*']))):
            with self.subTest(name):
                result = evaluate([raw])
                self.assertEqual(result['public_access_iam'], 'unknown')
                self.assertEqual([item['id'] for item in result['public_access_not_evaluated']], ['p'])
                self.assertIn('operator', result['public_access_not_evaluated'][0]['reason'])

    def test_a_policy_that_is_not_understood_but_is_for_another_bucket_is_left_out(self):
        conditional = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b2'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        self.assertEqual(evaluate([conditional])['public_access_iam'], 'not_public')

    def test_a_policy_without_access_to_the_objects_is_not_a_risk_even_if_it_is_not_understood(self):
        conditional = public_policy('p', [ROLE + 'Viewer'], **bucket_scope('b1'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        self.assertEqual(evaluate([conditional])['public_access_iam'], 'not_public')

    def test_a_policy_that_applies_wins_over_one_that_is_not_understood(self):
        conditional = public_policy('c', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b1'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        result = evaluate([conditional, public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS)])
        self.assertEqual(result['public_access_iam'], 'public')
        self.assertEqual([item['id'] for item in result['public_access_not_evaluated']], ['c'])

    def test_policies_that_are_not_active_access_policies_are_left_out(self):
        inactive = public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS)
        inactive['state'] = 'deleted'
        authorization = public_policy('q', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS)
        authorization['type'] = 'authorization'
        self.assertEqual(evaluate([inactive, authorization, 'x', {}])['public_access_iam'], 'not_public')

    def test_the_account_setting(self):
        raw = [public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS)]
        # Disabled: IBM deletes the policies, and none can be created
        self.assertEqual(evaluate([], enabled=False)['public_access_iam'], 'not_public')
        self.assertEqual(evaluate([], enabled=False, source_complete=False)['public_access_iam'], 'not_public')
        # Not read: the policies tell
        self.assertEqual(evaluate([], enabled=None)['public_access_iam'], 'not_public')
        self.assertEqual(evaluate(raw, enabled=None)['public_access_iam'], 'public')
        self.assertEqual(evaluate([], enabled=True)['public_access_iam'], 'not_public')

    def test_policies_that_may_be_incomplete_do_not_make_a_bucket_safe(self):
        raw = [public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b2'))]
        self.assertEqual(evaluate(raw, source_complete=False)['public_access_iam'], 'unknown')
        self.assertEqual(evaluate([], source_complete=False)['public_access_iam'], 'unknown')
        # What was found is still found
        raw = [public_policy('p', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('b1'))]
        self.assertEqual(evaluate(raw, source_complete=False)['public_access_iam'], 'public')

    def test_what_cannot_be_compared_is_not_evaluated(self):
        # The account or the resource group of the instance are not known
        raw = [public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS)]
        self.assertEqual(evaluate(raw, account_id=None)['public_access_iam'], 'unknown')
        raw = [public_policy('p', [SERVICE_ROLE + 'ObjectReader'], serviceName=COS, resourceGroupId='rg-1')]
        self.assertEqual(evaluate(raw, instance={'id': 'guid-1', 'resource_group_id': None})['public_access_iam'],
                         'unknown')


class TestBucketAccess(unittest.TestCase):

    @staticmethod
    def check(resource, roles=(SERVICE_ROLE + 'Reader',), **kwargs):
        raw = policy('p', {'iam_id': IDENTITY}, list(roles), {'accountId': ACCOUNT, **resource})
        raw.update(kwargs)
        return has_bucket_access([raw], COS, INSTANCE, ACCOUNT)

    def test_the_policies_that_cover_all_the_buckets_of_the_instance(self):
        for resource in ({'serviceName': COS}, {'serviceName': COS, 'serviceInstance': 'guid-1'},
                         {'serviceName': COS, 'resourceGroupId': 'rg-1'}, {'serviceType': 'service'},
                         {'resourceGroupId': 'rg-1'}, {}):
            with self.subTest(resource):
                self.assertTrue(self.check(resource))

    def test_the_roles_that_include_the_reader(self):
        for role in ('Reader', 'Writer', 'Manager'):
            self.assertTrue(self.check({'serviceName': COS}, [SERVICE_ROLE + role]), role)
        for role in (SERVICE_ROLE + 'ContentReader', SERVICE_ROLE + 'ObjectReader', ROLE + 'Viewer', ROLE + 'Administrator'):
            self.assertFalse(self.check({'serviceName': COS}, [role]), role)

    def test_the_policies_that_do_not_cover_them(self):
        for resource in ({'serviceName': COS, 'serviceInstance': 'guid-2'}, {'serviceName': COS, 'resourceGroupId': 'rg-2'},
                         {'serviceName': 'kms'}, {'serviceType': 'platform_service'},
                         # Some of the buckets
                         bucket_scope('b1'), {'serviceName': COS, 'resourceType': 'bucket'},
                         {'serviceName': COS, 'region': 'us-south'}):
            with self.subTest(resource):
                self.assertFalse(self.check(resource))
        self.assertFalse(self.check({'serviceName': COS}, state='x', type='authorization'))
        self.assertFalse(self.check({'serviceName': COS}, rule={'key': 'k'}))
        self.assertFalse(self.check({'serviceName': COS}, pattern='time-based'))
        self.assertFalse(has_bucket_access([with_tags(policy('p', {}, [SERVICE_ROLE + 'Reader'], {'serviceName': COS}),
                                                      [('a', 'b')])], COS, INSTANCE, ACCOUNT))
        stringmatch = policy('p', {}, [SERVICE_ROLE + 'Reader'], {'serviceName': COS})
        stringmatch['resource']['attributes'][0]['operator'] = 'stringMatch'
        self.assertFalse(has_bucket_access([stringmatch, 'x'], COS, INSTANCE, ACCOUNT))
        self.assertFalse(has_bucket_access([], COS, INSTANCE, ACCOUNT))

    def test_another_account(self):
        raw = policy('p', {}, [SERVICE_ROLE + 'Reader'], {'accountId': 'other', 'serviceName': COS})
        self.assertFalse(has_bucket_access([raw], COS, INSTANCE, ACCOUNT))
        self.assertFalse(has_bucket_access([raw], COS, INSTANCE, None))


class FakeTokenManager:
    def __init__(self):
        self.token = TOKEN

    def get_token(self):
        return self.token


@unittest.skipUnless(ibm_boto3, 'ibm-cos-sdk requires Python 3.11 or later')
class TestCOSClient(unittest.TestCase):
    """
    The client of ibm-cos-sdk that the facade builds, with the network replaced: what it sends is captured.
    """

    def setUp(self):
        self.token_manager = FakeTokenManager()
        self.credentials = IBMCredentials(types.SimpleNamespace(token_manager=self.token_manager),
                                          account_id=ACCOUNT, iam_id=IDENTITY)
        self.facade = COSFacade(self.credentials)
        self.requests = []
        self.answers = []
        self.stubbed = set()

    def client(self, location='us-south'):
        from ibm_botocore.awsrequest import AWSResponse

        def before_send(request, **kwargs):
            self.requests.append(request)
            answer = self.answers.pop(0) if self.answers else {}
            response = AWSResponse(request.url, answer.get('status', 200), answer.get('headers', {}), None)
            response._content = answer.get('body', b'')
            return response

        client = self.facade._s3_client(location)
        if location not in self.stubbed:
            # Once: the client is kept by the facade, and a second handler would answer the same request again
            self.stubbed.add(location)
            client.meta.events.register('before-send.s3', before_send)
        return client

    @staticmethod
    def header(request, name):
        value = request.headers[name]
        return value.decode() if isinstance(value, bytes) else value

    def test_the_token_of_the_authenticator_is_sent_and_never_kept(self):
        client = self.client()
        client.head_bucket(Bucket='b1')
        self.assertEqual(self.header(self.requests[0], 'Authorization'), f'Bearer {TOKEN}')
        # The authenticator renews it: the client gets the new one, not the one it saw
        self.token_manager.token = 'renewed'
        client.head_bucket(Bucket='b1')
        self.assertEqual(self.header(self.requests[1], 'Authorization'), 'Bearer renewed')
        self.assertNotIn(TOKEN, json.dumps(ScoutResultEncoder.to_dict(IBMProvider(credentials=self.credentials))))

    def test_the_request_goes_to_the_endpoint_of_the_location_that_is_known(self):
        self.client().head_bucket(Bucket='b1')
        self.client('eu-de').head_bucket(Bucket='b2')
        self.assertEqual([request.url for request in self.requests],
                         ['https://s3.us-south.cloud-object-storage.appdomain.cloud/b1',
                          'https://s3.eu-de.cloud-object-storage.appdomain.cloud/b2'])

    def test_a_location_that_is_not_known_has_no_client(self):
        for location in ('evil.example.com', 'us-south.evil.com', '', 'US-SOUTH', '../x'):
            with self.subTest(location), self.assertRaises(ValueError):
                self.facade._s3_client(location)

    def test_the_list_of_the_buckets(self):
        self.answers.append({'body': b'<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                                     b'<Owner><ID>o</ID></Owner><IsTruncated>false</IsTruncated><Buckets><Bucket>'
                                     b'<Name>b1</Name><CreationDate>2016-08-18T14:21:36.593Z</CreationDate>'
                                     b'<LocationConstraint>us-south-standard</LocationConstraint></Bucket></Buckets>'
                                     b'</ListAllMyBucketsResult>'})
        crn = instance_crn('guid-1')
        buckets = self.client(LISTING_LOCATION).list_buckets_extended(IBMServiceInstanceId=crn)['Buckets']
        self.assertEqual([(bucket['Name'], bucket['LocationConstraint']) for bucket in buckets],
                         [('b1', 'us-south-standard')])
        request = self.requests[0]
        self.assertEqual(request.url, 'https://s3.us.cloud-object-storage.appdomain.cloud/?extended')
        self.assertEqual(self.header(request, 'ibm-service-instance-id'), crn)

    def test_the_sdk_reads_the_header_of_the_key_as_off_and_the_facade_does_not(self):
        # The SDK only knows 'true' (it reads 'True' as False): the API sent 'true' on a real account, and the
        # documentation of IBM Cloud writes 'True' in an example
        self.answers.append({'headers': {'ibm-sse-kp-enabled': 'True', 'ibm-sse-kp-customer-root-key-crn': KEY_CRN}})
        self.assertIs(self.client().head_bucket(Bucket='b1')['IBMSSEKPEnabled'], False)
        self.answers.append({'headers': {'ibm-sse-kp-enabled': 'True', 'ibm-sse-kp-customer-root-key-crn': KEY_CRN}})

        async def read():
            with mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly):
                return await self.facade.get_bucket_encryption('b1', 'us-south')

        self.assertEqual(asyncio.run(read()), {'customer_managed_key': True, 'key_crn': KEY_CRN})

    def read_public_access_block(self, location='us-south'):
        # The network is replaced before anything is sent (a location that is not known has no client)
        if location in LOCATIONS:
            self.client(location)

        async def read():
            with mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly):
                return await self.facade.get_public_access_block('b1', location)

        return asyncio.run(read())

    @staticmethod
    def block_body(block='true', ignore='true'):
        return (f'<PublicAccessBlockConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                f'<BlockPublicAcls>{block}</BlockPublicAcls><IgnorePublicAcls>{ignore}</IgnorePublicAcls>'
                f'</PublicAccessBlockConfiguration>').encode()

    def test_the_sdk_reads_a_public_access_block_that_is_on_as_off_and_the_facade_does_not(self):
        # The documentation of IBM Cloud writes 'True' in its example, and the SDK only knows 'true'
        self.answers.append({'body': self.block_body('True', 'True')})
        parsed = self.client().get_public_access_block(Bucket='b1')['PublicAccessBlockConfiguration']
        self.assertEqual(parsed, {'BlockPublicAcls': True, 'IgnorePublicAcls': True})
        # (the facade's client fixes the values as they were received: the SDK alone reads them as False)
        from ibm_botocore.parsers import RestXMLParser
        response = {'status_code': 200, 'headers': {}, 'body': self.block_body('True', 'True')}
        model = self.client().meta.service_model.operation_model('GetPublicAccessBlock')
        sdk_alone = RestXMLParser().parse(response, model.output_shape)['PublicAccessBlockConfiguration']
        self.assertEqual(sdk_alone, {'BlockPublicAcls': False, 'IgnorePublicAcls': False})

    def test_the_facade_reads_the_public_access_block_as_it_was_received(self):
        for block, ignore, expected in (('True', 'True', (True, True)), ('true', 'false', (True, False)),
                                        ('FALSE', 'TRUE', (False, True)), (' false ', 'False', (False, False))):
            with self.subTest((block, ignore)):
                self.answers.append({'body': self.block_body(block, ignore)})
                self.assertEqual(self.read_public_access_block(),
                                 {'configured': True, 'block_public_acls': expected[0], 'ignore_public_acls': expected[1]})
        self.assertEqual(self.facade.errors, {})
        self.assertEqual({request.url for request in self.requests},
                         {'https://s3.us-south.cloud-object-storage.appdomain.cloud/b1?publicAccessBlock'})
        self.assertEqual({request.method for request in self.requests}, {'GET'})

    def test_a_public_access_block_that_is_not_understood_is_unknown(self):
        for name, body in (('odd value', self.block_body('yes', 'true')), ('no value', self.block_body('', 'true')),
                           ('missing flag', b'<PublicAccessBlockConfiguration><BlockPublicAcls>true</BlockPublicAcls>'
                                            b'</PublicAccessBlockConfiguration>'),
                           ('repeated flag', b'<PublicAccessBlockConfiguration><BlockPublicAcls>true</BlockPublicAcls>'
                                             b'<IgnorePublicAcls>true</IgnorePublicAcls><IgnorePublicAcls>false'
                                             b'</IgnorePublicAcls></PublicAccessBlockConfiguration>'),
                           ('empty body', b''), ('not xml', b'true')):
            with self.subTest(name):
                self.facade.errors.clear()
                self.answers.append({'body': body})
                self.assertIsNone(self.read_public_access_block())
                self.assertEqual(self.facade.errors['bucket_public_access_block']['reason'], 'error')

    def test_a_bucket_without_a_public_access_block_ignores_no_acl(self):
        # The error of the S3 API. IBM Cloud does not document the answer: this is not confirmed
        self.answers.append({'status': 404, 'body': b'<Error><Code>NoSuchPublicAccessBlockConfiguration</Code></Error>'})
        self.assertEqual(self.read_public_access_block(),
                         {'configured': False, 'block_public_acls': False, 'ignore_public_acls': False})
        self.assertEqual(self.facade.errors, {})

    def test_the_other_errors_of_the_public_access_block_are_unknown(self):
        for status, code, reason in ((403, 'AccessDenied', 'access_denied'), (404, 'NoSuchBucket', 'error'),
                                     (500, 'InternalError', 'error')):
            with self.subTest(status):
                self.facade.errors.clear()
                self.answers.extend([{'status': status, 'body': f'<Error><Code>{code}</Code></Error>'.encode()}] * 8)
                self.assertIsNone(self.read_public_access_block())
                self.assertEqual(self.facade.errors['bucket_public_access_block']['reason'], reason)
                self.assertEqual(self.facade.errors['bucket_public_access_block']['http_status'], status)
                self.answers.clear()

    def test_the_error_of_a_public_access_block_is_left_as_the_sdk_made_it(self):
        from ibm_botocore.exceptions import ClientError
        self.answers.append({'status': 404, 'body': b'<Error><Code>NoSuchPublicAccessBlockConfiguration</Code></Error>'})
        with self.assertRaises(ClientError) as raised:
            self.client().get_public_access_block(Bucket='b1')
        self.assertNotIn('PublicAccessBlockConfiguration', raised.exception.response)
        self.assertEqual(raised.exception.response['Error']['Code'], 'NoSuchPublicAccessBlockConfiguration')

    def test_the_public_access_block_is_not_read_for_a_location_that_is_not_known(self):
        self.assertIsNone(self.read_public_access_block('evil.example.com'))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.facade.errors['bucket_public_access_block']['reason'], 'error')

    def test_the_sdk_gets_the_http_status_of_its_errors(self):
        # The network is replaced before the request (without this, it goes to the real endpoint)
        self.client()
        self.answers.append({'status': 403, 'body': b'<Error><Code>AccessDenied</Code></Error>'})

        async def read():
            with mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly):
                return await self.facade.get_bucket_encryption('b1', 'us-south')

        self.assertIsNone(asyncio.run(read()))
        self.assertEqual(self.facade.errors['bucket_encryption']['reason'], 'access_denied')
        self.assertEqual(self.facade.errors['bucket_encryption']['http_status'], 403)

    def test_the_timeouts_and_the_retries_are_set(self):
        config = self.client().meta.config
        self.assertEqual((config.connect_timeout, config.read_timeout), (60, 60))
        self.assertEqual(config.retries['total_max_attempts'], 4)
        self.assertEqual(config.signature_version, 'oauth')
        self.assertEqual(config.s3['addressing_style'], 'path')


class TestCOSFacade(AsyncCOSTestCase):

    def setUp(self):
        super().setUp()
        self.facade = COSFacade(self.credentials)
        self.crn = instance_crn('guid-1')

    def serve_buckets(self, pages):
        markers = []

        def list_buckets_extended(IBMServiceInstanceId, Marker=None):
            markers.append(Marker)
            page = pages[len(markers) - 1]
            if isinstance(page, Exception):
                raise page
            return page
        self.s3.list_buckets_extended = list_buckets_extended
        return markers

    async def test_the_instances_of_all_the_pages(self):
        self.data['instances'] = [[raw_instance('g1')], [raw_instance('g2')]]
        instances = await self.facade.get_instances()
        self.assertEqual([instance['guid'] for instance in instances], ['g1', 'g2'])
        self.assertEqual([kwargs for _, kwargs in self.controller.calls_of('list_resource_instances')],
                         [{'resource_id': COS_CATALOG_ID, 'limit': PAGE_SIZE, 'start': None},
                          {'resource_id': COS_CATALOG_ID, 'limit': PAGE_SIZE, 'start': '1'}])
        self.assertEqual(self.facade.errors, {})

    async def test_the_instances_of_a_page_that_failed(self):
        self.data['instances'] = [[raw_instance('g1')], denied()]
        instances = await self.facade.get_instances()
        self.assertEqual([instance['guid'] for instance in instances], ['g1'])
        self.assertEqual(self.facade.errors['instances'],
                         {'reason': 'access_denied', 'http_status': 403, 'failures': 1, 'partial': True})

    async def test_the_buckets_of_all_the_pages(self):
        buckets = await self.facade.get_buckets('guid-1', self.crn)
        self.assertEqual([bucket['Name'] for bucket in buckets],
                         ['open.bucket', 'firewalled-bucket', 'private-bucket', 'blind-bucket'])
        self.assertEqual(self.s3.calls, [('list_buckets_extended', self.crn, None),
                                         ('list_buckets_extended', self.crn, '1')])
        self.assertEqual(self.locations, [LISTING_LOCATION])
        self.assertEqual(self.facade.errors, {})

    async def test_the_marker_is_the_last_name_if_there_is_no_next_marker(self):
        markers = self.serve_buckets([{'Buckets': [raw_bucket('a'), raw_bucket('b')], 'IsTruncated': True},
                                      {'Buckets': [raw_bucket('c')], 'IsTruncated': False}])
        buckets = await self.facade.get_buckets('guid-1', self.crn)
        self.assertEqual([bucket['Name'] for bucket in buckets], ['a', 'b', 'c'])
        self.assertEqual(markers, [None, 'b'])

    async def test_a_list_that_is_not_truncated_is_one_page(self):
        markers = self.serve_buckets([{'Buckets': [raw_bucket('a')], 'NextMarker': 'x'}])
        self.assertEqual(len(await self.facade.get_buckets('guid-1', self.crn)), 1)
        self.assertEqual(markers, [None])
        self.assertEqual(self.facade.errors, {})

    async def test_a_list_that_is_truncated_without_a_marker_is_an_error_not_the_end(self):
        self.serve_buckets([{'Buckets': [], 'IsTruncated': True}])
        self.assertEqual(await self.facade.get_buckets('guid-1', self.crn), [])
        self.assertEqual(self.facade.errors['buckets_guid-1']['reason'], 'error')
        self.assertTrue(self.facade.errors['buckets_guid-1']['partial'])

    async def test_a_marker_that_does_not_advance_is_an_error(self):
        page = {'Buckets': [raw_bucket('a')], 'IsTruncated': True, 'NextMarker': 'x'}
        markers = self.serve_buckets([page, page, page])
        self.assertEqual(len(await self.facade.get_buckets('guid-1', self.crn)), 2)
        self.assertEqual(markers, [None, 'x'])
        self.assertEqual(self.facade.errors['buckets_guid-1']['reason'], 'error')

    async def test_the_buckets_of_a_page_that_failed(self):
        self.data['buckets']['guid-1'] = [[raw_bucket('a')], FakeBotoError(500)]
        buckets = await self.facade.get_buckets('guid-1', self.crn)
        self.assertEqual([bucket['Name'] for bucket in buckets], ['a'])
        self.assertEqual(self.facade.errors['buckets_guid-1'],
                         {'reason': 'error', 'http_status': 500, 'failures': 1, 'partial': True})

    async def test_the_buckets_of_an_instance_that_cannot_be_listed(self):
        self.data['buckets']['guid-1'] = FakeBotoError(403)
        self.assertEqual(await self.facade.get_buckets('guid-1', self.crn), [])
        self.assertEqual(self.facade.errors['buckets_guid-1'],
                         {'reason': 'access_denied', 'http_status': 403, 'failures': 1, 'partial': False})

    async def encryption(self, result):
        self.data['heads']['b1'] = result
        return await self.facade.get_bucket_encryption('b1', 'us-south')

    async def test_the_encryption_header_is_read_as_it_was_received(self):
        for spelling in ('True', 'true', 'TRUE'):
            with self.subTest(spelling):
                self.assertEqual(await self.encryption(head(True, spelling)),
                                 {'customer_managed_key': True, 'key_crn': KEY_CRN})
        self.assertEqual(self.facade.errors, {})
        self.assertEqual(await self.encryption({'ResponseMetadata': {'HTTPHeaders': {
            'IBM-SSE-KP-ENABLED': 'True', 'Ibm-Sse-Kp-Customer-Root-Key-Crn': KEY_CRN}}}),
            {'customer_managed_key': True, 'key_crn': KEY_CRN})

    async def test_a_reader_gets_no_id_of_the_key(self):
        # A bucket with a key of the customer, for a Reader: the key exists, its ID is not known (it is not "no key")
        self.assertEqual(await self.encryption(head(True, key_crn=None)), {'customer_managed_key': True, 'key_crn': None})
        # The old header was not returned by the API (confirmed on a real account): it is not the CRN of the key
        result = head(True, key_crn=None)
        result['ResponseMetadata']['HTTPHeaders']['ibm-sse-kp-crk-id'] = KEY_CRN
        self.assertEqual(await self.encryption(result), {'customer_managed_key': True, 'key_crn': None})

    async def test_a_bucket_without_a_key_of_the_customer(self):
        for spelling in ('False', 'false'):
            with self.subTest(spelling):
                self.assertEqual(await self.encryption(head(True, spelling)),
                                 {'customer_managed_key': False, 'key_crn': None})
        self.assertEqual(await self.encryption(head()), {'customer_managed_key': False, 'key_crn': None})
        self.assertEqual(self.facade.errors, {})

    async def test_a_value_that_is_not_understood_is_not_a_bucket_without_a_key(self):
        self.assertIsNone(await self.encryption(head(True, 'yes')))
        self.assertEqual(self.facade.errors['bucket_encryption']['reason'], 'error')

    async def test_a_bucket_that_cannot_be_read_has_no_encryption_answer(self):
        self.assertIsNone(await self.encryption(FakeBotoError(403)))
        self.assertEqual(self.facade.errors['bucket_encryption'],
                         {'reason': 'access_denied', 'http_status': 403, 'failures': 1, 'partial': False})

    async def public_access_block(self, result):
        self.data['public_access_blocks']['b1'] = result
        return await self.facade.get_public_access_block('b1', 'us-south')

    async def test_the_public_access_block(self):
        for block, ignore in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest((block, ignore)):
                self.assertEqual(await self.public_access_block(access_block(block, ignore)),
                                 {'configured': True, 'block_public_acls': block, 'ignore_public_acls': ignore})
        self.assertEqual(self.facade.errors, {})

    async def test_a_bucket_without_a_public_access_block_does_not_ignore_acls(self):
        result = await self.public_access_block(FakeBotoError(404, 'NoSuchPublicAccessBlockConfiguration'))
        self.assertEqual(result, {'configured': False, 'block_public_acls': False, 'ignore_public_acls': False})
        self.assertEqual(self.facade.errors, {})

    async def test_a_public_access_block_that_cannot_be_read_is_unknown(self):
        self.assertIsNone(await self.public_access_block(FakeBotoError(403, 'AccessDenied')))
        self.assertEqual(self.facade.errors['bucket_public_access_block'],
                         {'reason': 'access_denied', 'http_status': 403, 'failures': 1, 'partial': False})
        # The code is only the one of a bucket without a block: with another status or code it is an error
        self.assertIsNone(await self.public_access_block(FakeBotoError(404, 'NoSuchBucket')))
        self.assertEqual(self.facade.errors['bucket_public_access_block']['failures'], 2)
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_a_public_access_block_that_is_not_understood_is_unknown(self):
        for result in ({}, {'PublicAccessBlockConfiguration': None}, {'PublicAccessBlockConfiguration': {}},
                       {'PublicAccessBlockConfiguration': {'BlockPublicAcls': True}},
                       {'PublicAccessBlockConfiguration': {'BlockPublicAcls': 'true', 'IgnorePublicAcls': True}},
                       {'PublicAccessBlockConfiguration': {'BlockPublicAcls': None, 'IgnorePublicAcls': None}}):
            with self.subTest(result):
                self.assertIsNone(await self.public_access_block(result))
        self.assertEqual(self.facade.errors['bucket_public_access_block']['reason'], 'error')

    async def test_the_configuration_is_asked_with_the_name_encoded(self):
        self.data['configurations']['a b/c?d'] = configuration('a b/c?d')
        result = await self.facade.get_bucket_configuration('a b/c?d')
        self.assertEqual(result['name'], 'a b/c?d')
        [request] = self.configuration.calls
        self.assertEqual(request['method'], 'GET')
        self.assertEqual(request['url'], '/b/a%20b%2Fc%3Fd')
        self.assertEqual(request['headers'], {'Accept': 'application/json'})

    async def test_a_configuration_that_cannot_be_read(self):
        self.data['configurations']['b1'] = denied()
        self.assertIsNone(await self.facade.get_bucket_configuration('b1'))
        self.assertEqual(self.facade.errors['bucket_configuration']['reason'], 'access_denied')
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_an_answer_that_is_not_a_configuration_is_an_error(self):
        self.data['configurations']['b1'] = {'unexpected': True}
        self.assertIsNone(await self.facade.get_bucket_configuration('b1'))
        self.assertEqual(self.facade.errors['bucket_configuration']['reason'], 'error')

    async def test_the_public_access_group(self):
        asked = []
        self.public_overrides[('policies', 'list_v2_policies')] = lambda account_id, **kwargs: (
            asked.append((account_id, kwargs['access_group_id'])) or {'policies': self.data['public_policies']})
        result = await self.facade.get_public_access()
        self.assertEqual(result['enabled'], True)
        self.assertEqual([item['id'] for item in result['policies']], ['public-1', 'public-2', 'public-3'])
        self.assertTrue(result['complete'])
        self.assertEqual(asked, [(ACCOUNT, PUBLIC_ACCESS_GROUP_ID)])
        self.assertEqual(self.facade.errors, {})

    async def test_if_public_access_is_disabled_the_policies_are_not_asked(self):
        self.public_enabled = False
        asked = []
        self.public_overrides[('policies', 'list_v2_policies')] = lambda *args, **kwargs: asked.append(1) or {
            'policies': self.data['public_policies']}
        result = await self.facade.get_public_access()
        self.assertEqual(result, {'enabled': False, 'policies': [], 'complete': True})
        self.assertEqual(asked, [])

    async def test_a_setting_that_cannot_be_read_is_not_disabled(self):
        self.public_overrides[('access_groups', 'get_account_settings')] = denied
        result = await self.facade.get_public_access()
        self.assertIsNone(result['enabled'])
        self.assertEqual(len(result['policies']), 3)
        self.assertTrue(result['complete'])
        self.assertEqual(self.facade.errors['public_access_settings']['reason'], 'access_denied')

    async def test_a_setting_that_is_not_a_boolean_is_not_read(self):
        self.public_enabled = 'yes'
        self.assertIsNone((await self.facade.get_public_access())['enabled'])

    async def test_policies_that_cannot_be_read_are_not_complete(self):
        self.public_overrides[('policies', 'list_v2_policies')] = denied
        result = await self.facade.get_public_access()
        self.assertEqual((result['enabled'], result['policies'], result['complete']), (True, [], False))
        self.assertEqual(self.facade.errors['public_access_policies']['reason'], 'access_denied')

    async def test_without_the_account_public_access_is_not_read(self):
        facade = COSFacade(IBMCredentials(FakeAuthenticator(SECRET), iam_id=IDENTITY))
        self.assertEqual(await facade.get_public_access(), {'enabled': None, 'policies': [], 'complete': False})
        self.assertEqual(facade.errors['account']['reason'], 'error')


class TestCOSResources(AsyncCOSTestCase):

    async def test_the_instances(self):
        cos = await self.fetch_cos()
        self.assertEqual(sorted(cos['instances']), ['guid-1', 'guid-2'])
        self.assertEqual(cos['instances_count'], 2)
        instance = cos['instances']['guid-1']
        for key, value in {'name': 'cos-1', 'crn': instance_crn('guid-1'), 'region_id': 'global',
                           'resource_group_id': 'rg-1', 'state': 'active', 'buckets_count': 4,
                           'bucket_listing': 'read', 'bucket_access': 'ok'}.items():
            self.assertEqual(instance[key], value, key)
        self.assertEqual(cos['instances']['guid-2']['buckets_count'], 0)
        # The parameters of an instance may have credentials
        for resource in cos['instances'].values():
            self.assertNotIn('parameters', resource)

    async def test_the_ids_of_the_buckets_have_no_dots(self):
        cos = await self.fetch_cos()
        self.assertEqual(cos['buckets_count'], 4)
        for bucket_id, bucket in cos['buckets'].items():
            self.assertNotIn('.', bucket_id)
            self.assertEqual(bucket['id'], bucket_id)
            self.assertEqual(bucket_id, get_non_provider_id(bucket['name']))
        self.assertEqual(bucket_of(cos, 'open.bucket')['name'], 'open.bucket')

    async def test_the_public_buckets(self):
        cos = await self.fetch_cos()
        opened = bucket_of(cos, 'open.bucket')
        self.assertEqual((opened['public_access_iam'], opened['is_public'], opened['public_restricted_by_firewall'],
                          opened['public_write']), ('public', True, False, False))
        self.assertEqual([item['id'] for item in opened['public_access_policies']], ['public-1'])
        # Public, but nobody can reach it: the firewall denies the requests whatever the policies say
        firewalled = bucket_of(cos, 'firewalled-bucket')
        self.assertEqual((firewalled['public_access_iam'], firewalled['is_public'],
                          firewalled['public_restricted_by_firewall']), ('public', False, True))
        private = bucket_of(cos, 'private-bucket')
        self.assertEqual((private['public_access_iam'], private['is_public'], private['public_restricted_by_firewall']),
                         ('not_public', False, False))
        # The policy of the Writer role is for a bucket that is not in the account
        self.assertEqual(cos['access_errors'].get('cos_access'), None)

    async def test_the_settings_of_the_buckets(self):
        cos = await self.fetch_cos()
        opened = bucket_of(cos, 'open.bucket')
        self.assertEqual((opened['location'], opened['storage_class'], opened['instance_id'], opened['instance_name']),
                         ('us-south', 'standard', 'guid-1', 'cos-1'))
        self.assertEqual((opened['customer_managed_key'], opened['encryption_key_crn'], opened['firewall_state'],
                          opened['data_events_tracked']), (False, None, 'none', True))
        firewalled = bucket_of(cos, 'firewalled-bucket')
        self.assertEqual((firewalled['location'], firewalled['storage_class']), ('eu-de', 'smart'))
        self.assertEqual((firewalled['customer_managed_key'], firewalled['encryption_key_crn'],
                          firewalled['firewall_state'], firewalled['firewall_allowed_ips'],
                          firewalled['data_events_tracked']), (True, KEY_CRN, 'restricted', ['192.0.2.0/24'], False))
        private = bucket_of(cos, 'private-bucket')
        self.assertEqual((private['location'], private['storage_class'], private['customer_managed_key']),
                         ('us-east', 'vault', True))

    async def test_a_bucket_that_cannot_be_read_is_unknown_not_safe(self):
        cos = await self.fetch_cos()
        blind = bucket_of(cos, 'blind-bucket')
        self.assertEqual(blind['location'], 'us')
        self.assertIsNone(blind['customer_managed_key'])
        self.assertIsNone(blind['encryption_key_crn'])
        self.assertIsNone(blind['data_events_tracked'])
        self.assertFalse(blind['configuration_read'])
        self.assertEqual(blind['firewall_state'], 'unknown')
        self.assertIsNone(blind['ignore_public_acls'])
        self.assertIsNone(blind['block_public_acls'])
        self.assertIsNone(blind['public_access_block_configured'])
        self.assertFalse(blind['public_access_block_read'])
        for key in ('bucket_encryption', 'bucket_configuration', 'bucket_public_access_block'):
            self.assertEqual(cos['access_errors'][key]['reason'], 'access_denied', key)
            self.assertEqual(cos['access_errors'][key]['http_status'], 403, key)
            self.assertEqual(cos['access_errors'][key]['failures'], 1, key)
        self.assertEqual(sorted(cos['access_errors']),
                         ['bucket_configuration', 'bucket_encryption', 'bucket_public_access_block'])
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_the_public_access_block_of_the_buckets(self):
        cos = await self.fetch_cos()
        fields = ('public_access_block_read', 'public_access_block_configured', 'block_public_acls', 'ignore_public_acls')
        # No block: nothing is ignored
        self.assertEqual(tuple(bucket_of(cos, 'open.bucket')[field] for field in fields), (True, False, False, False))
        self.assertEqual(tuple(bucket_of(cos, 'firewalled-bucket')[field] for field in fields), (True, True, True, True))
        # BlockPublicAcls only stops the new ACLs: the ones that exist are not ignored
        self.assertEqual(tuple(bucket_of(cos, 'private-bucket')[field] for field in fields), (True, True, True, False))
        self.assertEqual(tuple(bucket_of(cos, 'blind-bucket')[field] for field in fields), (False, None, None, None))

    async def test_a_bucket_with_a_public_access_block_that_is_not_understood_is_unknown(self):
        self.data['public_access_blocks']['open.bucket'] = {'PublicAccessBlockConfiguration': {'BlockPublicAcls': True}}
        cos = await self.fetch_cos()
        self.assertIsNone(bucket_of(cos, 'open.bucket')['ignore_public_acls'])
        self.assertEqual(cos['access_errors']['bucket_public_access_block']['reason'], 'error')
        self.assertEqual(cos['access_errors']['bucket_public_access_block']['failures'], 2)

    async def test_the_public_access_block_does_not_change_the_public_access_through_iam(self):
        cos = await self.fetch_cos()
        for name, expected in (('open.bucket', 'public'), ('firewalled-bucket', 'public'), ('private-bucket', 'not_public')):
            self.assertEqual(bucket_of(cos, name)['public_access_iam'], expected)
        self.assertTrue(bucket_of(cos, 'open.bucket')['is_public'])

    async def test_a_public_bucket_with_a_firewall_that_is_not_known_is_public(self):
        self.data['configurations']['open.bucket'] = FakeApiException(500)
        cos = await self.fetch_cos()
        opened = bucket_of(cos, 'open.bucket')
        self.assertEqual((opened['firewall_state'], opened['is_public'], opened['public_restricted_by_firewall']),
                         ('unknown', True, False))

    async def test_a_firewall_that_allows_every_address_does_not_restrict_a_public_bucket(self):
        for allowed_ip in (['0.0.0.0/0'], ['::/0'], ['0.0.0.0/1', '128.0.0.0/1']):
            with self.subTest(allowed_ip):
                self.data['configurations']['open.bucket'] = configuration('open.bucket', allowed_ip=allowed_ip,
                                                                           denied_ip=['198.51.100.0/24'])
                cos = await self.fetch_cos()
                opened = bucket_of(cos, 'open.bucket')
                self.assertEqual((opened['firewall_state'], opened['firewall_allowed_ips_cover_all'], opened['is_public'],
                                  opened['public_restricted_by_firewall']), ('none', True, True, False))
                self.assertEqual(opened['firewall_denied_ips'], ['198.51.100.0/24'])

    async def test_a_firewall_that_allows_some_addresses_restricts_a_public_bucket(self):
        self.data['configurations']['open.bucket'] = configuration('open.bucket', allowed_ip=['0.0.0.0/1'])
        cos = await self.fetch_cos()
        opened = bucket_of(cos, 'open.bucket')
        self.assertEqual((opened['firewall_state'], opened['firewall_allowed_ips_cover_all'], opened['is_public'],
                          opened['public_restricted_by_firewall']), ('restricted', False, False, True))

    async def test_a_bucket_with_a_location_that_is_not_known_is_not_read(self):
        self.data['buckets']['guid-1'][1].append(raw_bucket('weird', 'mars-standard'))
        self.data['heads']['weird'] = head()
        self.data['configurations']['weird'] = configuration('weird')
        cos = await self.fetch_cos()
        weird = bucket_of(cos, 'weird')
        self.assertIsNone(weird['location'])
        self.assertIsNone(weird['customer_managed_key'])
        self.assertFalse(weird['configuration_read'])
        self.assertNotIn(('head_bucket', 'weird'), self.s3.calls)
        self.assertNotIn('/b/weird', [request['url'] for request in self.configuration.calls])
        self.assertEqual(cos['access_errors']['bucket_locations']['reason'], 'error')

    async def test_only_the_settings_are_read_and_only_from_known_hosts(self):
        await self.fetch_cos()
        self.assertEqual({call[0] for call in self.s3.calls},
                         {'list_buckets_extended', 'head_bucket', 'get_public_access_block'})
        self.assertFalse(any(hasattr(self.s3, name) for name in ('list_objects', 'list_objects_v2', 'get_object',
                                                                 'get_bucket_acl', 'get_object_acl')))
        self.assertTrue(set(self.locations) <= set(LOCATIONS))
        self.assertEqual({location for location in self.locations}, {LISTING_LOCATION, 'us-south', 'eu-de', 'us-east'})
        for request in self.configuration.calls:
            self.assertRegex(request['url'], r'^/b/[A-Za-z0-9._%-]+$')

    async def test_a_policy_that_is_not_understood_is_not_evaluated_not_safe(self):
        conditional = public_policy('public-4', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('private-bucket'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        self.data['public_policies'].append(conditional)
        cos = await self.fetch_cos()
        private = bucket_of(cos, 'private-bucket')
        self.assertEqual(private['public_access_iam'], 'unknown')
        self.assertFalse(private['is_public'])
        self.assertEqual([item['id'] for item in private['public_access_not_evaluated']], ['public-4'])
        self.assertEqual(bucket_of(cos, 'open.bucket')['public_access_iam'], 'public')

    async def test_the_policies_of_every_scope_apply(self):
        self.data['public_policies'] = [public_policy('account', [ROLE + 'Administrator'])]
        cos = await self.fetch_cos()
        self.assertEqual({bucket['public_access_iam'] for bucket in cos['buckets'].values()}, {'public'})

    async def test_public_access_that_is_disabled_makes_the_buckets_not_public(self):
        self.public_enabled = False
        cos = await self.fetch_cos()
        self.assertEqual({bucket['public_access_iam'] for bucket in cos['buckets'].values()}, {'not_public'})

    async def test_policies_that_cannot_be_read(self):
        self.public_overrides[('policies', 'list_v2_policies')] = denied
        cos = await self.fetch_cos()
        # Nothing was read: a bucket is not "not public"
        self.assertEqual({bucket['public_access_iam'] for bucket in cos['buckets'].values()}, {'unknown'})
        self.assertEqual(cos['access_errors']['public_access_policies']['reason'], 'access_denied')

    async def test_a_setting_that_cannot_be_read(self):
        self.public_overrides[('access_groups', 'get_account_settings')] = denied
        cos = await self.fetch_cos()
        self.assertEqual(bucket_of(cos, 'open.bucket')['public_access_iam'], 'public')
        self.assertEqual(bucket_of(cos, 'private-bucket')['public_access_iam'], 'not_public')
        self.assertEqual(cos['access_errors']['public_access_settings']['reason'], 'access_denied')

    async def test_the_identity_policies_cannot_be_read(self):
        self.policies = None
        cos = await self.fetch_cos()
        self.assertEqual(sorted(cos['access_errors']),
                         ['bucket_configuration', 'bucket_encryption', 'bucket_public_access_block', 'cos_access_unknown'])
        self.assertEqual(cos['access_errors']['cos_access_unknown']['reason'], 'possibly_incomplete')
        self.assertEqual({instance['bucket_access'] for instance in cos['instances'].values()}, {'unknown'})
        # The policies may be incomplete: a bucket without a policy is not "not public"
        self.assertEqual(bucket_of(cos, 'private-bucket')['public_access_iam'], 'unknown')
        self.assertEqual(bucket_of(cos, 'open.bucket')['public_access_iam'], 'public')

    async def test_the_identity_cannot_view_all_of_object_storage(self):
        self.policies = ACCESS[1:]
        cos = await self.fetch_cos()
        self.assertEqual(cos['access_errors']['cos_access']['reason'], 'possibly_incomplete')
        self.assertEqual(bucket_of(cos, 'private-bucket')['public_access_iam'], 'unknown')

    async def test_the_identity_cannot_read_all_the_buckets(self):
        self.policies = ACCESS[:1]
        cos = await self.fetch_cos()
        self.assertEqual({instance['bucket_access'] for instance in cos['instances'].values()}, {'possibly_incomplete'})
        error = cos['access_errors']['cos_bucket_access']
        self.assertEqual(error['reason'], 'possibly_incomplete')
        self.assertIn('cos-1, cos-2', error['missing'])
        self.assertNotIn('cos_access', cos['access_errors'])
        # The policies of the Public Access group were all viewed
        self.assertEqual(bucket_of(cos, 'private-bucket')['public_access_iam'], 'not_public')

    async def test_no_instances_without_the_access_is_not_a_clean_account(self):
        self.data['instances'] = [[]]
        self.policies = []
        cos = await self.fetch_cos()
        self.assertEqual((cos['instances_count'], cos['buckets_count']), (0, 0))
        self.assertEqual(sorted(cos['access_errors']), ['cos_access'])

    async def test_the_instances_cannot_be_listed(self):
        self.controller.handlers['list_resource_instances'] = denied
        cos = await self.fetch_cos()
        self.assertEqual((cos['instances_count'], cos['buckets_count']), (0, 0))
        self.assertEqual(sorted(cos['access_errors']), ['instances'])
        self.assertEqual(cos['access_errors']['instances']['reason'], 'access_denied')

    async def test_the_instances_of_one_listing_that_failed_have_no_buckets(self):
        self.data['buckets']['guid-1'] = FakeBotoError(403)
        cos = await self.fetch_cos()
        self.assertEqual(cos['instances']['guid-1']['bucket_listing'], 'failed')
        self.assertEqual(cos['instances']['guid-2']['bucket_listing'], 'read')
        self.assertEqual(cos['access_errors']['buckets_guid-1']['reason'], 'access_denied')
        self.assertEqual(cos['access_errors']['buckets_guid-1']['name'], 'Buckets of cos-1')

    async def test_the_account_is_not_known(self):
        credentials = IBMCredentials(FakeAuthenticator(SECRET), iam_id=IDENTITY)
        cos = await self.fetch_cos(credentials=credentials)
        self.assertEqual(cos['access_errors']['account']['reason'], 'error')
        self.assertIn('cos_access_unknown', cos['access_errors'])
        self.assertEqual({bucket['public_access_iam'] for bucket in cos['buckets'].values()}, {'unknown'})

    async def test_no_secret_is_in_the_report(self):
        provider = await self.fetch_provider()
        text = json.dumps(ScoutResultEncoder.to_dict(provider))
        for secret in (SECRET, HMAC_SECRET, TOKEN, 'secret_access_key', 'access_key_id'):
            self.assertNotIn(secret, text)
        self.assertNotIn(SECRET, str(ERRORS_LIST))
        self.assertNotIn(HMAC_SECRET, str(ERRORS_LIST))


class TestReaderAndManager(AsyncCOSTestCase):
    """
    What the APIs answer to an identity with the Reader role, and to one with the Manager role (confirmed on a real
    account): the Reader does not get the firewall, the ID of the key, nor the public access block, and the API leaves out
    what was never configured, for both. A bucket firewall that blocks the address of Scout answers 403.
    """

    def use_world(self, manager):
        names = ['tracked-bucket', 'plain-bucket', 'closed-bucket']
        self.policies = MANAGER_ACCESS if manager else ACCESS
        self.data['buckets'] = {'guid-1': [[raw_bucket(name) for name in names]], 'guid-2': [[]]}
        self.data['public_policies'] = []
        if manager:
            self.data['heads'] = {'tracked-bucket': head(True), 'plain-bucket': head(),
                                  'closed-bucket': FakeBotoError(403)}
            self.data['configurations'] = {
                # The firewall only has the list that was set
                'tracked-bucket': configuration('tracked-bucket', firewall=False, data_events=True),
                'plain-bucket': configuration('plain-bucket', firewall=False, data_events=None),
                'closed-bucket': configuration('closed-bucket', allowed_ip=['192.0.2.0/24'], data_events=True)}
            self.data['configurations']['tracked-bucket']['firewall'] = {'allowed_ip': ['0.0.0.0/0']}
            self.data['public_access_blocks'] = {
                'tracked-bucket': FakeBotoError(404, 'NoSuchPublicAccessBlockConfiguration'),
                'plain-bucket': FakeBotoError(404, 'NoSuchPublicAccessBlockConfiguration'),
                'closed-bucket': FakeBotoError(403, 'AccessDenied')}
        else:
            # The ID of the key, the firewall and the public access block are for the Manager role
            self.data['heads'] = {'tracked-bucket': head(True, key_crn=None), 'plain-bucket': head(),
                                  'closed-bucket': FakeBotoError(403)}
            self.data['configurations'] = {
                'tracked-bucket': configuration('tracked-bucket', firewall=False, data_events=True),
                'plain-bucket': configuration('plain-bucket', firewall=False, data_events=None),
                'closed-bucket': FakeApiException(403, 'forbidden')}
            self.data['public_access_blocks'] = {name: FakeBotoError(403, 'AccessDenied') for name in names}

    async def test_a_reader(self):
        self.use_world(manager=False)
        provider = await self.fetch_provider()
        cos = provider.services['cos']
        tracked, plain, closed = (bucket_of(cos, name) for name in ('tracked-bucket', 'plain-bucket', 'closed-bucket'))
        # There is a key of the customer, and its ID is not known: it is not "no key"
        self.assertEqual((tracked['customer_managed_key'], tracked['encryption_key_crn']), (True, None))
        self.assertEqual((plain['customer_managed_key'], plain['encryption_key_crn']), (False, None))
        # Without the firewall in the answer, it is not "none": the Manager role is needed
        for bucket in (tracked, plain):
            self.assertEqual((bucket['configuration_read'], bucket['firewall_state'], bucket['firewall_needs_manager']),
                             (True, 'unknown', True))
        # The Reader does receive the activity tracking when it is set, and its absence is "not tracked"
        self.assertEqual((tracked['data_events_tracked'], plain['data_events_tracked']), (True, False))
        for bucket in (tracked, plain, closed):
            self.assertEqual((bucket['public_access_block_read'], bucket['ignore_public_acls']), (False, None))
        self.assertEqual((closed['customer_managed_key'], closed['configuration_read'], closed['data_events_tracked'],
                          closed['firewall_state'], closed['firewall_needs_manager']), (None, False, None, 'unknown', False))
        self.assertEqual({instance['manager_access'] for instance in cos['instances'].values()}, {'possibly_incomplete'})
        errors = cos['access_errors']
        self.assertEqual(sorted(errors), ['bucket_configuration', 'bucket_encryption', 'bucket_public_access_block',
                                          'cos_manager_access'])
        self.assertEqual(errors['cos_manager_access']['reason'], 'possibly_incomplete')
        self.assertIn('Manager', errors['cos_manager_access']['required_access'])
        self.assertIn('cos-1', errors['cos_manager_access']['missing'])
        self.assertNotIn('cos-2', errors['cos_manager_access']['missing'])
        self.assertIn('unknown', errors['cos_manager_access']['missing'])

    async def test_a_manager(self):
        self.use_world(manager=True)
        provider = await self.fetch_provider()
        cos = provider.services['cos']
        tracked, plain, closed = (bucket_of(cos, name) for name in ('tracked-bucket', 'plain-bucket', 'closed-bucket'))
        self.assertEqual((tracked['customer_managed_key'], tracked['encryption_key_crn']), (True, KEY_CRN))
        # A firewall that only has an address list that covers all of IPv4 restricts nothing
        self.assertEqual((tracked['firewall_state'], tracked['firewall_allowed_ips_cover_all']), ('none', True))
        # No firewall in the answer to a Manager: the bucket has none
        self.assertEqual((plain['firewall_state'], plain['firewall_needs_manager']), ('none', False))
        self.assertEqual((closed['firewall_state'], closed['firewall_allowed_ips']), ('restricted', ['192.0.2.0/24']))
        # No activity tracking in the answer, also to a Manager: it was never configured
        self.assertEqual((tracked['data_events_tracked'], plain['data_events_tracked']), (True, False))
        # The Manager reads the public access block: a bucket that has none ignores no ACL
        for bucket in (tracked, plain):
            self.assertEqual((bucket['public_access_block_read'], bucket['public_access_block_configured'],
                              bucket['ignore_public_acls']), (True, False, False))
        # The firewall of the bucket blocks Scout: HEAD and the public access block are denied, the configuration is not
        self.assertEqual((closed['customer_managed_key'], closed['configuration_read'], closed['ignore_public_acls']),
                         (None, True, None))
        self.assertEqual({instance['manager_access'] for instance in cos['instances'].values()}, {'ok'})
        self.assertEqual(sorted(cos['access_errors']), ['bucket_encryption', 'bucket_public_access_block'])

    async def test_the_findings_for_a_reader_and_for_a_manager(self):
        self.use_world(manager=False)
        provider = await self.fetch_provider()
        findings = self.analyze(provider)
        self.assertEqual(findings['cos-bucket-no-data-event-tracking'], ['plain-bucket'])
        # What could not be read is not reported as a bucket that does not ignore the ACLs
        self.assertEqual(findings['cos-bucket-public-acls-not-ignored'], [])
        self.assertIn('Firewall of the buckets', findings['cos-incomplete-data'])
        self.assertIn('Public access block of the buckets', findings['cos-incomplete-data'])
        self.use_world(manager=True)
        provider = await self.fetch_provider()
        findings = self.analyze(provider)
        self.assertEqual(findings['cos-bucket-no-data-event-tracking'], ['plain-bucket'])
        self.assertEqual(findings['cos-bucket-public-acls-not-ignored'], ['plain-bucket', 'tracked-bucket'])
        self.assertNotIn('Firewall of the buckets', findings['cos-incomplete-data'])

    async def test_a_denial_can_come_from_the_role_a_firewall_or_a_restriction(self):
        self.use_world(manager=False)
        cos = await self.fetch_cos()
        for key in ('bucket_encryption', 'bucket_configuration', 'bucket_public_access_block'):
            with self.subTest(key):
                required_access = cos['access_errors'][key]['required_access']
                for text in ('missing role', 'firewall of the bucket', 'context-based restriction'):
                    self.assertIn(text, required_access)
        # The role that each one needs
        errors = cos['access_errors']
        self.assertIn('Manager service role', errors['bucket_public_access_block']['required_access'])
        self.assertIn('Reader service role', errors['bucket_configuration']['required_access'])
        self.assertIn('only returned to the Manager', errors['bucket_configuration']['required_access'])
        self.assertIn('only returned to the Manager', errors['bucket_encryption']['required_access'])
        self.assertNotIn('resource-configuration.read', json.dumps(errors))
        self.assertNotIn('not confirmed', json.dumps(errors).lower())
        self.assertNotIn('not documented', json.dumps(errors).lower())

    async def test_the_manager_role_must_be_on_all_the_buckets_of_the_instance(self):
        self.use_world(manager=True)
        # A policy on one bucket does not tell that the API shows the firewall of the others
        limited = policy('access-manage-one', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Manager'],
                         {'accountId': ACCOUNT, 'serviceName': COS, 'resourceType': 'bucket', 'resource': 'plain-bucket'})
        self.policies = ACCESS + [limited]
        cos = await self.fetch_cos()
        self.assertEqual({instance['manager_access'] for instance in cos['instances'].values()}, {'possibly_incomplete'})
        self.assertEqual(bucket_of(cos, 'plain-bucket')['firewall_state'], 'unknown')
        # The identity policies are not known: the same
        self.policies = None
        cos = await self.fetch_cos()
        self.assertEqual({instance['manager_access'] for instance in cos['instances'].values()}, {'unknown'})
        self.assertEqual(bucket_of(cos, 'plain-bucket')['firewall_state'], 'unknown')
        self.assertIn('cos_manager_access', cos['access_errors'])

    async def test_the_writer_role_is_not_the_manager_role(self):
        self.use_world(manager=True)
        # The Writer role can read the buckets, and does not get the firewall
        writer = policy('access-write', {'iam_id': IDENTITY}, [SERVICE_ROLE + 'Writer'],
                        {'accountId': ACCOUNT, 'serviceName': COS})
        self.policies = ACCESS + [writer]
        cos = await self.fetch_cos()
        self.assertEqual({instance['bucket_access'] for instance in cos['instances'].values()}, {'ok'})
        self.assertEqual({instance['manager_access'] for instance in cos['instances'].values()}, {'possibly_incomplete'})
        self.assertEqual(bucket_of(cos, 'plain-bucket')['firewall_state'], 'unknown')


class TestCOSFindings(AsyncCOSTestCase):

    async def findings(self):
        provider = await self.fetch_provider()
        return provider, self.analyze(provider)

    async def test_the_findings(self):
        provider, findings = await self.findings()
        self.assertEqual(findings, {
            'cos-bucket-public-access': ['open.bucket'],
            'cos-bucket-public-access-restricted-by-firewall': ['firewalled-bucket'],
            'cos-bucket-public-access-not-evaluated': [],
            'cos-bucket-public-acls-not-ignored': ['open.bucket', 'private-bucket'],
            'cos-bucket-no-customer-managed-key': ['open.bucket'],
            'cos-bucket-no-data-event-tracking': ['firewalled-bucket'],
            'cos-incomplete-data': ['Encryption of the buckets', 'Firewall, activity tracking and metrics of the buckets',
                                    'Public access block of the buckets'],
        })
        cos = provider.services['cos']
        self.assertEqual(cos['findings']['cos-bucket-public-access']['level'], 'danger')
        for name, finding in cos['findings'].items():
            if name != 'cos-bucket-public-access':
                self.assertEqual(finding['level'], 'warning', name)
        self.assertEqual(cos['findings']['cos-bucket-public-access']['items'],
                         [f'cos.buckets.{get_non_provider_id("open.bucket")}.is_public'])

    async def test_a_bucket_that_cannot_be_read_does_not_pass(self):
        _, findings = await self.findings()
        # It is not flagged as a bucket without a key, but its data is reported as missing
        self.assertNotIn('blind-bucket', findings['cos-bucket-no-customer-managed-key'])
        self.assertNotIn('blind-bucket', findings['cos-bucket-no-data-event-tracking'])
        # A public access block that could not be read is unknown: it is not "not ignoring the ACLs", nor "ignoring" them
        self.assertNotIn('blind-bucket', findings['cos-bucket-public-acls-not-ignored'])
        self.assertIn('Public access block of the buckets', findings['cos-incomplete-data'])
        self.assertTrue(findings['cos-incomplete-data'])

    async def test_the_buckets_that_cannot_be_evaluated(self):
        conditional = public_policy('public-4', [SERVICE_ROLE + 'ObjectReader'], **bucket_scope('private-bucket'))
        conditional['rule'] = {'key': 'name', 'operator': 'stringEquals', 'value': 'x'}
        self.data['public_policies'].append(conditional)
        _, findings = await self.findings()
        self.assertEqual(findings['cos-bucket-public-access-not-evaluated'], ['private-bucket'])

    async def test_the_policies_that_cannot_be_read_are_not_a_pass(self):
        self.public_overrides[('policies', 'list_v2_policies')] = denied
        _, findings = await self.findings()
        self.assertEqual(len(findings['cos-bucket-public-access-not-evaluated']), 4)
        self.assertIn('Public Access group policies', findings['cos-incomplete-data'])
        self.assertEqual(findings['cos-bucket-public-access'], [])

    async def test_the_possibly_incomplete_data_is_reported(self):
        self.policies = ACCESS[:1]
        _, findings = await self.findings()
        self.assertIn('Buckets that the identity can view', findings['cos-incomplete-data'])

    async def test_the_summary_and_the_resources(self):
        provider = await self.fetch_provider()
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        provider.preprocessing()
        provider.postprocessing(datetime.datetime.now(), ruleset, {})
        summary = provider.last_run['summary']['cos']
        self.assertEqual(summary['rules_count'], 7)
        self.assertEqual(summary['max_level'], 'danger')
        resources = provider.metadata['security']['cos']['resources']
        self.assertEqual({name: resource['count'] for name, resource in resources.items()},
                         {'instances': 2, 'buckets': 4, 'access_errors': 3})

    def test_the_findings_are_in_the_default_ruleset(self):
        ruleset = Ruleset(cloud_provider='ibm', filename='default.json', rule_type='findings')
        names = sorted(name for name in ruleset.rules if name.startswith('cos-'))
        files = sorted(os.path.basename(path) for path in glob.glob(os.path.join(FINDINGS_DIR, 'cos-*.json')))
        self.assertEqual(names, files)
        self.assertEqual(len(names), 7)
        for name in names:
            with open(os.path.join(FINDINGS_DIR, name)) as finding_file:
                finding = json.load(finding_file)
            self.assertTrue(finding['path'].startswith('cos.') and finding['path'].endswith('.id'), name)
            self.assertEqual(finding['conditions'][0], 'and', name)
            for condition in finding['conditions'][1:]:
                self.assertTrue(condition[0].startswith(finding['path']), name)
            for key in ('description', 'rationale', 'remediation', 'dashboard_name', 'id_suffix'):
                self.assertTrue(finding[key], (name, key))
            self.assertTrue(all(url.startswith('https://') for url in finding['references']), name)

    def test_the_public_access_finding_says_what_it_does_not_evaluate(self):
        with open(os.path.join(FINDINGS_DIR, 'cos-bucket-public-access.json')) as finding_file:
            rationale = json.load(finding_file)['rationale']
        for text in ('access control list', 'Public Access group', 'firewall', 'Context-based restrictions',
                     'does not list the objects'):
            self.assertIn(text, rationale)

    def test_the_public_acls_finding_says_that_objects_may_be_public(self):
        with open(os.path.join(FINDINGS_DIR, 'cos-bucket-public-acls-not-ignored.json')) as finding_file:
            rationale = json.load(finding_file)['rationale']
        for text in ('may be public', 'does not list the objects', 'BlockPublicAcls only stops new', 'IgnorePublicAcls',
                     'could not be read is not reported'):
            self.assertIn(text, rationale)

    def test_the_public_acls_finding_links_to_the_page_of_the_operation(self):
        with open(os.path.join(FINDINGS_DIR, 'cos-bucket-public-acls-not-ignored.json')) as finding_file:
            references = json.load(finding_file)['references']
        self.assertTrue(any(url.endswith('#compatibility-api-get-block') for url in references), references)

    def test_the_public_access_finding_covers_the_write_only_access(self):
        with open(os.path.join(FINDINGS_DIR, 'cos-bucket-public-access.json')) as finding_file:
            rationale = json.load(finding_file)['rationale']
        for text in ('Object Writer', 'can upload but not read', 'anybody can write'):
            self.assertIn(text, rationale)

    def test_the_activity_tracking_finding_says_that_a_missing_configuration_is_not_tracked(self):
        with open(os.path.join(FINDINGS_DIR, 'cos-bucket-no-data-event-tracking.json')) as finding_file:
            rationale = json.load(finding_file)['rationale']
        self.assertIn('leaves out the activity tracking of a bucket where it was never configured', rationale)

    def test_nothing_that_is_confirmed_is_said_to_be_not_confirmed(self):
        paths = glob.glob(os.path.join(FINDINGS_DIR, 'cos-*.json'))
        paths += glob.glob(os.path.join(PARTIALS_DIR, 'services.cos.*.html'))
        for path in paths:
            with open(path) as checked:
                text = checked.read().lower()
            for words in ('not confirmed', 'resource-configuration.read'):
                self.assertNotIn(words, text, path)


class TestCOSPages(unittest.TestCase):

    def test_every_resource_has_a_page(self):
        resources = IBMProvider(credentials=IBMCredentials(FakeAuthenticator(SECRET))).metadata['security']['cos'][
            'resources']
        self.assertEqual(sorted(resources), ['access_errors', 'buckets', 'instances'])
        for name, resource in resources.items():
            with self.subTest(name):
                self.assertEqual(resource['path'], f'services.cos.{name}')
                with open(os.path.join(PARTIALS_DIR, f'services.cos.{name}.html')) as partial:
                    self.assertIn(f'cos.{name}.', partial.read())

    def test_every_item_of_a_finding_is_on_a_page(self):
        # The report highlights the element whose ID is the item of the finding
        for path in glob.glob(os.path.join(FINDINGS_DIR, 'cos-*.json')):
            with open(path) as finding_file:
                finding = json.load(finding_file)
            resource = finding['path'].split('.')[1]
            with open(os.path.join(PARTIALS_DIR, f'services.cos.{resource}.html')) as partial:
                self.assertIn(f'id="cos.{resource}.{{{{@key}}}}.{finding["id_suffix"]}"', partial.read(), path)

    def test_the_page_of_the_instances_shows_the_manager_access(self):
        with open(os.path.join(PARTIALS_DIR, 'services.cos.instances.html')) as partial:
            self.assertIn('id="cos.instances.{{@key}}.manager_access"', partial.read())

    def test_the_partials_do_not_compare_with_the_null_literal(self):
        # Handlebars 3.0.0 does not know the null literal: {{#ifEqual x null}} is never true, and a value that was not
        # read would be shown as nothing. A value is unknown if it is neither true nor false.
        for path in glob.glob(os.path.join(PARTIALS_DIR, '*.html')):
            with open(path) as partial:
                self.assertNotRegex(partial.read(), r'ifEqual\s+\S+\s+(null|undefined)\s*}}', path)

    def test_the_pages_do_not_show_what_must_not_be_in_the_report(self):
        for name in ('instances', 'buckets', 'access_errors'):
            with open(os.path.join(PARTIALS_DIR, f'services.cos.{name}.html')) as partial:
                text = partial.read().lower()
            for word in ('secret', 'token', 'hmac', 'api_key', 'apikey', 'parameters'):
                self.assertNotIn(word, text, (name, word))


class TestCOSReport(COSFixtures, unittest.TestCase):
    """
    Runs Scout, with the fake SDKs, to the report.
    """

    def run_scout(self, report_dir, **kwargs):
        from ScoutSuite.__main__ import run
        # run() closes its event loop, and other tests can leave none set
        asyncio.set_event_loop(asyncio.new_event_loop())
        strategy = mock.MagicMock()
        strategy.authenticate.return_value = self.credentials
        with mock.patch('ScoutSuite.__main__.get_authentication_strategy', return_value=strategy):
            return run(provider='ibm', ibm_api_key=SECRET, report_dir=report_dir, no_browser=True, force_write=True,
                       quiet=True, skipped_services=['iam', 'vpc'], **kwargs)

    def test_report(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(report_dir)
            files = [os.path.join(root, name) for root, _, names in os.walk(report_dir) for name in names]
            [results_path] = [path for path in files if os.path.basename(path).startswith('scoutsuite_results')]
            with open(results_path) as results_file:
                text = results_file.read()
            results = json.JSONDecoder().raw_decode(text[text.index('{'):])[0]
            for path in files:
                with open(path, 'rb') as report_file:
                    content = report_file.read()
                for secret in (SECRET, HMAC_SECRET, TOKEN):
                    self.assertNotIn(secret.encode(), content, path)
        # The bucket that cannot be read is an error that was handled
        self.assertEqual(code, 200)
        self.assertEqual(results['service_list'], ['cos'])
        cos = results['services']['cos']
        self.assertEqual(cos['findings']['cos-bucket-public-access']['items'],
                         [f'cos.buckets.{get_non_provider_id("open.bucket")}.is_public'])
        self.assertEqual(cos['buckets_count'], 4)
        self.assertTrue(any(name.endswith('.html') for name in files))
