from ScoutSuite.providers.azure.resources.subscriptions import Subscriptions

from .role_assignments import RoleAssignments
from .roles import Roles
from .custom_roles_report import  CustomRolesReport


class RBAC(Subscriptions):
    _children = [
        (Roles, 'roles'),
        (RoleAssignments, 'role_assignments'),
        (CustomRolesReport, 'custom_roles_report'),
    ]

    async def finalize(self):
        for sub_id, sub_data in self.get('subscriptions', {}).items():
            assignments = (sub_data.get('role_assignments') or {}).values()
            owner_count = sum(1 for a in assignments if a.get('is_subscription_owner'))
            unrestricted = any(a.get('unrestricted_rbac_delegation') for a in assignments)
            report = (sub_data.get('custom_roles_report') or {}).get(sub_id)
            if report is not None:
                report['subscription_owners_count'] = owner_count
                report['subscription_owners_compliant'] = 2 <= owner_count <= 3
                report['unrestricted_rbac_delegation_exists'] = unrestricted

    def get_user_id_list(self):
        """
        Generates and returns a unique list of user IDs which have a role assigned.
        """
        user_set = set()
        for subscription in self['subscriptions'].values():
            for role_assignment in subscription['role_assignments'].values():
                if role_assignment['principal_type'] == 'User':
                    user_set.add(role_assignment['principal_id'])
        return list(user_set)

