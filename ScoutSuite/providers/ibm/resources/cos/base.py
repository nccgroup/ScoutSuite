import asyncio
import ipaddress

from ScoutSuite.providers.ibm.facade.cos import COS_SERVICE_NAME, get_location
from ScoutSuite.providers.ibm.resources.base import IBMResources
from ScoutSuite.providers.ibm.resources.cos.access import (BUCKET_LISTING_ROLE_SUFFIXES, MANAGER_ROLE_SUFFIXES,
                                                           has_bucket_access)
from ScoutSuite.providers.ibm.resources.cos.public_access import evaluate_bucket, parse_public_access_policies
from ScoutSuite.providers.ibm.resources.iam.identity_access import has_service_access
from ScoutSuite.providers.utils import get_non_provider_id

REQUIRED_ACCESS = 'Viewer platform role on IBM Cloud Object Storage'
REQUIRED_BUCKET_ACCESS = 'Reader service role on the instance'
REQUIRED_MANAGER_ACCESS = 'Manager service role on the instance'

# What a 403 can mean for a bucket: Scout cannot tell which (confirmed on a real account for the first two)
DENIED_CAUSES = ('A denial can come from a missing role, from a firewall of the bucket that blocks the address that Scout '
                 'runs from, or from a context-based restriction')

# For each kind of data: its name, what is missing when it cannot be read, and the access that is needed to read it. See
# doc/ibm-cloud.md.
ACCESS_ERROR_DETAILS = {
    'instances': ('Object Storage instances', 'The instances of Object Storage, hence their buckets',
                  f'{REQUIRED_ACCESS}, to list the instances'),
    'bucket_encryption': ('Encryption of the buckets', 'Whether the buckets have a customer-managed root key',
                          f'{REQUIRED_BUCKET_ACCESS} (cloud-object-storage.bucket.head and '
                          f'cloud-object-storage.bucket.list_crk_id). The ID of the key is only returned to the Manager '
                          f'service role. {DENIED_CAUSES}'),
    'bucket_public_access_block': ('Public access block of the buckets',
                                   'Whether the buckets ignore the public access control lists of their objects',
                                   f'{REQUIRED_MANAGER_ACCESS} (cloud-object-storage.bucket.get_public_access_block): the '
                                   f'Reader service role is denied. {DENIED_CAUSES}'),
    'bucket_configuration': ('Firewall, activity tracking and metrics of the buckets',
                             'The firewall, the activity tracking and the metrics monitoring of the buckets',
                             f'{REQUIRED_BUCKET_ACCESS} (cloud-object-storage.bucket.list_bucket_crn, '
                             f'cloud-object-storage.bucket.get_activity_tracking and '
                             f'cloud-object-storage.bucket.get_metrics_monitoring). The firewall is only returned to the '
                             f'Manager service role (cloud-object-storage.bucket.get_firewall). {DENIED_CAUSES}'),
    'public_access_settings': ('Public Access setting', 'Whether public access is enabled in the account',
                               'Viewer role on Identity and Access Management (the IAM Access Groups settings)'),
    'public_access_policies': ('Public Access group policies', 'The policies of the Public Access group, which make '
                               'buckets public', 'Viewer role on IAM Access Groups, and on Object Storage'),
    'bucket_locations': ('Locations of the buckets', 'The buckets whose location is not one that Scout knows: their '
                         'encryption, firewall and activity tracking were not read',
                         'Update ScoutSuite (the locations are in "Endpoints and storage locations")'),
}

ACCOUNT_ERROR = {'account': {'name': 'Account',
                             'missing': 'The account ID is unknown, so the Public Access group could not be read: '
                                        'public access cannot be evaluated',
                             'required_access': 'Use --account-id'}}

