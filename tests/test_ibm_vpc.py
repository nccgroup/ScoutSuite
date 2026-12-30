import asyncio
import datetime
import glob
import inspect
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

from ScoutSuite import ERRORS_LIST
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.output.result_encoder import ScoutResultEncoder
from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.common import PAGE_SIZE, REQUEST_TIMEOUT_SECONDS
from ScoutSuite.providers.ibm.facade.iam import IAMFacade
from ScoutSuite.providers.ibm.facade.vpc import API_VERSION, VPCFacade
from ScoutSuite.providers.ibm.provider import IBMProvider
from ScoutSuite.providers.ibm.resources.iam.identity_access import has_service_access
from ScoutSuite.providers.ibm.resources.vpc.network_rules import (get_network_acl_exposure, get_security_group_exposure,
                                                                  is_known_protocol, order_acl_rules, parse_acl_rule,
                                                                  parse_security_group_rule)
from test_ibm_iam import (ACCOUNT, IDENTITY, ROLE, SECRET, SERVICE_ROLE, FakeApiException, FakeAuthenticator, FakeClient,
                          denied, policy, run_directly, serve)

try:
    import ibm_vpc
except ImportError:
    ibm_vpc = None

REGIONS = {'r1': 'https://r1.iaas.cloud.ibm.com/v1', 'r2': 'https://r2.iaas.cloud.ibm.com/v1'}

# The collections that are read in a region, and the call of the SDK that lists each one
METHODS = {
    'vpcs': 'list_vpcs',
    'subnets': 'list_subnets',
    'security_groups': 'list_security_groups',
    'network_acls': 'list_network_acls',
    'instances': 'list_instances',
    'floating_ips': 'list_floating_ips',
    'public_gateways': 'list_public_gateways',
}

PARTIALS_DIR = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'output', 'data', 'html', 'partials', 'ibm')

VIEWER_ON_VPC = [policy('policy-vpc', {'iam_id': IDENTITY}, [ROLE + 'Viewer'], {'accountId': ACCOUNT, 'serviceName': 'is'})]


def ref(item_id, **extra):
    return {'id': item_id, 'name': item_id, **extra}


def sg_rule(rule_id, direction='inbound', protocol='tcp', remote=None, **extra):
    return {'id': rule_id, 'direction': direction, 'protocol': protocol, 'ip_version': 'ipv4',
            'remote': {'cidr_block': '0.0.0.0/0'} if remote is None else remote, **extra}


def acl_rule(rule_id, action='allow', before=None, direction='inbound', protocol='any', source='0.0.0.0/0',
             destination='0.0.0.0/0', **extra):
    rule = {'id': rule_id, 'action': action, 'direction': direction, 'protocol': protocol, 'source': source,
            'destination': destination, **extra}
    if before:
        rule['before'] = {'id': before}
    return rule


def tcp_rule(rule_id, action, before=None, ports=None, **extra):
    """
    An inbound rule from everywhere. The ports are the destination ports.
    """
    if ports:
        extra.update(destination_port_min=ports[0], destination_port_max=ports[1])
    return acl_rule(rule_id, action, before, protocol='tcp', **extra)


def world():
    """
    What the API returns for the region 'r1', as pages: for each collection, a list of one page.
    """
    nic = {'resource_type': 'network_interface'}
    return {
        'vpcs': [[{'id': 'vpc-1', 'name': 'vpc one', 'status': 'available', 'classic_access': False,
                   'default_security_group': ref('sg-default'), 'default_network_acl': ref('acl-default'),
                   'default_routing_table': ref('rt-1')}]],
        'subnets': [[{'id': 'subnet-1', 'name': 'subnet one', 'vpc': ref('vpc-1'), 'zone': {'name': 'r1-1'},
                      'network_acl': ref('acl-default'), 'public_gateway': ref('pgw-1'),
                      'ipv4_cidr_block': '10.0.0.0/24', 'status': 'available'}]],
        'security_groups': [[
            # The default security group: its members only
            {'id': 'sg-default', 'name': 'sg default', 'vpc': ref('vpc-1'),
             'rules': [sg_rule('r-self', remote=ref('sg-default', crn='crn:sg'))],
             'targets': [dict(ref('nic-1'), **nic)]},
            # All the ports, from the Internet, and nothing uses it
            {'id': 'sg-all', 'name': 'sg all', 'vpc': ref('vpc-1'), 'rules': [sg_rule('r-all', protocol='any')],
             'targets': []},
            # SSH from the Internet. The outbound rule is not an exposure
            {'id': 'sg-ssh', 'name': 'sg ssh', 'vpc': ref('vpc-1'),
             'rules': [sg_rule('r-ssh', port_min=22, port_max=22),
                       sg_rule('r-out', direction='outbound', protocol='any')],
             'targets': [dict(ref('nic-2'), **nic)]},
            # SSH, but not from the Internet
            {'id': 'sg-private', 'name': 'sg private', 'vpc': ref('vpc-1'),
             'rules': [sg_rule('r-10', port_min=22, port_max=22, remote={'cidr_block': '10.0.0.0/8'}),
                       sg_rule('r-ip', port_min=22, port_max=22, remote={'address': '1.2.3.4'}),
                       sg_rule('r-half', port_min=22, port_max=22, remote={'cidr_block': '0.0.0.0/1'}),
                       sg_rule('r-sg', port_min=22, port_max=22, remote=ref('sg-ssh'))],
             'targets': [{'id': 'vni-1', 'name': 'vni', 'resource_type': 'virtual_network_interface'}]},
        ]],
        'network_acls': [[
            # The default network ACL allows everything in
            {'id': 'acl-default', 'name': 'acl default', 'vpc': ref('vpc-1'), 'subnets': [ref('subnet-1')],
             'rules': [acl_rule('allow-out', direction='outbound'), acl_rule('allow-in', before='allow-out')][::-1]},
            # Everything is denied before SSH is allowed
            {'id': 'acl-shadowed', 'name': 'acl shadowed', 'vpc': ref('vpc-1'), 'subnets': [],
             'rules': [acl_rule('deny-all', 'deny', before='allow-ssh'), tcp_rule('allow-ssh', 'allow', ports=(22, 22))]},
            # The ports 20 to 25 are allowed, but not 23
            {'id': 'acl-ssh', 'name': 'acl ssh', 'vpc': ref('vpc-1'), 'subnets': [],
             'rules': [tcp_rule('deny-telnet', 'deny', before='allow-range', ports=(23, 23)),
                       tcp_rule('allow-range', 'allow', ports=(20, 25))]},
            # SSH, but not from the Internet
            {'id': 'acl-private', 'name': 'acl private', 'vpc': ref('vpc-1'), 'subnets': [],
             'rules': [tcp_rule('allow-10', 'allow', ports=(22, 22), source='10.0.0.0/8')]},
        ]],
        'instances': [[
            {'id': 'inst-1', 'name': 'inst one', 'vpc': ref('vpc-1'), 'status': 'running', 'zone': {'name': 'r1-1'},
             'profile': {'name': 'bx2-2x8'},
             'network_interfaces': [{'id': 'nic-1', 'name': 'nic', 'primary_ip': {'address': '10.0.0.4'},
                                     'subnet': ref('subnet-1')}]},
            {'id': 'inst-2', 'name': 'inst two', 'vpc': ref('vpc-1'), 'status': 'running',
             'network_interfaces': [{'id': 'nic-2', 'name': 'nic', 'subnet': ref('subnet-1')}]},
            # The network interface of an instance with network attachments only represents the attachment
            {'id': 'inst-3', 'name': 'inst three', 'vpc': ref('vpc-1'), 'status': 'running',
             'network_interfaces': [{'id': 'att-1', 'name': 'att', 'subnet': ref('subnet-1')}],
             'network_attachments': [{'id': 'att-1', 'virtual_network_interface': ref('vni-1')}]},
            {'id': 'inst-4', 'name': 'inst four', 'vpc': ref('vpc-1'), 'status': 'running',
             'network_interfaces': [{'id': 'nic-4', 'name': 'nic', 'subnet': ref('subnet-1')}]},
        ]],
        'floating_ips': [[
            {'id': 'fip-1', 'name': 'fip one', 'address': '169.1.1.1', 'target': dict(ref('nic-1'), **nic)},
            {'id': 'fip-2', 'name': 'fip two', 'address': '169.1.1.2',
             'target': {'id': 'vni-1', 'name': 'vni', 'resource_type': 'virtual_network_interface'}},
            # The address of a public gateway: outbound only
            {'id': 'fip-3', 'name': 'fip three', 'address': '169.1.1.3',
             'target': {'id': 'pgw-1', 'name': 'pgw', 'resource_type': 'public_gateway'}},
            # The network interface of a bare metal server: the API gives it the type of the one of an instance
            {'id': 'fip-4', 'name': 'fip four', 'address': '169.1.1.4',
             'target': {'id': 'nic-bm', 'name': 'nic', 'resource_type': 'network_interface'}},
            {'id': 'fip-5', 'name': 'fip five', 'address': '169.1.1.5'},
        ]],
        'public_gateways': [[{'id': 'pgw-1', 'name': 'pgw one', 'vpc': ref('vpc-1'), 'zone': {'name': 'r1-1'},
                              'status': 'available', 'floating_ip': {'address': '169.1.1.3'}}]],
    }


def paged(name, pages, total_count='all'):
    """
    A list call of a collection: one page for each list of items. The total of the API is the number of different items
    that the pages have, unless it is given (None: the API does not give it).
    """
    handler = serve(name, pages, 'start',
                    lambda index: {'next': {'href': f'{REGIONS["r1"]}/{name}?start={index}&limit={PAGE_SIZE}'}})
    if total_count == 'all':
        total_count = len({item['id'] for page in pages if isinstance(page, list) for item in page
                           if isinstance(item, dict) and item.get('id')})

    def list_call(*args, **kwargs):
        result = handler(*args, **kwargs)
        if isinstance(result, dict) and total_count is not None:
            result['total_count'] = total_count
        return result

    return list_call


def make_client(pages=None, overrides=None, api_regions=('r1', 'r2')):
    """
    The SDK client of a region: every collection is empty, unless the pages are given. Any client can list the regions.
    """
    pages = {**{name: [[]] for name in METHODS}, **(pages or {})}
    client = FakeClient()
    for name, method in METHODS.items():
        client.handlers[method] = paged(name, pages[name])
    client.handlers['list_regions'] = lambda **kwargs: {
        'regions': [{'name': name, 'status': 'available', 'endpoint': f'https://{name}.iaas.cloud.ibm.com'}
                    for name in api_regions]}
    client.handlers.update(overrides or {})
    return client


