from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class BastionHosts(AzureResources):
    """Collect Azure Bastion Hosts for CIS 8.4.1 and 8.4.2."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_host in await self.facade.network.get_bastion_hosts(self.subscription_id):
            host_id, host = self._parse_host(raw_host)
            self[host_id] = host

    def _parse_host(self, raw_host):
        raw_id = raw_host.get('id') or ''
        props = raw_host.get('properties') or {}
        sku_name = (raw_host.get('sku') or {}).get('name') or ''
        enable_shareable = bool(props.get('enableShareableLink'))
        is_std_or_prem = sku_name.lower() in ('standard', 'premium')
        host_id = get_non_provider_id(raw_id.lower())
        return host_id, {
            'id': host_id,
            'name': raw_host.get('name'),
            'location': raw_host.get('location'),
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'sku_name': sku_name,
            'enable_shareable_link': enable_shareable,
            'shareable_link_non_compliant': bool(is_std_or_prem and enable_shareable),
        }
