from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.utils import get_non_provider_id


class Pricings(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_pricing in await self.facade.securitycenter.get_pricings(self.subscription_id):
            id, pricing = self._parse_pricing(raw_pricing)
            self[id] = pricing

    def _parse_pricing(self, pricing):
        pricing_dict = {}
        if isinstance(pricing, dict):
            props = pricing.get('properties') or {}
            raw_id = pricing.get('id') or pricing.get('name') or ''
            name = pricing.get('name')
            tier = props.get('pricingTier') or 'Free'
            sub_plan = props.get('subPlan')
            raw_exts = props.get('extensions') or []
            extensions = {
                ext.get('name'): (str(ext.get('isEnabled')).lower() == 'true')
                for ext in raw_exts
                if ext.get('name')
            }
        else:
            raw_id = pricing.id
            name = pricing.name
            tier = pricing.pricing_tier
            sub_plan = getattr(pricing, 'sub_plan', None)
            extensions = {}

        pricing_dict['id'] = get_non_provider_id(raw_id)
        pricing_dict['name'] = name
        pricing_dict['pricing_tier'] = tier
        pricing_dict['sub_plan'] = sub_plan
        pricing_dict['extensions'] = extensions
        pricing_dict['file_integrity_monitoring_enabled'] = bool(
            tier == 'Standard' and sub_plan == 'P2' and extensions.get('FileIntegrityMonitoring') is True
        )
        pricing_dict['ai_prompt_evidence_enabled'] = bool(
            tier == 'Standard' and extensions.get('AIPromptEvidence') is True
        )
        pricing_dict['agentless_vm_scanning_enabled'] = bool(
            tier == 'Standard' and extensions.get('AgentlessVmScanning') is True
        )

        return pricing_dict['id'], pricing_dict