def denied_in_a_region(*args, **kwargs):
    return FakeApiException(500, f'error {SECRET}')


class VPCFixtures:
    """
    The SDK, and what the identity can see, are replaced: the region 'r1' has the world, the region 'r2' is empty.
    """

    def setUp(self):
        super().setUp()
        ERRORS_LIST.clear()
        self.addCleanup(ERRORS_LIST.clear)
        self.credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT, iam_id=IDENTITY)
        self.clients = {'r1': make_client(world()), 'r2': make_client()}
        self.policies = VIEWER_ON_VPC
        self.endpoints = dict(REGIONS)

        def client_of(facade, region):
            if isinstance(self.clients[region], Exception):
                raise self.clients[region]
            return self.clients[region]

        async def identity_policies(facade):
            return self.policies

        for target, name, replacement in (
                (VPCFacade, '_regional_endpoints', staticmethod(lambda: self.endpoints)),
                (VPCFacade, '_client', client_of),
                (IAMFacade, 'get_identity_policies', identity_policies)):
            patcher = mock.patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)


def calls_of_the_lists(client):
    """
    The calls that read the resources of a region (not the one that lists the regions).
    """
    return [call for call in client.calls if call[0] != 'list_regions']


class AsyncVPCTestCase(VPCFixtures, unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def fetch_provider(self, regions=None, excluded_regions=None, credentials=None):
        provider = IBMProvider(credentials=credentials or self.credentials, skipped_services=['iam', 'cos'])
        await provider.fetch(regions=regions, excluded_regions=excluded_regions)
        return provider

    @staticmethod
    def analyze(provider):
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        return {name: sorted(finding['items']) for name, finding in provider.services['vpc']['findings'].items()}


class TestSecurityGroupRules(unittest.TestCase):

    @staticmethod
    def exposure(*raw_rules):
        return get_security_group_exposure([parse_security_group_rule(raw_rule) for raw_rule in raw_rules])

    def test_all_the_ports(self):
        for rule in (sg_rule('r', protocol='any'), sg_rule('r', protocol='icmp_tcp_udp'), sg_rule('r'),
                     sg_rule('r', port_min=1, port_max=65535), sg_rule('r', protocol='udp')):
            with self.subTest(rule=rule):
                exposure = self.exposure(rule)
                self.assertTrue(exposure['all'])
                self.assertTrue(exposure['inbound_from_internet'])
                # It is reported on its own
                self.assertFalse(exposure['sensitive'])
                self.assertEqual(exposure['sensitive_ports'], [])
                self.assertEqual(exposure['rules'], ['r'])

    def test_sensitive_ports(self):
        memcached = sg_rule('r2', protocol='udp', port_min=11211, port_max=11211)
        exposure = self.exposure(sg_rule('r1', port_min=22, port_max=22), memcached)
        self.assertTrue(exposure['sensitive'])
        self.assertFalse(exposure['all'])
        self.assertEqual(exposure['sensitive_ports'], ['tcp/22 (SSH)', 'udp/11211 (Memcached)'])
        exposure = self.exposure(sg_rule('r', port_min=20, port_max=25))
        self.assertEqual(exposure['sensitive_ports'], ['tcp/22 (SSH)', 'tcp/23 (Telnet)'])
        # A port that is not sensitive is an inbound rule, and nothing else
        exposure = self.exposure(sg_rule('r', port_min=443, port_max=443))
        self.assertEqual((exposure['inbound_from_internet'], exposure['all'], exposure['sensitive']),
                         (True, False, False))

    def test_the_remote_must_be_the_whole_internet(self):
        remotes = ({'cidr_block': '10.0.0.0/8'}, {'cidr_block': '0.0.0.0/1'}, {'cidr_block': '0.0.0.0/32'},
                   {'address': '1.2.3.4'}, {'address': '0.0.0.0'}, ref('sg-1', crn='crn:sg', href='https://x'),
                   {'id': 'sg-1', 'name': '0.0.0.0/0'})
        for remote in remotes:
            with self.subTest(remote=remote):
                exposure = self.exposure(sg_rule('r', protocol='any', remote=remote))
                self.assertFalse(exposure['inbound_from_internet'])
                self.assertFalse(exposure['all'])
                self.assertEqual(exposure['rules'], [])
        for cidr_block in ('0.0.0.0/0', '::/0'):
            with self.subTest(cidr_block=cidr_block):
                self.assertTrue(self.exposure(sg_rule('r', remote={'cidr_block': cidr_block}))['all'])

    def test_outbound_rules_are_not_an_exposure(self):
        self.assertFalse(self.exposure(sg_rule('r', direction='outbound', protocol='any'))['inbound_from_internet'])

    def test_the_other_protocols(self):
        exposure = self.exposure(sg_rule('r', protocol='icmp'))
        self.assertEqual((exposure['inbound_from_internet'], exposure['all'], exposure['sensitive']),
                         (True, False, False))
        exposure = self.exposure(sg_rule('r', protocol='gre'))
        self.assertEqual((exposure['inbound_from_internet'], exposure['all'], exposure['sensitive']),
                         (True, False, False))

    def test_all_the_ports_wins_over_the_sensitive_ports(self):
        exposure = self.exposure(sg_rule('r1', port_min=22, port_max=22), sg_rule('r2', protocol='any'))
        self.assertEqual((exposure['all'], exposure['sensitive'], exposure['sensitive_ports']), (True, False, []))
        self.assertEqual(exposure['rules'], ['r1', 'r2'])

    def test_the_protocols_are_the_ones_of_the_api(self):
        for protocol in ('any', 'icmp', 'tcp', 'udp', 'icmp_tcp_udp', 'ah', 'esp', 'gre', 'ip_in_ip', 'l2tp', 'rsvp', 'sctp',
                         'vrrp', 'number_0', 'number_2', 'number_255', 'number_200'):
            with self.subTest(protocol):
                self.assertTrue(is_known_protocol(protocol))
                self.assertIsNotNone(parse_security_group_rule(sg_rule('r', protocol=protocol)))
                self.assertIsNotNone(parse_acl_rule(acl_rule('r', protocol=protocol)))

    def test_a_protocol_that_is_not_one_of_the_api_is_a_rule_that_is_not_understood(self):
        for protocol in ('future_protocol', 'TCP', 'ipv6', 'http', 'number_1', 'number_6', 'number_17', 'number_132',
                         'number_256', 'number_07', 'number_', 'number_-1', 'number_1000', 'number', '', None, 6, ['tcp']):
            with self.subTest(protocol=protocol):
                self.assertFalse(is_known_protocol(protocol))
                # From the Internet, on all the ports: it must not be ignored without a warning
                self.assertIsNone(parse_security_group_rule(sg_rule('r', protocol=protocol)))
                self.assertIsNone(parse_acl_rule(acl_rule('r', protocol=protocol)))

    def test_the_rule_as_shown(self):
        rule = parse_security_group_rule(sg_rule('r', port_min=20, port_max=25, local={'address': '10.0.0.1'}))
        self.assertEqual((rule['ports'], rule['remote_type'], rule['remote'], rule['local'], rule['open_to_internet']),
                         ('20-25', 'cidr', '0.0.0.0/0', '10.0.0.1', True))
        rule = parse_security_group_rule(sg_rule('r', port_min=22, port_max=22, remote=ref('sg-1')))
        self.assertEqual((rule['ports'], rule['remote_type'], rule['remote'], rule['remote_security_group_id']),
                         ('22', 'security_group', 'sg-1', 'sg-1'))
        rule = parse_security_group_rule(sg_rule('r', protocol='icmp', type=8, code=0, remote={'address': '1.2.3.4'}))
        self.assertEqual((rule['ports'], rule['remote_type']), ('type 8, code 0', 'ip'))

    def test_a_rule_that_cannot_be_understood_is_not_ignored(self):
        for rule in (None, 'rule', {}, sg_rule('r', direction='sideways'), sg_rule('r', protocol=None),
                     sg_rule('r', remote={}), sg_rule('r', remote='0.0.0.0/0'), dict(sg_rule('r'), id=None)):
            with self.subTest(rule=rule):
                self.assertIsNone(parse_security_group_rule(rule))


class TestNetworkAclRules(unittest.TestCase):

    @staticmethod
    def exposure(*raw_rules):
        rules = [parse_acl_rule(raw_rule) for raw_rule in order_acl_rules(list(raw_rules))]
        return get_network_acl_exposure(rules), {rule['id']: rule['internet_ingress'] for rule in rules}

    def test_the_order_of_the_rules(self):
        rules = [acl_rule('c'), acl_rule('a', before='b'), acl_rule('b', before='c')]
        self.assertEqual([rule['id'] for rule in order_acl_rules(rules)], ['a', 'b', 'c'])
        self.assertEqual(order_acl_rules([]), [])
        self.assertEqual([rule['id'] for rule in order_acl_rules([acl_rule('a')])], ['a'])

    def test_an_order_that_is_not_known(self):
        broken = {
            'two firsts': [acl_rule('a'), acl_rule('b')],
            'a loop': [acl_rule('a', before='b'), acl_rule('b', before='a')],
            'a rule that is not there': [acl_rule('a', before='x')],
            'twice the same rule': [acl_rule('a'), acl_rule('a')],
            'a rule without an ID': [dict(acl_rule('a'), id=None)],
            'something that is not a rule': ['a'],
            'a chain and a loop': [acl_rule('a', before='b'), acl_rule('b'), acl_rule('c', before='d'),
                                   acl_rule('d', before='c')],
            'two chains': [acl_rule('a', before='b'), acl_rule('b'), acl_rule('c', before='d'), acl_rule('d')],
        }
        for name, rules in broken.items():
            with self.subTest(name):
                self.assertIsNone(order_acl_rules(rules))

    def test_an_allow_rule_from_the_internet(self):
        exposure, ingress = self.exposure(acl_rule('a'))
        self.assertEqual((exposure['inbound_from_internet'], exposure['all'], exposure['rules']), (True, True, ['a']))
        self.assertEqual(ingress, {'a': 'allowed'})

    def test_other_rules_are_not_an_exposure(self):
        rules = (acl_rule('deny', 'deny'), tcp_rule('private', 'allow', ports=(22, 22), source='10.0.0.0/8'),
                 tcp_rule('out', 'allow', direction='outbound', ports=(22, 22)),
                 tcp_rule('half', 'allow', ports=(22, 22), source='0.0.0.0/1'))
        for rule in rules:
            with self.subTest(rule=rule['id']):
                exposure, ingress = self.exposure(rule)
                self.assertFalse(exposure['inbound_from_internet'])
                self.assertEqual(ingress, {rule['id']: None})

    def test_an_earlier_deny_wins(self):
        exposure, ingress = self.exposure(acl_rule('deny', 'deny', before='allow'), acl_rule('allow'))
        self.assertEqual((exposure['inbound_from_internet'], exposure['all'], exposure['sensitive']),
                         (False, False, False))
        self.assertEqual(ingress, {'deny': None, 'allow': 'never_matches'})

    def test_a_later_deny_does_not_matter(self):
        exposure, ingress = self.exposure(acl_rule('allow', before='deny'), acl_rule('deny', 'deny'))
        self.assertTrue(exposure['all'])
        self.assertEqual(ingress['allow'], 'allowed')

    def test_a_deny_of_some_of_the_ports_leaves_the_others(self):
        exposure, _ = self.exposure(tcp_rule('deny', 'deny', 'allow', ports=(23, 23)),
                                    tcp_rule('allow', 'allow', ports=(20, 25)))
        self.assertEqual(exposure['sensitive_ports'], ['tcp/22 (SSH)'])
        exposure, _ = self.exposure(tcp_rule('deny', 'deny', 'allow', ports=(1, 1000)), tcp_rule('allow', 'allow'))
        # It is not all the ports, but the ports that are above 1000 are open
        self.assertFalse(exposure['all'])
        self.assertTrue(exposure['sensitive'])
        self.assertIn('tcp/3306 (MySQL)', exposure['sensitive_ports'])
        self.assertNotIn('tcp/22 (SSH)', exposure['sensitive_ports'])

    def test_a_deny_of_all_the_ports_blocks_the_rule(self):
        cases = {
            'a deny without ports': [tcp_rule('d1', 'deny', 'allow')],
            'all the ports': [tcp_rule('d1', 'deny', 'allow', ports=(1, 65535))],
            'all the ports in two rules': [tcp_rule('d1', 'deny', 'd2', ports=(1, 100)),
                                           tcp_rule('d2', 'deny', 'allow', ports=(101, 65535))],
        }
        for name, denies in cases.items():
            with self.subTest(name):
                _, ingress = self.exposure(*denies, tcp_rule('allow', 'allow', ports=(22, 22)))
                self.assertEqual(ingress['allow'], 'never_matches')

    def test_the_denied_sources_together(self):
        denies = (acl_rule('d1', 'deny', 'd2', source='0.0.0.0/1'), acl_rule('d2', 'deny', 'allow', source='128.0.0.0/1'))
        exposure, ingress = self.exposure(*denies, acl_rule('allow'))
        self.assertEqual((ingress['allow'], exposure['inbound_from_internet']), ('never_matches', False))
        # Only a part of the Internet
        exposure, ingress = self.exposure(acl_rule('d1', 'deny', 'allow', source='0.0.0.0/1'), acl_rule('allow'))
        self.assertEqual((ingress['allow'], exposure['all']), ('allowed', True))

    def test_the_deny_rules_that_match_only_a_part_of_the_traffic_do_not_block(self):
        cases = {
            'a source port': tcp_rule('d', 'deny', 'allow', source_port_min=1000, source_port_max=2000),
            'an ICMP type': acl_rule('d', 'deny', 'allow', protocol='icmp', type=8),
            'another protocol': acl_rule('d', 'deny', 'allow', protocol='udp'),
            'a protocol that is not evaluated': acl_rule('d', 'deny', 'allow', protocol='gre'),
            'a part of the destinations': acl_rule('d', 'deny', 'allow', destination='10.0.0.0/8'),
            'the outbound direction': acl_rule('d', 'deny', 'allow', direction='outbound'),
        }
        for name, deny in cases.items():
            with self.subTest(name):
                allow = acl_rule('allow', protocol='icmp') if deny['protocol'] == 'icmp' else tcp_rule('allow', 'allow')
                exposure, ingress = self.exposure(deny, allow)
                self.assertEqual(ingress['allow'], 'allowed')
                self.assertTrue(exposure['inbound_from_internet'])

    def test_a_deny_of_all_the_protocols_blocks_every_one(self):
        for protocol in ('tcp', 'icmp'):
            with self.subTest(protocol=protocol):
                _, ingress = self.exposure(acl_rule('d', 'deny', 'allow'), acl_rule('allow', protocol=protocol))
                self.assertEqual(ingress['allow'], 'never_matches')
        # The traffic of the other protocols is still allowed
        exposure, _ = self.exposure(acl_rule('d', 'deny', 'allow', protocol='tcp'), acl_rule('allow'))
        self.assertTrue(exposure['all'])

    def test_the_other_protocols_are_matched_only_by_a_rule_for_all_the_protocols(self):
        # What is not ICMP, TCP or UDP (for example GRE) is allowed by 'any', and denied only by 'any'
        exposure, ingress = self.exposure(acl_rule('d', 'deny', 'allow', protocol='icmp_tcp_udp'), acl_rule('allow'))
        # Allowed, but no port is open: it is not all the ports
        self.assertEqual((ingress['allow'], exposure['inbound_from_internet'], exposure['all'], exposure['sensitive']),
                         ('allowed', True, False, False))
        self.assertEqual(exposure['rules'], ['allow'])
        _, ingress = self.exposure(acl_rule('d', 'deny', 'allow', protocol='icmp_tcp_udp'),
                                   acl_rule('allow', protocol='tcp'))
        self.assertEqual(ingress['allow'], 'never_matches')

    def test_the_ports_are_all_open_only_if_the_whole_range_of_tcp_or_udp_is_allowed(self):
        cases = {
            'udp is denied, all tcp is allowed': (acl_rule('d', 'deny', 'allow', protocol='udp'), True),
            'tcp is denied, all udp is allowed': (acl_rule('d', 'deny', 'allow', protocol='tcp'), True),
            'tcp and udp are denied, the rest is allowed': (acl_rule('d', 'deny', 'allow', protocol='icmp_tcp_udp'), False),
        }
        for name, (deny, all_ports) in cases.items():
            with self.subTest(name):
                exposure, _ = self.exposure(deny, acl_rule('allow'))
                self.assertTrue(exposure['inbound_from_internet'])
                self.assertEqual(exposure['all'], all_ports)

    def test_a_rule_for_a_protocol_that_is_not_evaluated_is_not_said_to_never_match(self):
        exposure, ingress = self.exposure(acl_rule('allow', protocol='gre'))
        self.assertEqual((ingress['allow'], exposure['inbound_from_internet']), (None, False))

    def test_a_deny_of_a_bigger_destination_blocks(self):
        _, ingress = self.exposure(acl_rule('d', 'deny', 'allow'), acl_rule('allow', destination='10.0.0.0/8'))
        self.assertEqual(ingress['allow'], 'never_matches')

    def test_an_allow_before_a_deny_decides(self):
        # The first rule that matches decides, the allow rule is after the deny rule of a part of the ports
        exposure, _ = self.exposure(tcp_rule('allow-a', 'allow', 'deny', ports=(22, 22)),
                                    tcp_rule('deny', 'deny', 'allow-b', ports=(22, 22)),
                                    tcp_rule('allow-b', 'allow', ports=(22, 22)))
        self.assertEqual(exposure['rules'], ['allow-a'])


class TestVPCFacade(AsyncVPCTestCase):

    def make_facade(self):
        return VPCFacade(self.credentials)

    async def test_the_regions_are_the_ones_of_the_sdk(self):
        self.assertEqual(self.make_facade().get_regions(), ['r1', 'r2'])

    async def test_every_list_follows_all_the_pages(self):
        facade = self.make_facade()
        for name, method in METHODS.items():
            with self.subTest(name):
                pages = [[{'id': 'a'}], [{'id': 'b'}], [{'id': 'c'}]]
                self.clients['r1'] = make_client({name: pages})
                items = await getattr(facade, f'get_{name}')('r1')
                self.assertEqual([item['id'] for item in items], ['a', 'b', 'c'])
                calls = self.clients['r1'].calls_of(method)
                self.assertEqual([kwargs.get('start') for _, kwargs in calls], [None, '1', '2'])
                self.assertEqual({kwargs.get('limit') for _, kwargs in calls}, {PAGE_SIZE})
        self.assertEqual(facade.errors, {})

    async def test_a_page_that_fails_is_remembered_with_the_pages_before_it(self):
        self.clients['r1'] = make_client({'vpcs': [[{'id': 'a'}], denied_in_a_region()]})
        facade = self.make_facade()
        self.assertEqual([item['id'] for item in await facade.get_vpcs('r1')], ['a'])
        self.assertEqual(facade.errors, {'r1_vpcs': {'reason': 'error', 'http_status': 500, 'failures': 1,
                                                     'partial': True}})

    async def test_a_call_that_is_denied(self):
        self.clients['r1'] = make_client(overrides={'list_floating_ips': denied})
        facade = self.make_facade()
        self.assertEqual(await facade.get_floating_ips('r1'), [])
        self.assertEqual(facade.errors['r1_floating_ips']['reason'], 'access_denied')
        self.assertEqual(facade.errors['r1_floating_ips']['http_status'], 403)
        self.assertNotIn('r1_vpcs', facade.errors)
        # The message of the exception, which may have the secret, is not logged
        self.assertEqual(len(ERRORS_LIST), 1)
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_a_client_that_cannot_be_created(self):
        self.clients['r2'] = RuntimeError(f'cannot {SECRET}')
        facade = self.make_facade()
        self.assertEqual(await facade.get_vpcs('r2'), [])
        self.assertEqual(facade.errors['r2_vpcs'], {'reason': 'error', 'http_status': None, 'failures': 1,
                                                    'partial': False})
        self.assertNotIn(SECRET, str(ERRORS_LIST))
        # The other region is not affected
        self.assertEqual(len(await facade.get_vpcs('r1')), 1)

    async def test_the_items_that_the_pages_repeat_are_kept_once(self):
        # The order of the items is not stable: an item can be on two pages. All of them were read in the end
        pages = [[{'id': 'a'}, {'id': 'b'}], [{'id': 'b'}, {'id': 'c'}], [{'id': 'd'}]]
        self.clients['r1'] = make_client(overrides={'list_public_gateways': paged('public_gateways', pages, 4)})
        facade = self.make_facade()
        self.assertEqual([item['id'] for item in await facade.get_public_gateways('r1')], ['a', 'b', 'c', 'd'])
        self.assertEqual(facade.errors, {})

    async def test_a_list_with_repeated_items_that_leaves_others_out_is_partial(self):
        # 'b' is on two pages, and the API says that there are 4 items: one was not on any page
        pages = [[{'id': 'a'}, {'id': 'b'}], [{'id': 'b'}, {'id': 'c'}]]
        self.clients['r1'] = make_client(overrides={'list_public_gateways': paged('public_gateways', pages, 4)})
        facade = self.make_facade()
        self.assertEqual([item['id'] for item in await facade.get_public_gateways('r1')], ['a', 'b', 'c'])
        self.assertEqual(facade.errors, {'r1_public_gateways': {'reason': 'error', 'http_status': None, 'failures': 1,
                                                                'partial': True}})
        self.assertEqual(len(ERRORS_LIST), 1)
        self.assertIn('the data is incomplete', ERRORS_LIST[0]['exception'])

    async def test_a_list_that_skips_items_is_partial(self):
        for name in METHODS:
            with self.subTest(name):
                facade = self.make_facade()
                pages = [[{'id': 'a'}], [{'id': 'c'}]]
                self.clients['r1'] = make_client(overrides={METHODS[name]: paged(name, pages, 3)})
                self.assertEqual([item['id'] for item in await getattr(facade, f'get_{name}')('r1')], ['a', 'c'])
                self.assertEqual(facade.errors[f'r1_{name}']['partial'], True)
                self.assertEqual(list(facade.errors), [f'r1_{name}'])

    async def test_an_item_without_an_id_is_kept_and_not_counted(self):
        # It cannot be told from another item, and it does not make the list complete
        self.clients['r1'] = make_client(overrides={'list_vpcs': paged('vpcs', [[{'id': 'a'}, {'name': 'x'}]], 2)})
        facade = self.make_facade()
        self.assertEqual(await facade.get_vpcs('r1'), [{'id': 'a'}, {'name': 'x'}])
        self.assertEqual(facade.errors['r1_vpcs']['partial'], True)

    async def test_more_items_than_the_total_is_not_an_error(self):
        # An item that was created while the pages were read
        self.clients['r1'] = make_client(overrides={'list_vpcs': paged('vpcs', [[{'id': 'a'}, {'id': 'b'}]], 1)})
        facade = self.make_facade()
        self.assertEqual(len(await facade.get_vpcs('r1')), 2)
        self.assertEqual(facade.errors, {})

    async def test_a_total_that_is_not_given_is_an_error(self):
        for total in (None, '1', 1.0, True):
            with self.subTest(total=total):
                facade = self.make_facade()
                page = {'vpcs': [{'id': 'a'}]} if total is None else {'vpcs': [{'id': 'a'}], 'total_count': total}
                self.clients['r1'] = make_client(overrides={'list_vpcs': lambda page=page, **kwargs: page})
                self.assertEqual(len(await facade.get_vpcs('r1')), 1)
                self.assertEqual(facade.errors['r1_vpcs']['partial'], True)

    async def test_a_page_that_fails_is_not_also_counted_as_missing_items(self):
        self.clients['r1'] = make_client(overrides={
            'list_vpcs': paged('vpcs', [[{'id': 'a'}], denied_in_a_region()], 5)})
        facade = self.make_facade()
        await facade.get_vpcs('r1')
        self.assertEqual(facade.errors['r1_vpcs']['failures'], 1)

    async def test_the_regions_of_the_api(self):
        facade = self.make_facade()
        self.assertEqual(await facade.get_api_regions(), ['r1', 'r2'])
        # The client of a region of the SDK asks, once. The first one if there is no us-south
        self.assertEqual(len(self.clients['r1'].calls_of('list_regions')), 1)
        self.assertEqual(self.clients['r2'].calls, [])
        self.assertEqual(facade.errors, {})

    async def test_the_regions_of_the_api_are_asked_to_us_south(self):
        self.endpoints['us-south'] = 'https://us-south.iaas.cloud.ibm.com/v1'
        self.clients['us-south'] = make_client(api_regions=('us-south', 'r2'))
        facade = self.make_facade()
        self.assertEqual(await facade.get_api_regions(), ['us-south', 'r2'])
        self.assertEqual(self.clients['r1'].calls, [])

    async def test_the_regions_of_the_api_that_cannot_be_read(self):
        cases = {
            'denied': (denied, 'access_denied', 403),
            'no regions': (lambda **kwargs: {'regions': []}, 'error', None),
            'regions that are not a list': (lambda **kwargs: {'regions': 'r1'}, 'error', None),
            'no list': (lambda **kwargs: {'other': []}, 'error', None),
            'names that are missing': (lambda **kwargs: {'regions': [{'status': 'available'}, 'r1', None]}, 'error', None),
        }
        for name, (handler, reason, status) in cases.items():
            with self.subTest(name):
                facade = self.make_facade()
                self.clients['r1'] = make_client(overrides={'list_regions': handler})
                self.assertIsNone(await facade.get_api_regions())
                self.assertEqual(facade.errors['regions_list']['reason'], reason)
                self.assertEqual(facade.errors['regions_list']['http_status'], status)

    async def test_the_regions_of_the_api_when_the_client_cannot_be_created(self):
        self.clients['r1'] = RuntimeError(f'cannot {SECRET}')
        facade = self.make_facade()
        self.assertIsNone(await facade.get_api_regions())
        self.assertEqual(facade.errors['regions_list']['reason'], 'error')
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_the_api_that_never_ends_stops(self):
        self.clients['r1'] = make_client(overrides={
            'list_vpcs': lambda **kwargs: {'vpcs': [{'id': 'a'}],
                                           'next': {'href': f'{REGIONS["r1"]}/vpcs?start=same&limit=100'}}})
        facade = self.make_facade()
        await facade.get_vpcs('r1')
        self.assertEqual(facade.errors['r1_vpcs']['reason'], 'error')
        self.assertEqual(len(self.clients['r1'].calls_of('list_vpcs')), 2)


@unittest.skipIf(ibm_vpc is None, 'The IBM Cloud SDK requires Python 3.11 or later')
class TestSDK(unittest.TestCase):
    """
    The facade with the real SDK (nothing is sent over the network).
    """

    def setUp(self):
        from ibm_cloud_sdk_core.authenticators import NoAuthAuthenticator
        self.authenticator = NoAuthAuthenticator()
        self.facade = VPCFacade(IBMCredentials(self.authenticator, account_id=ACCOUNT))

    def test_the_regions_and_their_endpoints_are_the_ones_of_the_sdk(self):
        endpoints = ibm_vpc.VpcV1.REGIONAL_ENDPOINTS
        self.assertEqual(self.facade.get_regions(), sorted(endpoints))
        self.assertGreater(len(endpoints), 1)
        for region, url in endpoints.items():
            self.assertTrue(url.startswith(f'https://{region}.'), url)

    def test_the_clients(self):
        for region, url in ibm_vpc.VpcV1.REGIONAL_ENDPOINTS.items():
            with self.subTest(region):
                client = self.facade._client(region)
                self.assertIs(client.authenticator, self.authenticator)
                self.assertEqual(client.service_url, url)
                self.assertEqual(client.version, API_VERSION)
                self.assertEqual(client.generation, 2)
                self.assertEqual(client.http_config, {'timeout': REQUEST_TIMEOUT_SECONDS})
                self.assertIsNotNone(client.retry_config)
                self.assertFalse(client.disable_ssl_verification)
                self.assertIs(self.facade._client(region), client)

    def test_the_version_of_the_api_is_pinned(self):
        # A new version must be chosen on purpose, after checking what it changes
        self.assertEqual(API_VERSION, '2026-10-06')
        self.assertEqual(datetime.date.fromisoformat(API_VERSION).isoformat(), API_VERSION)

    def test_the_lists_exist_in_the_sdk(self):
        collections = {'vpcs': 'VPCCollection', 'subnets': 'SubnetCollection', 'security_groups': 'SecurityGroupCollection',
                       'network_acls': 'NetworkACLCollection', 'instances': 'InstanceCollection',
                       'floating_ips': 'FloatingIPCollection', 'public_gateways': 'PublicGatewayCollection'}
        for name, method in METHODS.items():
            with self.subTest(name):
                parameters = inspect.signature(getattr(ibm_vpc.VpcV1, method)).parameters
                self.assertIn('start', parameters)
                self.assertIn('limit', parameters)
                self.assertIn(name, inspect.signature(getattr(ibm_vpc.vpc_v1, collections[name]).__init__).parameters)

    def test_the_protocols_are_the_ones_of_the_sdk(self):
        import re
        with open(ibm_vpc.vpc_v1.__file__) as sdk_file:
            source = sdk_file.read()
        values = set()
        for enum in re.finditer(r'class ProtocolEnum\(str, Enum\):(.*?)(?=\n    class |\n\nclass )', source, re.S):
            values |= set(re.findall(r"= '([^']+)'", enum.group(1)))
        # The protocols of the load balancers are not the ones of the rules
        values -= {'http', 'https'}
        candidates = values | {f'number_{number}' for number in range(300)}
        self.assertGreater(len(values), 250)
        self.assertEqual({value for value in candidates if is_known_protocol(value)}, values)

    def test_the_request(self):
        import requests
        response = requests.Response()
        response.status_code = 200
        response.headers['Content-Type'] = 'application/json'
        response._content = json.dumps({'vpcs': [{'id': 'vpc-1'}]}).encode()
        client = self.facade._client('eu-de')
        client.http_client.request = mock.Mock(return_value=response)
        facade = self.facade

        async def call():
            with mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly):
                return await facade.get_vpcs('eu-de')

        loop = asyncio.new_event_loop()
        try:
            vpcs = loop.run_until_complete(call())
        finally:
            loop.close()
        self.assertEqual(vpcs, [{'id': 'vpc-1'}])
        client.http_client.request.assert_called_once()
        call_args = client.http_client.request.call_args
        self.assertEqual(call_args.kwargs['method'], 'GET')
        self.assertEqual(call_args.kwargs['url'], 'https://eu-de.iaas.cloud.ibm.com/v1/vpcs')
        self.assertEqual(call_args.kwargs['params'], {'version': API_VERSION, 'generation': 2, 'limit': PAGE_SIZE})
        self.assertEqual(call_args.kwargs['timeout'], REQUEST_TIMEOUT_SECONDS)

    def test_the_regions_of_the_api_are_asked_to_an_endpoint_of_the_sdk(self):
        import requests
        response = requests.Response()
        response.status_code = 200
        response.headers['Content-Type'] = 'application/json'
        # The endpoint that the API gives is not used
        response._content = json.dumps({'regions': [
            {'name': 'eu-de', 'status': 'available', 'endpoint': 'https://other.example.com'},
            {'name': 'x-new', 'status': 'available', 'endpoint': 'https://other.example.com'}]}).encode()
        client = self.facade._client('us-south')
        client.http_client.request = mock.Mock(return_value=response)
        facade = self.facade

        async def call():
            with mock.patch('ScoutSuite.providers.ibm.facade.common.run_concurrently', run_directly):
                return await facade.get_api_regions()

        loop = asyncio.new_event_loop()
        try:
            names = loop.run_until_complete(call())
        finally:
            loop.close()
        self.assertEqual(names, ['eu-de', 'x-new'])
        client.http_client.request.assert_called_once()
        call_args = client.http_client.request.call_args
        self.assertEqual(call_args.kwargs['url'], 'https://us-south.iaas.cloud.ibm.com/v1/regions')
        self.assertEqual(call_args.kwargs['params'], {'version': API_VERSION, 'generation': 2})
        self.assertEqual(self.facade.errors, {})
        # Only the clients of the SDK exist
        self.assertEqual(list(self.facade._clients), ['us-south'])


