from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class PublicIpAddresses(AzureResources):
    """Collect Public IP Addresses for CIS 8.5 (Azure DDoS Protection)."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_pip in await self.facade.network.get_public_ip_addresses(self.subscription_id):
            pip_id, pip = self._parse_pip(raw_pip)
            self[pip_id] = pip

    def _parse_pip(self, raw_pip):
        if isinstance(raw_pip, dict):
            raw_id = raw_pip.get('id') or ''
            name = raw_pip.get('name')
            location = raw_pip.get('location')
            props = raw_pip.get('properties') or {}
            ddos_settings = props.get('ddosSettings') or {}
            protection_mode = ddos_settings.get('protectionMode')
            nat_gw = props.get('natGateway')
            ip_config = props.get('ipConfiguration') or {}
            ip_config_id = ip_config.get('id') or ''
        else:
            raw_id = getattr(raw_pip, 'id', '') or ''
            name = getattr(raw_pip, 'name', None)
            location = getattr(raw_pip, 'location', None)
            ddos_settings = getattr(raw_pip, 'ddos_settings', None)
            protection_mode = getattr(ddos_settings, 'protection_mode', None) if ddos_settings else None
            nat_gw = getattr(raw_pip, 'nat_gateway', None)
            ip_config = getattr(raw_pip, 'ip_configuration', None)
            ip_config_id = getattr(ip_config, 'id', '') or '' if ip_config else ''

        is_nat_gw_pip = bool(nat_gw) or '/natgateways/' in ip_config_id.lower()
        direct_protected = str(protection_mode or '').lower() == 'enabled'
        pip_id = get_non_provider_id(raw_id.lower())
        return pip_id, {
            'id': pip_id,
            'name': name,
            'location': location,
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'ddos_protection_mode': protection_mode,
            'is_nat_gateway_pip': is_nat_gw_pip,
            'ip_configuration_id': ip_config_id,
            'ddos_protected': direct_protected,
            'ddos_protection_non_compliant': (not is_nat_gw_pip) and (not direct_protected),
        }
