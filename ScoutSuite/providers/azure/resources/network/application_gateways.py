from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources
from ScoutSuite.providers.azure.utils import get_resource_group_name
from ScoutSuite.providers.utils import get_non_provider_id


def _is_tls_v12_or_higher(ssl_policy):
    if not ssl_policy:
        return False
    min_ver = (ssl_policy.get('minProtocolVersion') if isinstance(ssl_policy, dict)
               else getattr(ssl_policy, 'min_protocol_version', None)) or ''
    policy_name = (ssl_policy.get('policyName') if isinstance(ssl_policy, dict)
                   else getattr(ssl_policy, 'policy_name', None)) or ''
    if min_ver in ('TLSv1_2', 'TLSv1_3'):
        return True
    if policy_name in ('AppGwSslPolicy20220101', 'AppGwSslPolicy20220101S', 'AppGwSslPolicy20170401S'):
        return True
    return False


def _is_tls_v13(ssl_policy):
    if not ssl_policy:
        return False
    min_ver = (ssl_policy.get('minProtocolVersion') if isinstance(ssl_policy, dict)
               else getattr(ssl_policy, 'min_protocol_version', None)) or ''
    policy_name = (ssl_policy.get('policyName') if isinstance(ssl_policy, dict)
                   else getattr(ssl_policy, 'policy_name', None)) or ''
    return min_ver == 'TLSv1_3' or policy_name == 'AppGwSslPolicy20220101S'


class ApplicationGateways(AzureResources):
    """Collect Azure Application Gateways and linked WAF policies for CIS 7.2.1 - 7.2.6."""

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        waf_policies = await self.facade.network.get_waf_policies(self.subscription_id)
        waf_by_id = {}
        for wp in waf_policies or []:
            wid = (wp.get('id') if isinstance(wp, dict) else getattr(wp, 'id', '') or '').lower()
            if wid:
                waf_by_id[wid] = wp

        for raw_gw in await self.facade.network.get_application_gateways(self.subscription_id):
            gw_id, gw = self._parse_gateway(raw_gw, waf_by_id)
            self[gw_id] = gw

    def _parse_gateway(self, raw_gw, waf_by_id):
        if isinstance(raw_gw, dict):
            raw_id = raw_gw.get('id') or ''
            name = raw_gw.get('name')
            location = raw_gw.get('location')
            props = raw_gw.get('properties') or {}
            sku = props.get('sku') or {}
            sku_tier = sku.get('tier') or ''
            enable_http2 = bool(props.get('enableHttp2'))
            ssl_policy = props.get('sslPolicy')
            ssl_profiles = props.get('sslProfiles') or []
            fw_policy_ref = (props.get('firewallPolicy') or {}).get('id')
            waf_cfg = props.get('webApplicationFirewallConfiguration') or {}
            legacy_waf_enabled = bool(waf_cfg.get('enabled'))
        else:
            raw_id = getattr(raw_gw, 'id', '') or ''
            name = getattr(raw_gw, 'name', None)
            location = getattr(raw_gw, 'location', None)
            sku = getattr(raw_gw, 'sku', None)
            sku_tier = getattr(sku, 'tier', '') or '' if sku else ''
            enable_http2 = bool(getattr(raw_gw, 'enable_http2', False))
            ssl_policy = getattr(raw_gw, 'ssl_policy', None)
            ssl_profiles = getattr(raw_gw, 'ssl_profiles', None) or []
            fw_policy = getattr(raw_gw, 'firewall_policy', None)
            fw_policy_ref = getattr(fw_policy, 'id', None) if fw_policy else None
            waf_cfg = getattr(raw_gw, 'web_application_firewall_configuration', None)
            legacy_waf_enabled = bool(getattr(waf_cfg, 'enabled', False)) if waf_cfg else False

        all_ssl_policies = [ssl_policy]
        for prof in ssl_profiles:
            sp = prof.get('sslPolicy') if isinstance(prof, dict) else getattr(prof, 'ssl_policy', None)
            if sp:
                all_ssl_policies.append(sp)

        ssl_v12_plus = all(_is_tls_v12_or_higher(p) for p in all_ssl_policies)
        ssl_v13 = all(_is_tls_v13(p) for p in all_ssl_policies)
        waf_enabled = bool(fw_policy_ref) or (sku_tier.lower() in ('waf', 'waf_v2') and legacy_waf_enabled)

        bot_protection_enabled = False
        request_body_inspection_enabled = False
        if fw_policy_ref and fw_policy_ref.lower() in waf_by_id:
            wp = waf_by_id[fw_policy_ref.lower()]
            if isinstance(wp, dict):
                wprops = wp.get('properties') or {}
                ps = wprops.get('policySettings') or {}
                request_body_inspection_enabled = bool(ps.get('requestBodyCheck'))
                rule_sets = (wprops.get('managedRules') or {}).get('managedRuleSets') or []
                bot_protection_enabled = any(
                    'botmanager' in (rs.get('ruleSetType') or '').lower() for rs in rule_sets
                )
            else:
                ps = getattr(wp, 'policy_settings', None)
                request_body_inspection_enabled = bool(getattr(ps, 'request_body_check', False)) if ps else False
                mr = getattr(wp, 'managed_rules', None)
                rule_sets = getattr(mr, 'managed_rule_sets', None) or [] if mr else []
                bot_protection_enabled = any(
                    'botmanager' in (getattr(rs, 'rule_set_type', '') or '').lower() for rs in rule_sets
                )

        gw_id = get_non_provider_id(raw_id.lower())
        return gw_id, {
            'id': gw_id,
            'name': name,
            'location': location,
            'resource_group_name': get_resource_group_name(raw_id) if '/resourceGroups/' in raw_id else None,
            'enable_http2': enable_http2,
            'ssl_min_protocol_v1_2_or_higher': ssl_v12_plus,
            'ssl_min_protocol_v1_3': ssl_v13,
            'waf_enabled': waf_enabled,
            'waf_bot_protection_enabled': bot_protection_enabled,
            'waf_request_body_inspection_enabled': request_body_inspection_enabled,
        }
