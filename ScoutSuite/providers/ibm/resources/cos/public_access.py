from ScoutSuite.providers.ibm.facade.cos import COS_SERVICE_NAME
from ScoutSuite.providers.ibm.resources.iam.policies import parse_policy

# The roles that give access to the objects of a bucket, through the policies of the Public Access group. "Managing
# public access" documents three roles: Administrator, Content Reader and Object Reader. The roles of "IAM service access
# roles and actions" are cumulative (the Reader adds listing the buckets to the Content Reader, the Writer adds to the
# Reader, the Manager adds to the Writer), so they give it too.
READ_ROLE_SUFFIXES = (':role:Administrator', ':serviceRole:ContentReader', ':serviceRole:ObjectReader',
                      ':serviceRole:Reader', ':serviceRole:Writer', ':serviceRole:Manager')

# The roles that let anybody write: the Writer uploads and removes objects, and the Manager does what the Writer does.
# The Object Writer (crn:v1:bluemix:public:cloud-object-storage::::serviceRole:ObjectWriter, confirmed on a real account)
# can upload objects but not read them: a policy of the Public Access group that has it lets anybody write.
WRITE_ROLE_SUFFIXES = (':serviceRole:ObjectWriter', ':serviceRole:Writer', ':serviceRole:Manager')

# The platform roles that only manage the instance, not the objects: "Platform management roles" (the Operator is "Not
# used by Object Storage")
NO_ACCESS_ROLE_SUFFIXES = (':role:Viewer', ':role:Operator', ':role:Editor')

# The attributes of the resource of a policy that Scout knows how to compare with a bucket
KNOWN_ATTRIBUTES = ('accountId', 'serviceName', 'serviceType', 'serviceInstance', 'resourceType', 'resource',
                    'resourceGroupId')

REASONS = {
    'conditional': 'The policy has conditions, which Scout does not evaluate',
    'tags': 'The policy is limited by access management tags, which Scout does not evaluate',
    'operator': 'The policy compares an attribute with an operator that Scout does not evaluate (it evaluates '
                'stringEquals, and stringMatch on the name of the bucket, with the wildcards that IBM documents)',
    'attribute': 'The policy has an attribute that Scout does not know',
    'roles': 'The policy has a role that Scout does not know',
    'unknown_scope': 'The policy has a scope that Scout cannot compare with the bucket',
}


def match_wildcard(pattern, value):
    """
    Whether a value matches the pattern of the operator stringMatch, as "Using wildcards" of IAM documents it: the match
    is case-sensitive, '*' is any sequence of zero or more characters, '?' is any one character, and a '*' or a '?' that
    is not a wildcard is written {{*}} or {{?}}. Nothing else is documented: a pattern with any other '{{' or '}}' is not
    understood.

    Returns True or False, or None if the pattern is not understood (or the pattern or the value is not a string).
    """
    if not isinstance(pattern, str) or not isinstance(value, str):
        return None
    tokens = []
    position = 0
    while position < len(pattern):
        if pattern.startswith('{{*}}', position) or pattern.startswith('{{?}}', position):
            tokens.append(('character', pattern[position + 2]))
            position += 5
        elif pattern.startswith('{{', position) or pattern.startswith('}}', position):
            return None
        else:
            character = pattern[position]
            tokens.append(('any_run',) if character == '*' else ('any_character',) if character == '?'
                          else ('character', character))
            position += 1
    # Matches from the left, and goes back to the last '*' when a character does not match
    token_index = value_index = 0
    star_index = star_value_index = None
    while value_index < len(value):
        token = tokens[token_index] if token_index < len(tokens) else None
        if token and (token[0] == 'any_character' or (token[0] == 'character' and token[1] == value[value_index])):
            token_index += 1
            value_index += 1
        elif token and token[0] == 'any_run':
            star_index, star_value_index = token_index, value_index
            token_index += 1
        elif star_index is not None:
            star_value_index += 1
            token_index, value_index = star_index + 1, star_value_index
        else:
            return False
    return all(token[0] == 'any_run' for token in tokens[token_index:])


def _is_evaluated(attribute):
    """
    Whether Scout evaluates the operator of an attribute of the resource: stringEquals, and stringMatch on the name of the
    bucket (the attribute 'resource'), which is the only one that is documented here.
    """
    operator = attribute['operator']
    if operator in (None, 'stringEquals'):
        return True
    return operator == 'stringMatch' and attribute['key'] == 'resource' and match_wildcard(attribute['value'], '') is not None


