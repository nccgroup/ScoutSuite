import asyncio
import json
import os
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.providers.azure.cis_v7_assessment import (
    evaluate_cis_v7,
    load_mapping,
    load_scoutsuite_results,
    write_excel_report,
)
from ScoutSuite.providers.azure.resources.aad.policies import Policies
from ScoutSuite.providers.azure.resources.keyvault.vaults import Vaults
from ScoutSuite.providers.azure.resources.loggingmonitoring.activity_log_alerts import ActivityLogAlerts
from ScoutSuite.providers.azure.resources.loggingmonitoring.diagnostic_resource_key_vault import (
    DiagnosticResourceKeyVault,
)
from ScoutSuite.providers.azure.resources.loggingmonitoring.diagnostic_settings import DiagnosticSettings
from ScoutSuite.providers.azure.resources.network.application_gateways import ApplicationGateways
from ScoutSuite.providers.azure.resources.network.bastion_hosts import BastionHosts
from ScoutSuite.providers.azure.resources.network.flow_logs import FlowLogs
from ScoutSuite.providers.azure.resources.network.front_doors import FrontDoors
from ScoutSuite.providers.azure.resources.network.public_ip_addresses import PublicIpAddresses
from ScoutSuite.providers.azure.resources.network.security_groups import SecurityGroups
from ScoutSuite.providers.azure.resources.network.virtual_networks import VirtualNetworks
from ScoutSuite.providers.azure.resources.network.vpn_gateways import VpnGateways
from ScoutSuite.providers.azure.resources.rbac.base import RBAC
from ScoutSuite.providers.azure.resources.rbac.custom_roles_report import CustomRolesReport
from ScoutSuite.providers.azure.resources.rbac.role_assignments import (
    OWNER_ROLE_ID,
    RBAC_ADMIN_ROLE_ID,
    RoleAssignments,
    USER_ACCESS_ADMIN_ROLE_ID,
)
from ScoutSuite.providers.azure.resources.securitycenter.base import SecurityCenter
from ScoutSuite.providers.azure.resources.securitycenter.pricings import Pricings
from ScoutSuite.providers.azure.resources.securitycenter.security_contacts import SecurityContacts
from ScoutSuite.providers.azure.resources.storageaccounts.blob_services import BlobServices
from ScoutSuite.providers.azure.resources.storageaccounts.storage_accounts import StorageAccounts


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
CIS_BENCHMARK_PATH = os.path.join(
    REPO_ROOT, "CIS", "CIS_Microsoft_Azure_Foundations_Benchmark_v7.0.0.json"
)
SAMPLE_SCAN_PATH = os.environ.get("SCOUTSUITE_AZURE_SAMPLE_PATH", "")


def _run_async(coro):
    return asyncio.run(coro)


class TestAzureCisV7MappingAndRuleset(unittest.TestCase):
    def test_mapping_covers_all_128_controls_uniquely(self):
        with open(CIS_BENCHMARK_PATH, "r", encoding="utf-8") as f:
            cis_bench = json.load(f)
        mapping = load_mapping()

        bench_ids = [r["Number"] for r in cis_bench["recommendations"]]
        mapped_ids = [c["cis_id"] for c in mapping["controls"]]
        self.assertEqual(len(bench_ids), 128)
        self.assertEqual(len(mapped_ids), 128)
        self.assertEqual(len(set(mapped_ids)), 128)
        self.assertEqual(bench_ids, mapped_ids)
        self.assertEqual(mapping["automated_controls"], 100)
        self.assertEqual(mapping["manual_controls"], 28)

    def test_azure_cis_7_0_0_ruleset_loads_and_covers_all_automated_controls(self):
        rs = Ruleset(cloud_provider="azure", filename="cis-7.0.0.json")
        self.assertGreaterEqual(len(rs.rules), 70)
        refs = set()
        for rule_list in rs.rules.values():
            for rule in rule_list:
                self.assertTrue(rule.enabled)
                self.assertTrue(rule.path)
                for comp in getattr(rule, "compliance", []) or []:
                    if comp.get("name") == "CIS Microsoft Azure Foundations" and comp.get("version") == "7.0.0":
                        refs.add(comp.get("reference"))

        mapping = load_mapping()
        automated_ids = {c["cis_id"] for c in mapping["controls"] if c["automated_check"]}
        missing = sorted(automated_ids - refs)
        self.assertEqual(missing, [], f"Automated CIS v7.0.0 controls missing from ruleset: {missing}")


