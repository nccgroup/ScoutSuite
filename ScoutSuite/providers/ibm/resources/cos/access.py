from ScoutSuite.providers.ibm.resources.iam.policies import parse_policy

# The service roles that let an identity list the buckets of an instance and read their settings: the Reader, and the
# roles that add to it (see "IAM service access roles and actions")
BUCKET_LISTING_ROLE_SUFFIXES = (':serviceRole:Reader', ':serviceRole:Writer', ':serviceRole:Manager')

# The Manager role, which the firewall and the public access block of a bucket need (it includes the other roles)
MANAGER_ROLE_SUFFIXES = (':serviceRole:Manager',)

COVERAGE_ATTRIBUTES = ('accountId', 'serviceName', 'serviceType', 'serviceInstance', 'resourceGroupId')


def has_bucket_access(raw_policies, service_name, instance, account_id, role_suffixes=BUCKET_LISTING_ROLE_SUFFIXES):
    """
    Whether the policies give the Reader role, or a higher one (or a role whose ID ends with role_suffixes), on all the
    buckets of an instance: a policy on the service, on the instance, on its resource group, or on all the Identity and
    Access enabled services. A policy that is limited (to some buckets, to a resource type, by tags or conditions) does
    not count: the list of the buckets of the instance only has the buckets that the identity can view, and the API does
    not say that it left some out.
    """
    for raw_policy in raw_policies:
        policy = parse_policy(raw_policy) if isinstance(raw_policy, dict) else None
        if not policy or policy['type'] != 'access' or policy['conditional'] or policy['resource_tags']:
            continue
        if raw_policy.get('pattern') or not any(role_id.endswith(role_suffixes) for role_id in policy['role_ids']):
            continue
        attributes = policy['resource_attributes']
        if any(attribute['key'] not in COVERAGE_ATTRIBUTES for attribute in attributes):
            continue
        if any(attribute['operator'] not in (None, 'stringEquals') for attribute in attributes):
            continue
        values = {}
        for attribute in attributes:
            values.setdefault(attribute['key'], set()).add(attribute['value'])
        # A policy on another account, or on another service, instance or resource group, is not for this instance
        if values.get('accountId', {account_id}) != {account_id}:
            continue
        if values.get('serviceName', {service_name}) != {service_name}:
            continue
        if values.get('serviceInstance', {instance['id']}) != {instance['id']}:
            continue
        if values.get('resourceGroupId', {instance['resource_group_id']}) != {instance['resource_group_id']}:
            continue
        if 'serviceName' not in values and values.get('serviceType', {'service'}) != {'service'}:
            continue
        return True
    return False
