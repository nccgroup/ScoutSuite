import json
import os
import re
import unittest

from ScoutSuite.core.console import set_logger_configuration
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset
from ScoutSuite.providers.gcp.resources.cloudsql.database_instances import DatabaseInstances


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
CIS_GCP_V5_BENCHMARK_PATH = os.path.join(
    REPO_ROOT, "CIS", "CIS_Google_Cloud_Platform_Foundation_Benchmark_v5.0.0.json"
)
GCP_RULESETS_DIR = os.path.join(
    REPO_ROOT, "ScoutSuite", "providers", "gcp", "rules", "rulesets"
)
GCP_FINDINGS_DIR = os.path.join(
    REPO_ROOT, "ScoutSuite", "providers", "gcp", "rules", "findings"
)


class DummyProvider:
    def __init__(self, services):
        self.services = services
        self.service_list = list(services.keys())


class TestGCPCisV5Ruleset(unittest.TestCase):

    def setUp(self):
        set_logger_configuration(is_debug=False)

    def test_cis_5_0_0_and_cis_latest_match_and_align_with_benchmark(self):
        with open(CIS_GCP_V5_BENCHMARK_PATH, "r", encoding="utf-8") as f:
            benchmark = json.load(f)
        recs = {r["Number"]: r for r in benchmark["recommendations"]}

        with open(os.path.join(GCP_RULESETS_DIR, "cis-5.0.0.json"), "r", encoding="utf-8") as f:
            cis_5 = json.load(f)
        with open(os.path.join(GCP_RULESETS_DIR, "cis.json"), "r", encoding="utf-8") as f:
            cis_latest = json.load(f)

        self.assertEqual(cis_5, cis_latest)

        for rule_file, entries in cis_5["rules"].items():
            with open(os.path.join(GCP_FINDINGS_DIR, rule_file), "r", encoding="utf-8") as ff:
                finding = json.load(ff)
            comp_refs = {
                c["reference"]
                for c in finding.get("compliance", [])
                if c.get("name") == "CIS Google Cloud Platform Foundations"
                and c.get("version") == "5.0.0"
            }

            for entry in entries:
                match = re.search(r"Recommendation\s+([0-9.]+)", entry.get("comment", ""))
                self.assertIsNotNone(match, f"Missing Recommendation comment in {rule_file}: {entry}")
                rec_num = match.group(1)
                self.assertIn(rec_num, recs, f"{rule_file} references unknown CIS v5.0.0 rec {rec_num}")
                self.assertIn(
                    rec_num,
                    comp_refs,
                    f"{rule_file} compliance 5.0.0 references {comp_refs} do not include {rec_num}",
                )
                is_automated = "(Automated)" in recs[rec_num]["Title"]
                self.assertEqual(
                    entry.get("scored"),
                    is_automated,
                    f"{rule_file} rec {rec_num} scored={entry.get('scored')} != automated={is_automated}",
                )

    def test_firewall_ssh_and_rdp_rules_3_6_and_3_7(self):
        rs = Ruleset(cloud_provider="gcp", filename="cis-5.0.0.json")
        pe = ProcessingEngine(rs)

        services = {
            "computeengine": {
                "projects": {
                    "proj-1": {
                        "firewalls": {
                            "fw-ssh-world": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "INGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["22"]},
                            },
                            "fw-rdp-world": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "INGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["3389"]},
                            },
                            "fw-all-ports-world": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "INGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["0-65535"], "udp": ["0-65535"]},
                            },
                            "fw-http-only-world": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "INGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["80", "443"]},
                            },
                            "fw-ssh-restricted": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "INGRESS",
                                "source_ranges": ["10.0.0.0/8"],
                                "allowed_traffic": {"tcp": ["22"]},
                            },
                            "fw-ssh-egress": {
                                "action": "allowed",
                                "disabled": False,
                                "direction": "EGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["22"]},
                            },
                            "fw-ssh-disabled": {
                                "action": "allowed",
                                "disabled": True,
                                "direction": "INGRESS",
                                "source_ranges": ["0.0.0.0/0"],
                                "allowed_traffic": {"tcp": ["22"]},
                            },
                        }
                    }
                }
            }
        }

        provider = DummyProvider(services)
        pe.run(provider)

        findings = provider.services["computeengine"]["findings"]
        ssh_finding = findings["computeengine-firewall-rule-opens-SSH-port-to-all"]
        rdp_finding = findings["computeengine-firewall-rule-opens-RDP-port-to-all"]

        ssh_fws = {item.split(".")[4] for item in ssh_finding["items"]}
        rdp_fws = {item.split(".")[4] for item in rdp_finding["items"]}

        self.assertEqual(ssh_fws, {"fw-ssh-world", "fw-all-ports-world"})
        self.assertEqual(rdp_fws, {"fw-rdp-world", "fw-all-ports-world"})

    def test_cloudsql_flag_types_ssl_mode_and_missing_log_min_error_statement(self):
        instances = DatabaseInstances(facade=None, project_id="proj-1")

        _, pg_compliant = instances._parse_instance(
            {
                "name": "pg-ok",
                "project": "proj-1",
                "databaseVersion": "POSTGRES_15",
                "settings": {
                    "ipConfiguration": {"sslMode": "ENCRYPTED_ONLY"},
                    "databaseFlags": [
                        {"name": "log_min_duration_statement", "value": "-1"},
                        {"name": "log_min_error_statement", "value": "error"},
                        {"name": "log_connections", "value": "on"},
                        {"name": "log_disconnections", "value": "on"},
                        {"name": "cloudsql.enable_pgaudit", "value": "on"},
                    ],
                },
            }
        )
        self.assertTrue(pg_compliant["ssl_required"])
        self.assertTrue(pg_compliant["log_min_duration_statement_-1"])
        self.assertEqual(pg_compliant["log_min_error_statement"], "error")

        _, pg_missing_flags = instances._parse_instance(
            {
                "name": "pg-no-flags",
                "project": "proj-1",
                "databaseVersion": "POSTGRES_15",
                "settings": {"ipConfiguration": {}},
            }
        )
        self.assertFalse(pg_missing_flags["ssl_required"])
        self.assertFalse(pg_missing_flags["log_min_error_statement"])
        self.assertFalse(pg_missing_flags["cloudsql_enable_pgaudit"])

        _, mysql_ok = instances._parse_instance(
            {
                "name": "mysql-ok",
                "project": "proj-1",
                "databaseVersion": "MYSQL_8_0",
                "settings": {"ipConfiguration": {"requireSsl": True}},
            }
        )
        self.assertTrue(mysql_ok["ssl_required"])
        self.assertIsNone(mysql_ok["log_min_error_statement"])
        self.assertFalse(mysql_ok["skip_show_database_on"])

        rs = Ruleset(cloud_provider="gcp", filename="cis-5.0.0.json")
        pe = ProcessingEngine(rs)
        provider = DummyProvider(
            {
                "cloudsql": {
                    "projects": {
                        "proj-1": {
                            "instances": {
                                "pg-ok": pg_compliant,
                                "pg-no-flags": pg_missing_flags,
                                "mysql-ok": mysql_ok,
                            }
                        }
                    }
                }
            }
        )
        pe.run(provider)

        findings = provider.services["cloudsql"]["findings"]
        ssl_flagged = {i.split(".")[4] for i in findings["cloudsql-instance-ssl-not-required"]["items"]}
        dur_flagged = {
            i.split(".")[4]
            for i in findings["cloudsql-postgresql-instances-log-min-duration-not-set-1"]["items"]
        }
        err_not_set_flagged = {
            i.split(".")[4]
            for i in findings["cloudsql-postgresql-instances-log-min-error-statement-not-set"]["items"]
        }
        pgaudit_flagged = {
            i.split(".")[4]
            for i in findings["cloudsql-postgresql-instances-pgaudit-disabled"]["items"]
        }
        skip_show_flagged = {
            i.split(".")[4]
            for i in findings["cloudsql-mysql-instances-skip-show-database-on"]["items"]
        }

        self.assertEqual(ssl_flagged, {"pg-no-flags"})
        self.assertEqual(dur_flagged, {"pg-no-flags"})
        self.assertEqual(err_not_set_flagged, {"pg-no-flags"})
        self.assertEqual(pgaudit_flagged, {"pg-no-flags"})
        self.assertEqual(skip_show_flagged, {"mysql-ok"})
