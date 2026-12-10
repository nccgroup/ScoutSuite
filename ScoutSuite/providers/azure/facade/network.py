from azure.mgmt.network import NetworkManagementClient
from azure.mgmt.resource import ResourceManagementClient

from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.azure.utils import arm_get_paginated
from ScoutSuite.providers.utils import run_concurrently
from ScoutSuite.utils import get_user_agent


class NetworkFacade:

    def __init__(self, credentials):
        self.credentials = credentials

    def get_client(self, subscription_id: str):
        client = NetworkManagementClient(self.credentials.get_credentials(),
                                         subscription_id=subscription_id,
                                         user_agent=get_user_agent())
        return client

    async def get_network_watchers(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(
                lambda: list(client.network_watchers.list_all())
            )
        except Exception as e:
            print_exception(f'Failed to retrieve network watchers: {e}')
            return []

    async def get_network_security_groups(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(
                lambda: list(client.network_security_groups.list_all())
            )
        except Exception as e:
            print_exception(f'Failed to retrieve network security groups: {e}')
            return []

    async def get_application_security_groups(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(
                lambda: list(client.application_security_groups.list_all())
            )
        except Exception as e:
            print_exception(f'Failed to retrieve application security groups: {e}')
            return []

    async def get_virtual_networks(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            vnets = await run_concurrently(
                lambda: list(client.virtual_networks.list_all())
            )
            # Enrich subnets with defaultOutboundAccess from ARM REST 2023-09-01 (CIS 7.11)
            rest_vnets, err = await arm_get_paginated(
                self.credentials,
                f'/subscriptions/{subscription_id}/providers/Microsoft.Network/virtualNetworks?api-version=2023-09-01',
            )
            if not err and rest_vnets:
                subnet_outbound = {}
                for rv in rest_vnets:
                    for rs in ((rv.get('properties') or {}).get('subnets') or []):
                        sid = (rs.get('id') or '').lower()
                        if sid:
                            subnet_outbound[sid] = (rs.get('properties') or {}).get('defaultOutboundAccess')
                for vnet in vnets:
                    for sub in (getattr(vnet, 'subnets', None) or []):
                        sid = (getattr(sub, 'id', '') or '').lower()
                        if sid in subnet_outbound:
                            setattr(sub, 'default_outbound_access', subnet_outbound[sid])
            return vnets
        except Exception as e:
            print_exception(f'Failed to retrieve virtual networks: {e}')
            return []

    async def get_network_interfaces(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(
                lambda: list(client.network_interfaces.list_all())
            )
        except Exception as e:
            print_exception(f'Failed to retrieve network interfaces: {e}')
            return []

    async def get_application_gateways(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Network/applicationGateways?api-version=2023-09-01',
        )
        if not err:
            return items
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(lambda: list(client.application_gateways.list_all()))
        except Exception as e:
            print_exception(f'Failed to retrieve application gateways: {e}')
            return []

    async def get_waf_policies(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies?api-version=2023-09-01',
        )
        if not err:
            return items
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(lambda: list(client.web_application_firewall_policies.list_all()))
        except Exception as e:
            print_exception(f'Failed to retrieve WAF policies: {e}')
            return []

    async def get_flow_logs(self, subscription_id: str, watcher_rg: str, watcher_name: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/resourceGroups/{watcher_rg}/providers/Microsoft.Network/networkWatchers/{watcher_name}/flowLogs?api-version=2023-09-01',
        )
        if err:
            return []
        return items

    async def get_virtual_network_gateways(self, subscription_id: str):
        try:
            res_client = ResourceManagementClient(
                self.credentials.get_credentials(), subscription_id=subscription_id, user_agent=get_user_agent()
            )
            rgs = await run_concurrently(lambda: list(res_client.resource_groups.list()))
            gateways = []
            for rg in rgs:
                items, err = await arm_get_paginated(
                    self.credentials,
                    f'/subscriptions/{subscription_id}/resourceGroups/{rg.name}/providers/Microsoft.Network/virtualNetworkGateways?api-version=2023-09-01',
                )
                if not err and items:
                    gateways.extend(items)
            return gateways
        except Exception as e:
            print_exception(f'Failed to retrieve virtual network gateways: {e}')
            return []

    async def get_bastion_hosts(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Network/bastionHosts?api-version=2023-09-01',
        )
        if err:
            return []
        return items

    async def get_public_ip_addresses(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Network/publicIPAddresses?api-version=2023-09-01',
        )
        if not err:
            return items
        try:
            client = self.get_client(subscription_id)
            return await run_concurrently(lambda: list(client.public_ip_addresses.list_all()))
        except Exception as e:
            print_exception(f'Failed to retrieve public IP addresses: {e}')
            return []

    async def get_front_door_profiles(self, subscription_id: str):
        profiles, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Cdn/profiles?api-version=2023-05-01',
        )
        if err:
            return []
        return profiles

    async def get_front_door_profile_details(self, profile_id: str):
        endpoints, _ = await arm_get_paginated(
            self.credentials, f'{profile_id}/afdEndpoints?api-version=2023-05-01'
        )
        custom_domains, _ = await arm_get_paginated(
            self.credentials, f'{profile_id}/customDomains?api-version=2023-05-01'
        )
        security_policies, _ = await arm_get_paginated(
            self.credentials, f'{profile_id}/securityPolicies?api-version=2023-05-01'
        )
        return endpoints, custom_domains, security_policies

    async def get_front_door_waf_policies(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.Network/FrontDoorWebApplicationFirewallPolicies?api-version=2022-05-01',
        )
        if err:
            return []
        return items
