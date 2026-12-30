import asyncio
import base64
import contextlib
import importlib.util
import io
import json
import logging
import os
import sys
import tempfile
import unittest
import warnings
from unittest import mock

from ScoutSuite.core.cli_parser import ScoutSuiteArgumentParser
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.output.result_encoder import ScoutResultEncoder
from ScoutSuite.providers import get_provider_object
from ScoutSuite.providers.base.authentication_strategy import AuthenticationException
from ScoutSuite.providers.base.authentication_strategy_factory import get_authentication_strategy
from ScoutSuite.providers.ibm.authentication_strategy import IBMAuthenticationStrategy, IBMCredentials
from ScoutSuite.providers.ibm.provider import IBMProvider
from ScoutSuite.providers.ibm.resources.base import IBMResources
from ScoutSuite.providers.ibm.services import IBMServicesConfig
from ScoutSuite.utils import format_provider_code

IBM_SDK_AVAILABLE = importlib.util.find_spec('ibm_cloud_sdk_core') is not None
SECRET = 'test-secret-value-that-must-never-be-reported'


def make_token(claims):
    def encode(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')

    return '.'.join([encode({'alg': 'none'}), encode(claims), 'signature'])


def parse(*args):
    return ScoutSuiteArgumentParser().parse_args(['ibm', *args])


class TestIBMCommandLine(unittest.TestCase):

    def test_defaults(self):
        args = parse()
        self.assertEqual(args.provider, 'ibm')
        self.assertIsNone(args.ibm_api_key)
        self.assertIsNone(args.ibm_trusted_profile_id)
        self.assertIsNone(args.ibm_account_id)
        self.assertEqual(args.regions, [])
        self.assertEqual(args.excluded_regions, [])

    def test_regions_arguments(self):
        args = parse('--regions', 'us-south', 'eu-de', '--exclude-regions', 'jp-tok')
        self.assertEqual(args.regions, ['us-south', 'eu-de'])
        self.assertEqual(args.excluded_regions, ['jp-tok'])

    def test_trusted_profile_arguments(self):
        args = parse('--trusted-profile-name', 'profile', '--cr-token-file', '/tmp/token', '--account-id', 'abc')
        self.assertEqual(args.ibm_trusted_profile_name, 'profile')
        self.assertEqual(args.ibm_cr_token_file, '/tmp/token')
        self.assertEqual(args.ibm_account_id, 'abc')

    def test_invalid_combinations(self):
        for arguments in (['--api-key', 'k', '--trusted-profile-id', 'p'],
                          ['--api-key', 'k', '--trusted-profile-name', 'p'],
                          ['--trusted-profile-id', 'p', '--trusted-profile-name', 'n'],
                          ['--vpc-instance'],
                          ['--cr-token-file', '/tmp/token'],
                          ['--trusted-profile-id', 'p', '--vpc-instance', '--cr-token-file', '/tmp/token']):
            with self.subTest(arguments=arguments):
                with mock.patch('sys.stderr'):
                    with self.assertRaises(SystemExit):
                        parse(*arguments)

    def test_other_providers_do_not_get_ibm_arguments(self):
        args = ScoutSuiteArgumentParser().parse_args(['oci'])
        self.assertEqual(args.provider, 'oci')
        self.assertFalse(hasattr(args, 'ibm_api_key'))


class TestIBMRegistration(unittest.TestCase):

    def test_provider_is_registered(self):
        self.assertIs(get_provider_object('ibm'), IBMProvider)
        self.assertIsInstance(get_authentication_strategy('ibm'), IBMAuthenticationStrategy)

    def test_provider_name_is_formatted(self):
        self.assertEqual(format_provider_code('ibm'), 'IBM Cloud')


class TestIBMResources(unittest.TestCase):

    def test_fetch_all_accepting_kwargs_is_allowed(self):
        class Global(IBMResources):
            async def fetch_all(self, **kwargs):
                pass

        class GlobalWithExtraArguments(IBMResources):
            async def fetch_all(self, partition=None, **kwargs):
                pass

        self.assertTrue(issubclass(Global, IBMResources))
        self.assertTrue(issubclass(GlobalWithExtraArguments, IBMResources))

    def test_fetch_all_without_kwargs_is_rejected(self):
        with self.assertRaises(TypeError):
            class Bad(IBMResources):
                async def fetch_all(self, regions=None):
                    pass


class TestIBMAuthenticationStrategy(unittest.TestCase):

    def test_sdk_not_installed(self):
        with mock.patch.dict(sys.modules, {'ibm_cloud_sdk_core.authenticators': None}):
            with self.assertRaises(AuthenticationException) as context:
                IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        self.assertIn('Python 3.11', str(context.exception))
        self.assertNotIn(SECRET, str(context.exception))

    def test_account_id_from_token(self):
        get_account_id = IBMAuthenticationStrategy._get_account_id
        self.assertEqual(get_account_id(make_token({'account': {'bss': 'abc123'}})), 'abc123')
        for invalid in (None, '', 'not-a-token', 'a.b.c', make_token({}), make_token({'account': 'x'})):
            with self.subTest(token=invalid):
                self.assertIsNone(get_account_id(invalid))

    def test_iam_id_from_token(self):
        get_iam_id = IBMAuthenticationStrategy._get_iam_id
        self.assertEqual(get_iam_id(make_token({'iam_id': 'iam-ServiceId-1'})), 'iam-ServiceId-1')
        for invalid in (None, '', 'not-a-token', 'a.b.c', make_token({}), make_token({'iam_id': 5})):
            with self.subTest(token=invalid):
                self.assertIsNone(get_iam_id(invalid))
        self.assertIsNone(IBMCredentials(object()).iam_id)


@contextlib.contextmanager
def sdk_authenticator(name, token=None, error=None):
    """
    Replaces an IBM SDK authenticator class. autospec makes the mock reject constructor arguments that the real
    class does not accept.
    """
    with mock.patch(f'ibm_cloud_sdk_core.authenticators.{name}', autospec=True) as authenticator_class:
        authenticator = authenticator_class.return_value
        authenticator.token_manager = mock.MagicMock()
        if error:
            authenticator.token_manager.get_token.side_effect = error
        else:
            authenticator.token_manager.get_token.return_value = token
        yield authenticator_class


@unittest.skipUnless(IBM_SDK_AVAILABLE, 'The IBM Cloud SDK requires Python 3.11 or later')
class TestIBMAuthenticationStrategyWithSDK(unittest.TestCase):

    def test_api_key_argument(self):
        with sdk_authenticator('IAMAuthenticator', make_token({'account': {'bss': 'acct1'}})) as iam:
            credentials = IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        iam.assert_called_once_with(SECRET)
        self.assertIsInstance(credentials, IBMCredentials)
        self.assertIs(credentials.authenticator, iam.return_value)
        self.assertEqual(credentials.account_id, 'acct1')

    def test_the_iam_id_of_the_token_is_in_the_credentials(self):
        with sdk_authenticator('IAMAuthenticator', make_token({'account': {'bss': 'acct1'}, 'iam_id': 'IBMid-1'})):
            credentials = IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        self.assertEqual(credentials.iam_id, 'IBMid-1')

    def test_api_key_environment_variable(self):
        with mock.patch.dict(os.environ, {'IBMCLOUD_API_KEY': SECRET}):
            with sdk_authenticator('IAMAuthenticator', make_token({'account': {'bss': 'acct1'}})) as iam:
                IBMAuthenticationStrategy().authenticate()
        iam.assert_called_once_with(SECRET)

    def test_matching_account_id(self):
        with sdk_authenticator('IAMAuthenticator', make_token({'account': {'bss': 'acct1'}})):
            credentials = IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET, ibm_account_id='acct1')
        self.assertEqual(credentials.account_id, 'acct1')

    def test_account_id_that_differs_from_the_token_is_rejected(self):
        with sdk_authenticator('IAMAuthenticator', make_token({'account': {'bss': 'acct1'}})):
            with self.assertRaises(AuthenticationException) as context:
                IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET, ibm_account_id='other')
        self.assertIn('--account-id other', str(context.exception))
        self.assertIn('acct1', str(context.exception))
        self.assertNotIn(SECRET, str(context.exception))

    def test_account_id_is_used_when_the_token_has_none(self):
        with sdk_authenticator('IAMAuthenticator', make_token({})):
            credentials = IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET, ibm_account_id='given')
        self.assertEqual(credentials.account_id, 'given')

    def test_no_account_id_at_all(self):
        with sdk_authenticator('IAMAuthenticator', make_token({})):
            credentials = IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        self.assertIsNone(credentials.account_id)

    def test_no_credentials(self):
        with mock.patch.dict(os.environ, clear=True):
            with self.assertRaises(AuthenticationException) as context:
                IBMAuthenticationStrategy().authenticate()
        self.assertIn('IBMCLOUD_API_KEY', str(context.exception))

    def test_trusted_profile_with_container_token(self):
        with tempfile.TemporaryDirectory() as directory:
            token_file = os.path.join(directory, 'token')
            with open(token_file, 'w') as f:
                f.write('compute-resource-token')
            with sdk_authenticator('ContainerAuthenticator', make_token({'account': {'bss': 'acct1'}})) as container:
                credentials = IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_name='profile',
                                                                       ibm_cr_token_file=token_file)
        container.assert_called_once_with(cr_token_filename=token_file, iam_profile_id=None,
                                          iam_profile_name='profile')
        self.assertEqual(credentials.account_id, 'acct1')

    def test_missing_cr_token_file_is_reported_by_path(self):
        with tempfile.TemporaryDirectory() as directory:
            for path in (os.path.join(directory, 'missing'), directory):  # a missing file, and a directory
                with self.subTest(path=path):
                    with sdk_authenticator('ContainerAuthenticator', make_token({})) as container:
                        with self.assertRaises(AuthenticationException) as context:
                            IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_id='profile-id',
                                                                     ibm_cr_token_file=path)
                    self.assertIn(path, str(context.exception))
                    container.assert_not_called()

    @unittest.skipIf(not hasattr(os, 'geteuid') or os.geteuid() == 0, 'File permissions are not enforced')
    def test_unreadable_cr_token_file_is_reported_by_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'token')
            with open(path, 'w') as f:
                f.write('compute-resource-token')
            os.chmod(path, 0)
            with sdk_authenticator('ContainerAuthenticator', make_token({})):
                with self.assertRaises(AuthenticationException) as context:
                    IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_id='profile-id',
                                                             ibm_cr_token_file=path)
        self.assertIn(path, str(context.exception))

    def test_missing_default_cr_token_files_are_all_reported(self):
        from ibm_cloud_sdk_core.token_managers.container_token_manager import ContainerTokenManager
        with mock.patch('os.path.isfile', return_value=False):
            with sdk_authenticator('ContainerAuthenticator', make_token({})):
                with self.assertRaises(AuthenticationException) as context:
                    IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_id='profile-id')
        for path in (ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME1, ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME2,
                     ContainerTokenManager.DEFAULT_CR_TOKEN_FILENAME3):
            self.assertIn(path, str(context.exception))

    def test_trusted_profile_on_vpc_instance(self):
        with sdk_authenticator('VPCInstanceAuthenticator', make_token({'account': {'bss': 'acct1'}})) as vpc:
            IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_id='profile-id', ibm_vpc_instance=True)
        vpc.assert_called_once_with(iam_profile_id='profile-id', iam_profile_name=None)

    def test_api_key_and_trusted_profile_are_exclusive(self):
        with self.assertRaises(AuthenticationException):
            IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET, ibm_trusted_profile_id='profile-id')

    def test_trusted_profile_id_and_name_are_exclusive(self):
        with self.assertRaises(AuthenticationException) as context:
            IBMAuthenticationStrategy().authenticate(ibm_trusted_profile_id='profile-id',
                                                     ibm_trusted_profile_name='profile', ibm_vpc_instance=True)
        self.assertIn('not both', str(context.exception))

    def test_failure_does_not_leak_secrets(self):
        with sdk_authenticator('IAMAuthenticator', error=RuntimeError(f'rejected {SECRET}')):
            with self.assertRaises(AuthenticationException) as context:
                IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        self.assertNotIn(SECRET, str(context.exception))
        self.assertIn('RuntimeError', str(context.exception))
        # The original exception, which contains the key, must not be chained to the one that is raised
        self.assertIsNone(context.exception.__cause__)
        self.assertTrue(context.exception.__suppress_context__)

    def test_failure_reports_http_status(self):
        from ibm_cloud_sdk_core import ApiException
        # The deprecated attribute "code" of the SDK warns when it is read: the status is read from "status_code"
        with warnings.catch_warnings():
            warnings.simplefilter('error', DeprecationWarning)
            with sdk_authenticator('IAMAuthenticator', error=ApiException(400, message=f'rejected {SECRET}')):
                with self.assertRaises(AuthenticationException) as context:
                    IBMAuthenticationStrategy().authenticate(ibm_api_key=SECRET)
        self.assertNotIn(SECRET, str(context.exception))
        self.assertEqual(str(context.exception), 'IBM Cloud authentication failed (ApiException, HTTP 400)')

    def test_debug_output_and_log_file_do_not_contain_the_key(self):
        from ScoutSuite import ERRORS_LIST
        from ScoutSuite.__main__ import run
        from ScoutSuite.core import console

        def restore_logging():
            for handler in list(console.logger.handlers):
                if isinstance(handler, logging.FileHandler):
                    console.logger.removeHandler(handler)
                    handler.close()
            console.set_logger_configuration(False, True, None)
            ERRORS_LIST.clear()

        self.addCleanup(restore_logging)
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            log_path = os.path.join(directory, 'scout.log')
            with sdk_authenticator('IAMAuthenticator', error=RuntimeError(f'rejected {SECRET}')):
                with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
                    code = run(provider='ibm', ibm_api_key=SECRET, report_dir=directory, no_browser=True,
                               force_write=True, debug=True, log_file=log_path)
            with open(log_path) as log_file:
                log = log_file.read()
        self.assertEqual(code, 101)
        # Debug mode does print the traceback of the failure, in both places...
        for text in (output.getvalue(), log):
            self.assertIn('Traceback', text)
            self.assertIn('IBM Cloud authentication failed (RuntimeError)', text)
            # ...but it does not contain the key, nor the original SDK exception
            self.assertNotIn(SECRET, text)
        # The errors that are saved in the report must not contain it either
        self.assertNotIn(SECRET, json.dumps(ERRORS_LIST))


