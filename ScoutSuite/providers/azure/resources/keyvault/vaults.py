from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.utils import get_non_provider_id
from ScoutSuite.providers.azure.utils import get_resource_group_name


class Vaults(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        for raw_vault in await self.facade.keyvault.get_key_vaults(self.subscription_id):
            id, vault = self._parse_key_vault(raw_vault)
            dp = await self.facade.keyvault.get_vault_dataplane_audit(
                vault.get('vault_uri'), sku_name=vault.get('sku_name')
            )
            vault['dataplane_status'] = dp.get('status')
            vault['dataplane_error'] = dp.get('error')
            is_rbac = vault.get('rbac_authorization_enabled', False)
            if dp.get('status') == 'ok':
                keys_no_exp = dp.get('keys_without_expiration', [])
                secrets_no_exp = dp.get('secrets_without_expiration', [])
                vault['keys_without_expiration_rbac'] = bool(is_rbac and keys_no_exp)
                vault['keys_without_expiration_policy'] = bool((not is_rbac) and keys_no_exp)
                vault['secrets_without_expiration_rbac'] = bool(is_rbac and secrets_no_exp)
                vault['secrets_without_expiration_policy'] = bool((not is_rbac) and secrets_no_exp)
                vault['certificates_exceeding_12_months'] = bool(dp.get('certificates_exceeding_12_months'))
                vault['keys_without_auto_rotation'] = bool(dp.get('keys_without_auto_rotation'))
                vault['premium_keys_not_hsm_protected'] = bool(dp.get('premium_keys_not_hsm'))
                vault['dataplane_details'] = dp
            else:
                vault['keys_without_expiration_rbac'] = None
                vault['keys_without_expiration_policy'] = None
                vault['secrets_without_expiration_rbac'] = None
                vault['secrets_without_expiration_policy'] = None
                vault['certificates_exceeding_12_months'] = None
                vault['keys_without_auto_rotation'] = None
                vault['premium_keys_not_hsm_protected'] = None
            self[id] = vault

    def _parse_key_vault(self, raw_vault):
        vault = {}
        vault['id'] = get_non_provider_id(raw_vault.id)
        vault['arm_id'] = raw_vault.id
        vault['name'] = raw_vault.name
        vault['type'] = raw_vault.type
        vault['location'] = raw_vault.location

        vault['additional_properties'] = raw_vault.additional_properties
        if raw_vault.tags is not None:
            vault['tags'] = ["{}:{}".format(key, value) for key, value in raw_vault.tags.items()]
        else:
            vault['tags'] = []
        vault['resource_group_name'] = get_resource_group_name(raw_vault.id)
        vault['properties'] = raw_vault.properties
        props = raw_vault.properties
        soft_delete = bool(getattr(props, 'enable_soft_delete', False))
        purge_protection = bool(getattr(props, 'enable_purge_protection', False))
        vault['soft_delete_enabled'] = soft_delete
        vault['purge_protection_enabled'] = purge_protection
        vault['recovery_protection_enabled'] = soft_delete and purge_protection
        vault['public_access_allowed'] = self._is_public_access_allowed(raw_vault)

        pna = getattr(props, 'public_network_access', None)
        vault['public_network_access'] = pna
        # CIS 8.3.11: publicNetworkAccess must be 'Disabled'
        vault['public_network_access_disabled'] = str(pna).lower() == 'disabled' if pna is not None else False
        # CIS 8.3.10: networkAcls.defaultAction == 'Deny' (or publicNetworkAccess == 'Disabled')
        net_acls = getattr(props, 'network_acls', None)
        default_action = getattr(net_acls, 'default_action', None) if net_acls else None
        vault['network_acls_default_action'] = default_action or 'Allow'
        vault['network_acls_default_deny'] = (
            vault['public_network_access_disabled'] or str(vault['network_acls_default_action']).lower() == 'deny'
        )
        # CIS 8.3.12: Private endpoints
        pe_conns = getattr(props, 'private_endpoint_connections', None) or []
        vault['private_endpoint_connections_count'] = len(pe_conns)
        vault['private_endpoint_enabled'] = len(pe_conns) > 0
        sku = getattr(props, 'sku', None)
        vault['sku_name'] = getattr(sku, 'name', None) if sku else None
        vault['vault_uri'] = getattr(props, 'vault_uri', None)
        vault['rbac_authorization_enabled'] = bool(getattr(props, 'enable_rbac_authorization', False))
        return vault['id'], vault

    def _is_public_access_allowed(self, raw_vault):
        return raw_vault.properties.network_acls is None or raw_vault.properties.network_acls.default_action == 'Allow'
