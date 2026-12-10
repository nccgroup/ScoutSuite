from azure.mgmt.keyvault import KeyVaultManagementClient

from ScoutSuite.core.console import print_exception
from ScoutSuite.providers.azure.utils import (
    arm_get_paginated,
    keyvault_dataplane_get,
    keyvault_dataplane_get_paginated,
)
from ScoutSuite.providers.utils import run_concurrently
from ScoutSuite.utils import get_user_agent


class KeyVaultFacade:

    def __init__(self, credentials):
        self.credentials = credentials

    def get_client(self, subscription_id: str):
        client = KeyVaultManagementClient(self.credentials.get_credentials(),
                                          subscription_id=subscription_id, user_agent=get_user_agent())
        return client

    async def get_key_vaults(self, subscription_id: str):
        try:
            client = self.get_client(subscription_id)
            vaults = await run_concurrently(
                lambda: list(client.vaults.list_by_subscription()))
            # Enrich from ARM REST 2023-07-01 for publicNetworkAccess
            rest_vaults, err = await arm_get_paginated(
                self.credentials,
                f'/subscriptions/{subscription_id}/providers/Microsoft.KeyVault/vaults?api-version=2023-07-01',
            )
            if not err and rest_vaults:
                by_id = {(v.get('id') or '').lower(): v for v in rest_vaults}
                for v in vaults:
                    rv = by_id.get((getattr(v, 'id', '') or '').lower())
                    if rv and getattr(v, 'properties', None) is not None:
                        pna = (rv.get('properties') or {}).get('publicNetworkAccess')
                        if pna is not None:
                            setattr(v.properties, 'public_network_access', pna)
            return vaults
        except Exception as e:
            print_exception(f'Failed to retrieve key vaults: {e}')
            return []

    async def get_managed_hsms(self, subscription_id: str):
        items, err = await arm_get_paginated(
            self.credentials,
            f'/subscriptions/{subscription_id}/providers/Microsoft.KeyVault/managedHSMs?api-version=2023-07-01',
        )
        if err:
            return [], err
        return items, None

    async def get_vault_dataplane_audit(self, vault_uri: str, sku_name: str = None):
        """
        Inspect keys, secrets, certificates, and key rotation policies via Key Vault data plane.
        Surfaces Forbidden/NetworkBlocked explicitly so missing permissions never false-pass.
        """
        result = {
            'status': 'ok',
            'error': None,
            'keys_checked': 0,
            'keys_without_expiration': [],
            'keys_without_auto_rotation': [],
            'premium_keys_not_hsm': [],
            'secrets_checked': 0,
            'secrets_without_expiration': [],
            'certificates_checked': 0,
            'certificates_exceeding_12_months': [],
        }
        if not vault_uri:
            result['status'] = 'error'
            result['error'] = {'code': 'MissingVaultUri', 'message': 'No vault_uri available'}
            return result

        keys, kerr = await keyvault_dataplane_get_paginated(self.credentials, vault_uri, 'keys')
        if kerr:
            result['status'] = 'error'
            result['error'] = kerr
            return result

        is_premium = (sku_name or '').lower() == 'premium'
        for k in keys:
            attrs = k.get('attributes') or {}
            if not attrs.get('enabled', True):
                continue
            result['keys_checked'] += 1
            kid = k.get('kid') or ''
            kname = kid.rstrip('/').split('/')[-1]
            if not attrs.get('exp'):
                result['keys_without_expiration'].append(kname or kid)

            # Fetch key metadata + rotation policy
            if kname:
                if is_premium:
                    kobj, kd_err = await keyvault_dataplane_get(self.credentials, vault_uri, f'keys/{kname}')
                    if not kd_err and kobj:
                        kty = ((kobj.get('key') or {}).get('kty') or '').upper()
                        if kty and not kty.endswith('-HSM'):
                            result['premium_keys_not_hsm'].append(kname)

                rot_obj, rot_err = await keyvault_dataplane_get(
                    self.credentials, vault_uri, f'keys/{kname}/rotationpolicy'
                )
                if rot_err and rot_err.get('status_code') == 404:
                    result['keys_without_auto_rotation'].append(kname)
                elif not rot_err and rot_obj:
                    actions = rot_obj.get('lifetimeActions') or []
                    has_rotate = any(
                        ((act.get('action') or {}).get('type') or '').lower() == 'rotate'
                        for act in actions
                    )
                    if not has_rotate:
                        result['keys_without_auto_rotation'].append(kname)

        secrets, serr = await keyvault_dataplane_get_paginated(self.credentials, vault_uri, 'secrets')
        if serr:
            result['status'] = 'error'
            result['error'] = serr
            return result
        for s in secrets:
            attrs = s.get('attributes') or {}
            if not attrs.get('enabled', True):
                continue
            result['secrets_checked'] += 1
            if not attrs.get('exp'):
                sid = s.get('id') or ''
                result['secrets_without_expiration'].append(sid.rstrip('/').split('/')[-1] or sid)

        certs, cerr = await keyvault_dataplane_get_paginated(self.credentials, vault_uri, 'certificates')
        if cerr:
            result['status'] = 'error'
            result['error'] = cerr
            return result
        for c in certs:
            attrs = c.get('attributes') or {}
            if not attrs.get('enabled', True):
                continue
            result['certificates_checked'] += 1
            cid = c.get('id') or ''
            cname = cid.rstrip('/').split('/')[-1]
            if cname:
                cdetail, cd_err = await keyvault_dataplane_get(
                    self.credentials, vault_uri, f'certificates/{cname}'
                )
                if not cd_err and cdetail:
                    validity = ((cdetail.get('policy') or {}).get('x509_props') or {}).get('validity_months')
                    if validity is None or int(validity) > 12:
                        result['certificates_exceeding_12_months'].append(cname)

        return result
