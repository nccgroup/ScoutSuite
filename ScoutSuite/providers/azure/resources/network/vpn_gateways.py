from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class VpnGateways(AzureResources):
    """Collect Virtual Network Gateways for CIS 7.7 (P2S Entra ID auth only)."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_gw in await self.facade.network.get_virtual_network_gateways(self.subscription_id):
            gw_id, gw = self._parse_gateway(raw_gw)
            self[gw_id] = gw

    def _parse_gateway(self, raw_gw):
        raw_id = raw_gw.get('id') or ''
        props = raw_gw.get('properties') or {}
        vpn_client_cfg = props.get('vpnClientConfiguration')
        has_p2s = vpn_client_cfg is not None
        auth_types = (vpn_client_cfg or {}).get('vpnAuthenticationTypes') or []
        p2s_aad_only = (
            [str(t).upper() for t in auth_types] == ['AAD']
            if has_p2s
            else True
        )
        gw_id = get_non_provider_id(raw_id.lower())
        return gw_id, {
            'id': gw_id,
            'name': raw_gw.get('name'),
            'location': raw_gw.get('location'),
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'has_p2s_config': has_p2s,
            'vpn_authentication_types': auth_types,
            'p2s_aad_only_non_compliant': bool(has_p2s and not p2s_aad_only),
        }
