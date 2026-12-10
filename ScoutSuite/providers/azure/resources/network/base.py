from ScoutSuite.providers.azure.resources.subscriptions import Subscriptions
from ScoutSuite.providers.utils import get_non_provider_id
from .application_security_groups import ApplicationSecurityGroups
from .application_gateways import ApplicationGateways
from .bastion_hosts import BastionHosts
from .flow_logs import FlowLogs
from .front_doors import FrontDoors
from .network_interfaces import NetworkInterfaces
from .public_ip_addresses import PublicIpAddresses
from .security_groups import SecurityGroups
from .virtual_networks import VirtualNetworks
from .vpn_gateways import VpnGateways
from .watchers import Watchers


class Networks(Subscriptions):
    _children = [
        (VirtualNetworks, 'virtual_networks'),
        (SecurityGroups, 'security_groups'),
        (ApplicationSecurityGroups, 'application_security_groups'),
        (NetworkInterfaces, 'network_interfaces'),
        (Watchers, 'watchers'),
        (ApplicationGateways, 'application_gateways'),
        (FlowLogs, 'flow_logs'),
        (VpnGateways, 'vpn_gateways'),
        (FrontDoors, 'front_doors'),
        (BastionHosts, 'bastion_hosts'),
        (PublicIpAddresses, 'public_ip_addresses'),
    ]

    async def finalize(self):
        await self._match_subnets_and_security_groups()
        await self._match_subnets_and_network_interfaces()
        await self._match_asgs_and_network_interfaces()
        await self._match_public_ips_and_ddos_vnets()

    async def _match_subnets_and_security_groups(self):
        """
        Goes through each security groups' subnets and adds the ID of the subnet's virtual network.
        This is useful in the partials as both the subnet and its network's IDs are needed to build the path.
        """
        for subscription in self['subscriptions']:
            for sg in self['subscriptions'][subscription]['security_groups']:
                for subnet in self['subscriptions'][subscription]['security_groups'][sg]['subnets']:
                    for network in self['subscriptions'][subscription]['virtual_networks']:
                        for network_subnet in self['subscriptions'][subscription]['virtual_networks'][network].get('subnets', []):
                            if subnet == network_subnet:
                                self['subscriptions'][subscription]['security_groups'][sg]['subnets'][subnet]['virtual_network_id'] = network

    async def _match_subnets_and_network_interfaces(self):
        """
        Goes through each security groups' subnets and adds the network interfaces and instances that are placed in it.
        """
        for subscription in self['subscriptions']:
            for interface in self['subscriptions'][subscription]['network_interfaces']:
                subnet_id = self['subscriptions'][subscription]['network_interfaces'][interface]['ip_configuration']['subnet']['id']
                for network in self['subscriptions'][subscription]['virtual_networks']:
                    for network_subnet in self['subscriptions'][subscription]['virtual_networks'][network].get('subnets', []):
                        if not 'instances' in self['subscriptions'][subscription]['virtual_networks'][network]['subnets'][network_subnet]:
                            self['subscriptions'][subscription]['virtual_networks'][network]['subnets'][network_subnet]['instances'] = []
                        if subnet_id == network_subnet:
                            self['subscriptions'][subscription]['network_interfaces'][interface]['ip_configuration']['subnet'][
                                'virtual_network_id'] = network
                            self['subscriptions'][subscription]['virtual_networks'][network]['subnets'][network_subnet]['instances'].append(
                                self['subscriptions'][subscription]['network_interfaces'][interface]['virtual_machine'])

    async def _match_asgs_and_network_interfaces(self):
        """
        Goes through each application security group and add the network interfaces and instances that are placed in it.
        """
        for subscription in self['subscriptions']:
            for interface in self['subscriptions'][subscription]['network_interfaces']:
                for asg in self['subscriptions'][subscription]['network_interfaces'][interface]['ip_configuration']['application_security_groups']:
                    self['subscriptions'][subscription]['application_security_groups'][asg]['network_interfaces'].append(interface)

    async def _match_public_ips_and_ddos_vnets(self):
        """
        CIS 8.5: Public IPs attached to resources in a DDoS-protected VNet are protected.
        """
        for sub_data in self.get('subscriptions', {}).values():
            ddos_vnet_ids = {
                vid for vid, vnet in (sub_data.get('virtual_networks') or {}).items()
                if vnet.get('enable_ddos_protection')
            }
            if not ddos_vnet_ids:
                continue
            nic_vnet_by_ipcfg = {}
            for nic in (sub_data.get('network_interfaces') or {}).values():
                ip_cfg = nic.get('ip_configuration') or {}
                subnet = ip_cfg.get('subnet') or {}
                vnet_id = subnet.get('virtual_network_id')
                raw_nic_id = (nic.get('id') or '').lower()
                if vnet_id and raw_nic_id:
                    nic_vnet_by_ipcfg[raw_nic_id] = vnet_id

            for pip in (sub_data.get('public_ip_addresses') or {}).values():
                if pip.get('is_nat_gateway_pip') or pip.get('ddos_protected'):
                    continue
                ip_cfg_id = (pip.get('ip_configuration_id') or '').lower()
                if not ip_cfg_id:
                    continue
                # Check if attached NIC belongs to a DDoS-enabled VNet
                nic_part = ip_cfg_id.split('/ipconfigurations/')[0]
                if nic_part and get_non_provider_id(nic_part) in nic_vnet_by_ipcfg:
                    vnet_id = nic_vnet_by_ipcfg[get_non_provider_id(nic_part)]
                    if vnet_id in ddos_vnet_ids:
                        pip['ddos_protected'] = True
                        pip['ddos_protection_non_compliant'] = False