class TestVPCResources(AsyncVPCTestCase):

    async def test_the_resources(self):
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual(sorted(vpc['regions']), ['r1', 'r2'])
        self.assertEqual(vpc['regions']['r1'], {
            'id': 'r1', 'name': 'r1', 'status': 'scanned', 'vpcs_count': 1, 'subnets_count': 1,
            'security_groups_count': 4, 'network_acls_count': 4, 'instances_count': 4, 'floating_ips_count': 5,
            'public_gateways_count': 1})
        self.assertEqual(vpc['regions']['r2']['status'], 'scanned')
        self.assertEqual(vpc['regions']['r2']['vpcs_count'], 0)
        for name, count in (('vpcs', 1), ('subnets', 1), ('security_groups', 4), ('network_acls', 4), ('instances', 4),
                            ('floating_ips', 5), ('public_gateways', 1), ('regions', 2), ('access_errors', 0)):
            self.assertEqual(vpc[name + '_count'], count, name)
            self.assertEqual(len(vpc[name]), count, name)
        self.assertEqual(vpc['vpcs']['vpc-1']['default_security_group_id'], 'sg-default')
        self.assertEqual(vpc['vpcs']['vpc-1']['default_network_acl_id'], 'acl-default')
        subnet = vpc['subnets']['subnet-1']
        self.assertEqual((subnet['vpc_id'], subnet['zone'], subnet['network_acl_id'], subnet['public_gateway_id'],
                          subnet['region']), ('vpc-1', 'r1-1', 'acl-default', 'pgw-1', 'r1'))
        self.assertEqual(vpc['public_gateways']['pgw-1']['floating_ip_address'], '169.1.1.3')
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_security_groups(self):
        groups = (await self.fetch_provider()).services['vpc']['security_groups']
        self.assertEqual({name: (group['is_default'], group['unused'], group['internet_exposure']['all'],
                                 group['internet_exposure']['sensitive'],
                                 group['internet_exposure']['inbound_from_internet'])
                          for name, group in groups.items()},
                         {'sg-default': (True, False, False, False, False), 'sg-all': (False, True, True, False, True),
                          'sg-ssh': (False, False, False, True, True), 'sg-private': (False, False, False, False, False)})
        self.assertEqual(groups['sg-ssh']['internet_exposure']['sensitive_ports'], ['tcp/22 (SSH)'])
        self.assertEqual(groups['sg-ssh']['internet_exposure']['rules'], ['r-ssh'])
        self.assertEqual(groups['sg-ssh']['rules_count'], 2)
        self.assertTrue(all(group['rules_understood'] for group in groups.values()))
        self.assertEqual(groups['sg-default']['targets'], [{'id': 'nic-1', 'name': 'nic-1', 'type': 'network_interface'}])
        self.assertEqual(groups['sg-private']['rules']['r-sg']['remote_type'], 'security_group')
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_network_acls(self):
        acls = (await self.fetch_provider()).services['vpc']['network_acls']
        self.assertEqual({name: (acl['is_default'], acl['internet_exposure']['all'], acl['internet_exposure']['sensitive'],
                                 acl['internet_exposure']['inbound_from_internet'])
                          for name, acl in acls.items()},
                         {'acl-default': (True, True, False, True), 'acl-shadowed': (False, False, False, False),
                          'acl-ssh': (False, False, True, True), 'acl-private': (False, False, False, False)})
        # The rules are in the order of evaluation, not in the order that the API returned them
        self.assertEqual({rule['id']: rule['order'] for rule in acls['acl-default']['rules'].values()},
                         {'allow-in': 1, 'allow-out': 2})
        self.assertEqual(acls['acl-default']['subnets'], [{'id': 'subnet-1', 'name': 'subnet-1'}])
        self.assertEqual(acls['acl-shadowed']['rules']['allow-ssh']['internet_ingress'], 'never_matches')
        self.assertEqual(acls['acl-ssh']['internet_exposure']['sensitive_ports'], ['tcp/22 (SSH)'])
        self.assertEqual(acls['acl-ssh']['rules']['allow-range']['ports'], '20-25')
        self.assertTrue(all(acl['internet_exposure']['evaluated'] for acl in acls.values()))
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_instances_and_their_floating_ips(self):
        vpc = (await self.fetch_provider()).services['vpc']
        instances = vpc['instances']
        self.assertEqual({name: (instance['has_floating_ip'], [fip['id'] for fip in instance['floating_ips']],
                                 [group['id'] for group in instance['security_groups']])
                          for name, instance in instances.items()},
                         {'inst-1': (True, ['fip-1'], ['sg-default']),
                          # Through the virtual network interface of the attachment
                          'inst-3': (True, ['fip-2'], ['sg-private']),
                          'inst-2': (False, [], ['sg-ssh']),
                          # No floating IP: the one of the bare metal server interface is not the one of this instance
                          'inst-4': (False, [], [])})
        floating_ips = vpc['floating_ips']
        self.assertEqual({name: (fip['target_type'], fip['instance_id']) for name, fip in floating_ips.items()},
                         {'fip-1': ('network_interface', 'inst-1'),
                          'fip-2': ('virtual_network_interface', 'inst-3'),
                          'fip-3': ('public_gateway', None),
                          'fip-4': ('network_interface', None),
                          'fip-5': (None, None)})
        self.assertEqual(instances['inst-1']['floating_ips'][0]['address'], '169.1.1.1')
        self.assertEqual(floating_ips['fip-1']['instance_name'], 'inst one')
        # Only what is on the interface of something that is not an instance that was read is unlinked: not the instances,
        # the public gateway (outbound only), and the floating IP that is not attached
        self.assertEqual({name: (fip['unlinked'], fip['owner_status']) for name, fip in floating_ips.items()},
                         {'fip-1': (False, 'instance'), 'fip-2': (False, 'instance'), 'fip-3': (False, None),
                          'fip-4': (True, 'not_an_instance'), 'fip-5': (False, None)})

    async def test_the_owner_of_a_floating_ip_is_unknown_if_the_instances_could_not_be_read(self):
        self.clients['r1'] = make_client(world(), {'list_instances': denied})
        provider = await self.fetch_provider()
        floating_ips = provider.services['vpc']['floating_ips']
        self.assertEqual({name: (fip['unlinked'], fip['owner_status']) for name, fip in floating_ips.items()},
                         {'fip-1': (True, 'unknown'), 'fip-2': (True, 'unknown'), 'fip-3': (False, None),
                          'fip-4': (True, 'unknown'), 'fip-5': (False, None)})
        findings = self.analyze(provider)
        self.assertEqual(findings['vpc-floating-ip-without-instance'],
                         ['vpc.floating_ips.fip-1.unlinked', 'vpc.floating_ips.fip-2.unlinked',
                          'vpc.floating_ips.fip-4.unlinked'])
        self.assertEqual(findings['vpc-incomplete-data'], ['vpc.access_errors.r1_instances.reason'])

    async def test_a_floating_ip_on_an_interface_of_an_instance_that_was_not_returned_is_flagged(self):
        # The list leaves out an instance that the identity cannot view, without an error: its interface has the same type
        # as the one of a bare metal server, and it cannot be told from it
        pages = world()
        instances = [[item for item in page if item['id'] != 'inst-1'] for page in pages['instances']]
        self.clients['r1'] = make_client(pages, {'list_instances': paged('instances', instances)})
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertNotIn('inst-1', vpc['instances'])
        self.assertEqual(vpc['floating_ips']['fip-1']['target_type'], 'network_interface')
        self.assertEqual({name: (fip['unlinked'], fip['owner_status']) for name, fip in vpc['floating_ips'].items()},
                         {'fip-1': (True, 'not_an_instance'), 'fip-2': (False, 'instance'), 'fip-3': (False, None),
                          'fip-4': (True, 'not_an_instance'), 'fip-5': (False, None)})
        self.assertEqual(self.analyze(provider)['vpc-floating-ip-without-instance'],
                         ['vpc.floating_ips.fip-1.unlinked', 'vpc.floating_ips.fip-4.unlinked'])

    async def test_a_list_with_missing_items_is_incomplete_data(self):
        pages = [[{'id': 'pgw-1', 'name': 'one'}], [{'id': 'pgw-3', 'name': 'three'}]]
        self.clients['r1'] = make_client(world(), {'list_public_gateways': paged('public_gateways', pages, 3)})
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual(sorted(vpc['public_gateways']), ['pgw-1', 'pgw-3'])
        self.assertEqual(vpc['regions']['r1']['status'], 'incomplete')
        self.assertEqual(vpc['access_errors']['r1_public_gateways']['partial'], True)
        self.assertEqual(self.analyze(provider)['vpc-incomplete-data'], ['vpc.access_errors.r1_public_gateways.reason'])
        self.assertEqual(len(ERRORS_LIST), 1)

    async def test_the_regions_that_are_chosen(self):
        provider = await self.fetch_provider(regions=['r1'])
        self.assertEqual(sorted(provider.services['vpc']['regions']), ['r1'])
        self.assertEqual(self.clients['r2'].calls, [])
        # The regions that are chosen are read without asking the API for the regions
        self.assertEqual(self.clients['r1'].calls_of('list_regions'), [])
        self.assertEqual(len(provider.services['vpc']['vpcs']), 1)
        self.assertEqual(provider.services['vpc']['access_errors'], {})
        self.assertEqual(ERRORS_LIST, [])

    async def test_the_regions_that_are_excluded(self):
        provider = await self.fetch_provider(excluded_regions=['r1'])
        self.assertEqual(sorted(provider.services['vpc']['regions']), ['r2'])
        self.assertEqual(calls_of_the_lists(self.clients['r1']), [])
        self.assertEqual(provider.services['vpc']['vpcs'], {})
        self.assertEqual(ERRORS_LIST, [])

    async def test_a_region_that_is_excluded_is_not_read_even_if_it_is_chosen(self):
        provider = await self.fetch_provider(regions=['r1', 'r2'], excluded_regions=['r2'])
        self.assertEqual(sorted(provider.services['vpc']['regions']), ['r1'])
        self.assertEqual(self.clients['r2'].calls, [])

    async def test_a_region_that_is_not_known_is_an_error(self):
        provider = await self.fetch_provider(regions=['r1', 'nowhere'], excluded_regions=['typo'])
        vpc = provider.services['vpc']
        self.assertEqual(sorted(vpc['regions']), ['r1'])
        self.assertEqual(vpc['vpcs_count'], 1)
        error = vpc['access_errors']['regions']
        self.assertEqual(error['reason'], 'error')
        self.assertIn('nowhere, typo', error['missing'])
        self.assertEqual(len(ERRORS_LIST), 1)
        self.assertIn('nowhere, typo', ERRORS_LIST[0]['exception'])
        self.assertIn('vpc.access_errors.regions.reason', self.analyze(provider)['vpc-incomplete-data'])

    async def test_only_regions_that_are_not_known_read_nothing(self):
        provider = await self.fetch_provider(regions=['nowhere'])
        vpc = provider.services['vpc']
        # It does not fall back to all the regions
        self.assertEqual((vpc['regions'], vpc['vpcs']), ({}, {}))
        self.assertEqual(self.clients['r1'].calls, [])
        self.assertEqual(sorted(vpc['access_errors']), ['regions'])

    async def test_a_region_that_fails_does_not_stop_the_others(self):
        self.clients['r1'] = make_client(world(), {method: denied_in_a_region for method in METHODS.values()})
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual({name: region['status'] for name, region in vpc['regions'].items()},
                         {'r1': 'failed', 'r2': 'scanned'})
        self.assertEqual(sorted(vpc['access_errors']), sorted(f'r1_{name}' for name in METHODS))
        self.assertEqual(len(vpc['vpcs']), 0)
        self.assertEqual(len(self.clients['r2'].calls), len(METHODS))
        self.assertEqual(len(self.clients['r1'].calls_of('list_regions')), 1)
        error = vpc['access_errors']['r1_vpcs']
        self.assertEqual((error['reason'], error['http_status'], error['name']), ('error', 500, 'VPCs (r1)'))
        self.assertEqual(len(ERRORS_LIST), len(METHODS))
        self.assertNotIn(SECRET, str(ERRORS_LIST))

    async def test_a_region_whose_client_cannot_be_created_does_not_stop_the_others(self):
        self.clients['r2'] = RuntimeError('cannot create the client')
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual({name: region['status'] for name, region in vpc['regions'].items()},
                         {'r1': 'scanned', 'r2': 'failed'})
        self.assertEqual(vpc['vpcs_count'], 1)
        self.assertEqual(len(vpc['access_errors']), len(METHODS))

    async def test_a_list_that_cannot_be_read_does_not_become_a_pass(self):
        self.clients['r1'] = make_client(world(), {'list_floating_ips': denied})
        vpc = (await self.fetch_provider()).services['vpc']
        self.assertEqual(vpc['regions']['r1']['status'], 'incomplete')
        error = vpc['access_errors']['r1_floating_ips']
        self.assertEqual(error['reason'], 'access_denied')
        self.assertIn('is.floating-ip.floating-ip.list', error['required_access'])
        # Not known, and not False
        self.assertTrue(all(instance['has_floating_ip'] is None for instance in vpc['instances'].values()))
        self.assertEqual(vpc['security_groups']['sg-all']['unused'], True)

    async def test_the_default_resources_are_not_known_if_the_vpcs_cannot_be_read(self):
        self.clients['r1'] = make_client(world(), {'list_vpcs': denied})
        vpc = (await self.fetch_provider()).services['vpc']
        self.assertTrue(all(group['is_default'] is None and group['unused'] is None
                            for group in vpc['security_groups'].values()))
        self.assertTrue(all(acl['is_default'] is None for acl in vpc['network_acls'].values()))
        self.assertEqual(vpc['security_groups']['sg-all']['internet_exposure']['all'], True)

    async def test_the_default_security_group_is_not_unused_even_if_nothing_uses_it(self):
        pages = world()
        pages['security_groups'][0][0]['targets'] = []
        self.clients['r1'] = make_client(pages)
        groups = (await self.fetch_provider()).services['vpc']['security_groups']
        self.assertEqual({name: group['unused'] for name, group in groups.items() if not group['targets']},
                         {'sg-default': False, 'sg-all': True})

    async def test_the_security_groups_whose_targets_are_not_given_are_not_known_to_be_unused(self):
        pages = world()
        for group in pages['security_groups'][0]:
            del group['targets']
        self.clients['r1'] = make_client(pages)
        groups = (await self.fetch_provider()).services['vpc']['security_groups']
        self.assertTrue(all(group['unused'] is None for group in groups.values()))

    async def test_the_rules_that_cannot_be_understood_are_an_error(self):
        pages = world()
        pages['security_groups'][0][1]['rules'].append({'id': 'r-new', 'direction': 'inbound', 'protocol': 'tcp'})
        pages['network_acls'][0][2]['rules'][0]['action'] = 'maybe'
        pages['network_acls'][0][3]['rules'] = [acl_rule('a'), acl_rule('b')]
        self.clients['r1'] = make_client(pages)
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertFalse(vpc['security_groups']['sg-all']['rules_understood'])
        self.assertEqual(vpc['security_groups']['sg-all']['rules_count'], 1)
        # What is understood of the rules is used
        self.assertTrue(vpc['security_groups']['sg-all']['internet_exposure']['all'])
        # One rule that is not understood, or an order that is not known: nothing can be said of the ACL
        for name in ('acl-ssh', 'acl-private'):
            acl = vpc['network_acls'][name]
            self.assertFalse(acl['rules_understood'], name)
            self.assertFalse(acl['internet_exposure']['evaluated'], name)
            self.assertFalse(acl['internet_exposure']['inbound_from_internet'], name)
        self.assertEqual(sorted(vpc['access_errors']), ['r1_network_acls', 'r1_security_groups'])
        self.assertEqual(vpc['access_errors']['r1_network_acls']['reason'], 'error')
        self.assertEqual(sorted(self.analyze(provider)['vpc-incomplete-data']),
                         ['vpc.access_errors.r1_network_acls.reason', 'vpc.access_errors.r1_security_groups.reason'])

    async def test_a_rule_with_a_protocol_that_is_not_known_is_an_error(self):
        pages = world()
        pages['security_groups'][0][1]['rules'].append(sg_rule('r-new', protocol='future_protocol'))
        pages['network_acls'][0][3]['rules'] = [tcp_rule('allow-10', 'allow', ports=(22, 22), source='10.0.0.0/8'),
                                                acl_rule('allow-new', 'allow', protocol='future_protocol')]
        pages['network_acls'][0][3]['rules'][0]['before'] = {'id': 'allow-new'}
        self.clients['r1'] = make_client(pages)
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertFalse(vpc['security_groups']['sg-all']['rules_understood'])
        self.assertFalse(vpc['network_acls']['acl-private']['rules_understood'])
        self.assertFalse(vpc['network_acls']['acl-private']['internet_exposure']['evaluated'])
        self.assertEqual(sorted(vpc['access_errors']), ['r1_network_acls', 'r1_security_groups'])
        self.assertEqual(len(ERRORS_LIST), 2)
        self.assertEqual(sorted(self.analyze(provider)['vpc-incomplete-data']),
                         ['vpc.access_errors.r1_network_acls.reason', 'vpc.access_errors.r1_security_groups.reason'])

    async def test_the_items_without_an_id_are_ignored(self):
        pages = world()
        pages['vpcs'][0].extend([{'name': 'no id'}, 'not a vpc', None])
        self.clients['r1'] = make_client(pages)
        self.assertEqual(sorted((await self.fetch_provider()).services['vpc']['vpcs']), ['vpc-1'])


