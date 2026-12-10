"""CIS Microsoft Azure Foundations Benchmark v7.0.0 assessment & reporting engine."""

import argparse
import html
import json
import os
import re
import zipfile
from xml.sax.saxutils import escape as xml_escape


DEFAULT_MAPPING_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "rules", "cis_v7_0_0_mapping.json"
)

ALL_STATUSES = (
    "Compliant",
    "Non-Compliant",
    "Partially Compliant",
    "Manual Review",
    "Not Applicable",
    "Not Assessed",
    "Error",
)


def strip_html(text):
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", str(text))
    return re.sub(r"\s+", " ", html.unescape(cleaned)).strip()


def load_scoutsuite_results(path):
    """Safely parse ScoutSuite JS (`scoutsuite_results = ...`) or JSON results file."""
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    if raw.startswith("{"):
        return json.loads(raw)
    match = re.match(r"^\s*(?:var|let|const)?\s*scoutsuite_results\s*=\s*", raw)
    if match:
        payload = raw[match.end():].rstrip().rstrip(";")
        return json.loads(payload)
    eq_idx = raw.find("=")
    if eq_idx != -1:
        payload = raw[eq_idx + 1:].rstrip().rstrip(";")
        return json.loads(payload)
    raise ValueError(f"Unsupported ScoutSuite results format in {path}")


def load_mapping(mapping_path=DEFAULT_MAPPING_PATH):
    with open(mapping_path, "r", encoding="utf-8") as f:
        return json.load(f)


def _index_findings(scout_data):
    """Return {finding_id: (service_name, finding_dict)} from ScoutSuite services."""
    findings = {}
    for svc_name, svc_data in (scout_data.get("services") or {}).items():
        if not isinstance(svc_data, dict):
            continue
        for fid, fobj in (svc_data.get("findings") or {}).items():
            if isinstance(fobj, dict):
                findings[fid] = (svc_name, fobj)
    return findings


def _extract_guard_errors(ctrl, scout_data):
    """Check permission/API error guards recorded on collected Azure services."""
    services = scout_data.get("services") or {}
    errors = []

    if "status_path" in ctrl:
        cur = services
        for key in ctrl["status_path"]:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if cur == "error":
            err_key = ctrl["status_path"][-1].replace("_status", "_error")
            parent = services
            for key in ctrl["status_path"][:-1]:
                parent = parent.get(key) if isinstance(parent, dict) else None
            err_obj = parent.get(err_key) if isinstance(parent, dict) else None
            errors.append(f"API/permission error: {err_obj}")

    if "status_sub_path" in ctrl:
        svc, child, field = ctrl["status_sub_path"]
        subs = ((services.get(svc) or {}).get("subscriptions") or {})
        for sub_id, sub_data in subs.items():
            child_map = sub_data.get(child) or {}
            for item in child_map.values():
                if isinstance(item, dict) and item.get(field) == "error":
                    err_field = field.replace("_status", "_error")
                    errors.append(f"[{sub_id}] API/permission error: {item.get(err_field)}")

    if ctrl.get("dataplane_check"):
        subs = ((services.get("keyvault") or {}).get("subscriptions") or {})
        for sub_id, sub_data in subs.items():
            for vault in (sub_data.get("vaults") or {}).values():
                if isinstance(vault, dict) and vault.get("dataplane_status") == "error":
                    errors.append(
                        f"[{sub_id}/{vault.get('name')}] Key Vault data-plane error: {vault.get('dataplane_error')}"
                    )

    return errors


def _get_resource_count(ctrl, scout_data):
    rc_spec = ctrl.get("resource_count_service")
    if not rc_spec:
        return None
    svc_name, count_key = rc_spec
    svc_data = (scout_data.get("services") or {}).get(svc_name)
    if not isinstance(svc_data, dict):
        return None
    if count_key in svc_data:
        return svc_data.get(count_key)
    subs = svc_data.get("subscriptions") or {}
    total = 0
    found = False
    for sub_data in subs.values():
        if isinstance(sub_data, dict) and count_key in sub_data:
            total += int(sub_data.get(count_key) or 0)
            found = True
    return total if found else None