def parse_public_access_policies(raw_policies):
    """
    The policies of the Public Access group in the form that is compared with the buckets. A policy that is not an
    active access policy gives no access and is left out.
    """
    parsed = []
    for raw_policy in raw_policies:
        policy = parse_policy(raw_policy) if isinstance(raw_policy, dict) else None
        if not policy or policy['type'] != 'access' or policy['state'] not in (None, 'active'):
            continue
        role_ids = policy['role_ids']
        reasons = []
        # A condition: a rule, or a pattern (such as the time of the day)
        if raw_policy.get('rule') or raw_policy.get('pattern'):
            reasons.append('conditional')
        if policy['resource_tags']:
            reasons.append('tags')
        if not all(_is_evaluated(attribute) for attribute in policy['resource_attributes']):
            reasons.append('operator')
        if any(attribute['key'] not in KNOWN_ATTRIBUTES for attribute in policy['resource_attributes']):
            reasons.append('attribute')
        if any(not role_id.endswith(READ_ROLE_SUFFIXES + WRITE_ROLE_SUFFIXES + NO_ACCESS_ROLE_SUFFIXES)
               for role_id in role_ids) or not role_ids:
            reasons.append('roles')
        parsed.append({
            'id': policy['id'],
            'name': policy['name'],
            'roles': policy['roles'],
            'attributes': [(attribute['key'], attribute['operator'], attribute['value'])
                           for attribute in policy['resource_attributes']],
            'reads': any(role_id.endswith(READ_ROLE_SUFFIXES) for role_id in role_ids),
            'writes': any(role_id.endswith(WRITE_ROLE_SUFFIXES) for role_id in role_ids),
            # What keeps the policy from being evaluated with certainty
            'reasons': reasons,
        })
    return parsed


def _compare_attribute(key, operator, value, bucket, instance, account_id):
    """
    Whether an attribute of the resource of a policy applies to the bucket: True, False, or None if it cannot be told.
    """
    if operator == 'stringMatch' and key == 'resource':
        return match_wildcard(value, bucket['name'])
    if operator not in (None, 'stringEquals'):
        return None
    if key == 'accountId':
        return value == account_id if account_id else None
    if key == 'serviceName':
        return value == COS_SERVICE_NAME
    if key == 'serviceType':
        # Cloud Object Storage is one of the Identity and Access enabled services
        return True if value == 'service' else None
    if key == 'serviceInstance':
        return value == instance['id']
    if key == 'resourceType':
        return True if value == 'bucket' else None
    if key == 'resource':
        return value == bucket['name']
    if key == 'resourceGroupId':
        return value == instance['resource_group_id'] if instance['resource_group_id'] else None
    return None


def _applies_to(policy, bucket, instance, account_id):
    """
    Whether a policy applies to a bucket. The scope of a policy can be a bucket, an instance, a resource group, all of
    Cloud Object Storage, all the Identity and Access enabled services, or the whole account: an attribute that the
    policy does not have does not restrict it.

    Returns 'yes', 'no', or 'unknown' if the policy cannot be evaluated: it has conditions, or an attribute or a role
    that Scout does not know, and it is not for another bucket.
    """
    comparisons = [_compare_attribute(key, operator, value, bucket, instance, account_id)
                   for key, operator, value in policy['attributes']]
    if False in comparisons:
        return 'no'
    # The roles are not part of the scope: a policy that has a role that is not known can still give access
    if None in comparisons or [reason for reason in policy['reasons'] if reason != 'roles']:
        return 'unknown'
    return 'yes'


def get_reason(policy):
    reasons = policy['reasons'] + ['unknown_scope'] * (not policy['reasons'])
    return '. '.join(REASONS[reason] for reason in reasons)


def evaluate_bucket(policies, bucket, instance, account_id, enabled, source_complete):
    """
    Whether the policies of the Public Access group make a bucket public.

    :param policies: what parse_public_access_policies returns
    :param enabled: the account setting that allows public access: True, False, or None if it could not be read
    :param source_complete: whether all the policies of the group were read, and the identity can view all of them
    :return: 'public_access_iam' is 'public' (a policy that applies gives access to the objects), 'not_public' (none
             does, and nothing could have been missed), or 'unknown' (it cannot be told: a policy could not be
             evaluated, or the policies may be incomplete)
    """
    matching = []
    not_evaluated = []
    for policy in policies:
        applies = _applies_to(policy, bucket, instance, account_id)
        gives_access = policy['reads'] or policy['writes']
        if applies == 'yes' and gives_access:
            matching.append(policy)
        elif applies != 'no' and (gives_access or 'roles' in policy['reasons']):
            # A policy that only has roles that give no access to the objects (the Viewer role) is not a risk, evaluated
            # or not
            not_evaluated.append(policy)
    if matching:
        status = 'public'
    elif enabled is False:
        # IBM deletes the policies of the group when the setting is disabled, and none can be created
        status = 'not_public'
    elif not_evaluated or not source_complete:
        status = 'unknown'
    else:
        status = 'not_public'
    return {
        'public_access_iam': status,
        'public_access_policies': [{'id': policy['id'], 'name': policy['name'], 'roles': policy['roles']}
                                   for policy in matching],
        'public_write': any(policy['writes'] for policy in matching),
        'public_access_not_evaluated': [{'id': policy['id'], 'name': policy['name'], 'reason': get_reason(policy)}
                                        for policy in not_evaluated],
    }