class TestVPCRegions(AsyncVPCTestCase):
    """
    Without a choice, the regions are the ones of the SDK that the API lists. The SDK has regions that are not usable.
    """

    def setUp(self):
        super().setUp()
        # The SDK knows 'r3', and the API does not list it
        self.endpoints['r3'] = 'https://r3.iaas.cloud.ibm.com/v1'
        self.clients['r3'] = make_client()

    async def test_the_regions_that_the_api_does_not_list_are_skipped_and_logged(self):
        with self.assertLogs(level='INFO') as logs:
            provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual(sorted(vpc['regions']), ['r1', 'r2'])
        self.assertEqual(self.clients['r3'].calls, [])
        self.assertEqual(vpc['access_errors'], {})
        self.assertEqual(ERRORS_LIST, [])
        self.assertEqual(len(self.clients['r1'].calls_of('list_regions')), 1)
        self.assertTrue(any('r3' in message and 'does not list' in message for message in logs.output), logs.output)
        # Not an error: the finding of the incomplete data has nothing
        self.assertEqual(self.analyze(provider)['vpc-incomplete-data'], [])

    async def test_a_region_that_the_api_lists_and_the_sdk_does_not_know_is_an_error(self):
        self.clients['r1'] = make_client(world(), api_regions=('r1', 'r2', 'r4'))
        provider = await self.fetch_provider()
        vpc = provider.services['vpc']
        self.assertEqual(sorted(vpc['regions']), ['r1', 'r2'])
        error = vpc['access_errors']['regions_not_scanned']
        self.assertEqual(error['reason'], 'error')
        self.assertIn('r4', error['missing'])
        self.assertIn('not scanned', error['missing'])
        self.assertEqual(list(vpc['access_errors']), ['regions_not_scanned'])
        self.assertEqual(len(ERRORS_LIST), 1)
        self.assertIn('r4', ERRORS_LIST[0]['exception'])
        self.assertEqual(self.analyze(provider)['vpc-incomplete-data'], ['vpc.access_errors.regions_not_scanned.reason'])

    async def test_a_region_that_is_excluded_is_not_an_error(self):
        self.clients['r1'] = make_client(world(), api_regions=('r1', 'r2', 'r4'))
        provider = await self.fetch_provider(excluded_regions=['r4'])
        self.assertEqual(provider.services['vpc']['access_errors'], {})
        self.assertEqual(sorted(provider.services['vpc']['regions']), ['r1', 'r2'])
        self.assertEqual(ERRORS_LIST, [])

    async def test_a_region_that_is_excluded_and_is_not_listed_is_not_logged(self):
        with self.assertLogs(level='INFO') as logs:
            # assertLogs needs one message
            logging.getLogger().info('start')
            provider = await self.fetch_provider(excluded_regions=['r3'])
        self.assertEqual(provider.services['vpc']['access_errors'], {})
        self.assertFalse(any('r3' in message for message in logs.output), logs.output)

    async def test_a_region_that_is_chosen_is_read_even_if_the_api_does_not_list_it(self):
        self.clients['r3'] = make_client(overrides={method: denied for method in METHODS.values()})
        provider = await self.fetch_provider(regions=['r3'])
        vpc = provider.services['vpc']
        self.assertEqual({name: region['status'] for name, region in vpc['regions'].items()}, {'r3': 'failed'})
        self.assertEqual(len(self.clients['r3'].calls), len(METHODS))
        # The failure is reported
        self.assertEqual(sorted(vpc['access_errors']), sorted(f'r3_{name}' for name in METHODS))
        self.assertEqual({error['reason'] for error in vpc['access_errors'].values()}, {'access_denied'})
        # The API was not asked for the regions
        self.assertEqual(self.clients['r1'].calls, [])
        self.assertEqual(len(ERRORS_LIST), len(METHODS))

    async def test_if_the_regions_of_the_api_cannot_be_read_those_of_the_sdk_are_used(self):
        for name, handler in (('denied', denied), ('empty', lambda **kwargs: {'regions': []})):
            with self.subTest(name):
                ERRORS_LIST.clear()
                self.clients['r1'] = make_client(world(), {'list_regions': handler})
                provider = await self.fetch_provider()
                vpc = provider.services['vpc']
                self.assertEqual(sorted(vpc['regions']), ['r1', 'r2', 'r3'])
                error = vpc['access_errors']['regions_list']
                self.assertEqual(error['name'], 'Regions of the API')
                self.assertEqual(error['reason'], 'access_denied' if name == 'denied' else 'error')
                self.assertIn('regions of the SDK were used', error['missing'])
                self.assertEqual(list(vpc['access_errors']), ['regions_list'])
                self.assertEqual(len(ERRORS_LIST), 1)
                self.assertEqual(self.analyze(provider)['vpc-incomplete-data'], ['vpc.access_errors.regions_list.reason'])

    async def test_the_regions_of_the_sdk_that_fail_are_reported_if_the_api_cannot_be_read(self):
        self.clients['r1'] = make_client(world(), {'list_regions': denied})
        self.clients['r3'] = make_client(overrides={method: denied for method in METHODS.values()})
        vpc = (await self.fetch_provider()).services['vpc']
        self.assertEqual(vpc['regions']['r3']['status'], 'failed')
        self.assertIn('r3_vpcs', vpc['access_errors'])

    async def test_an_excluded_name_that_is_not_known_to_the_api_either_is_an_error(self):
        provider = await self.fetch_provider(excluded_regions=['typo'])
        self.assertEqual(list(provider.services['vpc']['access_errors']), ['regions'])


