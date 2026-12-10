from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources

USER_ACCESS_ADMIN_ROLE_ID = '18d7d88d-d35e-4fb5-a5c3-7773c20a72d9'
RBAC_ADMIN_ROLE_ID = 'f58310d9-a9f6-439a-9e8d-f62e7b41a168'
OWNER_ROLE_ID = '8e3af657-a8ff-443c-a75c-2fe8c4bcb635'


class CustomRolesReport(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        custom_role_dict = {}
        custom_role_dict['id'] = self.subscription_id
        custom_role_dict['missing_custom_role_administering_resource_locks'] = True

        for raw_role in await self.facade.rbac.get_roles(self.subscription_id):
            if raw_role.role_name == 'Resource Lock Administrator':
                custom_role_dict['missing_custom_role_administering_resource_locks'] = False

        custom_role_dict['subscription_owners_count'] = 0
        custom_role_dict['subscription_owners_compliant'] = False
        custom_role_dict['unrestricted_rbac_delegation_exists'] = False

        # Root '/' scope User Access Administrator check (CIS 5.3.3)
        root_assignments, root_err = await self.facade.rbac.get_root_scope_role_assignments()
        if root_err:
            custom_role_dict['root_user_access_admin_status'] = 'error'
            custom_role_dict['root_user_access_admin_error'] = root_err
            custom_role_dict['root_user_access_admin_exists'] = None
        else:
            custom_role_dict['root_user_access_admin_status'] = 'ok'
            custom_role_dict['root_user_access_admin_exists'] = any(
                ((a.get('properties') or {}).get('roleDefinitionId') or '').rstrip('/').split('/')[-1].lower()
                == USER_ACCESS_ADMIN_ROLE_ID
                for a in root_assignments
            )

        # Root management group hierarchy settings (CIS 5.8, 5.9)
        tenant_id = self.facade.credentials.get_tenant_id()
        mg_settings, mg_err = await self.facade.rbac.get_root_management_group_hierarchy_settings(tenant_id)
        if mg_err:
            custom_role_dict['management_group_settings_status'] = 'error'
            custom_role_dict['management_group_settings_error'] = mg_err
            custom_role_dict['default_mg_is_not_root'] = None
            custom_role_dict['mg_creation_requires_write_perm'] = None
        else:
            props = (mg_settings or {}).get('properties') or {}
            default_mg = props.get('defaultManagementGroup') or ''
            root_mg_id = f'/providers/Microsoft.Management/managementGroups/{tenant_id}'.lower()
            custom_role_dict['management_group_settings_status'] = 'ok'
            custom_role_dict['default_mg_is_not_root'] = bool(
                default_mg and default_mg.lower() != root_mg_id and default_mg.lower() != (tenant_id or '').lower()
            )
            custom_role_dict['mg_creation_requires_write_perm'] = bool(
                props.get('requireAuthorizationForGroupCreation') is True
            )

        self[custom_role_dict['id']] = custom_role_dict
