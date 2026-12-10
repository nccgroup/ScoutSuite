from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class FlowLogs(AzureResources):
    """Collect Network Watcher Flow Logs (VNet and NSG) for CIS 7.6 and 7.12."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        watchers = await self.facade.network.get_network_watchers(self.subscription_id)
        for watcher in watchers or []:
            w_id = getattr(watcher, 'id', '') or ''
            w_name = getattr(watcher, 'name', None)
            if not w_name or '/resourceGroups/' not in w_id:
                continue
            w_rg = get_resource_group_name(w_id)
            for raw_fl in await self.facade.network.get_flow_logs(self.subscription_id, w_rg, w_name):
                fl_id, fl = self._parse_flow_log(raw_fl)
                self[fl_id] = fl

    def _parse_flow_log(self, raw_fl):
        raw_id = raw_fl.get('id') or ''
        props = raw_fl.get('properties') or {}
        target_id = props.get('targetResourceId') or ''
        enabled = bool(props.get('enabled'))
        ret = props.get('retentionPolicy') or {}
        days = ret.get('days')
        ret_enabled = ret.get('enabled', True)
        retention_ok = bool(ret_enabled and days is not None and (int(days) == 0 or int(days) >= 90))
        target_lower = target_id.lower()
        if '/virtualnetworks/' in target_lower:
            target_type = 'vnet'
        elif '/networksecuritygroups/' in target_lower:
            target_type = 'nsg'
        else:
            target_type = 'other'

        fl_id = get_non_provider_id(raw_id.lower())
        return fl_id, {
            'id': fl_id,
            'name': raw_fl.get('name'),
            'location': raw_fl.get('location'),
            'target_resource_id': target_id,
            'target_type': target_type,
            'enabled': enabled,
            'retention_days': days,
            'vnet_flow_log_non_compliant': (target_type == 'vnet' and (not enabled or not retention_ok)),
            # CIS 7.12: disabled NSG flow logs left by migration are out of scope
            'nsg_flow_log_non_compliant': (target_type == 'nsg' and enabled and not retention_ok),
        }
