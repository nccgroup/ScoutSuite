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


def get_service_types_without_access(raw_policies):
    """
    The groups of services on which the policies do not give the Viewer role, or a higher one, across the account.

    A policy counts if it is an unconditional access policy, whose resource is the whole group (no attribute other than
    the account and the type of service), and that is not limited by tags. IBM documents one policy for each group of
    services. A policy on the account without a type of service is not counted for any: what it covers is not confirmed.
    """
    covered = set()
    for raw_policy in raw_policies:
        policy = parse_policy(raw_policy)
        if not policy or policy['type'] != 'access' or policy['conditional'] or policy['resource_tags']:
            continue
        if not any(role_id.endswith(f':role:{role}') for role_id in policy['role_ids'] for role in VIEWER_OR_HIGHER_ROLES):
            continue
        attributes = policy['resource_attributes']
        if any(attribute['key'] not in ACCOUNT_WIDE_RESOURCE_ATTRIBUTES for attribute in attributes):
            continue
        service_types = {attribute['value'] for attribute in attributes if attribute['key'] == 'serviceType'}
        covered |= service_types
    return [service_type for service_type in REQUIRED_SERVICE_TYPES if service_type not in covered]