class TestAzureCisV7CollectorsAndRules(unittest.TestCase):
    def test_aad_policies_security_defaults_and_mfa_error_guard(self):
        facade = mock.MagicMock()
        facade.aad.get_policies = mock.AsyncMock(return_value={"id": "authorizationPolicy", "displayName": "Auth"})
        facade.aad.get_security_defaults_policy = mock.AsyncMock(return_value={"status": "ok", "isEnabled": False})
        facade.aad.get_per_user_mfa_summary = mock.AsyncMock(
            return_value={
                "status": "error",
                "error": {"status_code": 403, "code": "Forbidden"},
                "checked_users": 0,
                "non_compliant_users": [],
                "all_compliant": None,
            }
        )
        policies = Policies(facade)
        _run_async(policies.fetch_all())
        p = policies["authorizationPolicy"]
        self.assertEqual(p["security_defaults_status"], "ok")
        self.assertFalse(p["security_defaults_enabled"])
        self.assertEqual(p["per_user_mfa_status"], "error")
        self.assertIsNone(p["per_user_mfa_all_compliant"])

    def test_rbac_owners_delegation_and_root_errors(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()
        facade.credentials.get_tenant_id.return_value = "tenant-123"
        facade.rbac.get_roles = mock.AsyncMock(return_value=[])
        facade.rbac.get_role_assignments = mock.AsyncMock(
            return_value=[
                SimpleNamespace(
                    name="ra1",
                    role_definition_id=f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/{OWNER_ROLE_ID}",
                    type="Microsoft.Authorization/roleAssignments",
                    scope=f"/subscriptions/{sub_id}",
                    principal_id="u1",
                    principal_type="User",
                    condition=None,
                    additional_properties={},
                ),
                SimpleNamespace(
                    name="ra2",
                    role_definition_id=f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/{RBAC_ADMIN_ROLE_ID}",
                    type="Microsoft.Authorization/roleAssignments",
                    scope=f"/subscriptions/{sub_id}",
                    principal_id="u2",
                    principal_type="User",
                    condition=None,
                    additional_properties={},
                ),
                SimpleNamespace(
                    name="ra3",
                    role_definition_id=f"/subscriptions/{sub_id}/providers/Microsoft.Authorization/roleDefinitions/{USER_ACCESS_ADMIN_ROLE_ID}",
                    type="Microsoft.Authorization/roleAssignments",
                    scope=f"/subscriptions/{sub_id}/resourceGroups/rg1",
                    principal_id="u3",
                    principal_type="User",
                    condition="some-cond",
                    additional_properties={},
                ),
            ]
        )
        facade.rbac.get_root_scope_role_assignments = mock.AsyncMock(
            return_value=([], {"status_code": 403, "code": "Forbidden"})
        )
        facade.rbac.get_root_management_group_hierarchy_settings = mock.AsyncMock(
            return_value=({"properties": {"defaultManagementGroup": "/providers/Microsoft.Management/managementGroups/tenant-123", "requireAuthorizationForGroupCreation": False}}, None)
        )

        rbac = RBAC(facade)
        rbac["subscriptions"] = {sub_id: {}}
        ra = RoleAssignments(facade, sub_id)
        cr = CustomRolesReport(facade, sub_id)
        _run_async(ra.fetch_all())
        _run_async(cr.fetch_all())
        rbac["subscriptions"][sub_id]["role_assignments"] = ra
        rbac["subscriptions"][sub_id]["custom_roles_report"] = cr
        _run_async(rbac.finalize())

        self.assertEqual(cr[sub_id]["subscription_owners_count"], 1)
        self.assertFalse(cr[sub_id]["subscription_owners_compliant"])
        self.assertTrue(cr[sub_id]["unrestricted_rbac_delegation_exists"])
        self.assertEqual(cr[sub_id]["root_user_access_admin_status"], "error")
        self.assertIsNone(cr[sub_id]["root_user_access_admin_exists"])
        self.assertFalse(cr[sub_id]["default_mg_is_not_root"])
        self.assertFalse(cr[sub_id]["mg_creation_requires_write_perm"])
        self.assertFalse(ra["ra1"]["unrestricted_rbac_delegation"])
        self.assertTrue(ra["ra2"]["unrestricted_rbac_delegation"])
        self.assertTrue(ra["ra3"]["unrestricted_rbac_delegation"])

    def test_logging_monitoring_alerts_diag_and_key_vault_logs(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()

        def _alert(op_or_cat, field="operationName", scopes=None, enabled=True):
            return SimpleNamespace(
                location="Global",
                enabled=enabled,
                scopes=scopes or [f"/subscriptions/{sub_id}"],
                condition=SimpleNamespace(all_of=[SimpleNamespace(field=field, equals=op_or_cat)]),
            )

        facade.loggingmonitoring.get_activity_log_alerts = mock.AsyncMock(
            return_value=[
                _alert("Microsoft.Sql/servers/firewallRules/write"),
                # Intentionally omit delete firewall rule to ensure write & delete are separated!
                _alert("ServiceHealth", field="category"),
            ]
        )
        alerts = ActivityLogAlerts(facade, sub_id)
        _run_async(alerts.fetch_all())
        self.assertTrue(alerts[sub_id]["create_update_firewall_rule_exist"])
        self.assertFalse(alerts[sub_id]["delete_firewall_rule_exist"])
        self.assertFalse(alerts[sub_id]["create_delete_firewall_rule_exist"])
        self.assertTrue(alerts[sub_id]["service_health_alert_exist"])

        facade.loggingmonitoring.get_subscription_diagnostic_settings = mock.AsyncMock(
            return_value=[
                {
                    "properties": {
                        "workspaceId": "/subscriptions/sub-123/workspaces/ws1",
                        "logs": [
                            {"category": "Administrative", "enabled": True},
                            {"category": "Alert", "enabled": True},
                            {"category": "Policy", "enabled": True},
                            {"category": "Security", "enabled": False},
                        ],
                    }
                }
            ]
        )
        facade.loggingmonitoring.get_app_insights = mock.AsyncMock(return_value=([], None))
        ds = DiagnosticSettings(facade, sub_id)
        _run_async(ds.fetch_all())
        self.assertTrue(ds[sub_id]["diagnostic_exist"])
        self.assertFalse(ds[sub_id]["captures_required_categories"])
        self.assertFalse(ds[sub_id]["app_insights_configured"])

        facade.loggingmonitoring.get_diagnostic_settings = mock.AsyncMock(
            return_value=[
                SimpleNamespace(
                    workspace_id="/ws/1",
                    storage_account_id=None,
                    event_hub_authorization_rule_id=None,
                    marketplace_partner_id=None,
                    logs=[SimpleNamespace(category="AuditEvent", category_group=None, enabled=True)],
                )
            ]
        )
        kv_diag = DiagnosticResourceKeyVault(facade, "/subscriptions/sub-123/vaults/v1", sub_id)
        _run_async(kv_diag.fetch_all())
        self.assertTrue(kv_diag["audit_event_enabled"])

    def test_storage_accounts_and_blob_services_filestorage_exclusion(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()
        raw_sa = SimpleNamespace(
            id=f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Storage/storageAccounts/sa1",
            name="sa1",
            kind="StorageV2",
            enable_https_traffic_only=True,
            network_rule_set=SimpleNamespace(default_action="Deny", bypass="AzureServices"),
            allow_shared_key_access=True,
            public_network_access="Enabled",
            default_to_o_auth_authentication=False,
            minimum_tls_version="TLS1_0",
            allow_blob_public_access=None,
            activity_logs=[],
            encryption=SimpleNamespace(key_source="Microsoft.Storage"),
            tags={},
        )
        facade.storageaccounts.get_storage_accounts = mock.AsyncMock(return_value=[raw_sa])
        facade.storageaccounts.get_blob_containers = mock.AsyncMock(return_value=[])
        facade.storageaccounts.get_blob_services = mock.AsyncMock(return_value=[])

        sas = StorageAccounts(facade, sub_id)
        _run_async(sas.fetch_all())
        parsed = list(sas.values())[0]
        self.assertFalse(parsed["public_network_access_disabled"])  # 9.2.1.1 fail
        self.assertTrue(parsed["network_default_action_deny"])       # 9.2.1.2 pass
        self.assertFalse(parsed["default_to_oauth_authentication"])  # 9.2.2.1 fail
        self.assertEqual(parsed["minimum_tls_version"], "TLS1_0")    # 9.2.4 fail
        self.assertTrue(parsed["blob_anonymous_access_allowed"])     # 9.2.5 None -> non-compliant

        # FileStorage must be cleared from blob_services for 9.1.1
        raw_fs = SimpleNamespace(**{**raw_sa.__dict__, "id": f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Storage/storageAccounts/fs1", "name": "fs1", "kind": "FileStorage"})
        facade.storageaccounts.get_storage_accounts = mock.AsyncMock(return_value=[raw_fs])
        facade.storageaccounts.get_blob_services = mock.AsyncMock(return_value=[SimpleNamespace(id="/sa/fs1/blobServices/default", name="default", delete_retention_policy=SimpleNamespace(enabled=False))])
        sas_fs = StorageAccounts(facade, sub_id)
        _run_async(sas_fs.fetch_all())
        parsed_fs = list(sas_fs.values())[0]
        self.assertEqual(parsed_fs["blob_services"], {})
        self.assertEqual(parsed_fs["blob_services_count"], 0)

    def test_keyvault_isolation_and_dataplane_error_guard(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()
        raw_vault = SimpleNamespace(
            id=f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.KeyVault/vaults/kv1",
            name="kv1",
            type="Microsoft.KeyVault/vaults",
            location="eastus",
            additional_properties={},
            tags={},
            properties=SimpleNamespace(
                enable_soft_delete=True,
                enable_purge_protection=False,
                enable_rbac_authorization=True,
                public_network_access="Disabled",
                network_acls=SimpleNamespace(default_action="Deny"),
                private_endpoint_connections=[{"id": "pe1"}],
                sku=SimpleNamespace(name="standard"),
                vault_uri="https://kv1.vault.azure.net/",
            ),
        )
        facade.keyvault.get_key_vaults = mock.AsyncMock(return_value=[raw_vault])
        facade.keyvault.get_vault_dataplane_audit = mock.AsyncMock(
            return_value={"status": "error", "error": {"status_code": 403, "code": "Forbidden"}}
        )

        vaults = Vaults(facade, sub_id)
        _run_async(vaults.fetch_all())
        v = list(vaults.values())[0]
        self.assertTrue(v["soft_delete_enabled"])
        self.assertFalse(v["purge_protection_enabled"])
        self.assertTrue(v["public_network_access_disabled"])
        self.assertTrue(v["network_acls_default_deny"])
        self.assertTrue(v["private_endpoint_enabled"])
        self.assertEqual(v["dataplane_status"], "error")
        self.assertIsNone(v["keys_without_expiration_rbac"])

    def test_network_collectors_appgw_bastion_flowlogs_vnets_frontdoor_pip(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()
        facade.network.get_waf_policies = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/waf/wp1",
                    "properties": {
                        "policySettings": {"requestBodyCheck": True},
                        "managedRules": {"managedRuleSets": [{"ruleSetType": "Microsoft_BotManagerRuleSet"}]},
                    },
                }
            ]
        )
        facade.network.get_application_gateways = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/appgw/gw1",
                    "name": "gw1",
                    "location": "eastus",
                    "properties": {
                        "sku": {"tier": "WAF_v2"},
                        "enableHttp2": True,
                        "sslPolicy": {"minProtocolVersion": "TLSv1_2"},
                        "firewallPolicy": {"id": "/subscriptions/sub-123/waf/wp1"},
                    },
                }
            ]
        )
        gws = ApplicationGateways(facade, sub_id)
        _run_async(gws.fetch_all())
        gw = list(gws.values())[0]
        self.assertTrue(gw["enable_http2"])
        self.assertTrue(gw["ssl_min_protocol_v1_2_or_higher"])
        self.assertFalse(gw["ssl_min_protocol_v1_3"])
        self.assertTrue(gw["waf_enabled"])
        self.assertTrue(gw["waf_bot_protection_enabled"])
        self.assertTrue(gw["waf_request_body_inspection_enabled"])

        # Flow logs
        facade.network.get_network_watchers = mock.AsyncMock(
            return_value=[SimpleNamespace(id=f"/subscriptions/{sub_id}/resourceGroups/NetworkWatcherRG/watchers/nw", name="nw")]
        )
        facade.network.get_flow_logs = mock.AsyncMock(
            return_value=[
                {
                    "id": "/fl/vnet1",
                    "name": "vnet-fl",
                    "location": "eastus",
                    "properties": {
                        "targetResourceId": f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Network/virtualNetworks/v1",
                        "enabled": True,
                        "retentionPolicy": {"enabled": True, "days": 30},
                    },
                }
            ]
        )
        fls = FlowLogs(facade, sub_id)
        _run_async(fls.fetch_all())
        fl = list(fls.values())[0]
        self.assertTrue(fl["vnet_flow_log_non_compliant"])
        self.assertFalse(fl["nsg_flow_log_non_compliant"])

        # Bastion
        facade.network.get_bastion_hosts = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/bastion/b1",
                    "name": "b1",
                    "location": "eastus",
                    "sku": {"name": "Standard"},
                    "properties": {"enableShareableLink": True},
                }
            ]
        )
        bh = BastionHosts(facade, sub_id)
        _run_async(bh.fetch_all())
        self.assertTrue(list(bh.values())[0]["shareable_link_non_compliant"])

        # VPN Gateways
        facade.network.get_virtual_network_gateways = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/vpngw/vg1",
                    "name": "vg1",
                    "location": "eastus",
                    "properties": {"vpnClientConfiguration": {"vpnAuthenticationTypes": ["Certificate", "AAD"]}},
                }
            ]
        )
        vpngw = VpnGateways(facade, sub_id)
        _run_async(vpngw.fetch_all())
        self.assertTrue(list(vpngw.values())[0]["p2s_aad_only_non_compliant"])

        # Front Door
        facade.network.get_front_door_profiles = mock.AsyncMock(
            return_value=[{"id": "/subscriptions/sub-123/afd/p1", "name": "p1", "sku": {"name": "Standard_AzureFrontDoor"}}]
        )
        facade.network.get_front_door_waf_policies = mock.AsyncMock(
            return_value=[{"id": "/subscriptions/sub-123/fdwaf/w1", "properties": {"policySettings": {"enabledState": "Enabled"}}}]
        )
        facade.network.get_front_door_profile_details = mock.AsyncMock(
            return_value=(
                [{"id": "/ep/1"}],
                [],
                [{"properties": {"parameters": {"wafPolicy": {"id": "/subscriptions/sub-123/fdwaf/w1"}, "associations": [{"domains": [{"id": "/ep/1"}]}]}}}],
            )
        )
        fds = FrontDoors(facade, sub_id)
        _run_async(fds.fetch_all())
        self.assertTrue(list(fds.values())[0]["waf_enabled"])

        # Public IPs (NAT gateway PIP excluded)
        facade.network.get_public_ip_addresses = mock.AsyncMock(
            return_value=[
                {"id": "/pip/nat", "name": "nat-pip", "location": "eastus", "properties": {"natGateway": {"id": "/ng/1"}}},
                {"id": "/pip/vm", "name": "vm-pip", "location": "eastus", "properties": {"ddosSettings": {"protectionMode": "Disabled"}}},
            ]
        )
        pips = PublicIpAddresses(facade, sub_id)
        _run_async(pips.fetch_all())
        pip_vals = {p["name"]: p for p in pips.values()}
        self.assertFalse(pip_vals["nat-pip"]["ddos_protection_non_compliant"])
        self.assertTrue(pip_vals["vm-pip"]["ddos_protection_non_compliant"])

    def test_securitycenter_pricings_and_contacts(self):
        sub_id = "sub-123"
        facade = mock.MagicMock()
        facade.securitycenter.get_pricings = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/pricings/CloudPosture",
                    "name": "CloudPosture",
                    "properties": {
                        "pricingTier": "Standard",
                        "extensions": [{"name": "AgentlessVmScanning", "isEnabled": "True"}],
                    },
                },
                {
                    "id": "/subscriptions/sub-123/pricings/VirtualMachines",
                    "name": "VirtualMachines",
                    "properties": {
                        "pricingTier": "Standard",
                        "subPlan": "P2",
                        "extensions": [{"name": "FileIntegrityMonitoring", "isEnabled": "False"}],
                    },
                },
            ]
        )
        sc = SecurityCenter(facade)
        sc["subscriptions"] = {sub_id: {}}
        pr = Pricings(facade, sub_id)
        _run_async(pr.fetch_all())
        sc["subscriptions"][sub_id]["pricings"] = pr
        _run_async(sc.finalize())
        by_name = {p["name"]: p for p in pr.values()}
        self.assertTrue(by_name["VirtualMachines"]["effective_agentless_vm_scanning_enabled"])
        self.assertFalse(by_name["VirtualMachines"]["file_integrity_monitoring_enabled"])

        facade.securitycenter.get_security_contacts = mock.AsyncMock(
            return_value=[
                {
                    "id": "/subscriptions/sub-123/securityContacts/default",
                    "name": "default",
                    "properties": {
                        "emails": "sec@example.com",
                        "notificationsByRole": {"state": "On", "roles": ["Owner"]},
                        "notificationsSources": [
                            {"sourceType": "Alert", "state": "On", "minimalSeverity": "High"},
                            {"sourceType": "AttackPath", "state": "Off", "minimalRiskLevel": "High"},
                        ],
                    },
                }
            ]
        )
        contacts = SecurityContacts(facade, sub_id)
        _run_async(contacts.fetch_all())
        c = list(contacts.values())[0]
        self.assertTrue(c["has_email"])
        self.assertTrue(c["alerts_to_admins"])
        self.assertTrue(c["alert_notifications"])
        self.assertFalse(c["attack_path_notifications"])