def _resolve_resource_name(scout_data, item_path):
    """Resolve human-readable resource name and subscription ID from a ScoutSuite item path."""
    parts = str(item_path).split(".")
    sub_id = ""
    if "subscriptions" in parts:
        idx = parts.index("subscriptions")
        if idx + 1 < len(parts):
            sub_id = parts[idx + 1]

    cur = scout_data.get("services") or {}
    for p in parts:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            cur = None
            break
    if isinstance(cur, dict):
        name = cur.get("name") or cur.get("display_name") or cur.get("id") or parts[-1]
        return str(name), sub_id
    return parts[-1] if parts else str(item_path), sub_id


def evaluate_cis_v7(scout_data, mapping=None):
    """Evaluate all 128 CIS Azure v7.0.0 controls against parsed ScoutSuite results."""
    mapping = mapping or load_mapping()
    findings_idx = _index_findings(scout_data)
    last_checked = ((scout_data.get("last_run") or {}).get("time")) or ""
    sub_ids = scout_data.get("subscription_ids") or list(
        ((scout_data.get("services") or {}).get("rbac") or {}).get("subscriptions", {}).keys()
    )
    all_subs = bool(scout_data.get("all_subscriptions", False))

    control_rows = []
    resource_findings = []
    gap_register = []

    for ctrl in mapping["controls"]:
        cid = ctrl["cis_id"]
        title = ctrl["title"]
        rule_ids = ctrl.get("scout_rule_ids") or []
        matched_findings = [(rid, findings_idx[rid]) for rid in rule_ids if rid in findings_idx]
        guard_errors = _extract_guard_errors(ctrl, scout_data)
        res_count = _get_resource_count(ctrl, scout_data)

        flagged_total = 0
        checked_total = 0
        evidence_parts = []
        affected_resources = []
        affected_resource_ids = []
        affected_subs = set()

        for rid, (svc_name, fobj) in matched_findings:
            flagged = int(fobj.get("flagged_items") or 0)
            checked = int(fobj.get("checked_items") or 0)
            flagged_total += flagged
            checked_total += checked
            desc = fobj.get("description") or rid
            evidence_parts.append(f"{desc} ({flagged}/{checked} flagged)")
            for item_path in fobj.get("items") or []:
                rname, rsub = _resolve_resource_name(scout_data, item_path)
                affected_resources.append(rname)
                affected_resource_ids.append(item_path)
                if rsub:
                    affected_subs.add(rsub)
                resource_findings.append({
                    "cis_id": cid,
                    "control": title,
                    "scout_rule_id": rid,
                    "service": svc_name,
                    "subscription_id": rsub or (", ".join(sub_ids) if sub_ids else ""),
                    "resource_name": rname,
                    "resource_id": item_path,
                    "status": "Manual Review" if not ctrl["automated_check"] else "Non-Compliant",
                    "expected_value": ctrl["expected_configuration"],
                    "actual_value": f"Flagged by {rid}",
                })

        # Determine authoritative control status
        notes = []
        if not ctrl["automated_check"]:
            status = "Manual Review"
            actual_val = f"Manual review required ({flagged_total}/{checked_total} aid findings)" if matched_findings else "Manual review required"
            notes.append(ctrl.get("manual_evidence_requirements") or "Requires manual portal/governance evidence.")
            gap_register.append({
                "cis_id": cid,
                "control": title,
                "category": "Manual Only",
                "reason": "CIS benchmark designates this control as Manual.",
                "required_permissions": ctrl.get("required_permissions"),
            })
        elif guard_errors and flagged_total == 0:
            status = "Not Assessed"
            actual_val = "Insufficient permissions or API error"
            notes.extend(guard_errors)
            gap_register.append({
                "cis_id": cid,
                "control": title,
                "category": "Permission / API Error",
                "reason": "; ".join(guard_errors),
                "required_permissions": ctrl.get("required_permissions"),
            })
        elif not matched_findings:
            if res_count == 0:
                status = "Not Applicable"
                actual_val = "0 applicable resources in scanned subscription(s)"
                notes.append("No resources of target type exist in scanned scope.")
            else:
                status = "Not Assessed"
                actual_val = "Rule not present in supplied ScoutSuite scan results"
                notes.append("Re-run ScoutSuite with updated cis-7.0.0 ruleset to evaluate this control.")
                gap_register.append({
                    "cis_id": cid,
                    "control": title,
                    "category": "Not in Scan Results",
                    "reason": "Rule did not execute in the provided scan snapshot.",
                    "required_permissions": ctrl.get("required_permissions"),
                })
        elif flagged_total > 0:
            if guard_errors:
                status = "Partially Compliant"
                notes.extend(guard_errors)
            else:
                status = "Non-Compliant"
            actual_val = f"{flagged_total} non-compliant out of {checked_total} checked"
        elif checked_total == 0:
            if res_count == 0:
                status = "Not Applicable"
                actual_val = "0 applicable resources in scanned subscription(s)"
                notes.append("No resources of target type exist in scanned scope.")
            else:
                status = "Not Assessed"
                actual_val = "0/0 items checked"
                notes.append("0/0 checked items cannot be treated as Compliant.")
                gap_register.append({
                    "cis_id": cid,
                    "control": title,
                    "category": "Zero Checked Items (0/0)",
                    "reason": "Check returned 0/0 items without confirmed zero-resource applicability.",
                    "required_permissions": ctrl.get("required_permissions"),
                })
        elif guard_errors:
            status = "Partially Compliant"
            actual_val = f"0/{checked_total} flagged, but some resources had data-plane/API errors"
            notes.extend(guard_errors)
        else:
            status = "Compliant"
            actual_val = f"0/{checked_total} flagged (all checked items passed)"

        control_rows.append({
            "CIS ID": cid,
            "Control": title,
            "Status": status,
            "Resource Name": ", ".join(affected_resources[:10]) + (" ..." if len(affected_resources) > 10 else ""),
            "Resource ID": ", ".join(affected_resource_ids[:10]) + (" ..." if len(affected_resource_ids) > 10 else ""),
            "Subscription ID": ", ".join(sorted(affected_subs)) if affected_subs else ", ".join(sub_ids),
            "Expected Value": ctrl["expected_configuration"],
            "Actual Value": actual_val,
            "Scout Rule ID": ", ".join(rid for rid, _ in matched_findings) if matched_findings else ", ".join(rule_ids),
            "Evidence": "; ".join(evidence_parts) if evidence_parts else "No ScoutSuite rule output in scan",
            "Remediation": strip_html(ctrl.get("remediation")),
            "Assessment Method": "Automated (ScoutSuite)" if ctrl["automated_check"] else "Manual Review",
            "Last Checked": last_checked,
            "Coverage": ctrl["mapping_quality"],
            "Error/Review Notes": " | ".join(notes),
        })

    status_counts = {s: 0 for s in ALL_STATUSES}
    for row in control_rows:
        status_counts[row["Status"]] = status_counts.get(row["Status"], 0) + 1

    total = len(control_rows)
    automated_evaluated = sum(
        1 for r in control_rows
        if r["Assessment Method"].startswith("Automated")
        and r["Status"] in ("Compliant", "Non-Compliant", "Partially Compliant", "Not Applicable")
    )
    automated_total = sum(1 for r in control_rows if r["Assessment Method"].startswith("Automated"))

    summary = {
        "benchmark": mapping.get("benchmark"),
        "version": mapping.get("version"),
        "total_controls": total,
        "status_counts": status_counts,
        "automated_controls_total": automated_total,
        "automated_controls_evaluated": automated_evaluated,
        "automated_coverage_pct": round((automated_evaluated / automated_total) * 100.0, 2) if automated_total else 0.0,
        "overall_verified_or_na_pct": round(
            ((status_counts["Compliant"] + status_counts["Non-Compliant"] + status_counts["Partially Compliant"] + status_counts["Not Applicable"]) / total) * 100.0,
            2,
        ) if total else 0.0,
        "scan_scope": {
            "all_subscriptions": all_subs,
            "subscription_ids": sub_ids,
            "last_checked": last_checked,
            "ruleset_name": (scout_data.get("last_run") or {}).get("ruleset_name"),
        },
        "baseline_comparison": {
            "previous_baseline": {"Compliant": 4, "Non-Compliant": 10, "To Review": 114},
            "current_counts": status_counts,
        },
    }

    return {
        "summary": summary,
        "controls": control_rows,
        "resource_findings": resource_findings,
        "coverage_gap_register": gap_register,
    }