class TestVPCAccess(AsyncVPCTestCase):

    async def access_errors(self, **kwargs):
        return (await self.fetch_provider(**kwargs)).services['vpc']['access_errors']

    async def test_the_access_to_all_the_resources(self):
        self.assertEqual(await self.access_errors(), {})

    async def test_without_a_policy_the_data_may_be_incomplete(self):
        for name, policies in (('no policy', []), ('another service', [
                policy('p', {'iam_id': IDENTITY}, [ROLE + 'Viewer'], {'accountId': ACCOUNT, 'serviceName': 'iam-identity'})])):
            with self.subTest(name):
                self.policies = policies
                errors = await self.access_errors()
                self.assertEqual(list(errors), ['vpc_access'])
                self.assertEqual(errors['vpc_access']['reason'], 'possibly_incomplete')
                self.assertIn('Viewer role on VPC Infrastructure Services', errors['vpc_access']['required_access'])

    async def test_the_access_that_is_not_known(self):
        self.policies = None
        errors = await self.access_errors()
        self.assertEqual(list(errors), ['vpc_access_unknown'])
        self.assertEqual(errors['vpc_access_unknown']['reason'], 'possibly_incomplete')

    async def test_an_identity_that_is_not_known(self):
        credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id=ACCOUNT)
        self.assertEqual(list(await self.access_errors(credentials=credentials)), ['vpc_access_unknown'])

    async def test_nothing_read_is_not_incomplete(self):
        self.policies = []
        self.assertEqual(await self.access_errors(excluded_regions=['r1', 'r2']), {})

    async def test_the_incomplete_data_is_a_finding(self):
        self.policies = []
        findings = self.analyze(await self.fetch_provider())
        self.assertEqual(findings['vpc-incomplete-data'], ['vpc.access_errors.vpc_access.reason'])
        # The other findings are those of what was returned
        self.assertEqual(findings['vpc-security-group-open-all-to-internet'], [
            'vpc.security_groups.sg-all.internet_exposure.all'])


