from azure.mgmt.authorization import AuthorizationManagementClient

from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.azure.utils import arm_get, arm_get_paginated
from ScoutSuite.providers.utils import run_concurrently
from ScoutSuite.utils import get_user_agent


class RBACFacade:

    def __init__(self, credentials):
        self.credentials = credentials

    def get_client(self, subscription_id: str):
        client = AuthorizationManagementClient(self.credentials.get_credentials(),
                                               subscription_id=subscription_id,
                                               user_agent=get_user_agent())
        return client

    async def get_roles(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            scope = f'/subscriptions/{subscription_id}'
            return await run_concurrently(lambda: list(client.role_definitions.list(scope=scope)))
        except Exception as e:
            print_exception(f'Failed to retrieve roles: {e}')
            return []

    async def get_role_assignments(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            scope = f'/subscriptions/{subscription_id}'
            assignments = await run_concurrently(lambda: list(client.role_assignments.list_for_scope(scope=scope)))
            # Enrich with REST 2022-04-01 for condition field (CIS 5.12)
            rest_items, err = await arm_get_paginated(
                self.credentials,
                f'/subscriptions/{subscription_id}/providers/Microsoft.Authorization/roleAssignments?api-version=2022-04-01',
            )
            if not err and rest_items:
                cond_by_id = {
                    (item.get('id') or '').lower(): (item.get('properties') or {}).get('condition')
                    for item in rest_items
                }
                for a in assignments:
                    aid = (getattr(a, 'id', '') or '').lower()
                    if aid in cond_by_id:
                        setattr(a, 'condition', cond_by_id[aid])
            return assignments
        except Exception as e:
            print_exception(f'Failed to retrieve role assignments: {e}')
            return []

    async def get_root_scope_role_assignments(self):
        """Retrieve role assignments at root scope '/' for CIS 5.3.3."""
        items, err = await arm_get_paginated(
            self.credentials,
            '/providers/Microsoft.Authorization/roleAssignments?api-version=2022-04-01&$filter=atScope()',
        )
        if err:
            return [], err
        root_items = [i for i in items if (i.get('properties') or {}).get('scope') == '/']
        return root_items, None

    async def get_root_management_group_hierarchy_settings(self, tenant_id: str):
        """Retrieve Tenant Root Group hierarchy settings for CIS 5.8 and 5.9."""
        if not tenant_id:
            return None, {'status_code': None, 'code': 'MissingTenantId', 'message': 'Tenant ID unavailable'}
        payload, err = await arm_get(
            self.credentials,
            f'/providers/Microsoft.Management/managementGroups/{tenant_id}/settings?api-version=2021-04-01',
        )
        if err:
            return None, err
        values = (payload or {}).get('value')
        if isinstance(values, list):
            return (values[0] if values else {}), None
        return payload or {}, None
