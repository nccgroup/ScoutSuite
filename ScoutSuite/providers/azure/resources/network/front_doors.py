from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


class FrontDoors(AzureResources):
    """Collect Azure Front Door Standard/Premium profiles and WAF coverage for CIS 7.10."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        profiles = await self.facade.network.get_front_door_profiles(self.subscription_id)
        afd_profiles = [
            p for p in (profiles or [])
            if ((p.get('sku') or {}).get('name') or '') in ('Standard_AzureFrontDoor', 'Premium_AzureFrontDoor')
        ]
        if not afd_profiles:
            return

        waf_policies = await self.facade.network.get_front_door_waf_policies(self.subscription_id)
        enabled_wafs = {
            (w.get('id') or '').lower()
            for w in (waf_policies or [])
            if (((w.get('properties') or {}).get('policySettings') or {}).get('enabledState') or '').lower() == 'enabled'
        }

        for prof in afd_profiles:
            pid = prof.get('id') or ''
            endpoints, custom_domains, sec_policies = await self.facade.network.get_front_door_profile_details(pid)
            covered_domains = set()
            for sp in sec_policies or []:
                sprops = sp.get('properties') or {}
                params = sprops.get('parameters') or {}
                waf_id = ((params.get('wafPolicy') or {}).get('id') or '').lower()
                if waf_id and waf_id in enabled_wafs:
                    for assoc in params.get('associations') or []:
                        for dom in assoc.get('domains') or []:
                            did = (dom.get('id') or '').lower()
                            if did:
                                covered_domains.add(did)

            required_ids = {
                (e.get('id') or '').lower() for e in (endpoints or []) if e.get('id')
            } | {
                (d.get('id') or '').lower() for d in (custom_domains or []) if d.get('id')
            }
            uncovered = sorted(required_ids - covered_domains)
            fd_id = get_non_provider_id(pid.lower())
            self[fd_id] = {
                'id': fd_id,
                'name': prof.get('name'),
                'sku_name': (prof.get('sku') or {}).get('name'),
                'resource_group_name': get_resource_group_name(pid) if '/resourceGroups/' in pid else None,
                'endpoints_and_domains_count': len(required_ids),
                'uncovered_domains': uncovered,
                'waf_enabled': len(required_ids) > 0 and len(uncovered) == 0,
            }
