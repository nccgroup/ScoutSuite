from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.ibm.resources.base import IBMCompositeResources
from ScoutSuite.providers.ibm.resources.iam.access_groups import AccessGroups
from ScoutSuite.providers.ibm.resources.iam.account_settings import AccountSettings
from ScoutSuite.providers.ibm.resources.iam.api_keys import ApiKeys
from ScoutSuite.providers.ibm.resources.iam.policies import Policies, PublicAccessPolicies, get_policy_name
from ScoutSuite.providers.ibm.resources.iam.users import Users

# For each kind of data: its name, what is missing when it cannot be read, and the access that is needed to read it. See
# doc/ibm-cloud.md.
ACCESS_ERROR_DETAILS = {
    'account': ('Account', 'Nothing could be read: the account ID is unknown',
                'Use the --account-id argument'),
    'users': ('Users', 'The users of the account',
              'Viewer role on the User Management service'),
    'user_mfa_status': ('MFA status of the users', 'The MFA status of the users',
                        'Administrator role on the IAM Identity Service'),
    'access_groups': ('Access groups', 'The access groups of the account. Access groups that the identity cannot view '
                                       'are not returned, and this is not an error',
                      'Viewer role on the IAM Access Groups Service'),
    'access_group_members': ('Access group members', 'The members of the access groups',
                             'Viewer role on the IAM Access Groups Service'),
    'policies': ('Policies', 'The IAM policies of the account',
                 'Viewer role on the IAM Access Management service'),
    'public_access_policies': ('Public Access policies', 'The policies of the Public Access group',
                               'Viewer role on the IAM Access Management service'),
    'user_api_keys': ('API keys of the users', 'The API keys of the users',
                      'Administrator, Editor or Operator role on the IAM Identity Service'),
    'serviceid_api_keys': ('API keys of the service IDs', 'The API keys of the service IDs',
                           'Administrator, Editor or Operator role on the IAM Identity Service'),
    'account_settings': ('Account settings', 'The IAM settings of the account (MFA, API key restrictions)',
                         'Viewer role on the IAM Identity Service'),
    'public_access_settings': ('Public Access setting', 'The Public Access setting of the account',
                               'Viewer role on the IAM Access Groups Service'),
}

# The IBM Cloud API does not fail when it cannot give everything: it returns less. These are the results that are
# suspicious, and what may be missing. A result that is cut short, but not empty, cannot be detected.
POSSIBLY_INCOMPLETE_DETAILS = {
    'users': 'Only one user, or none, was returned. The API returns only the current user, without an error, when the '
             'identity cannot list the users',
    'access_groups': 'No access group other than Public Access was returned. The API does not return the groups that '
                     'the identity cannot view, without an error',
    'policies': 'No policy was returned. The API returns an empty list, without an error, when the identity cannot '
                'read the policies',
    'public_access_policies': 'Public access is enabled, and no policy was returned, neither for the account nor for '
                              'the Public Access group. The policies may not be readable',
}


