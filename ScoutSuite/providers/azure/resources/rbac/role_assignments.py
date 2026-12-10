from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources

USER_ACCESS_ADMIN_ROLE_ID = '18d7d88d-d35e-4fb5-a5c3-7773c20a72d9'
RBAC_ADMIN_ROLE_ID = 'f58310d9-a9f6-439a-9e8d-f62e7b41a168'
OWNER_ROLE_ID = '8e3af657-a8ff-443c-a75c-2fe8c4bcb635'


class RoleAssignments(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_role_assignment in await self.facade.rbac.get_role_assignments(self.subscription_id):
            id, role_assignment = self._parse_role_assignment(raw_role_assignment)
            self[id] = role_assignment

    def _parse_role_assignment(self, raw_role_assignment):
        role_assignment_dict = {}
        role_assignment_dict['id'] = raw_role_assignment.name
        role_assignment_dict['name'] = raw_role_assignment.name
        role_assignment_dict['role_definition_id'] = raw_role_assignment.role_definition_id
        role_assignment_dict['type'] = raw_role_assignment.type
        role_assignment_dict['scope'] = raw_role_assignment.scope
        role_assignment_dict['principal_id'] = raw_role_assignment.principal_id
        role_assignment_dict['principal_type'] = raw_role_assignment.principal_type
        role_assignment_dict['can_delegate'] = "None"
        role_assignment_dict['condition'] = getattr(raw_role_assignment, 'condition', None)
        role_def_guid = (raw_role_assignment.role_definition_id or '').rstrip('/').split('/')[-1].lower()
        scope = raw_role_assignment.scope or ''
        role_assignment_dict['is_subscription_owner'] = (
            role_def_guid == OWNER_ROLE_ID and scope.lower() == f'/subscriptions/{self.subscription_id}'.lower()
        )
        role_assignment_dict['unrestricted_rbac_delegation'] = (
            scope != '/' and (
                role_def_guid == USER_ACCESS_ADMIN_ROLE_ID
                or (role_def_guid == RBAC_ADMIN_ROLE_ID and not role_assignment_dict['condition'])
            )
        )
        role_assignment_dict['additional_properties'] = raw_role_assignment.additional_properties
        return role_assignment_dict['id'], role_assignment_dict
