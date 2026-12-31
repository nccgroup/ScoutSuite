import json
import os
import tempfile
import unittest

from ScoutSuite.core.console import set_logger_configuration
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset


class DummyObject(object):
    pass


def network_policy(name, spec):
    return {
        'data': {
            'apiVersion': 'networking.k8s.io/v1',
            'kind': 'NetworkPolicy',
            'metadata': {'name': name, 'namespace': 'default'},
            'spec': spec,
        }
    }


class TestKubernetesNetworkPolicyIngressRule(unittest.TestCase):
    rule_file = 'networkpolicy-unrestricted-cluster-network-ingress.json'
    rule_key = 'networkpolicy-unrestricted-cluster-network-ingress'

    def setUp(self):
        set_logger_configuration(is_debug=False)

    def _run_rule(self, policies):
        ruleset = {'rules': {self.rule_file: [{'enabled': True, 'level': 'danger'}]}, 'about': 'test'}
        with tempfile.NamedTemporaryFile('wt', delete=False, suffix='.json') as f:
            json.dump(ruleset, f)
            ruleset_file = f.name
        try:
            ruleset = Ruleset(cloud_provider='kubernetes', filename=ruleset_file)
            engine = ProcessingEngine(ruleset)
            provider = DummyObject()
            provider.services = {'network_policy': {'v1-networking-k8s-io': {'resources': policies}}}
            provider.service_list = ['network_policy']
            engine.run(provider)
        finally:
            os.unlink(ruleset_file)
        findings = provider.services['network_policy']['findings']
        return findings[self.rule_key]['items']

    def test_restricted_ingress_is_not_flagged(self):
        policies = {
            '--default--restricted': network_policy('restricted', {
                'podSelector': {},
                'policyTypes': ['Ingress'],
                'ingress': [{
                    'from': [{'podSelector': {'matchLabels': {'app': 'frontend'}}}],
                    'ports': [{'port': 80, 'protocol': 'TCP'}],
                }],
            }),
        }
        self.assertEqual(self._run_rule(policies), [])

    def test_ingress_without_ports_or_peers_is_flagged(self):
        policies = {
            '--default--empty-rule': network_policy('empty-rule', {
                'podSelector': {},
                'policyTypes': ['Ingress'],
                'ingress': [{}],
            }),
            '--default--empty-arrays': network_policy('empty-arrays', {
                'podSelector': {},
                'policyTypes': ['Ingress'],
                'ingress': [{'ports': [], 'from': []}],
            }),
        }
        self.assertEqual(set(self._run_rule(policies)), {
            'network_policy.v1-networking-k8s-io.resources.--default--empty-rule.data.spec.ingress.0',
            'network_policy.v1-networking-k8s-io.resources.--default--empty-arrays.data.spec.ingress.0',
        })

    def test_ingress_with_restricted_and_open_rules_flags_open_rule_only(self):
        policies = {
            '--default--mixed': network_policy('mixed', {
                'podSelector': {},
                'policyTypes': ['Ingress'],
                'ingress': [
                    {'from': [{'namespaceSelector': {}}], 'ports': [{'port': 443}]},
                    {},
                ],
            }),
        }
        self.assertEqual(self._run_rule(policies), [
            'network_policy.v1-networking-k8s-io.resources.--default--mixed.data.spec.ingress.1',
        ])

    def test_empty_ingress_list_and_egress_only_policy_are_not_flagged(self):
        policies = {
            '--default--deny-all': network_policy('deny-all', {
                'podSelector': {},
                'policyTypes': ['Ingress'],
                'ingress': [],
            }),
            '--default--egress-only': network_policy('egress-only', {
                'podSelector': {},
                'policyTypes': ['Egress'],
                'egress': [{'to': [{'podSelector': {}}]}],
            }),
        }
        self.assertEqual(self._run_rule(policies), [])