class IAM(IBMCompositeResources):
    """
    The IAM configuration of the account: users, access groups, policies, API keys and account settings.
    """

    _children = [
        (Users, 'users'),
        (AccessGroups, 'access_groups'),
        (Policies, 'policies'),
        (ApiKeys, 'api_keys'),
        (AccountSettings, 'account_settings'),
    ]

    def __init__(self, facade):
        super().__init__(facade)
        self.service = 'iam'

    async def fetch_all(self, **kwargs):
        iam = self.facade.iam
        for name in [child_name for _, child_name in self._children] + ['user_mfa', 'public_access_policies']:
            self[name] = {}
            self[name + '_count'] = 0

        if not iam.account_id:
            print_exception('The account ID is unknown, the IAM service was not scanned: use --account-id')
            iam.errors['account'] = {'reason': 'error', 'http_status': None, 'failures': 1, 'partial': False}
        else:
            await self._fetch_children(resource_parent=self)
            self['user_mfa'] = self._get_user_mfa()
            self['user_mfa_count'] = len(self['user_mfa'])
            # Nobody can use the Public Access group before the setting is enabled. If the setting could not be
            # read, its policies are listed anyway.
            if self['account_settings'].get('public_access_enabled') is not False:
                public_access_policies = PublicAccessPolicies(self.facade)
                await public_access_policies.fetch_all()
                self['public_access_policies'] = dict(public_access_policies)
                self['public_access_policies_count'] = len(public_access_policies)

        # The settings are not a collection of resources, the report must not count them
        self['account_settings_count'] = 0
        self['access_errors'] = self._get_access_errors(iam.errors, self._get_possibly_incomplete(iam.errors))
        self['access_errors_count'] = len(self['access_errors'])

    def _get_user_mfa(self):
        """
        The MFA requirement of the users whose MFA status was read, which the MFA rules check. The other users are not
        in it, so that they are not counted as checked: the users that cannot have a status (not active, or not IBMid),
        and the users whose status could not be read.
        """
        return {user['id']: {
            'id': user['id'],
            'name': user['name'],
            'email': user['email'],
            'type': user['mfa']['type'],
            'enforced': user['mfa']['enforced'],
            'required_methods': user['mfa']['required_methods'],
            'effective_trait': user['mfa']['effective_trait'],
            'security_questions_required': user['mfa']['security_questions_required'],
            'complies': user['mfa']['complies'],
            'comply_state': user['mfa']['comply_state']
        } for user in self['users'].values() if user['mfa']['available']}

    def _get_possibly_incomplete(self, errors):
        """
        The data that was read without an error, but that is empty or too small to be believed. Data that could not be
        read is not here: it is in the errors.
        """
        if 'account' in errors:
            return []
        suspicious = []
        if len(self['users']) <= 1:
            suspicious.append('users')
        if not [group for group in self['access_groups'].values() if not group['is_public']]:
            suspicious.append('access_groups')
        if not self['policies']:
            suspicious.append('policies')
        public_access_enabled = self['account_settings'].get('public_access_enabled') is True
        if public_access_enabled and not (self['policies'] or self['public_access_policies']):
            suspicious.append('public_access_policies')
        return [name for name in suspicious if name not in errors]

    @staticmethod
    def _get_access_errors(errors, possibly_incomplete=()):
        """
        The data that could not be read, which makes some of the checks incomplete. They are in the report so that the
        missing data is never mistaken for a check that passed.
        """
        access_errors = {}
        for name, error in errors.items():
            title, missing, required_access = ACCESS_ERROR_DETAILS.get(name, (name, name, None))
            access_errors[name] = {'id': name, 'name': title, **error, 'missing': missing,
                                   'required_access': required_access}
        for name in possibly_incomplete:
            title, _, required_access = ACCESS_ERROR_DETAILS[name]
            access_errors[name] = {'id': name, 'name': title, 'reason': 'possibly_incomplete', 'http_status': None,
                                   'failures': 0, 'partial': False, 'missing': POSSIBLY_INCOMPLETE_DETAILS[name],
                                   'required_access': required_access}
        return access_errors

    async def finalize(self):
        self._add_groups_to_users()
        self._add_names_to_group_members()
        self._add_names_to_policy_subjects()
        self._name_policies()

    def _add_groups_to_users(self):
        for group in self['access_groups'].values():
            for member in group['members']:
                user = self['users'].get(member['iam_id'])
                if user and member['type'] == 'user':
                    user['groups'].append({'id': group['id'], 'name': group['name']})

    def _add_names_to_group_members(self):
        for group in self['access_groups'].values():
            for member in group['members']:
                user = self['users'].get(member['iam_id'])
                if user:
                    member['name'] = user['name']

    def _add_names_to_policy_subjects(self):
        for collection in ('policies', 'public_access_policies'):
            for policy in self[collection].values():
                user = self['users'].get(policy['subject_id'])
                group = self['access_groups'].get(policy['subject_id'])
                if user and policy['subject_type'] == 'unknown':
                    policy['subject_type'] = 'user'
                if user and policy['subject_type'] == 'user':
                    policy['subject_name'] = user['name']
                elif group and policy['subject_type'] == 'access_group':
                    policy['subject_name'] = group['name']

    def _name_policies(self):
        for collection in ('policies', 'public_access_policies'):
            for policy in self[collection].values():
                policy['name'] = get_policy_name(policy)
