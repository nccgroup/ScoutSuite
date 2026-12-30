import functools
import re
import urllib.parse

from ScoutSuite.providers.ibm.authentication_strategy import IBMCredentials
from ScoutSuite.providers.ibm.facade.common import (IBMPaginationError, IBMServiceFacade, PAGE_SIZE,
                                                    REQUEST_TIMEOUT_SECONDS, get_query_param)
from ScoutSuite.providers.ibm.facade.iam import IAMFacade, PUBLIC_ACCESS_GROUP_ID

# The ID of Cloud Object Storage in the Global Catalog (name 'cloud-object-storage', kind 'service'), read from
# https://globalcatalog.cloud.ibm.com/api/v1/object-storage-group/*. The resource controller lists the instances of a
# service by this ID.
COS_CATALOG_ID = 'dff97f5c-bc5e-4455-b470-411c3edbe49c'

# The name of Cloud Object Storage in IAM, the one of the policies
COS_SERVICE_NAME = 'cloud-object-storage'

# The Resource Configuration API is global, one address for all the buckets
RESOURCE_CONFIGURATION_URL = 'https://config.cloud-object-storage.cloud.ibm.com/v1'

# The locations that have a public endpoint 's3.<location>.cloud-object-storage.appdomain.cloud' in "Endpoints and
# storage locations" (cross region, regional and single data center locations, including the ones that are no longer
# available: an existing bucket can still be in them). A bucket can only be read through the endpoint of its location.
# The endpoint is built from this list and never from what the API returns: the token is not sent to an address that
# comes from an answer. A location that is not in the list is not read.
LOCATIONS = frozenset((
    'ams03', 'ap', 'au-syd', 'br-sao', 'ca-mon', 'ca-tor', 'che01', 'eu', 'eu-de', 'eu-es', 'eu-gb', 'hkg02', 'in-che',
    'in-mum', 'jp-osa', 'jp-tok', 'mel01', 'mex01', 'mil01', 'mon01', 'osl01', 'par01', 'seo01', 'sjc04', 'sng01',
    'tor01', 'us', 'us-east', 'us-south'))

# What follows the location in the 'LocationConstraint' of a bucket: the storage classes of the provisioning codes in
# "Storage classes", and the ones of the SDK ('flex', 'onerate_active')
STORAGE_CLASSES = frozenset(('standard', 'vault', 'cold', 'smart', 'flex', 'onerate_active'))

# The buckets of an instance are listed through this endpoint. It lists the buckets of all the locations ("Getting an
# extended listing"), which was confirmed on a real account.
LISTING_LOCATION = 'us'

# Retries of the SDK, after the first attempt
S3_MAX_RETRIES = 3

# The error code that a bucket that has no public access block answers with (HTTP 404). Confirmed on a real account.
NO_PUBLIC_ACCESS_BLOCK_CODE = 'NoSuchPublicAccessBlockConfiguration'

PUBLIC_ACCESS_BLOCK_FLAGS = ('BlockPublicAcls', 'IgnorePublicAcls')


def get_location(location_constraint):
    """
    The location and the storage class of a bucket, from its 'LocationConstraint' (for example 'us-south-standard').
    (None, None) if it is not one that is known.
    """
    location, _, storage_class = (location_constraint if isinstance(location_constraint, str) else '').rpartition('-')
    if location in LOCATIONS and storage_class in STORAGE_CLASSES:
        return location, storage_class
    return None, None


def get_endpoint(location):
    return f'https://s3.{location}.cloud-object-storage.appdomain.cloud'


@functools.lru_cache(maxsize=None)
def _get_token_manager_class():
    # The SDK requires Python >= 3.11 and is only imported when it is used
    from ibm_botocore.credentials import TokenManager

    class AuthenticatorTokenManager(TokenManager):
        """
        Gives the token of the authenticator of the credentials (an API key, a trusted profile, on a compute resource
        or a VPC instance) to ibm-cos-sdk, which only knows how to get one from an API key. The authenticator gets and
        renews the token: this object does not keep it.
        """

        def __init__(self, authenticator):
            self._authenticator = authenticator

        def get_token(self):
            return self._authenticator.token_manager.get_token()

        def set_from_config(self, config):
            # Called by the SDK on its own token manager, which reads the settings from its configuration
            pass

    return AuthenticatorTokenManager


def _with_http_status(call):
    """
    Runs the call of ibm-cos-sdk. Its errors have the HTTP status in the response, not in an attribute like the ones of
    the other SDKs, and IBMServiceFacade expects it there.
    """
    try:
        return call()
    except Exception as e:
        status = ((getattr(e, 'response', None) or {}).get('ResponseMetadata') or {}).get('HTTPStatusCode')
        if isinstance(status, int):
            e.status_code = status
        raise


