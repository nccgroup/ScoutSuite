import json
import os
import unittest

from ScoutSuite.core.conditions import pass_condition


RULE_PATH = os.path.join(
    os.path.dirname(os.path.realpath(__file__)),
    '..',
    'ScoutSuite',
    'providers',
    'azure',
    'rules',
    'findings',
    'appservice-tls-v1-supported.json',
)


def is_flagged(tls_version):
    with open(RULE_PATH) as f:
        rule = json.load(f)
    conditions = rule['conditions']
    assert conditions[0] == 'and'
    return all(
        pass_condition(tls_version, condition[1], condition[2])
        for condition in conditions[1:]
    )


class TestAzureAppServiceTlsRule(unittest.TestCase):
    def test_tls_10_and_11_are_flagged(self):
        self.assertTrue(is_flagged('1.0'))
        self.assertTrue(is_flagged('1.1'))

    def test_tls_12_is_not_flagged(self):
        self.assertFalse(is_flagged('1.2'))

    def test_tls_13_is_not_flagged(self):
        # Regression test for #1682: TLS 1.3 is newer than the
        # recommended 1.2, so it should not be reported.
        self.assertFalse(is_flagged('1.3'))


if __name__ == '__main__':
    unittest.main()
