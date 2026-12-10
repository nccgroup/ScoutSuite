from ScoutSuite.providers.azure.resources.subscriptions import Subscriptions

from .auto_provisioning_settings import AutoProvisioningSettings
from .pricings import Pricings
from .security_contacts import SecurityContacts
from .settings import Settings
from .compliance_results import ComplianceResults
from .regulatory_compliance_results import RegulatoryComplianceResults


class SecurityCenter(Subscriptions):
    _children = [
        (AutoProvisioningSettings, 'auto_provisioning_settings'),
        (Pricings, 'pricings'),
        (SecurityContacts, 'security_contacts'),
        (Settings, 'settings'),
        (ComplianceResults, 'compliance_results'),
        (RegulatoryComplianceResults, 'regulatory_compliance_results')
    ]

    async def finalize(self):
        # CIS 8.1.3.4: AgentlessVmScanning can be enabled on VirtualMachines (P2) OR CloudPosture
        for sub_data in self.get('subscriptions', {}).values():
            pricings = (sub_data.get('pricings') or {}).values()
            any_agentless = any(p.get('agentless_vm_scanning_enabled') for p in pricings)
            for p in pricings:
                if p.get('name') in ('VirtualMachines', 'CloudPosture'):
                    p['effective_agentless_vm_scanning_enabled'] = any_agentless