class FakeAuthenticator:
    def __init__(self, api_key):
        self.api_key = api_key


class TestIBMProvider(unittest.TestCase):

    def setUp(self):
        self.credentials = IBMCredentials(FakeAuthenticator(SECRET), account_id='acct1')

    def test_provider(self):
        provider = IBMProvider(credentials=self.credentials)
        self.assertEqual(provider.provider_code, 'ibm')
        self.assertEqual(provider.account_id, 'acct1')
        self.assertEqual(provider.get_report_name(), 'ibm-acct1')
        self.assertEqual(provider.service_list, ['iam', 'cos', 'vpc'])

    def test_report_name_without_account(self):
        provider = IBMProvider(credentials=IBMCredentials(FakeAuthenticator(SECRET)))
        self.assertEqual(provider.get_report_name(), 'ibm')

    def test_services_config(self):
        services = IBMServicesConfig(self.credentials)
        # The facade (which holds the credentials) must not be an attribute, or it would be saved in the report
        self.assertEqual(set(vars(services)), {'credentials', 'iam', 'cos', 'vpc'})
        self.assertTrue(services._is_provider('ibm'))
        self.assertFalse(services._is_provider('aws'))

    def test_secrets_are_not_in_the_encoded_provider(self):
        provider = IBMProvider(credentials=self.credentials)
        encoded = json.dumps(ScoutResultEncoder.to_dict(provider))
        self.assertNotIn(SECRET, encoded)
        self.assertIn('acct1', encoded)

    def test_rulesets(self):
        for filename, rule_type in (('default.json', 'findings'), ('filters.json', 'filters')):
            with self.subTest(filename=filename):
                ruleset = Ruleset(cloud_provider='ibm', filename=filename, rule_type=rule_type)
                if filename == 'default.json':
                    self.assertEqual(len(ruleset.rules), 28)
                    self.assertEqual(len([name for name in ruleset.rules if name.startswith('iam-')]), 11)
                    self.assertEqual(len([name for name in ruleset.rules if name.startswith('vpc-')]), 10)
                    self.assertEqual(len([name for name in ruleset.rules if name.startswith('cos-')]), 7)
                else:
                    self.assertEqual(ruleset.rules, {})

    def test_report_is_generated_without_services(self):
        from ScoutSuite.__main__ import run
        asyncio.set_event_loop(asyncio.new_event_loop())
        strategy = mock.MagicMock()
        strategy.authenticate.return_value = self.credentials
        with tempfile.TemporaryDirectory() as report_dir:
            with mock.patch('ScoutSuite.__main__.get_authentication_strategy', return_value=strategy):
                code = run(provider='ibm', ibm_api_key=SECRET, report_dir=report_dir, no_browser=True,
                           force_write=True, quiet=True, skipped_services=['iam', 'cos', 'vpc'])
            self.assertEqual(code, 0)
            report_files = [os.path.join(root, name) for root, _, names in os.walk(report_dir) for name in names]
            self.assertTrue(any(name.endswith('.html') for name in report_files))
            for path in report_files:
                with open(path, 'rb') as report_file:
                    self.assertNotIn(SECRET.encode(), report_file.read(), path)
        strategy.authenticate.assert_called_once()
        self.assertEqual(strategy.authenticate.call_args.kwargs['ibm_api_key'], SECRET)


if __name__ == '__main__':
    unittest.main()