def _col_letter(idx):
    letters = ""
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _build_sheet_xml(rows):
    lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
        "<sheetData>",
    ]
    for r_idx, row in enumerate(rows, start=1):
        lines.append(f'<row r="{r_idx}">')
        for c_idx, val in enumerate(row, start=1):
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                lines.append(f'<c r="{ref}" t="n"><v>{val}</v></c>')
            else:
                text = xml_escape(str(val if val is not None else ""))
                # Strip control chars invalid in XML 1.0
                text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", text)
                lines.append(f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>')
        lines.append("</row>")
    lines.append("</sheetData></worksheet>")
    return "\n".join(lines)


def write_excel_report(report, output_xlsx_path):
    """Write a formatted multi-sheet .xlsx compliance workbook using Python stdlib only."""
    summary = report["summary"]
    counts = summary["status_counts"]
    summary_rows = [
        ["CIS Microsoft Azure Foundations Benchmark v7.0.0 Compliance Summary", "Value"],
        ["Total Controls", summary["total_controls"]],
        ["Compliant", counts["Compliant"]],
        ["Non-Compliant", counts["Non-Compliant"]],
        ["Partially Compliant", counts["Partially Compliant"]],
        ["Manual Review", counts["Manual Review"]],
        ["Not Applicable", counts["Not Applicable"]],
        ["Not Assessed", counts["Not Assessed"]],
        ["Error", counts["Error"]],
        ["Automated Controls Evaluated", f"{summary['automated_controls_evaluated']} / {summary['automated_controls_total']}"],
        ["Automated Coverage %", summary["automated_coverage_pct"]],
        ["Scan Date", summary["scan_scope"]["last_checked"]],
        ["Ruleset Used", summary["scan_scope"].get("ruleset_name") or ""],
        ["all_subscriptions", str(summary["scan_scope"]["all_subscriptions"])],
        ["Subscription IDs", ", ".join(summary["scan_scope"]["subscription_ids"])],
    ]

    ctrl_headers = [
        "CIS ID", "Control", "Status", "Resource Name", "Resource ID",
        "Subscription ID", "Expected Value", "Actual Value", "Scout Rule ID",
        "Evidence", "Remediation", "Assessment Method", "Last Checked",
        "Coverage", "Error/Review Notes",
    ]
    ctrl_rows = [ctrl_headers] + [[row.get(h, "") for h in ctrl_headers] for row in report["controls"]]

    rf_headers = [
        "CIS ID", "Control", "Status", "Service", "Scout Rule ID",
        "Subscription ID", "Resource Name", "Resource ID", "Expected Value", "Actual Value",
    ]
    rf_key_map = {
        "CIS ID": "cis_id", "Control": "control", "Status": "status",
        "Service": "service", "Scout Rule ID": "scout_rule_id",
        "Subscription ID": "subscription_id", "Resource Name": "resource_name",
        "Resource ID": "resource_id", "Expected Value": "expected_value",
        "Actual Value": "actual_value",
    }
    rf_rows = [rf_headers] + [[rf.get(rf_key_map[h], "") for h in rf_headers] for rf in report["resource_findings"]]

    gap_headers = ["CIS ID", "Control", "Category", "Reason", "Required Permissions"]
    gap_rows = [gap_headers] + [
        [g.get("cis_id", ""), g.get("control", ""), g.get("category", ""), g.get("reason", ""), g.get("required_permissions", "")]
        for g in report["coverage_gap_register"]
    ]

    sheets = [
        ("Summary", summary_rows),
        ("CIS v7.0.0 Controls", ctrl_rows),
        ("Resource Findings", rf_rows),
        ("Coverage Gap Register", gap_rows),
    ]

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for i in range(1, len(sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    wb_sheets = "".join(
        f'<sheet name="{xml_escape(name)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (name, _) in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        + "</Relationships>"
    )

    os.makedirs(os.path.dirname(os.path.abspath(output_xlsx_path)), exist_ok=True)
    with zipfile.ZipFile(output_xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "\n".join(content_types))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        for i, (_, rows) in enumerate(sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", _build_sheet_xml(rows))


def main():
    parser = argparse.ArgumentParser(description="Evaluate ScoutSuite Azure results against CIS v7.0.0.")
    parser.add_argument("--input", required=True, help="Path to ScoutSuite scoutsuite_results_*.js or .json")
    parser.add_argument("--mapping", default=DEFAULT_MAPPING_PATH, help="Path to cis_v7_0_0_mapping.json")
    parser.add_argument("--output-json", help="Output JSON report path")
    parser.add_argument("--output-xlsx", help="Output Excel (.xlsx) report path")
    args = parser.parse_args()

    scout_data = load_scoutsuite_results(args.input)
    mapping = load_mapping(args.mapping)
    report = evaluate_cis_v7(scout_data, mapping)

    if args.output_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.output_json)), exist_ok=True)
        with open(args.output_json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
            f.write("\n")

    if args.output_xlsx:
        write_excel_report(report, args.output_xlsx)

    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