class TestHasServiceAccess(unittest.TestCase):

    @staticmethod
    def viewer(resource, role=ROLE + 'Viewer'):
        return policy('p', {'iam_id': IDENTITY}, [role], {'accountId': ACCOUNT, **resource})

    def test_the_policies_that_give_the_access(self):
        for name, resource, role in (
                ('the service', {'serviceName': 'is'}, ROLE + 'Viewer'),
                ('a higher role', {'serviceName': 'is'}, ROLE + 'Administrator'),
                ('operator', {'serviceName': 'is'}, ROLE + 'Operator'),
                ('editor', {'serviceName': 'is'}, ROLE + 'Editor'),
                ('all the services', {'serviceType': 'service'}, ROLE + 'Viewer'),
                ('the service and its type', {'serviceName': 'is', 'serviceType': 'service'}, ROLE + 'Viewer')):
            with self.subTest(name):
                self.assertTrue(has_service_access([self.viewer(resource, role)], 'is'))

    def test_the_policies_that_do_not(self):
        for name, resource, role in (
                ('another service', {'serviceName': 'cloud-object-storage'}, ROLE + 'Viewer'),
                ('a service and the one that is needed', {'serviceName': 'cloud-object-storage'}, ROLE + 'Viewer'),
                ('a resource group', {'serviceName': 'is', 'resourceGroupId': 'group'}, ROLE + 'Viewer'),
                ('a resource', {'serviceName': 'is', 'resource': 'vpc-1'}, ROLE + 'Viewer'),
                ('a resource type', {'serviceName': 'is', 'resourceType': 'vpc'}, ROLE + 'Viewer'),
                ('the platform services', {'serviceType': 'platform_service'}, ROLE + 'Viewer'),
                ('the whole account', {}, ROLE + 'Viewer'),
                ('a service role', {'serviceName': 'is'}, SERVICE_ROLE + 'Reader'),
                ('a role that is not enough', {'serviceName': 'is'}, ROLE + 'Reader')):
            with self.subTest(name):
                self.assertFalse(has_service_access([self.viewer(resource, role)], 'is'))
        self.assertFalse(has_service_access([], 'is'))

    def test_a_policy_that_is_not_for_everything_is_not_enough(self):
        policies = {
            'a condition': dict(self.viewer({'serviceName': 'is'}), rule={'key': 'k', 'operator': 'equals', 'value': 'v'}),
            'a deny policy': dict(self.viewer({'serviceName': 'is'}), type='deny'),
        }
        pattern = self.viewer({'serviceName': 'is'})
        pattern['resource']['attributes'][1]['operator'] = 'stringMatch'
        policies['a pattern'] = pattern
        for name, raw in policies.items():
            with self.subTest(name):
                self.assertFalse(has_service_access([raw], 'is'))

    def test_one_policy_among_others(self):
        policies = [self.viewer({'serviceName': 'cloud-object-storage'}), self.viewer({'serviceName': 'is'})]
        self.assertTrue(has_service_access(policies, 'is'))
        self.assertTrue(has_service_access(policies, 'cloud-object-storage'))
        self.assertFalse(has_service_access(policies, 'kms'))


