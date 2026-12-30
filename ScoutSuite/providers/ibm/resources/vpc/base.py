import asyncio

from ScoutSuite.core.console import print_exception, print_info
from ScoutSuite.providers.ibm.resources.base import IBMResources
from ScoutSuite.providers.ibm.resources.iam.identity_access import has_service_access
from ScoutSuite.providers.ibm.resources.vpc.network_rules import (get_network_acl_exposure, get_security_group_exposure,
                                                                  new_exposure, order_acl_rules, parse_acl_rule,
                                                                  parse_security_group_rule)

# The name of VPC Infrastructure Services in IAM, the one of the policies
VPC_SERVICE_NAME = 'is'

# What is read in each region
COLLECTIONS = ('vpcs', 'subnets', 'security_groups', 'network_acls', 'instances', 'floating_ips', 'public_gateways')

# The targets of a floating IP that make something reachable from the Internet, and that can be an instance
UNLINKED_TARGET_TYPES = ('virtual_network_interface', 'network_interface')

REQUIRED_ACCESS = 'Viewer role on VPC Infrastructure Services'

# For each kind of data: its name, what is missing when it cannot be read, and the access that is needed to read it. See
# doc/ibm-cloud.md.
ACCESS_ERROR_DETAILS = {
    'vpcs': ('VPCs', 'The VPCs', f'{REQUIRED_ACCESS} (is.vpc.vpc.list)'),
    'subnets': ('Subnets', 'The subnets', f'{REQUIRED_ACCESS} (is.subnet.subnet.list)'),
    'security_groups': ('Security groups', 'The security groups, or their rules',
                        f'{REQUIRED_ACCESS} (is.security-group.security-group.read)'),
    'network_acls': ('Network ACLs', 'The network ACLs, or their rules',
                     f'{REQUIRED_ACCESS} (is.network-acl.network-acl.list)'),
    'instances': ('Virtual server instances', 'The virtual server instances',
                  f'{REQUIRED_ACCESS} (is.instance.instance.list)'),
    'floating_ips': ('Floating IPs', 'The floating IPs, which tell what is reachable from the Internet',
                     f'{REQUIRED_ACCESS} (is.floating-ip.floating-ip.list)'),
    'public_gateways': ('Public gateways', 'The public gateways',
                        f'{REQUIRED_ACCESS} (is.public-gateway.public-gateway.list)'),
}

# The list of the regions of the API, which is read to know the regions that can be scanned
REGIONS_LIST_ERROR = {
    'regions_list': {'name': 'Regions of the API',
                     'missing': 'The list of the regions of the API: the regions of the SDK were used, and the ones that '
                                'the API does not list fail',
                     'required_access': None},
}

# The API does not fail when it cannot give everything: it returns less. See doc/ibm-cloud.md.
POSSIBLY_INCOMPLETE_DETAILS = {
    'vpc_access': 'The identity that runs Scout does not have the Viewer role, or a higher one, on all the resources of '
                  'VPC Infrastructure Services (or on all Identity and Access enabled services), so the lists of the '
                  'API may only have the resources that it can view, without an error, and resources may be missing '
                  '(the owner of the account has this access without a policy)',
    'vpc_access_unknown': 'The access of the identity that runs Scout could not be determined (its IAM ID or the '
                          'account are unknown, or its policies could not be read), so the lists of the API may only '
                          'have the resources that it can view, without an error, and resources may be missing',
}


def get_reference(raw, key):
    """
    The ID and the name of a resource that a resource refers to.
    """
    reference = raw.get(key)
    reference = reference if isinstance(reference, dict) else {}
    return reference.get('id'), reference.get('name')