# The API does not fail when it cannot give everything: it returns less. See doc/ibm-cloud.md.
POSSIBLY_INCOMPLETE_DETAILS = {
    'cos_access': 'The identity that runs Scout does not have the Viewer role, or a higher one, on all the resources of '
                  'Object Storage (or on all Identity and Access enabled services), so the list of the instances, and '
                  'the policies of the Public Access group, may only have what it can view, without an error, and '
                  'instances or policies may be missing (the owner of the account has this access without a policy)',
    'cos_access_unknown': 'The access of the identity that runs Scout could not be determined (its IAM ID or the '
                          'account are unknown, or its policies could not be read), so the list of the instances, the '
                          'buckets, and the policies of the Public Access group may only have what it can view, '
                          'without an error, and some may be missing',
    'cos_manager_access': 'The identity that runs Scout does not have the Manager role on all the buckets of these '
                          'instances (or its access could not be determined), and the API leaves out the firewall of a '
                          'bucket both when the bucket has none and when the caller cannot view it, so the firewall of '
                          'their buckets that came without one is unknown, and not "none": {names}',
    'cos_bucket_access': 'The identity that runs Scout does not have the Reader role, or a higher one, on all the '
                         'buckets of these instances (or on all Identity and Access enabled services), so their lists '
                         'of buckets may only have the buckets that it can view, without an error, and buckets may be '
                         'missing: {names}',
}


def covers_all_addresses(entries):
    """
    Whether the ranges together are all of IPv4 or all of IPv6 (0.0.0.0/0, ::/0, or 0.0.0.0/1 and 128.0.0.0/1): an
    address filter that has them restricts nothing. An entry that is not a range (a CIDR block or an address) does not
    count: it is not understood, so it is never taken as covering everything.
    """
    networks = {4: [], 6: []}
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False) if isinstance(entry, str) else None
        except ValueError:
            network = None
        if network:
            networks[network.version].append(network)
    for version, everything in ((4, '0.0.0.0/0'), (6, '::/0')):
        if [str(network) for network in ipaddress.collapse_addresses(networks[version])] == [everything]:
            return True
    return False


def get_firewall(config, manager=False):
    """
    Whether the firewall of a bucket limits who can reach it: 'restricted' (requests from elsewhere are denied, whatever
    the access policies say, including the ones that make the bucket public), 'none', or 'unknown' (not read, or not
    understood).

    The API leaves out 'firewall' when the bucket has none, and also when the caller does not have the Manager role
    (confirmed on a real account). So, if the configuration was read and has no firewall, it is 'none' if the identity has
    the Manager role on the instance of the bucket (manager), and 'unknown' if not ('needs_manager').

    A firewall that is returned only has the lists that were set, so it does not need all of them. It restricts if the
    addresses that it allows do not cover all of IPv4 or all of IPv6 (see covers_all_addresses), or if the network types
    that it allows leave out the public one. Otherwise nothing in it restricts: 'none'. The addresses that it denies are
    returned, and are not used: a list that denies only some addresses leaves the bucket reachable from the others.
    """
    state = {'state': 'unknown', 'allowed_ips': [], 'denied_ips': [], 'network_types': [], 'allowed_ips_cover_all': False,
             'needs_manager': False}
    if not isinstance(config, dict):
        return state
    firewall = config.get('firewall')
    if firewall is None:
        return {**state, 'state': 'none' if manager else 'unknown', 'needs_manager': not manager}
    if not isinstance(firewall, dict):
        return state
    allowed_ips = firewall.get('allowed_ip')
    denied_ips = firewall.get('denied_ip')
    network_types = firewall.get('allowed_network_type')
    ips = allowed_ips if isinstance(allowed_ips, list) else []
    types = network_types if isinstance(network_types, list) else []
    cover_all = covers_all_addresses(ips)
    if (ips and not cover_all) or (types and 'public' not in types):
        firewall_state = 'restricted'
    elif any(value is not None and not isinstance(value, list) for value in (allowed_ips, denied_ips, network_types)):
        # A list that is not one is not understood: it is not "nothing restricts"
        firewall_state = 'unknown'
    else:
        firewall_state = 'none'
    return {**state, 'state': firewall_state, 'allowed_ips': ips,
            'denied_ips': denied_ips if isinstance(denied_ips, list) else [], 'network_types': types,
            'allowed_ips_cover_all': cover_all}