class TestVPCFindings(AsyncVPCTestCase):

    async def test_findings(self):
        findings = self.analyze(await self.fetch_provider())
        self.assertEqual(findings, {
            'vpc-security-group-open-all-to-internet': ['vpc.security_groups.sg-all.internet_exposure.all'],
            'vpc-security-group-open-sensitive-ports-to-internet': [
                'vpc.security_groups.sg-ssh.internet_exposure.sensitive_ports'],
            'vpc-network-acl-open-all-to-internet': ['vpc.network_acls.acl-default.internet_exposure.all'],
            'vpc-network-acl-open-sensitive-ports-to-internet': [
                'vpc.network_acls.acl-ssh.internet_exposure.sensitive_ports'],
            'vpc-default-security-group-allows-internet-inbound': [],
            'vpc-default-network-acl-allows-internet-inbound': [
                'vpc.network_acls.acl-default.internet_exposure.inbound_from_internet'],
            'vpc-instance-has-floating-ip': ['vpc.instances.inst-1.has_floating_ip',
                                             'vpc.instances.inst-3.has_floating_ip'],
            'vpc-security-group-unused': ['vpc.security_groups.sg-all.unused'],
            # The floating IP of the interface that no instance has (a bare metal server). The ones of the instances
            # (also through a virtual network interface), of the public gateway, and the one that is not attached,
            # are not reported
            'vpc-floating-ip-without-instance': ['vpc.floating_ips.fip-4.unlinked'],
            'vpc-incomplete-data': [],
        })
        self.assertEqual(ERRORS_LIST, [])

    async def test_levels(self):
        provider = await self.fetch_provider()
        self.analyze(provider)
        levels = {name: finding['level'] for name, finding in provider.services['vpc']['findings'].items()}
        self.assertEqual({name for name, level in levels.items() if level == 'danger'},
                         {'vpc-security-group-open-all-to-internet',
                          'vpc-security-group-open-sensitive-ports-to-internet'})
        self.assertEqual({level for level in levels.values()}, {'danger', 'warning'})
        self.assertEqual(len(levels), 10)

    async def test_the_default_security_group_that_allows_the_internet(self):
        pages = world()
        pages['security_groups'][0][0]['rules'].append(sg_rule('r-web', port_min=443, port_max=443))
        self.clients['r1'] = make_client(pages)
        findings = self.analyze(await self.fetch_provider())
        self.assertEqual(findings['vpc-default-security-group-allows-internet-inbound'],
                         ['vpc.security_groups.sg-default.internet_exposure.inbound_from_internet'])
        # The other security groups are not the default one
        self.assertEqual(findings['vpc-security-group-open-all-to-internet'],
                         ['vpc.security_groups.sg-all.internet_exposure.all'])

    async def test_the_rules_that_are_never_matched_are_not_a_finding(self):
        findings = self.analyze(await self.fetch_provider())
        for name, items in findings.items():
            self.assertFalse(any('acl-shadowed' in item for item in items), name)

    async def test_what_could_not_be_read_is_not_a_pass(self):
        self.clients['r1'] = make_client(world(), {'list_floating_ips': denied, 'list_vpcs': denied})
        findings = self.analyze(await self.fetch_provider())
        self.assertEqual(findings['vpc-incomplete-data'],
                         ['vpc.access_errors.r1_floating_ips.reason', 'vpc.access_errors.r1_vpcs.reason'])
        self.assertEqual(findings['vpc-instance-has-floating-ip'], [])
        self.assertEqual(findings['vpc-security-group-unused'], [])
        self.assertEqual(findings['vpc-default-network-acl-allows-internet-inbound'], [])

    async def test_the_summary_of_the_run(self):
        provider = await self.fetch_provider()
        ruleset = Ruleset(cloud_provider='ibm', environment_name='default', filename='default.json',
                          account_id=provider.account_id)
        ProcessingEngine(ruleset).run(provider)
        provider.preprocessing()
        provider.postprocessing(datetime.datetime.now(), ruleset, {})
        summary = provider.last_run['summary']['vpc']
        self.assertEqual(summary['rules_count'], 10)
        self.assertEqual(summary['max_level'], 'danger')
        self.assertEqual(summary['flagged_items'], 9)
        resources = provider.metadata['security']['vpc']['resources']
        self.assertEqual({name: resource['count'] for name, resource in resources.items()},
                         {'regions': 2, 'vpcs': 1, 'subnets': 1, 'security_groups': 4, 'network_acls': 4, 'instances': 4,
                          'floating_ips': 5, 'public_gateways': 1, 'access_errors': 0})

    def test_the_findings_are_in_the_default_ruleset(self):
        ruleset = Ruleset(cloud_provider='ibm', filename='default.json', rule_type='findings')
        names = sorted(name for name in ruleset.rules if name.startswith('vpc-'))
        files = sorted(os.path.basename(path) for path in glob.glob(os.path.join(
            os.path.dirname(__file__), '..', 'ScoutSuite', 'providers', 'ibm', 'rules', 'findings', 'vpc-*.json')))
        self.assertEqual(names, files)
        self.assertEqual(len(names), 10)
        for name in names:
            with open(os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'providers', 'ibm', 'rules', 'findings',
                                   name)) as finding_file:
                finding = json.load(finding_file)
            self.assertTrue(finding['path'].startswith('vpc.') and finding['path'].endswith('.id'), name)
            self.assertEqual(finding['conditions'][0], 'and', name)
            for condition in finding['conditions'][1:]:
                self.assertTrue(condition[0].startswith(finding['path']), name)
            for key in ('description', 'rationale', 'remediation', 'dashboard_name', 'id_suffix'):
                self.assertTrue(finding[key], (name, key))
            self.assertTrue(all(url.startswith('https://') for url in finding['references']), name)

    def test_the_network_acl_findings_say_how_the_rules_are_evaluated(self):
        for name in ('vpc-network-acl-open-all-to-internet', 'vpc-network-acl-open-sensitive-ports-to-internet',
                     'vpc-default-network-acl-allows-internet-inbound'):
            path = os.path.join(os.path.dirname(__file__), '..', 'ScoutSuite', 'providers', 'ibm', 'rules', 'findings',
                                name + '.json')
            with open(path) as finding_file:
                rationale = json.load(finding_file)['rationale']
            self.assertIn('stateless', rationale, name)
            self.assertIn('in order', rationale, name)

    def test_the_partials_only_use_the_syntax_of_the_bundled_handlebars(self):
        # Handlebars 3.0.0 cannot parse {{../@key}}: the page would be blank. {{@../key}} is the syntax to use.
        for path in glob.glob(os.path.join(PARTIALS_DIR, '*.html')):
            with open(path) as partial:
                self.assertNotIn('../@', partial.read(), path)

    def test_every_resource_has_a_page(self):
        resources = IBMProvider(credentials=IBMCredentials(FakeAuthenticator(SECRET))).metadata['security']['vpc']['resources']
        self.assertEqual(sorted(resources), sorted(list(METHODS) + ['regions', 'access_errors']))
        for name, resource in resources.items():
            with self.subTest(name):
                self.assertEqual(resource['path'], f'services.vpc.{name}')
                with open(os.path.join(PARTIALS_DIR, f'services.vpc.{name}.html')) as partial:
                    self.assertIn(f'vpc.{name}.', partial.read())


