from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class LogAnalyticsWorkspaces(AzureResources):
    """Collect Log Analytics workspaces for CIS 6.1.6."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        workspaces, err = await self.facade.loggingmonitoring.get_log_analytics_workspaces(self.subscription_id)
        if err:
            return
        for raw_ws in workspaces:
            ws_id, ws = self._parse_workspace(raw_ws)
            self[ws_id] = ws

    def _parse_workspace(self, raw_ws):
        props = raw_ws.get('properties') or {}
        ingestion = props.get('publicNetworkAccessForIngestion') or 'Enabled'
        query = props.get('publicNetworkAccessForQuery') or 'Enabled'
        raw_id = raw_ws.get('id') or ''
        ws_id = get_non_provider_id(raw_id.lower())
        return ws_id, {
            'id': ws_id,
            'name': raw_ws.get('name'),
            'location': raw_ws.get('location'),
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'public_network_access_for_ingestion': ingestion,
            'public_network_access_for_query': query,
            'public_network_access_disabled': (
                str(ingestion).lower() == 'disabled' and str(query).lower() == 'disabled'
            ),
        }