def _read_public_access_block_as_received(http_response, parsed, **kwargs):
    """
    Replaces what the SDK understood of the public access block with the values as they were received. The SDK only
    knows 'true' as true, and the documentation of IBM Cloud writes 'True' in the example of the request: a block that
    is on would be read as off. A flag that is missing, repeated or not 'true' or 'false' (in any case) is None.
    """
    if getattr(http_response, 'status_code', None) != 200:
        return
    body = bytes(http_response.content or b'').decode('utf-8', errors='replace')
    flags = {}
    for name in PUBLIC_ACCESS_BLOCK_FLAGS:
        values = re.findall(rf'<{name}>\s*([^<]*?)\s*</{name}>', body)
        value = values[0].lower() if len(values) == 1 else None
        flags[name] = {'true': True, 'false': False}.get(value)
    parsed['PublicAccessBlockConfiguration'] = flags


class COSFacade(IBMServiceFacade):
    """
    Reads IBM Cloud Object Storage: its instances (resource controller), their buckets and the encryption of each one
    (ibm-cos-sdk), and the firewall, the activity tracking and the metrics monitoring of each one (Resource
    Configuration API). Only the settings are read: never the objects, and never their list.

    The lists only have what the identity that runs Scout can view. See doc/ibm-cloud.md.
    """

    service_label = 'COS'

    def __init__(self, credentials: IBMCredentials, clients=None, iam=None):
        super().__init__()
        # The SDK clients hold the authenticator, hence the credentials: they are only kept in this object, which must
        # never be an attribute of something that is saved in the report (see IBMServicesConfig).
        self._credentials = credentials
        self._clients = {} if clients is None else clients
        # What reads the Public Access group. It has its own errors, so that what it records is not mixed with the one
        # of the IAM service
        self._iam = IAMFacade(credentials) if iam is None else iam

    def _client(self, name):
        if name not in self._clients:
            if name == 'resource_controller':
                from ibm_platform_services import ResourceControllerV2
                client = ResourceControllerV2(authenticator=self._credentials.authenticator)
            elif name == 'configuration':
                from ibm_cloud_sdk_core import BaseService
                client = BaseService(service_url=RESOURCE_CONFIGURATION_URL,
                                     authenticator=self._credentials.authenticator)
            else:
                raise KeyError(name)
            client.set_http_config({'timeout': REQUEST_TIMEOUT_SECONDS})
            client.enable_retries()
            self._clients[name] = client
        return self._clients[name]

    def _s3_client(self, location):
        key = f's3_{location}'
        if key not in self._clients:
            if location not in LOCATIONS:
                # The endpoint is only built for the locations of the list
                raise ValueError('Unknown location')
            import ibm_boto3
            from ibm_botocore.client import Config
            token_manager = _get_token_manager_class()(self._credentials.authenticator)
            # Only the token manager is given: an API key would be used instead of it
            self._clients[key] = ibm_boto3.client(
                's3', token_manager=token_manager, endpoint_url=get_endpoint(location),
                config=Config(signature_version='oauth', connect_timeout=REQUEST_TIMEOUT_SECONDS,
                              read_timeout=REQUEST_TIMEOUT_SECONDS, retries={'max_attempts': S3_MAX_RETRIES},
                              s3={'addressing_style': 'path'}))
            self._clients[key].meta.events.register('after-call.s3.GetPublicAccessBlock',
                                                    _read_public_access_block_as_received)
        return self._clients[key]

    async def get_instances(self):
        """
        The instances of Cloud Object Storage that are active or being provisioned. The API does not give a total: the
        list cannot be checked against one.
        """
        client = self._client('resource_controller')
        return await self._list_all(
            'instances',
            lambda token: client.list_resource_instances(resource_id=COS_CATALOG_ID, limit=PAGE_SIZE,
                                                         start=token).get_result(),
            'resources',
            lambda page: get_query_param(page.get('next_url'), 'start'))

    async def get_buckets(self, instance_id, instance_crn):
        """
        The buckets of an instance, with the location of each. A failure is remembered as 'buckets_<instance_id>'.
        """
        key = f'buckets_{instance_id}'

        def next_marker(page):
            if page.get('IsTruncated') is not True:
                return None
            buckets = page.get('Buckets') or []
            # A truncated page has no NextMarker (confirmed on a real account): the next one starts after the last name
            marker = page.get('NextMarker') or (buckets[-1].get('Name') if buckets else None)
            if not marker:
                raise IBMPaginationError('The list is truncated and has no marker for the next page')
            return marker

        try:
            client = self._s3_client(LISTING_LOCATION)
        except Exception as e:
            error = e
        else:
            def request(marker):
                parameters = {'IBMServiceInstanceId': instance_crn}
                if marker:
                    parameters['Marker'] = marker
                return _with_http_status(lambda: client.list_buckets_extended(**parameters))

            return await self._list_all(key, request, 'Buckets', next_marker)
        self._record_error(key, error)
        return []

    async def get_bucket_encryption(self, bucket_name, location):
        """
        Whether the bucket is encrypted with a root key of Key Protect or Hyper Protect Crypto Services, which the
        customer manages (HEAD bucket). None if it could not be read. A bucket without one is encrypted with the keys
        of IBM, as every bucket is by default.

        The CRN of the key is in the header 'ibm-sse-kp-customer-root-key-crn', which only the Manager role receives
        (confirmed on a real account): with the Reader role the bucket is known to have a customer key, and its CRN is
        None, which is not "no key".
        """
        try:
            client = self._s3_client(location)
        except Exception as e:
            error = e
        else:
            response = await self._get('bucket_encryption',
                                       lambda: _with_http_status(lambda: client.head_bucket(Bucket=bucket_name)))
            if response is None:
                return None
            # The SDK only knows 'true' (it reads 'True' as False). The API sent 'true' on a real account, and the
            # documentation of IBM Cloud writes 'True' in an example, so the headers are read as they were received, in
            # either case
            headers = {str(name).lower(): value for name, value in
                       ((response.get('ResponseMetadata') or {}).get('HTTPHeaders') or {}).items()}
            enabled = headers.get('ibm-sse-kp-enabled')
            if enabled is not None and str(enabled).lower() not in ('true', 'false'):
                self.record_unexpected_response('bucket_encryption')
                return None
            customer_managed = enabled is not None and str(enabled).lower() == 'true'
            key_crn = headers.get('ibm-sse-kp-customer-root-key-crn')
            return {'customer_managed_key': customer_managed,
                    'key_crn': key_crn if customer_managed and isinstance(key_crn, str) else None}
        self._record_error('bucket_encryption', error)
        return None

    async def get_public_access_block(self, bucket_name, location):
        """
        Whether the bucket ignores the public access control lists of its objects (the public access block, which does
        not affect the IAM policies). Returns {'configured': bool, 'block_public_acls': bool, 'ignore_public_acls':
        bool}, or None if it could not be read, or if the answer has a value that is not understood. A bucket for which
        the API answers with the error 'NoSuchPublicAccessBlockConfiguration' has none: both are False.
        """
        try:
            client = self._s3_client(location)
        except Exception as e:
            error = e
        else:
            def request():
                try:
                    return _with_http_status(lambda: client.get_public_access_block(Bucket=bucket_name))
                except Exception as e:
                    code = ((getattr(e, 'response', None) or {}).get('Error') or {}).get('Code')
                    if code == NO_PUBLIC_ACCESS_BLOCK_CODE:
                        return {'NotConfigured': True}
                    raise

            response = await self._get('bucket_public_access_block', request)
            if response is None:
                return None
            if response.get('NotConfigured') is True:
                return {'configured': False, 'block_public_acls': False, 'ignore_public_acls': False}
            config = response.get('PublicAccessBlockConfiguration')
            flags = [config.get(name) for name in PUBLIC_ACCESS_BLOCK_FLAGS] if isinstance(config, dict) else [None]
            if not all(isinstance(flag, bool) for flag in flags):
                self.record_unexpected_response('bucket_public_access_block')
                return None
            return {'configured': True, 'block_public_acls': flags[0], 'ignore_public_acls': flags[1]}
        self._record_error('bucket_public_access_block', error)
        return None

    async def get_bucket_configuration(self, bucket_name):
        """
        The firewall, the activity tracking and the metrics monitoring of a bucket, from the Resource Configuration
        API. None if they could not be read. A setting that the API does not return is missing from the result.
        """
        try:
            client = self._client('configuration')
        except Exception as e:
            error = e
        else:
            def request():
                encoded_name = urllib.parse.quote(bucket_name, safe='')
                return client.send(client.prepare_request('GET', url=f'/b/{encoded_name}',
                                                          headers={'Accept': 'application/json'}))

            return await self._get_result('bucket_configuration', request, ('name', 'crn'))
        self._record_error('bucket_configuration', error)
        return None

    async def get_public_access(self):
        """
        What makes a bucket public through IAM: the account setting that allows public access, and the policies of the
        Public Access group. If the setting is disabled, the group has no policies (IBM deletes them, and none can be
        created).

        Returns {'enabled': True, False or None if it could not be read, 'policies': the raw policies, 'complete':
        whether all the policies were read}. The failures are in 'errors'.
        """
        iam = self._iam
        if not iam.account_id:
            self.errors['account'] = {'reason': 'error', 'http_status': None, 'failures': 1, 'partial': False}
            return {'enabled': None, 'policies': [], 'complete': False}
        settings = await iam.get_access_groups_account_settings()
        enabled = (settings or {}).get('public_access_enabled')
        enabled = enabled if isinstance(enabled, bool) else None
        policies = []
        if enabled is not False:
            policies = await iam.get_policies('public_access_policies', access_group_id=PUBLIC_ACCESS_GROUP_ID)
        for key in ('public_access_settings', 'public_access_policies'):
            if key in iam.errors:
                self.errors[key] = iam.errors[key]
        # If the setting could not be read, the policies that were read are used. They are not all there if their list
        # failed.
        return {'enabled': enabled, 'policies': policies, 'complete': 'public_access_policies' not in iam.errors}