def get_flag(section, name):
    value = section.get(name) if isinstance(section, dict) else None
    return value if isinstance(value, bool) else None


def get_bucket_settings(config, manager=False):
    """
    The settings of a bucket that the Resource Configuration API returns. If the configuration could not be read, a
    setting is None: it is not known, it is not "off".

    If the configuration was read, the API leaves out 'activity_tracking' when it was never configured, also for the
    Manager role (confirmed on a real account, and the Reader role receives it when it is set): the bucket tracks no data
    event. If it is there but a flag is not, that flag is not known.
    """
    firewall = get_firewall(config, manager)
    tracking = (config or {}).get('activity_tracking')
    metrics = (config or {}).get('metrics_monitoring')
    read_events = get_flag(tracking, 'read_data_events')
    write_events = get_flag(tracking, 'write_data_events')
    if isinstance(config, dict) and tracking is None:
        read_events = write_events = False
    if read_events or write_events:
        data_events_tracked = True
    elif read_events is None or write_events is None:
        data_events_tracked = None
    else:
        data_events_tracked = False
    return {
        'configuration_read': config is not None,
        'firewall_state': firewall['state'],
        'firewall_allowed_ips': firewall['allowed_ips'],
        'firewall_allowed_ips_cover_all': firewall['allowed_ips_cover_all'],
        'firewall_denied_ips': firewall['denied_ips'],
        'firewall_allowed_network_types': firewall['network_types'],
        # The configuration came without a firewall, and the identity does not have the Manager role: see get_firewall
        'firewall_needs_manager': firewall['needs_manager'],
        'read_data_events': read_events,
        'write_data_events': write_events,
        'management_events': get_flag(tracking, 'management_events'),
        # Without a CRN, the events go to Event Routing, which Scout does not read
        'activity_tracker_crn': tracking.get('activity_tracker_crn') if isinstance(tracking, dict) else None,
        'data_events_tracked': data_events_tracked,
        'usage_metrics_enabled': get_flag(metrics, 'usage_metrics_enabled'),
        'request_metrics_enabled': get_flag(metrics, 'request_metrics_enabled'),
    }


