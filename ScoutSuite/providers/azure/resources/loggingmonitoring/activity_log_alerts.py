from ScoutSuite.providers.azure.facade.base import AzureFacade
from ScoutSuite.providers.azure.resources.base import AzureResources


class ActivityLogAlerts(AzureResources):

    def __init__(self, facade: AzureFacade, subscription_id: str):
        super().__init__(facade)
        self.subscription_id = subscription_id

    async def fetch_all(self):
        log_alerts = await self.facade.loggingmonitoring.get_activity_log_alerts(self.subscription_id)
        self[self.subscription_id] = self._parse_log_alerts(log_alerts)

    def _parse_log_alerts(self, log_alerts):
        log_alerts_dict = {}
        # 6.1.2.1 - 6.1.2.17
        log_alerts_dict['create_policy_assignment_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/policyAssignments/write'
        )
        log_alerts_dict['delete_policy_assignment_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/policyAssignments/delete'
        )
        log_alerts_dict['create_update_NSG_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/networkSecurityGroups/write', require_subscription_scope=False
        )
        log_alerts_dict['delete_NSG_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/networkSecurityGroups/delete', require_subscription_scope=False
        )
        log_alerts_dict['create_update_NSG_rule_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/networkSecurityGroups/securityRules/write', require_subscription_scope=False
        )
        log_alerts_dict['delete_NSG_rule_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/networkSecurityGroups/securityRules/delete', require_subscription_scope=False
        )
        log_alerts_dict['create_update_security_solution_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Security/securitySolutions/write', require_subscription_scope=False
        )
        log_alerts_dict['delete_security_solution_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Security/securitySolutions/delete', require_subscription_scope=False
        )
        log_alerts_dict['create_update_firewall_rule_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Sql/servers/firewallRules/write', require_subscription_scope=False
        )
        log_alerts_dict['delete_firewall_rule_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Sql/servers/firewallRules/delete', require_subscription_scope=False
        )
        # Preserve legacy combined key as logical AND of both write & delete
        log_alerts_dict['create_delete_firewall_rule_exist'] = (
            log_alerts_dict['create_update_firewall_rule_exist']
            and log_alerts_dict['delete_firewall_rule_exist']
        )
        log_alerts_dict['create_update_public_ip_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/publicIPAddresses/write', require_subscription_scope=False
        )
        log_alerts_dict['delete_public_ip_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Network/publicIPAddresses/delete', require_subscription_scope=False
        )
        log_alerts_dict['service_health_alert_exist'] = self.ensure_service_health_alert_exist(log_alerts)
        log_alerts_dict['create_role_assignment_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/roleAssignments/write'
        )
        log_alerts_dict['delete_role_assignment_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/roleAssignments/delete'
        )
        log_alerts_dict['create_update_policy_exemption_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/policyExemptions/write'
        )
        log_alerts_dict['delete_diagnostic_setting_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Insights/diagnosticSettings/delete'
        )
        log_alerts_dict['delete_resource_lock_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.Authorization/locks/delete'
        )
        log_alerts_dict['update_key_vault_access_policy_exist'] = self.ensure_alert_exist(
            log_alerts, 'Microsoft.KeyVault/vaults/accessPolicies/write', require_subscription_scope=False
        )

        return log_alerts_dict

    def _has_subscription_scope(self, log_alert, require_exact=True):
        expected = f'/subscriptions/{self.subscription_id}'.lower()
        scopes = [str(s).lower() for s in (getattr(log_alert, 'scopes', None) or [])]
        if require_exact:
            return any(s == expected for s in scopes)
        return any(s == expected or s.startswith(expected + '/') for s in scopes)

    def ensure_alert_exist(self, log_alerts, equals_value: str, require_subscription_scope: bool = True):
        target = equals_value.lower()
        for log_alert in log_alerts or []:
            if (getattr(log_alert, 'location', '') or '').lower() == 'global' and getattr(log_alert, 'enabled', False):
                if self._has_subscription_scope(log_alert, require_exact=require_subscription_scope):
                    cond_obj = getattr(log_alert, 'condition', None)
                    for condition in getattr(cond_obj, 'all_of', None) or []:
                        field = (getattr(condition, 'field', '') or '').lower()
                        equals = (getattr(condition, 'equals', '') or '').lower()
                        if field == 'operationname' and equals == target:
                            return True
        return False

    def ensure_service_health_alert_exist(self, log_alerts):
        for log_alert in log_alerts or []:
            if (getattr(log_alert, 'location', '') or '').lower() == 'global' and getattr(log_alert, 'enabled', False):
                if self._has_subscription_scope(log_alert):
                    cond_obj = getattr(log_alert, 'condition', None)
                    for condition in getattr(cond_obj, 'all_of', None) or []:
                        field = (getattr(condition, 'field', '') or '').lower()
                        equals = (getattr(condition, 'equals', '') or '').lower()
                        if field == 'category' and equals == 'servicehealth':
                            return True
        return False