class VPC(IBMResources):
    """
    The VPC infrastructure of the account: VPCs, subnets, security groups, network ACLs, virtual server instances,
    floating IPs and public gateways, in every region (or in the regions that are chosen). The data is flat, each
    resource has its region.
    """

    def __init__(self, facade):
        super().__init__(facade)
        self.service = 'vpc'

    async def fetch_all(self, regions=None, excluded_regions=None, **kwargs):
        vpc = self.facade.vpc
        for name in COLLECTIONS + ('regions', 'access_errors'):
            self[name] = {}
            self[name + '_count'] = 0

        # The regions that the API lists are only needed if the regions are not chosen
        api_regions = None if regions else await vpc.get_api_regions()
        selected, unknown, not_scanned, not_listed = self._select_regions(vpc.get_regions(), regions, excluded_regions,
                                                                          api_regions)
        if unknown:
            print_exception(f'These names are not VPC regions, they were ignored: {", ".join(unknown)}')
        if not_scanned:
            print_exception(f'The API lists VPC regions that the SDK does not know, they were not scanned: '
                            f'{", ".join(not_scanned)}')
        if not_listed:
            print_info(f'Skipping the VPC regions that the SDK knows and the API does not list: {", ".join(not_listed)}')
        await asyncio.gather(*(self._fetch_region(region) for region in selected))

        access_problem = await self._get_access_problem()
        self['access_errors'] = self._get_access_errors(vpc.errors, unknown, not_scanned, access_problem)
        for name in COLLECTIONS + ('regions', 'access_errors'):
            self[name + '_count'] = len(self[name])

    @staticmethod
    def _select_regions(sdk_regions, regions, excluded_regions, api_regions):
        """
        The regions to read. A region can only be read through an endpoint of the SDK. Without a choice, the regions
        are the ones that are both in the SDK and in the list of the API (the SDK has regions that the API does not
        list, which fail with an access error), or the ones of the SDK if the list of the API could not be read. A
        region that is chosen is read, whatever the API lists: if it fails, it is reported.

        :return: the regions to read, the names that are not regions (an error), the regions that the API lists and the
                 SDK does not know (an error, they are not read), and the regions of the SDK that the API does not list
                 (skipped)
        """
        requested = list(dict.fromkeys(regions or []))
        excluded = list(excluded_regions or [])
        known = set(sdk_regions) | set(api_regions or [])
        unknown_requested = {name for name in requested if name not in sdk_regions}
        unknown_excluded = {name for name in excluded if name not in known}
        unknown = sorted(unknown_requested | unknown_excluded)
        if requested:
            return [region for region in requested if region in sdk_regions and region not in excluded], unknown, [], []
        listed = sdk_regions if api_regions is None else [region for region in sdk_regions if region in api_regions]
        not_listed = [region for region in sdk_regions if region not in listed and region not in excluded]
        not_scanned = sorted(region for region in api_regions or [] if region not in sdk_regions and region not in excluded)
        return [region for region in listed if region not in excluded], unknown, not_scanned, not_listed

    async def _fetch_region(self, region):
        vpc = self.facade.vpc
        raw = dict(zip(COLLECTIONS, await asyncio.gather(
            vpc.get_vpcs(region), vpc.get_subnets(region), vpc.get_security_groups(region),
            vpc.get_network_acls(region), vpc.get_instances(region), vpc.get_floating_ips(region),
            vpc.get_public_gateways(region))))
        failed = {collection for collection in COLLECTIONS if f'{region}_{collection}' in vpc.errors}

        vpcs = self._parse_all(raw['vpcs'], self._parse_vpc, region)
        # Not known if the VPCs could not be read
        default_security_groups = None if 'vpcs' in failed else {item['default_security_group_id'] for item in vpcs.values()}
        default_network_acls = None if 'vpcs' in failed else {item['default_network_acl_id'] for item in vpcs.values()}
        collections = {
            'vpcs': vpcs,
            'subnets': self._parse_all(raw['subnets'], self._parse_subnet, region),
            'security_groups': self._parse_all(raw['security_groups'], self._parse_security_group, region,
                                               default_ids=default_security_groups),
            'network_acls': self._parse_all(raw['network_acls'], self._parse_network_acl, region,
                                            default_ids=default_network_acls),
            'instances': self._parse_all(raw['instances'], self._parse_instance, region),
            'floating_ips': self._parse_all(raw['floating_ips'], self._parse_floating_ip, region),
            'public_gateways': self._parse_all(raw['public_gateways'], self._parse_public_gateway, region),
        }
        self._link_instances(collections['instances'], collections['floating_ips'], collections['security_groups'],
                             floating_ips_known='floating_ips' not in failed,
                             security_groups_known='security_groups' not in failed,
                             instances_known='instances' not in failed)
        for name, resources in collections.items():
            self[name].update(resources)
        self['regions'][region] = {
            'id': region,
            'name': region,
            # What could be read: nothing, a part, or everything
            'status': 'failed' if len(failed) == len(COLLECTIONS) else 'incomplete' if failed else 'scanned',
            **{name + '_count': len(resources) for name, resources in collections.items()}
        }
        # The rules that cannot be understood make the checks on them incomplete: it is an error
        for name in ('security_groups', 'network_acls'):
            if any(not resource['rules_understood'] for resource in collections[name].values()):
                vpc.record_unexpected_response(f'{region}_{name}')

    @staticmethod
    def _parse_all(raw_items, parse, region, **kwargs):
        parsed = (parse(raw_item, region, **kwargs) for raw_item in raw_items if isinstance(raw_item, dict))
        return {item['id']: item for item in parsed if item}

    @staticmethod
    def _parse_vpc(raw, region):
        if not raw.get('id'):
            return None
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'status': raw.get('status'),
            'classic_access': raw.get('classic_access'),
            'default_security_group_id': get_reference(raw, 'default_security_group')[0],
            'default_network_acl_id': get_reference(raw, 'default_network_acl')[0],
            'default_routing_table_id': get_reference(raw, 'default_routing_table')[0],
            'created_at': raw.get('created_at'),
        }

    @staticmethod
    def _parse_subnet(raw, region):
        if not raw.get('id'):
            return None
        vpc_id, vpc_name = get_reference(raw, 'vpc')
        network_acl_id, network_acl_name = get_reference(raw, 'network_acl')
        public_gateway_id, public_gateway_name = get_reference(raw, 'public_gateway')
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'zone': (raw.get('zone') or {}).get('name'),
            'vpc_id': vpc_id,
            'vpc_name': vpc_name,
            'status': raw.get('status'),
            'ipv4_cidr_block': raw.get('ipv4_cidr_block'),
            'network_acl_id': network_acl_id,
            'network_acl_name': network_acl_name,
            # A public gateway gives the subnet access to the Internet, it does not make it reachable from it
            'public_gateway_id': public_gateway_id,
            'public_gateway_name': public_gateway_name,
        }

    @staticmethod
    def _parse_security_group(raw, region, default_ids=None):
        if not raw.get('id'):
            return None
        vpc_id, vpc_name = get_reference(raw, 'vpc')
        raw_rules = raw.get('rules')
        raw_targets = raw.get('targets')
        rules = [rule for rule in map(parse_security_group_rule, raw_rules) if rule] if isinstance(raw_rules, list) else []
        targets = [{'id': target.get('id'), 'name': target.get('name') or target.get('id'),
                    'type': target.get('resource_type')}
                   for target in raw_targets if isinstance(target, dict)] if isinstance(raw_targets, list) else None
        is_default = None if default_ids is None else raw['id'] in default_ids
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'vpc_id': vpc_id,
            'vpc_name': vpc_name,
            'is_default': is_default,
            # The resources that the security group applies to
            'targets': targets or [],
            'targets_count': len(targets or []),
            # The default security group is the one that the resources use if they have none. Not known if the targets,
            # or the default security group, are not.
            'unused': None if targets is None or is_default is None else not targets and not is_default,
            'rules': {rule['id']: rule for rule in rules},
            'rules_count': len(rules),
            'rules_understood': isinstance(raw_rules, list) and len(rules) == len(raw_rules),
            'internet_exposure': {'evaluated': True, **get_security_group_exposure(rules)},
        }

    @staticmethod
    def _parse_network_acl(raw, region, default_ids=None):
        if not raw.get('id'):
            return None
        vpc_id, vpc_name = get_reference(raw, 'vpc')
        raw_rules = raw.get('rules')
        ordered = order_acl_rules(raw_rules) if isinstance(raw_rules, list) else None
        parsed = None if ordered is None else [parse_acl_rule(raw_rule) for raw_rule in ordered]
        # The result of a rule depends on the rules before it: if one is not understood, or the order is not known,
        # nothing can be said
        understood = parsed is not None and all(parsed)
        rules = parsed if understood else []
        exposure = get_network_acl_exposure(rules) if understood else new_exposure()
        subnets = raw.get('subnets')
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'vpc_id': vpc_id,
            'vpc_name': vpc_name,
            'is_default': None if default_ids is None else raw['id'] in default_ids,
            'subnets': [{'id': subnet.get('id'), 'name': subnet.get('name') or subnet.get('id')}
                        for subnet in subnets if isinstance(subnet, dict)] if isinstance(subnets, list) else [],
            # The rules in the order in which they are evaluated: the first one that matches decides
            'rules': {rule['id']: {**rule, 'order': index + 1} for index, rule in enumerate(rules)},
            'rules_count': len(rules),
            'rules_understood': understood,
            'internet_exposure': {'evaluated': understood, **exposure},
        }

    @staticmethod
    def _parse_instance(raw, region):
        if not raw.get('id'):
            return None
        vpc_id, vpc_name = get_reference(raw, 'vpc')
        interfaces = [{'id': interface.get('id'), 'name': interface.get('name') or interface.get('id'),
                       'subnet_id': get_reference(interface, 'subnet')[0],
                       'private_ip': (interface.get('primary_ip') or {}).get('address')}
                      for interface in raw.get('network_interfaces') or [] if isinstance(interface, dict)]
        # The virtual network interfaces of the network attachments: a floating IP can be attached to them. The network
        # interfaces of such an instance only represent the attachments.
        virtual_interface_ids = [get_reference(attachment, 'virtual_network_interface')[0]
                                 for attachment in raw.get('network_attachments') or []
                                 if isinstance(attachment, dict)]
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'zone': (raw.get('zone') or {}).get('name'),
            'status': raw.get('status'),
            'profile': (raw.get('profile') or {}).get('name'),
            'vpc_id': vpc_id,
            'vpc_name': vpc_name,
            'network_interfaces': interfaces,
            'virtual_network_interface_ids': [interface_id for interface_id in virtual_interface_ids if interface_id],
            'security_groups': [],
            'floating_ips': [],
            # None if the floating IPs could not be read
            'has_floating_ip': None,
            'created_at': raw.get('created_at'),
        }

    @staticmethod
    def _parse_floating_ip(raw, region):
        if not raw.get('id'):
            return None
        target = raw.get('target') if isinstance(raw.get('target'), dict) else {}
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'address': raw.get('address'),
            'status': raw.get('status'),
            'zone': (raw.get('zone') or {}).get('name'),
            # 'network_interface' (the one of an instance or of a bare metal server: the API gives the same type to
            # both), 'virtual_network_interface' (the one of an instance with network attachments, or a stand-alone
            # one), or 'public_gateway' (the gateway has an address to reach the Internet, which does not make anything
            # reachable from it). None if it is not attached.
            'target_type': target.get('resource_type'),
            'target_id': target.get('id'),
            'target_name': target.get('name'),
            'instance_id': None,
            'instance_name': None,
            # What the floating IP is attached to, if it is not an instance that was read: 'not_an_instance', or 'unknown'
            # if the instances could not be read. 'instance' if it is one. None for a public gateway, or nothing.
            'owner_status': None,
            'unlinked': False,
            'created_at': raw.get('created_at'),
        }

    @staticmethod
    def _parse_public_gateway(raw, region):
        if not raw.get('id'):
            return None
        vpc_id, vpc_name = get_reference(raw, 'vpc')
        return {
            'id': raw['id'],
            'name': raw.get('name') or raw['id'],
            'region': region,
            'zone': (raw.get('zone') or {}).get('name'),
            'status': raw.get('status'),
            'vpc_id': vpc_id,
            'vpc_name': vpc_name,
            'floating_ip_address': (raw.get('floating_ip') or {}).get('address'),
        }

    @staticmethod
    def _link_instances(instances, floating_ips, security_groups, floating_ips_known, security_groups_known,
                        instances_known=True):
        """
        Tells which floating IPs, and which security groups, are the ones of each instance: they refer to its network
        interfaces, or to the virtual network interfaces of its network attachments.
        """
        instance_of_interface = {}
        for instance in instances.values():
            interface_ids = [interface['id'] for interface in instance['network_interfaces']]
            for interface_id in interface_ids + instance['virtual_network_interface_ids']:
                if interface_id:
                    instance_of_interface[interface_id] = instance
        for floating_ip in floating_ips.values():
            instance = instance_of_interface.get(floating_ip['target_id'])
            if instance and floating_ip['target_type'] in ('network_interface', 'virtual_network_interface'):
                floating_ip['instance_id'] = instance['id']
                floating_ip['instance_name'] = instance['name']
                instance['floating_ips'].append({'id': floating_ip['id'], 'name': floating_ip['name'],
                                                 'address': floating_ip['address']})
        for floating_ip in floating_ips.values():
            # The floating IPs of the interfaces of the instances were linked. A floating IP on an interface that no
            # instance that was read has makes something reachable from the Internet. Its owner can be a bare metal
            # server (its interface has the same type as the one of an instance), a virtual network interface that is
            # not on an instance, or an instance that the identity cannot view (the list leaves it out without an
            # error). A public gateway only gives outbound access: it is not one of them.
            if floating_ip['instance_id'] is None and floating_ip['target_type'] in UNLINKED_TARGET_TYPES:
                floating_ip['unlinked'] = True
                floating_ip['owner_status'] = 'not_an_instance' if instances_known else 'unknown'
            elif floating_ip['instance_id'] is not None:
                floating_ip['owner_status'] = 'instance'
        for instance in instances.values():
            instance['has_floating_ip'] = bool(instance['floating_ips']) if floating_ips_known else None
        if security_groups_known:
            for security_group in security_groups.values():
                for target in security_group['targets']:
                    instance = instance_of_interface.get(target['id'])
                    if instance:
                        instance['security_groups'].append({'id': security_group['id'], 'name': security_group['name']})

    async def _get_access_problem(self):
        """
        Why the lists of the API may not have all the resources: the identity that runs Scout does not have the access
        to all of them, and the API drops what it cannot view without an error. None if it has it, or if nothing was
        read.
        """
        if not self['regions']:
            return None
        iam = self.facade.iam
        policies = await iam.get_identity_policies() if iam.account_id and iam.iam_id else None
        if policies is None:
            return 'vpc_access_unknown'
        return None if has_service_access(policies, VPC_SERVICE_NAME) else 'vpc_access'

    @staticmethod
    def _get_access_errors(errors, unknown_regions, not_scanned_regions, access_problem):
        """
        The data that could not be read, which makes some of the checks incomplete. They are in the report so that the
        missing data is never mistaken for a check that passed.
        """
        access_errors = {}
        for key, error in errors.items():
            if key in REGIONS_LIST_ERROR:
                access_errors[key] = {'id': key, **error, **REGIONS_LIST_ERROR[key]}
                continue
            region, _, collection = key.partition('_')
            title, missing, required_access = ACCESS_ERROR_DETAILS.get(collection, (collection, collection, None))
            access_errors[key] = {'id': key, 'name': f'{title} ({region})', **error,
                                  'missing': f'{missing} in {region}', 'required_access': required_access}
        if unknown_regions:
            access_errors['regions'] = {
                'id': 'regions', 'name': 'Regions', 'reason': 'error', 'http_status': None, 'failures': 1,
                'partial': False,
                'missing': f'The names that are not regions that the SDK knows: {", ".join(unknown_regions)}. '
                           f'They were ignored',
                'required_access': 'Use the names of the regions that the VPC SDK knows, in --regions and '
                                   '--exclude-regions'}
        if not_scanned_regions:
            access_errors['regions_not_scanned'] = {
                'id': 'regions_not_scanned', 'name': 'Regions that are not in the SDK', 'reason': 'error',
                'http_status': None, 'failures': 1, 'partial': False,
                'missing': f'The API lists regions that the installed SDK does not know: {", ".join(not_scanned_regions)}. '
                           f'They were not scanned',
                'required_access': 'Update the ibm-vpc package'}
        if access_problem:
            access_errors[access_problem] = {
                'id': access_problem, 'name': 'Resources that the identity can view', 'reason': 'possibly_incomplete',
                'http_status': None, 'failures': 0, 'partial': False,
                'missing': POSSIBLY_INCOMPLETE_DETAILS[access_problem],
                'required_access': f'{REQUIRED_ACCESS}, on all its resources'}
        return access_errors