class TestProcessingEngineAndAssessment(unittest.TestCase):
    def test_processing_engine_evaluates_new_cis_7_0_0_rules(self):
        rs = Ruleset(cloud_provider="azure", filename="cis-7.0.0.json")
        pe = ProcessingEngine(rs)

        sub_id = "sub-1"
        services = {
            "aad": {
                "policies": {
                    "authorizationPolicy": {
                        "id": "authorizationPolicy",
                        "security_defaults_status": "ok",
                        "security_defaults_enabled": False,
                        "per_user_mfa_status": "ok",
                        "per_user_mfa_all_compliant": True,
                    }
                },
                "users": {},
                "service_principals": {
                    "sp1": {"id": "sp1", "name": "sp1", "role_holding_with_client_secret": True}
                },
            },
            "rbac": {
                "subscriptions": {
                    sub_id: {
                        "roles": {},
                        "role_assignments": {
                            "ra1": {"id": "ra1", "unrestricted_rbac_delegation": True}
                        },
                        "custom_roles_report": {
                            sub_id: {
                                "id": sub_id,
                                "missing_custom_role_administering_resource_locks": False,
                                "root_user_access_admin_status": "ok",
                                "root_user_access_admin_exists": False,
                                "subscription_owners_compliant": False,
                                "management_group_settings_status": "ok",
                                "default_mg_is_not_root": True,
                                "mg_creation_requires_write_perm": True,
                            }
                        },
                    }
                }
            },
            "storageaccounts": {
                "subscriptions": {
                    sub_id: {
                        "storage_accounts_count": 1,
                        "storage_accounts": {
                            "sa1": {
                                "id": "sa1",
                                "name": "sa1",
                                "public_network_access_disabled": False,
                                "public_traffic_allowed": False,
                                "default_to_oauth_authentication": True,
                                "https_traffic_enabled": True,
                                "minimum_tls_version": "TLS1_0",
                                "blob_anonymous_access_allowed": True,
                                "blob_services": {
                                    "bs1": {"id": "bs1", "soft_delete_enabled": True}
                                },
                            }
                        },
                    }
                }
            },
            "network": {
                "subscriptions": {
                    sub_id: {
                        "security_groups_count": 1,
                        "security_groups": {
                            "nsg1": {
                                "id": "nsg1",
                                "name": "nsg1",
                                "has_workload_association": True,
                                "overrides_default_virtual_network_allow": False,
                                "security_rules": {
                                    "winrm": {
                                        "id": "winrm",
                                        "allow": True,
                                        "direction": "Inbound",
                                        "protocol": "Tcp",
                                        "source_address_prefixes": ["0.0.0.0/0"],
                                        "destination_ports": ["5985"],
                                    }
                                },
                            }
                        },
                        "virtual_networks_count": 0,
                        "virtual_networks": {},
                        "watchers": {"w1": {"id": "w1", "provisioning_state": "Succeeded"}},
                        "application_gateways_count": 0,
                        "application_gateways": {},
                        "flow_logs_count": 0,
                        "flow_logs": {},
                        "vpn_gateways_count": 0,
                        "vpn_gateways": {},
                        "front_doors_count": 0,
                        "front_doors": {},
                        "bastion_hosts": {},
                        "public_ip_addresses_count": 0,
                        "public_ip_addresses": {},
                    }
                }
            },
        }
        provider = SimpleNamespace(
            services=services,
            service_list=list(services.keys()),
        )
        pe.run(provider)

        aad_f = services["aad"]["findings"]
        self.assertEqual(aad_f["aad-security-defaults-disabled"]["flagged_items"], 1)
        self.assertEqual(aad_f["aad-per-user-mfa-disabled"]["flagged_items"], 0)
        self.assertEqual(aad_f["aad-service-principal-role-with-client-secret"]["flagged_items"], 1)

        sa_f = services["storageaccounts"]["findings"]
        self.assertEqual(sa_f["storageaccount-public-network-access-enabled"]["flagged_items"], 1)
        self.assertEqual(sa_f["storageaccount-public-traffic-allowed"]["flagged_items"], 0)
        self.assertEqual(sa_f["storageaccount-minimum-tls-below-1-2"]["flagged_items"], 1)
        self.assertEqual(sa_f["storageaccount-blob-anonymous-access-allowed"]["flagged_items"], 1)

        net_f = services["network"]["findings"]
        self.assertEqual(net_f["network-security-groups-rule-inbound-service-winrm"]["flagged_items"], 1)
        self.assertEqual(net_f["network-security-group-no-default-vnet-deny-override"]["flagged_items"], 1)
        self.assertEqual(net_f["network-bastion-host-missing"]["flagged_items"], 1)

        # Evaluate via cis_v7_assessment & verify Excel export
        scout_payload = {
            "all_subscriptions": False,
            "subscription_ids": [sub_id],
            "last_run": {"time": "2026-12-02 15:00:00+0000", "ruleset_name": "cis-7.0.0"},
            "services": services,
        }
        report = evaluate_cis_v7(scout_payload)
        self.assertEqual(report["summary"]["total_controls"], 128)
        by_id = {c["CIS ID"]: c for c in report["controls"]}
        self.assertEqual(by_id["5.1.1"]["Status"], "Non-Compliant")
        self.assertEqual(by_id["5.1.3"]["Status"], "Compliant")
        self.assertEqual(by_id["5.3.3"]["Status"], "Compliant")
        self.assertEqual(by_id["7.1.2"]["Status"], "Non-Compliant")
        self.assertEqual(by_id["7.2.1"]["Status"], "Not Applicable")
        self.assertEqual(by_id["8.4.1"]["Status"], "Non-Compliant")
        self.assertEqual(by_id["9.2.1.1"]["Status"], "Non-Compliant")
        self.assertEqual(by_id["9.2.1.2"]["Status"], "Compliant")

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = os.path.join(tmpdir, "cis_v7.xlsx")
            write_excel_report(report, xlsx_path)
            self.assertTrue(os.path.isfile(xlsx_path))
            with zipfile.ZipFile(xlsx_path) as zf:
                names = set(zf.namelist())
                self.assertIn("xl/workbook.xml", names)
                self.assertIn("xl/worksheets/sheet1.xml", names)
                self.assertIn("xl/worksheets/sheet2.xml", names)
                self.assertIn("xl/worksheets/sheet3.xml", names)
                self.assertIn("xl/worksheets/sheet4.xml", names)

    def test_regression_against_supplied_azure_scan_sample(self):
        if not os.path.isfile(SAMPLE_SCAN_PATH):
            self.skipTest("Sample Azure ScoutSuite scan file not present")
        scout_data = load_scoutsuite_results(SAMPLE_SCAN_PATH)
        report = evaluate_cis_v7(scout_data)
        self.assertEqual(report["summary"]["total_controls"], 128)
        counts = report["summary"]["status_counts"]
        self.assertEqual(sum(counts.values()), 128)
        # Manual controls remain Manual Review; 0/0 never becomes Compliant
        self.assertEqual(counts["Manual Review"], 28)
        by_id = {c["CIS ID"]: c for c in report["controls"]}
        self.assertEqual(by_id["6.1.1.2"]["Status"], "Not Assessed")  # 0/0 log_profiles in b909db42
        self.assertEqual(by_id["9.1.1"]["Status"], "Non-Compliant")   # 2/6 flagged in b909db42
        self.assertEqual(by_id["6.1.1.1"]["Status"], "Non-Compliant") # 1/1 flagged in b909db42

    def test_vm_instances_and_snapshots_handle_none_fields(self):
        from ScoutSuite.providers.azure.resources.virtualmachines.instances import Instances
        from ScoutSuite.providers.azure.resources.virtualmachines.snapshots import Snapshots

        sub_id = "sub-123"
        facade = mock.MagicMock()
        raw_vm = SimpleNamespace(
            id=f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Compute/virtualMachines/vm-custom",
            name="vm-custom",
            vm_id="vm-uid-1",
            zones=None,
            availability_set=None,
            proximity_placement_group=None,
            additional_properties={},
            location="eastus",
            type="Microsoft.Compute/virtualMachines",
            resources=None,
            tags=None,
            provisioning_state="Succeeded",
            plan=None,
            identity=None,
            additional_capabilities=None,
            license_type=None,
            hardware_profile=SimpleNamespace(vm_size="Standard_B2s"),
            diagnostics_profile=SimpleNamespace(boot_diagnostics=None),
            os_profile=SimpleNamespace(
                admin_username="azureuser",
                allow_extension_operations=True,
                computer_name="vm-custom",
                custom_data=None,
                secrets=None,
                windows_configuration=None,
                linux_configuration=SimpleNamespace(
                    disable_password_authentication=True,
                    provision_vm_agent=True,
                    patch_settings=SimpleNamespace(assessment_mode="ImageDefault"),
                ),
            ),
            storage_profile=SimpleNamespace(
                image_reference=None,
                os_disk=SimpleNamespace(
                    disk_size_gb=64,
                    name="osdisk",
                    vhd=None,
                    managed_disk=SimpleNamespace(
                        id=f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Compute/disks/osdisk",
                        storage_account_type="Premium_LRS",
                    ),
                ),
                data_disks=[],
            ),
            network_profile=SimpleNamespace(network_interfaces=[]),
        )
        facade.virtualmachines.get_instances = mock.AsyncMock(return_value=[raw_vm])
        facade.virtualmachines.get_instance_extensions = mock.AsyncMock(return_value=[])
        instances = Instances(facade, sub_id)
        _run_async(instances.fetch_all())
        self.assertEqual(len(instances), 1)
        vm_item = list(instances.values())[0]
        self.assertEqual(vm_item["os_patch_assessment_mode"], "ImageDefault")
        self.assertIsNone(vm_item["storage_profile"]["Publisher"])
        self.assertIsNone(vm_item["storage_profile"]["Release"])

        raw_snap = SimpleNamespace(
            id=f"/subscriptions/{sub_id}/resourceGroups/rg1/providers/Microsoft.Compute/snapshots/snap1",
            name="snap1",
            type="Microsoft.Compute/snapshots",
            location="eastus",
            tags=None,
            managed_by=None,
            sku=None,
            time_created=None,
            os_type="Linux",
            hyper_v_generation="V2",
            creation_data=None,
            disk_size_gb=64,
            provisioning_state="Succeeded",
            additional_properties={},
            encryption=None,
        )
        facade.virtualmachines.get_snapshots = mock.AsyncMock(return_value=[raw_snap])
        snaps = Snapshots(facade, sub_id)
        _run_async(snaps.fetch_all())
        self.assertEqual(len(snaps), 1)
        self.assertEqual(list(snaps.values())[0]["hyper_vgeneration"], "V2")


if __name__ == "__main__":
    unittest.main()