class TestVPCReport(VPCFixtures, unittest.TestCase):
    """
    Runs Scout, with the fake clients, to the report.
    """

    def run_scout(self, report_dir, **kwargs):
        from ScoutSuite.__main__ import run
        # run() closes its event loop, and other tests can leave none set
        asyncio.set_event_loop(asyncio.new_event_loop())
        strategy = mock.MagicMock()
        strategy.authenticate.return_value = self.credentials
        with mock.patch('ScoutSuite.__main__.get_authentication_strategy', return_value=strategy):
            return run(provider='ibm', ibm_api_key=SECRET, report_dir=report_dir, no_browser=True, force_write=True,
                       quiet=True, skipped_services=['iam', 'cos'], **kwargs)

    def read_report(self, report_dir):
        files = [os.path.join(root, name) for root, _, names in os.walk(report_dir) for name in names]
        [results_path] = [path for path in files if os.path.basename(path).startswith('scoutsuite_results')]
        with open(results_path) as results_file:
            text = results_file.read()
        results = json.JSONDecoder().raw_decode(text[text.index('{'):])[0]
        for path in files:
            with open(path, 'rb') as report_file:
                self.assertNotIn(SECRET.encode(), report_file.read(), path)
        return results, files

    def test_report(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(report_dir)
            results, files = self.read_report(report_dir)
        self.assertEqual(code, 0)
        self.assertEqual(results['service_list'], ['vpc'])
        vpc = results['services']['vpc']
        finding = vpc['findings']['vpc-security-group-open-sensitive-ports-to-internet']
        self.assertEqual(finding['items'], ['vpc.security_groups.sg-ssh.internet_exposure.sensitive_ports'])
        self.assertEqual(finding['level'], 'danger')
        self.assertEqual(vpc['security_groups']['sg-ssh']['internet_exposure']['sensitive_ports'], ['tcp/22 (SSH)'])
        self.assertEqual(vpc['instances']['inst-1']['floating_ips'][0]['address'], '169.1.1.1')
        self.assertEqual(vpc['regions']['r2']['status'], 'scanned')
        self.assertTrue(any(name.endswith('.html') for name in files))

    def test_the_regions_of_the_command_line(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(report_dir, regions=['r1'])
            results, _ = self.read_report(report_dir)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(results['services']['vpc']['regions']), ['r1'])
        self.assertEqual(self.clients['r2'].calls, [])
        with tempfile.TemporaryDirectory() as report_dir:
            self.assertEqual(self.run_scout(report_dir, excluded_regions=['r1']), 0)
            results, _ = self.read_report(report_dir)
        self.assertEqual(sorted(results['services']['vpc']['regions']), ['r2'])

    def test_a_region_that_is_not_known(self):
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(report_dir, regions=['nowhere'])
            results, _ = self.read_report(report_dir)
        # The run says that errors were handled, and the report says what is missing
        self.assertEqual(code, 200)
        vpc = results['services']['vpc']
        self.assertEqual(vpc['findings']['vpc-incomplete-data']['items'], ['vpc.access_errors.regions.reason'])
        self.assertEqual(vpc['regions'], {})

    def test_the_report_with_missing_data(self):
        self.clients['r1'] = make_client(world(), {'list_network_acls': denied})
        with tempfile.TemporaryDirectory() as report_dir:
            code = self.run_scout(report_dir)
            results, _ = self.read_report(report_dir)
        self.assertEqual(code, 200)
        vpc = results['services']['vpc']
        self.assertEqual(vpc['findings']['vpc-incomplete-data']['items'], ['vpc.access_errors.r1_network_acls.reason'])
        self.assertEqual(vpc['findings']['vpc-network-acl-open-all-to-internet']['items'], [])
        self.assertEqual(vpc['regions']['r1']['status'], 'incomplete')

    def test_the_secrets_are_not_in_the_provider(self):
        provider = IBMProvider(credentials=self.credentials)
        self.assertNotIn(SECRET, json.dumps(ScoutResultEncoder.to_dict(provider)))


if __name__ == '__main__':
    unittest.main()