class COS(IBMResources):
    """
    The Cloud Object Storage instances of the account, and their buckets. Only the settings of the buckets are read,
    never the objects, and never their list. The data is flat, each bucket has its instance.
    """

    def __init__(self, facade):
        super().__init__(facade)
        self.service = 'cos'

    async def fetch_all(self, **kwargs):
        cos = self.facade.cos
        for name in ('instances', 'buckets', 'access_errors'):
            self[name] = {}
            self[name + '_count'] = 0

        raw_instances = await cos.get_instances()
        for raw_instance in raw_instances:
            instance = self._parse_instance(raw_instance)
            if instance:
                self['instances'][instance['id']] = instance

        iam = self.facade.iam
        identity_policies = await iam.get_identity_policies() if iam.account_id and iam.iam_id else None
        public_access = await cos.get_public_access()
        service_access_problem = self._get_service_access_problem(identity_policies)
        bucket_access = {instance['id']: self._get_bucket_access(identity_policies, instance, iam.account_id)
                         for instance in self['instances'].values()}
        manager_access = {instance['id']: self._get_bucket_access(identity_policies, instance, iam.account_id,
                                                                  MANAGER_ROLE_SUFFIXES)
                          for instance in self['instances'].values()}

        listed = await asyncio.gather(*(cos.get_buckets(instance['id'], instance['crn'])
                                        for instance in self['instances'].values()))
        raw_buckets = [(instance, raw_bucket) for instance, raw_list in zip(self['instances'].values(), listed)
                       for raw_bucket in raw_list if isinstance(raw_bucket, dict)]
        buckets = [self._parse_bucket(raw_bucket, instance) for instance, raw_bucket in raw_buckets]
        buckets = [bucket for bucket in buckets if bucket]
        await asyncio.gather(*(self._read_bucket(bucket, manager_access[bucket['instance_id']] == 'ok')
                               for bucket in buckets))

        policies = parse_public_access_policies(public_access['policies'])
        source_complete = public_access['complete'] and service_access_problem is None
        for bucket in buckets:
            if bucket['id'] in self['buckets']:
                continue
            instance = self['instances'][bucket['instance_id']]
            bucket.update(evaluate_bucket(policies, bucket, instance, iam.account_id, public_access['enabled'],
                                          source_complete))
            public = bucket['public_access_iam'] == 'public'
            bucket['is_public'] = public and bucket['firewall_state'] != 'restricted'
            bucket['public_restricted_by_firewall'] = public and bucket['firewall_state'] == 'restricted'
            self['buckets'][bucket['id']] = bucket
        for instance in self['instances'].values():
            instance['buckets_count'] = len([bucket for bucket in self['buckets'].values()
                                             if bucket['instance_id'] == instance['id']])
            instance['bucket_listing'] = 'failed' if f'buckets_{instance["id"]}' in cos.errors else 'read'
            instance['bucket_access'] = bucket_access[instance['id']]
            instance['manager_access'] = manager_access[instance['id']]

        # The instances that have a bucket whose firewall is unknown because the identity does not have the Manager role
        manager_needed = sorted({bucket['instance_name'] for bucket in self['buckets'].values()
                                 if bucket['firewall_needs_manager']})
        self['access_errors'] = self._get_access_errors(cos.errors, service_access_problem, bucket_access,
                                                        manager_needed)
        for name in ('instances', 'buckets', 'access_errors'):
            self[name + '_count'] = len(self[name])

    @staticmethod
    def _parse_instance(raw):
        # The parameters of the instance are not read: they may have credentials
        if not raw.get('guid') or not raw.get('crn'):
            return None
        return {
            'id': raw['guid'],
            'name': raw.get('name') or raw['guid'],
            'crn': raw['crn'],
            'region_id': raw.get('region_id'),
            'resource_group_id': raw.get('resource_group_id'),
            'state': raw.get('state'),
            'created_at': raw.get('created_at'),
            'buckets_count': 0,
            # 'read' or 'failed'
            'bucket_listing': 'read',
            # Whether the identity that runs Scout can view all the buckets of the instance: 'ok', 'possibly_incomplete'
            # or 'unknown'
            'bucket_access': 'unknown',
            # The same for the Manager role, which the firewall of the buckets needs
            'manager_access': 'unknown',
        }

    @staticmethod
    def _parse_bucket(raw, instance):
        if not raw.get('Name'):
            return None
        created_at = raw.get('CreationDate')
        location, storage_class = get_location(raw.get('LocationConstraint'))
        return {
            # The name of a bucket can have dots, which a path of the report cannot have
            'id': get_non_provider_id(raw['Name']),
            'name': raw['Name'],
            'instance_id': instance['id'],
            'instance_name': instance['name'],
            'location_constraint': raw.get('LocationConstraint'),
            'location': location,
            'storage_class': storage_class,
            'created_at': created_at.isoformat() if hasattr(created_at, 'isoformat') else created_at,
            # What could not be read is None, never False. See doc/ibm-cloud.md.
            'customer_managed_key': None,
            'encryption_key_crn': None,
            # The public access block. Unread, or not understood, is None. A bucket that has none ignores no ACL: False.
            'public_access_block_read': False,
            'public_access_block_configured': None,
            'block_public_acls': None,
            'ignore_public_acls': None,
            **get_bucket_settings(None),
        }

    async def _read_bucket(self, bucket, manager):
        cos = self.facade.cos
        if not bucket['location']:
            # A bucket is only read through the endpoint of its location, and the endpoints are the ones that are known
            cos.record_unexpected_response('bucket_locations')
            return
        encryption, config, access_block = await asyncio.gather(
            cos.get_bucket_encryption(bucket['name'], bucket['location']),
            cos.get_bucket_configuration(bucket['name']),
            cos.get_public_access_block(bucket['name'], bucket['location']))
        if encryption:
            bucket['customer_managed_key'] = encryption['customer_managed_key']
            bucket['encryption_key_crn'] = encryption['key_crn']
        if isinstance(config, dict):
            bucket.update(get_bucket_settings(config, manager))
        if access_block:
            bucket.update({'public_access_block_read': True,
                           'public_access_block_configured': access_block['configured'],
                           'block_public_acls': access_block['block_public_acls'],
                           'ignore_public_acls': access_block['ignore_public_acls']})

    @staticmethod
    def _get_service_access_problem(identity_policies):
        """
        Why the list of the instances, and the policies of the Public Access group, may not be complete: the identity
        that runs Scout cannot view all the instances of Object Storage, and the API drops what it cannot view without
        an error. None if it can.
        """
        if identity_policies is None:
            return 'cos_access_unknown'
        return None if has_service_access(identity_policies, COS_SERVICE_NAME) else 'cos_access'

    @staticmethod
    def _get_bucket_access(identity_policies, instance, account_id, roles=BUCKET_LISTING_ROLE_SUFFIXES):
        if identity_policies is None:
            return 'unknown'
        return 'ok' if has_bucket_access(identity_policies, COS_SERVICE_NAME, instance, account_id, roles) \
            else 'possibly_incomplete'

    def _get_access_errors(self, errors, service_access_problem, bucket_access, manager_needed):
        """
        The data that could not be read, which makes some of the checks incomplete. They are in the report so that the
        missing data is never mistaken for a check that passed.
        """
        access_errors = {}
        for key, error in errors.items():
            if key == 'account':
                access_errors[key] = {'id': key, **error, **ACCOUNT_ERROR[key]}
            elif key.startswith('buckets_'):
                instance = self['instances'].get(key[len('buckets_'):])
                name = instance['name'] if instance else key
                access_errors[key] = {'id': key, 'name': f'Buckets of {name}', **error,
                                      'missing': f'The buckets of the instance {name}',
                                      'required_access': f'{REQUIRED_BUCKET_ACCESS} '
                                                         f'(cloud-object-storage.account.get_account_buckets)'}
            else:
                title, missing, required_access = ACCESS_ERROR_DETAILS.get(key, (key, key, None))
                access_errors[key] = {'id': key, 'name': title, **error, 'missing': missing,
                                      'required_access': required_access}
        if 'instances' not in errors:
            if service_access_problem:
                access_errors[service_access_problem] = self._get_possibly_incomplete(
                    service_access_problem, 'Resources that the identity can view', REQUIRED_ACCESS)
            limited = sorted(instance['name'] for instance in self['instances'].values()
                             if bucket_access[instance['id']] == 'possibly_incomplete')
            if limited and service_access_problem != 'cos_access_unknown':
                access_errors['cos_bucket_access'] = self._get_possibly_incomplete(
                    'cos_bucket_access', 'Buckets that the identity can view', REQUIRED_BUCKET_ACCESS,
                    names=', '.join(limited))
            if manager_needed:
                access_errors['cos_manager_access'] = self._get_possibly_incomplete(
                    'cos_manager_access', 'Firewall of the buckets', REQUIRED_MANAGER_ACCESS,
                    names=', '.join(manager_needed))
        return access_errors

    @staticmethod
    def _get_possibly_incomplete(key, name, required_access, **format_arguments):
        return {'id': key, 'name': name, 'reason': 'possibly_incomplete', 'http_status': None, 'failures': 0,
                'partial': False, 'missing': POSSIBLY_INCOMPLETE_DETAILS[key].format(**format_arguments),
                'required_access': f'{required_access}, on all its resources'}
