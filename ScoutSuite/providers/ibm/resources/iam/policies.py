from ScoutSuite.providers.ibm.facade.iam import PUBLIC_ACCESS_GROUP_ID
from ScoutSuite.providers.ibm.resources.base import IBMResources

ADMINISTRATOR_ROLE_SUFFIX = ':role:Administrator'

# The group of the services of IAM (IAM Identity, Access Management, Access Groups and User Management), which are
# account management services. Administrator on all of them allows to manage the access of the account.
IAM_SERVICE_GROUP_ID = 'IAM'

# The attributes of a resource that do not restrict the resources that a policy applies to
ACCOUNT_WIDE_RESOURCE_ATTRIBUTES = ('accountId', 'serviceType')
IAM_SERVICES_RESOURCE_ATTRIBUTES = ACCOUNT_WIDE_RESOURCE_ATTRIBUTES + ('service_group_id',)


def get_attributes(section):
    """
    The attributes of the subject or the resource of a policy, as a list of {'key', 'operator', 'value'}.
    """
    return [{'key': attribute['key'], 'operator': attribute.get('operator'), 'value': attribute.get('value')}
            for attribute in (section or {}).get('attributes') or [] if attribute.get('key')]


def get_tags(section):
    """
    The access management tags of the resource of a policy, as a list of {'key', 'operator', 'value'}.
    """
    return [{'key': tag['key'], 'operator': tag.get('operator'), 'value': tag.get('value')}
            for tag in (section or {}).get('tags') or [] if tag.get('key')]


def get_policy_name(policy):
    """
    A policy has no name: this describes who it is for, what it gives and where, so that it can be found in the report.
    """
    subject = policy['subject_name'] or policy['subject_id'] or policy['subject_type']
    name = f"{subject}: {', '.join(policy['roles']) or 'no roles'}"
    services = [attribute['value'] for attribute in policy['resource_attributes']
                if attribute['key'] == 'serviceName' and attribute['value']]
    return f"{name} on {services[0]}" if services else name


def get_subject_type(policy_type, subject_attributes):
    """
    The kind of identity that a policy is assigned to, and its ID. The type of an IAM ID can only be known from its
    prefix, so an ID with an unknown prefix is 'unknown': IAM.finalize makes it a 'user' if it is one of the users.
    """
    values = {attribute['key']: attribute['value'] for attribute in subject_attributes}
    if values.get('access_group_id'):
        return 'access_group', values['access_group_id']
    iam_id = values.get('iam_id')
    if iam_id:
        for prefix, subject_type in (('IBMid-', 'user'), ('iam-ServiceId-', 'service_id'),
                                     ('iam-Profile-', 'trusted_profile')):
            if iam_id.startswith(prefix):
                return subject_type, iam_id
        return 'unknown', iam_id
    # The subject of an authorization policy is a service
    return ('service' if policy_type == 'authorization' else 'unknown'), None


def parse_policy(raw_policy):
    policy_id = raw_policy.get('id')
    if not policy_id:
        return None
    subject_attributes = get_attributes(raw_policy.get('subject'))
    resource_attributes = get_attributes(raw_policy.get('resource'))
    resource_tags = get_tags(raw_policy.get('resource'))
    all_resources = not resource_tags and all(attribute['key'] in ACCOUNT_WIDE_RESOURCE_ATTRIBUTES
                                              for attribute in resource_attributes)
    iam_services_only = all(attribute['key'] in IAM_SERVICES_RESOURCE_ATTRIBUTES for attribute in resource_attributes)
    is_iam_service_group = any(attribute['key'] == 'service_group_id' and attribute['value'] == IAM_SERVICE_GROUP_ID
                               for attribute in resource_attributes)
    all_iam_services = not resource_tags and iam_services_only and is_iam_service_group
    subject_type, subject_id = get_subject_type(raw_policy.get('type'), subject_attributes)
    role_ids = [role['role_id'] for role in ((raw_policy.get('control') or {}).get('grant') or {}).get('roles') or []
                if role.get('role_id')]
    policy = {
        'id': policy_id,
        'name': policy_id,
        'type': raw_policy.get('type'),
        'state': raw_policy.get('state'),
        'description': raw_policy.get('description'),
        'subject_type': subject_type,
        'subject_id': subject_id,
        'subject_name': subject_id,
        'roles': [role_id.split(':')[-1] for role_id in role_ids],
        'role_ids': role_ids,
        'administrator': any(role_id.endswith(ADMINISTRATOR_ROLE_SUFFIX) for role_id in role_ids),
        # Resource attributes such as the service or the resource group, and the tags, make a policy narrower
        'all_resources': all_resources,
        'all_iam_services': all_iam_services,
        'resource_attributes': resource_attributes,
        'resource_tags': resource_tags,
        'conditional': bool(raw_policy.get('rule')),
        'created_at': raw_policy.get('created_at'),
        'last_modified_at': raw_policy.get('last_modified_at')
    }
    # The Administrator role on all the IAM services allows to grant access to others, like on all the resources
    policy['account_wide_administrator'] = policy['administrator'] and (all_resources or all_iam_services)
    policy['name'] = get_policy_name(policy)
    return policy


class Policies(IBMResources):
    """
    The active IAM policies of the account: access policies and authorization policies.
    """

    async def fetch_all(self, **kwargs):
        for raw_policy in await self.facade.iam.get_policies():
            policy = parse_policy(raw_policy)
            if policy:
                self[policy['id']] = policy


class PublicAccessPolicies(IBMResources):
    """
    The active policies of the Public Access group, which gives access to anybody. They are listed with a request of
    their own, so that they are never missing from the list of policies without anybody noticing.
    """

    async def fetch_all(self, **kwargs):
        raw_policies = await self.facade.iam.get_policies('public_access_policies',
                                                          access_group_id=PUBLIC_ACCESS_GROUP_ID)
        for raw_policy in raw_policies:
            policy = parse_policy(raw_policy)
            if policy:
                self[policy['id']] = policy
