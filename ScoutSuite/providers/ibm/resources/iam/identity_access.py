from ScoutSuite.providers.ibm.resources.iam.policies import ACCOUNT_WIDE_RESOURCE_ATTRIBUTES, parse_policy

# The roles that let an identity view a service
VIEWER_OR_HIGHER_ROLES = ('Viewer', 'Operator', 'Editor', 'Administrator')

# The groups of services (the 'serviceType' attribute of a policy) on which the identity that runs Scout must have one of
# the roles above, to see all the policies of the account. The API only returns the policies whose target service the
# identity can view. See doc/ibm-cloud.md.
REQUIRED_SERVICE_TYPES = {
    'service': 'All Identity and Access enabled services',
    'platform_service': 'All Account Management services',
}


def get_viewer_policies(raw_policies):
    """
    The unconditional access policies, not limited by tags, that give the Viewer role or a higher one.
    """
    for raw_policy in raw_policies:
        policy = parse_policy(raw_policy)
        if not policy or policy['type'] != 'access' or policy['conditional'] or policy['resource_tags']:
            continue
        if any(role_id.endswith(f':role:{role}') for role_id in policy['role_ids'] for role in VIEWER_OR_HIGHER_ROLES):
            yield policy


def get_service_types_without_access(raw_policies):
    """
    The groups of services on which the policies do not give the Viewer role, or a higher one, across the account.

    A policy counts if it is an unconditional access policy, whose resource is the whole group (no attribute other than
    the account and the type of service), and that is not limited by tags. IBM documents one policy for each group of
    services. A policy on the account without a type of service is not counted for any: what it covers is not confirmed.
    """
    covered = set()
    for policy in get_viewer_policies(raw_policies):
        attributes = policy['resource_attributes']
        if any(attribute['key'] not in ACCOUNT_WIDE_RESOURCE_ATTRIBUTES for attribute in attributes):
            continue
        service_types = {attribute['value'] for attribute in attributes if attribute['key'] == 'serviceType'}
        covered |= service_types
    return [service_type for service_type in REQUIRED_SERVICE_TYPES if service_type not in covered]


def has_service_access(raw_policies, service_name):
    """
    Whether the policies give the Viewer role, or a higher one, on all the resources of a service in the account: a
    policy on the service by its name, or on all the Identity and Access enabled services. A policy that is limited
    (to a resource group, a resource type, a resource, tags...) does not count: it lets the identity view only a part of
    the resources, and the lists of the service only have what the identity can view.
    """
    for policy in get_viewer_policies(raw_policies):
        attributes = policy['resource_attributes']
        if any(attribute['key'] not in ('accountId', 'serviceName', 'serviceType') for attribute in attributes):
            continue
        if any(attribute['operator'] not in (None, 'stringEquals') for attribute in attributes):
            continue
        names = {attribute['value'] for attribute in attributes if attribute['key'] == 'serviceName'}
        types = {attribute['value'] for attribute in attributes if attribute['key'] == 'serviceType'}
        if names == {service_name} or (not names and 'service' in types):
            return True
    return False
