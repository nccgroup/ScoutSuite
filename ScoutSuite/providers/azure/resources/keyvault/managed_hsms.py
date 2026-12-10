from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class ManagedHsms(AzureResources):
    """Collect Azure Key Vault Managed HSMs for CIS 8.3.1.2, 8.3.1.4, 8.3.1.5, 8.3.1.6."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        hsms, err = await self.facade.keyvault.get_managed_hsms(self.subscription_id)
        if err:
            return
        for raw_hsm in hsms:
            hsm_id, hsm = await self._parse_managed_hsm(raw_hsm)
            self[hsm_id] = hsm

    async def _parse_managed_hsm(self, raw_hsm):
        raw_id = raw_hsm.get('id') or ''
        hsm_id = get_non_provider_id(raw_id.lower())
        props = raw_hsm.get('properties') or {}
        pe_conns = props.get('privateEndpointConnections') or []
        diag_settings = await self.facade.loggingmonitoring.get_diagnostic_settings(self.subscription_id, raw_id)
        diag_enabled = False
        for ds in diag_settings or []:
            has_dest = any(
                bool(getattr(ds, attr, None))
                for attr in ('workspace_id', 'storage_account_id', 'event_hub_authorization_rule_id', 'marketplace_partner_id')
            )
            if not has_dest:
                continue
            for log in getattr(ds, 'logs', None) or []:
                cat = (getattr(log, 'category', None) or '').lower()
                cat_grp = (getattr(log, 'category_group', None) or '').lower()
                if getattr(log, 'enabled', False) and (cat == 'auditevent' or cat_grp == 'alllogs'):
                    diag_enabled = True
                    break

        return hsm_id, {
            'id': hsm_id,
            'name': raw_hsm.get('name'),
            'location': raw_hsm.get('location'),
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'purge_protection_enabled': bool(props.get('enablePurgeProtection')),
            'public_network_access_disabled': str(props.get('publicNetworkAccess') or '').lower() == 'disabled',
            'private_endpoint_enabled': len(pe_conns) > 0,
            'diagnostic_logging_enabled': diag_enabled,
        }
