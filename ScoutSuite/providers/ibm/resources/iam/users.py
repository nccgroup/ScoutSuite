from ScoutSuite.providers.ibm.resources.base import IBMResources
from ScoutSuite.providers.utils import get_and_set_concurrently

ID_BASED_MFA = 'id_based_mfa'
ACCOUNT_BASED_MFA = 'account_based_mfa'

# The MFA traits of the ID based MFA that mean that there is no MFA
NO_MFA_TRAITS = ('NONE', 'NONE_NO_ROPC')

# The methods of the account based MFA that are multifactor authentication. The security questions are not: alone, they
# are not a MFA.
ACCOUNT_BASED_MFA_METHODS = ('totp', 'verisign')


def parse_mfa_status(status):
    """
    Parses the answer of the MFA status of a user.

    'available' is True if the status says if MFA is required of the user, and only then are the other values known:
    'enforced' (is a MFA method required?) and 'required_methods'. Without it they are None, which is not "no MFA".

    The requirement that applies to the user is described by 'effective_mfa_type'.
    - ID based MFA: the requirement is a trait ('effective_trait'), and 'NONE' means that MFA is not required.
    - Account based MFA (the previous model): each method has a 'required' flag. MFA is required if one of the
      multifactor methods is. Security questions are not one.
    """
    mfa = {'available': False, 'type': None, 'enforced': None, 'required_methods': [], 'effective_trait': None,
           'user_specific_trait': None, 'security_questions_required': None, 'complies': None, 'comply_state': None}
    if not status:
        return mfa
    mfa['type'] = status.get('effective_mfa_type')
    if mfa['type'] == ACCOUNT_BASED_MFA:
        enrollment = status.get(ACCOUNT_BASED_MFA) or {}
        flags = {method: (enrollment.get(method) or {}).get('required') for method in ACCOUNT_BASED_MFA_METHODS}
        mfa['required_methods'] = [method for method, required in flags.items() if required is True]
        mfa['security_questions_required'] = (enrollment.get('security_questions') or {}).get('required')
        mfa['enforced'] = bool(mfa['required_methods'])
        mfa['available'] = any(isinstance(required, bool) for required in flags.values())
    elif mfa['type'] == ID_BASED_MFA:
        enrollment = status.get(ID_BASED_MFA) or {}
        mfa['effective_trait'] = enrollment.get('trait_effective')
        mfa['user_specific_trait'] = enrollment.get('trait_user_specific')
        mfa['comply_state'] = enrollment.get('comply_state')
        if mfa['effective_trait']:
            mfa['enforced'] = mfa['effective_trait'] not in NO_MFA_TRAITS
            mfa['required_methods'] = [mfa['effective_trait']] if mfa['enforced'] else []
            mfa['available'] = True
    else:
        return mfa
    mfa['complies'] = enrollment.get('complies')
    if not mfa['available']:
        mfa['enforced'] = None
        mfa['required_methods'] = []
    return mfa


class Users(IBMResources):
    """
    The users of the account, with their MFA status. Their groups are added by IAM.finalize.
    """

    async def fetch_all(self, **kwargs):
        for raw_user in await self.facade.iam.get_users():
            user = self._parse_user(raw_user)
            if user:
                self[user['id']] = user
        # The MFA status can only be read for the users that can log in with an IBMid
        users_with_mfa = [user for user in self.values() if user['state'] == 'ACTIVE' and user['realm'] == 'IBMid']
        await get_and_set_concurrently([self._get_and_set_mfa], users_with_mfa)

    @staticmethod
    def _parse_user(raw_user):
        iam_id = raw_user.get('iam_id')
        if not iam_id:
            return None
        name = ' '.join(part for part in (raw_user.get('firstname'), raw_user.get('lastname')) if part)
        return {
            'id': iam_id,
            'name': name or raw_user.get('user_id') or raw_user.get('email') or iam_id,
            'email': raw_user.get('email'),
            'state': raw_user.get('state'),
            'realm': raw_user.get('realm'),
            'mfa': parse_mfa_status(None),
            'groups': []
        }

    async def _get_and_set_mfa(self, user, **kwargs):
        status = await self.facade.iam.get_user_mfa_status(user['id'])
        user['mfa'] = parse_mfa_status(status)
        if status and not user['mfa']['available']:
            # An answer that does not say if MFA is required is missing data, it is not a user without MFA
            self.facade.iam.record_unexpected_response('user_mfa_status')
