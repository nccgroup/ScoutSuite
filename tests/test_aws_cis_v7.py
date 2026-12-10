import json
import os
import re
import unittest

from ScoutSuite.core.console import set_logger_configuration
from ScoutSuite.core.processingengine import ProcessingEngine
from ScoutSuite.core.ruleset import Ruleset


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
CIS_DIR = os.path.join(REPO_ROOT, "CIS")
CIS_AWS_V7_BENCHMARK_PATH = os.path.join(
    CIS_DIR, "CIS_Amazon_Web_Services_Foundations_Benchmark_v7.1.0.json"
)
AWS_RULESETS_DIR = os.path.join(
    REPO_ROOT, "ScoutSuite", "providers", "aws", "rules", "rulesets"
)
AWS_FINDINGS_DIR = os.path.join(
    REPO_ROOT, "ScoutSuite", "providers", "aws", "rules", "findings"
)


class DummyProvider:
    def __init__(self, services):
        self.services = services
        self.service_list = list(services.keys())


class TestAWSCisRulesets(unittest.TestCase):

    def setUp(self):
        set_logger_configuration(is_debug=False)

    def test_all_cis_benchmark_json_files_valid(self):
        cis_files = sorted(f for f in os.listdir(CIS_DIR) if f.endswith(".json"))
        self.assertGreaterEqual(len(cis_files), 5)
        for fname in cis_files:
            with open(os.path.join(CIS_DIR, fname), "r", encoding="utf-8") as f:
                data = json.load(f)
            recs = data.get("recommendations", [])
            self.assertGreater(len(recs), 0, f"{fname} has no recommendations")
            nums = [r.get("Number") for r in recs]
            self.assertEqual(len(nums), len(set(nums)), f"{fname} has duplicate Numbers")
            for r in recs:
                self.assertTrue(r.get("Number"), f"{fname} has empty Number")
                self.assertTrue(r.get("Title"), f"{fname} has empty Title")

    def test_cis_7_1_0_and_cis_latest_match_and_align_with_benchmark(self):
        with open(CIS_AWS_V7_BENCHMARK_PATH, "r", encoding="utf-8") as f:
            benchmark = json.load(f)
        recs = {r["Number"]: r for r in benchmark["recommendations"]}

        with open(os.path.join(AWS_RULESETS_DIR, "cis-7.1.0.json"), "r", encoding="utf-8") as f:
            cis_7 = json.load(f)
        with open(os.path.join(AWS_RULESETS_DIR, "cis.json"), "r", encoding="utf-8") as f:
            cis_latest = json.load(f)

        self.assertEqual(cis_7, cis_latest)

        for rule_file, entries in cis_7["rules"].items():
            with open(os.path.join(AWS_FINDINGS_DIR, rule_file), "r", encoding="utf-8") as ff:
                finding = json.load(ff)
            comp_refs = {
                c["reference"]
                for c in finding.get("compliance", [])
                if c.get("name") == "CIS Amazon Web Services Foundations"
                and c.get("version") == "7.1.0"
            }

            for entry in entries:
                match = re.search(r"Recommendation\s+([0-9.]+)", entry.get("comment", ""))
                self.assertIsNotNone(match, f"Missing Recommendation comment in {rule_file}: {entry}")
                rec_num = match.group(1)
                self.assertIn(rec_num, recs, f"{rule_file} references unknown CIS v7.1.0 rec {rec_num}")
                self.assertIn(
                    rec_num,
                    comp_refs,
                    f"{rule_file} compliance 7.1.0 references {comp_refs} do not include {rec_num}",
                )
                is_automated = "(Automated)" in recs[rec_num]["Title"]
                self.assertEqual(
                    entry.get("scored"),
                    is_automated,
                    f"{rule_file} rec {rec_num} scored={entry.get('scored')} != automated={is_automated}",
                )

    def test_cis_1_2_0_scored_fields_are_booleans(self):
        with open(os.path.join(AWS_RULESETS_DIR, "cis-1.2.0.json"), "r", encoding="utf-8") as f:
            cis_12 = json.load(f)
        for rule_file, entries in cis_12["rules"].items():
            for entry in entries:
                self.assertNotIn("score", entry, f"{rule_file} in cis-1.2.0.json has typo 'score'")
                if "scored" in entry:
                    self.assertIsInstance(
                        entry["scored"],
                        bool,
                        f"{rule_file} in cis-1.2.0.json has non-bool scored={entry['scored']!r}",
                    )

    def test_vpc_nacl_cis_6_2_only_checks_ingress(self):
        rs = Ruleset(cloud_provider="aws", filename="cis-7.1.0.json")
        pe = ProcessingEngine(rs)

        provider = DummyProvider(
            {
                "vpc": {
                    "regions": {
                        "us-east-1": {
                            "vpcs": {
                                "vpc-1": {
                                    "network_acls": {
                                        "acl-ingress-open": {
                                            "allow_all_ingress_traffic": "100",
                                            "use_default_ingress_rules": False,
                                            "allow_all_egress_traffic": "0",
                                            "use_default_egress_rules": False,
                                        },
                                        "acl-egress-only-open": {
                                            "allow_all_ingress_traffic": "0",
                                            "use_default_ingress_rules": False,
                                            "allow_all_egress_traffic": "100",
                                            "use_default_egress_rules": False,
                                        },
                                    }
                                }
                            }
                        }
                    }
                }
            }
        )
        pe.run(provider)

        findings = provider.services["vpc"]["findings"]
        self.assertIn("vpc-custom-network-acls-allow-all-ingress", findings)
        self.assertNotIn("vpc-custom-network-acls-allow-all-egress", findings)
        flagged = {
            i.split(".")[6]
            for i in findings["vpc-custom-network-acls-allow-all-ingress"]["items"]
        }
        self.assertEqual(flagged, {"acl-ingress-open"})
