import unittest
from unittest import mock

from ScoutSuite.providers.aws import provider as aws_provider
from ScoutSuite.providers.aws.provider import AWSProvider


def make_provider():
    provider = AWSProvider.__new__(AWSProvider)
    provider.services = {
        'name': 'test-instance',
        'ec2': {'external_attack_surface': {'1.2.3.4': {}}},
    }
    return provider


class TestCompleteInformationOnEc2AttackSurface(unittest.TestCase):
    def complete(self, current_config):
        provider = make_provider()
        with mock.patch.object(aws_provider, 'print_exception') as print_exception:
            provider._complete_information_on_ec2_attack_surface(
                current_config, ['a', 'b', 'c', 'd'], '1.2.3.4')
        # The helper catches and logs errors, so a regression would
        # show up as print_exception being called rather than raising.
        print_exception.assert_not_called()
        return provider.services['ec2']['external_attack_surface']['1.2.3.4']

    def test_none_association_does_not_crash(self):
        # Regression test for #1648: boto3 can return Association as
        # None, and `'PublicDnsName' in None` raised TypeError, which
        # dropped the EC2 attack surface information for that IP.
        surface = self.complete({'Association': None})
        self.assertEqual(surface['InstanceName'], 'test-instance')
        self.assertNotIn('PublicDnsName', surface)

    def test_missing_association_does_not_crash(self):
        surface = self.complete({})
        self.assertNotIn('PublicDnsName', surface)

    def test_public_dns_name_is_copied_when_present(self):
        surface = self.complete(
            {'Association': {'PublicDnsName': 'ec2-1-2-3-4.example.com'}})
        self.assertEqual(surface['PublicDnsName'], 'ec2-1-2-3-4.example.com')

    def test_none_current_config_does_not_crash(self):
        surface = self.complete(None)
        self.assertNotIn('PublicDnsName', surface)


if __name__ == '__main__':
    unittest.main()
