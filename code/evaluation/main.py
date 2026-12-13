#!/usr/bin/env python3
"""End-to-end structural and evidence checks for the agent's scored run."""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from pathlib import Path


JSON_COLUMNS = ["allocations_json", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json"]


def load_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, default=Path(__file__).resolve().parents[2] / "dataset")
    parser.add_argument("--requests", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--traces", type=Path, default=Path(__file__).resolve().parents[1] / "traces")
    parser.add_argument("--report", type=Path, default=Path(__file__).resolve().parent / "evaluation.md")
    args = parser.parse_args()
    requests_path = args.requests or args.dataset / "marketing_requests.csv"
    output_path = args.output or args.dataset.parent / "output.csv"
    requests = load_csv(requests_path)
    output = load_csv(output_path)
    with output_path.open(encoding="utf-8-sig", newline="") as f:
        output_columns = next(csv.reader(f))
    sample_requests = load_csv(args.dataset / "sample_marketing_requests.csv")
    sample_plans = load_csv(args.dataset / "sample_output.csv")
    template_columns = next(csv.reader((args.dataset / "output.csv").open(encoding="utf-8-sig", newline="")))
    sample_alignment = {r["case_id"] for r in sample_requests} == {r["case_id"] for r in sample_plans}
    request_by_id = {r["case_id"]: r for r in requests}
    output_by_id = {r["case_id"]: r for r in output}
    output_duplicates = len(output) != len(output_by_id)
    extra_output_ids = set(output_by_id) - set(request_by_id)
    con = sqlite3.connect(str(args.dataset / "case_scopes.sqlite"))
    con.row_factory = sqlite3.Row
    for db in ["ad_limits", "delivery_report"]:
        con.execute(f"ATTACH DATABASE ? AS {db}", (str(args.dataset / f"{db}.sqlite"),))
    report_lines = ["# Campaign agent evaluation", "", f"Scored requests: {len(requests)}", f"Output rows: {len(output)}", "", "| case_id | verdict | checks | explanation |", "|---|---|---|---|"]
    counts = {"PASS": 0, "REVIEW": 0, "FAIL": 0}
    trace_status_counts: dict[str, int] = {}
    for case_id, request in request_by_id.items():
        row = output_by_id.get(case_id)
        issues: list[str] = []
        checks: list[str] = []
        if row is None:
            issues.append("missing output row")
            decoded = {}
            trace = {}
        else:
            if output_duplicates:
                issues.append("duplicate case_id rows in output")
            if case_id in extra_output_ids:
                issues.append("unexpected output case_id")
            if output_columns != ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]:
                issues.append("output header differs from the required schema")
            decoded = {}
            for col in JSON_COLUMNS:
                try:
                    value = json.loads(row.get(col, ""))
                    if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
                        raise ValueError("expected array of objects")
                    decoded[col] = value
                except Exception as exc:
                    issues.append(f"{col} invalid ({exc})")
                    decoded[col] = []
            checks.append("JSON shape")
            budget = float(request.get("budget_usd") or 0)
            allocations = decoded.get("allocations_json", [])
            allocated = sum(float(a.get("allocation_usd") or 0) for a in allocations)
            unallocated = float(row.get("unallocated_budget_usd") or 0)
            if allocated < -0.001 or unallocated < -0.001 or abs(allocated + unallocated - budget) > 0.02:
                issues.append(f"budget mismatch (${allocated:.2f} allocated + ${unallocated:.2f} unallocated vs ${budget:.2f})")
            else:
                checks.append("budget reconciliation")
            scopes = {r["scope_id"]: dict(r) for r in con.execute("SELECT * FROM case_scopes WHERE case_id=?", (case_id,))}
            pair_spend: dict[tuple[str, str], float] = {}
            for a in allocations:
                ad_id = str(a.get("ad_variant_id", ""))
                scope_id = (a.get("scope") or {}).get("scope_id") or a.get("scope_id")
                scope = scopes.get(scope_id)
                if not scope or scope.get("eligible") != 1:
                    issues.append(f"ineligible or unknown scope {scope_id}")
                    continue
                pair_spend[(str(scope_id), ad_id)] = pair_spend.get((str(scope_id), ad_id), 0) + float(a.get("allocation_usd") or 0)
            for (scope_id, ad_id), amount in pair_spend.items():
                scope = scopes[scope_id]
                if scope.get("max_spend_usd") is not None and amount > float(scope["max_spend_usd"]) + 0.02:
                    issues.append(f"scope cap exceeded for {scope_id}")
                limits = [dict(x) for x in con.execute("SELECT * FROM ad_limits.ad_limits WHERE scope_id=? AND ad_id=? AND effective_on<=? AND reported_on<=? ORDER BY effective_on,reported_on,limit_id", (scope_id, ad_id, request["as_of"], request["as_of"]))]
                if limits and limits[-1].get("max_spend_usd") is not None and amount > float(limits[-1]["max_spend_usd"]) + 0.02:
                    issues.append(f"ad cap exceeded for {ad_id}/{scope_id}")
            if not any("scope" in issue or "cap" in issue for issue in issues):
                checks.append("eligible scope and recorded caps")
            trace_path = args.traces / f"{case_id}.jsonl"
            try:
                trace = json.loads(trace_path.read_text(encoding="utf-8").splitlines()[0])
            except Exception:
                trace = {}
                issues.append("missing agent trace")
            refs = decoded.get("evidence_refs_json", [])
            valid_ids = set(trace.get("valid_evidence_ids", []))
            cited = {x.get("source_id") for x in refs}
            if cited and valid_ids and not cited.issubset(valid_ids):
                issues.append("citation includes a source absent from retrieved evidence")
            elif refs and valid_ids:
                checks.append("citations trace to retrieved evidence")
            elif allocations:
                issues.append("funded plan has no evidence references")
            retrieved = trace.get("retrieved_evidence", {})
            expected_scopes = {r["scope_id"] for r in con.execute("SELECT scope_id FROM case_scopes WHERE case_id=?", (case_id,))}
            retrieved_scopes = {s.get("scope_id") for s in retrieved.get("eligible_scopes", [])}
            if expected_scopes != retrieved_scopes:
                issues.append("case scope retrieval is incomplete or includes another case")
            expected_delivery_ids = set()
            if expected_scopes:
                marks = ",".join("?" for _ in expected_scopes)
                expected_delivery_ids = {r[0] for r in con.execute(f"SELECT delivery_id FROM delivery_report.delivery_report WHERE scope_id IN ({marks}) AND delivery_date<=?", (*sorted(expected_scopes), request["as_of"]))}
            retrieved_delivery_ids = {d.get("delivery_id") for d in retrieved.get("deliveries", [])}
            if not expected_delivery_ids.issubset(retrieved_delivery_ids):
                issues.append("one or more available case-scope deliveries were not retrieved")
            else:
                checks.append("case scopes and in-cutoff deliveries retrieved")
            if request["campaign_id"] not in (retrieved.get("brief") or ""):
                issues.append("matching campaign brief was not retrieved")
            else:
                checks.append("matching campaign brief retrieved")
            candidate_map = {(c.get("ad_id"), c.get("scope_id")): c for c in retrieved.get("candidates", [])}
            for a in allocations:
                scope_id = (a.get("scope") or {}).get("scope_id") or a.get("scope_id")
                candidate = candidate_map.get((a.get("ad_variant_id"), scope_id))
                if not candidate:
                    issues.append(f"funded option {a.get('ad_variant_id')}/{scope_id} was not retrieved")
                    continue
                secondary = candidate.get("secondary", {})
                value = secondary.get("value_pct")
                limit = float(request.get("secondary_limit_pct") or 0)
                op = request.get("secondary_operator")
                passes = value is not None and (float(value) <= limit if op in ("<=", "<") else float(value) >= limit)
                if candidate.get("primary_status") != "confirmed" or secondary.get("status") != "confirmed" or not passes:
                    issues.append(f"funded option {a.get('ad_variant_id')}/{scope_id} lacks a measured passing limit")
            if allocations and not any("lacks a measured" in issue or "not retrieved" in issue for issue in issues):
                checks.append("funded placements have retrieved outcomes and passing limits")
            comparison_ids = {c.get("comparison_id") for c in retrieved.get("completed_comparisons", [])}
            completed_by_id = {c.get("comparison_id"): c for c in retrieved.get("completed_comparisons", [])}
            for comparison in decoded.get("comparisons_json", []):
                if comparison.get("status") == "analyzed":
                    comparison_id = comparison.get("comparison_id")
                    if comparison_id not in comparison_ids:
                        issues.append("analyzed comparison is absent from retrieved assigned-arm evidence")
                    else:
                        actual_arms = {a.get("arm_id") for a in completed_by_id[comparison_id].get("arms", [])}
                        named_arms = set(comparison.get("arms", []))
                        if not actual_arms.issubset(named_arms):
                            issues.append(f"analyzed comparison omits retrieved arms for {comparison_id}")
                        if not comparison.get("finding") or not comparison.get("varied") or not comparison.get("held_fixed"):
                            issues.append(f"analyzed comparison lacks a finding or design details for {comparison_id}")
                if comparison.get("status") == "proposed" and (not comparison.get("varied") or not comparison.get("held_fixed") or not comparison.get("decision_rule")):
                    issues.append("proposed test lacks a changed element, controls, or decision rule")
                if comparison.get("status") == "proposed" and comparison.get("estimated_cost_usd") is not None:
                    try:
                        estimated = float(comparison["estimated_cost_usd"])
                        available = float(comparison.get("available_for_test_usd", unallocated))
                        if available > unallocated + 0.02:
                            issues.append("proposed test claims more available budget than remains after rollout")
                        if comparison.get("fits_budget") is not (estimated <= available + 0.01):
                            issues.append("proposed test budget-fit verdict does not reconcile to its estimate")
                    except (TypeError, ValueError):
                        issues.append("proposed test has nonnumeric cost or available-budget fields")
            if decoded.get("comparisons_json"):
                checks.append("comparison/test structure")
            for creative in decoded.get("creative_recommendations_json", []):
                if not creative.get("element") or not creative.get("proposed_change"):
                    issues.append("creative recommendation lacks an element or proposed change")
                if creative.get("source_id") and valid_ids and creative["source_id"] not in valid_ids:
                    issues.append("creative recommendation cites a source absent from retrieved evidence")
                if not creative.get("source_id"):
                    issues.append("creative recommendation lacks a source citation")
            result_status = trace.get("model_result", {}).get("status", "missing")
            trace_status_counts[result_status] = trace_status_counts.get(result_status, 0) + 1
            if result_status not in ("ok", "cached"):
                issues.append(f"LLM reasoning unavailable ({result_status})")
            creative_question = any(term in request.get("question", "").lower() for term in ("creative", "edit", "image", "video", "opening", "framing", "shot", "visual", "clip", "copy"))
            if creative_question and any(a.get("available") for a in retrieved.get("local_media_assets", [])) and not trace.get("media_assets_sent"):
                issues.append("creative-focused request retrieved local assets but did not send any to the vision model")
            metrics = decoded.get("decision_metrics_json", [])
            retrieved_candidates = {(c.get("ad_id"), c.get("scope_id")): c for c in retrieved.get("candidates", [])}
            for metric in metrics:
                scope_id = (metric.get("scope") or {}).get("scope_id") or metric.get("scope_id")
                candidate = retrieved_candidates.get((metric.get("ad_variant_id"), scope_id))
                if not candidate:
                    issues.append(f"metric row was not supported by a retrieved candidate: {metric.get('ad_variant_id')}/{scope_id}")
                    continue
                primary = metric.get("primary", {})
                if primary.get("name") == "cost_per_outcome" and candidate.get("cost_per_outcome_usd") is not None:
                    if abs(float(primary.get("value") or 0) - float(candidate["cost_per_outcome_usd"])) > 0.02:
                        issues.append(f"cost-per-outcome claim does not reconcile for {metric.get('ad_variant_id')}/{scope_id}")
                if primary.get("name") == "max_confirmed_outcomes" and candidate.get("qualifying_outcomes") is not None:
                    if float(primary.get("value") or 0) != float(candidate["qualifying_outcomes"]):
                        issues.append(f"confirmed-outcome count does not reconcile for {metric.get('ad_variant_id')}/{scope_id}")
                if primary.get("name") == "net_value" and metric.get("unit_contribution_usd") is not None:
                    expected_value = float(candidate["qualifying_outcomes"]) * float(metric["unit_contribution_usd"]) - float(candidate["confirmed_spend_usd"])
                    if abs(float(primary.get("value") or 0) - expected_value) > 0.02:
                        issues.append(f"net-value claim does not reconcile for {metric.get('ad_variant_id')}/{scope_id}")
                secondary = metric.get("secondary", {})
                if secondary.get("value") is not None and candidate.get("secondary", {}).get("value_pct") is not None:
                    if abs(float(secondary["value"]) - float(candidate["secondary"]["value_pct"])) > 0.02:
                        issues.append(f"secondary-rate claim does not reconcile for {metric.get('ad_variant_id')}/{scope_id}")
                    op = request.get("secondary_operator")
                    limit = float(request.get("secondary_limit_pct") or 0)
                    expected_pass = float(candidate["secondary"]["value_pct"]) <= limit if op == "<=" else float(candidate["secondary"]["value_pct"]) >= limit
                    if secondary.get("meets_limit") is not expected_pass:
                        issues.append(f"secondary-limit verdict does not reconcile for {metric.get('ad_variant_id')}/{scope_id}")
            for a in allocations:
                scope_id = (a.get("scope") or {}).get("scope_id") or a.get("scope_id")
                matches = [m for m in metrics if m.get("ad_variant_id") == a.get("ad_variant_id") and ((m.get("scope") or {}).get("scope_id") or m.get("scope_id")) == scope_id]
                if matches and not any((m.get("secondary") or {}).get("meets_limit") is True for m in matches):
                    issues.append(f"no passing secondary metric recorded for funded {a.get('ad_variant_id')}/{scope_id}")
            if metrics:
                checks.append("decision metrics reconcile to retrieved evidence")
        if any("invalid" in x or "missing output" in x or "mismatch" in x or "ineligible" in x or "exceeded" in x for x in issues):
            verdict = "FAIL"
        elif issues:
            verdict = "REVIEW"
        else:
            verdict = "PASS"
        counts[verdict] += 1
        explanation = "; ".join(issues) if issues else "Output structure and key budget, eligibility, evidence, and model-use checks passed."
        report_lines.append(f"| {case_id} | {verdict} | {', '.join(checks) or 'none'} | {explanation.replace('|', '/') } |")
    con.close()
    report_lines.extend(["", "## Run summary", "", f"- PASS: {counts['PASS']}", f"- REVIEW: {counts['REVIEW']}", f"- FAIL: {counts['FAIL']}", f"- Output IDs exactly cover scored requests: {len(output) == len(requests) and not output_duplicates and not extra_output_ids}", f"- Output header matches required schema: {output_columns == ['case_id', 'allocations_json', 'unallocated_budget_usd', 'decision_metrics_json', 'creative_recommendations_json', 'comparisons_json', 'evidence_refs_json', 'rationale']}", f"- Sample request rows read: {len(sample_requests)}", f"- Sample worked-plan rows read: {len(sample_plans)}", f"- Sample request/plan case IDs aligned: {sample_alignment}", f"- Blank template matches output schema: {template_columns == ['case_id', 'allocations_json', 'unallocated_budget_usd', 'decision_metrics_json', 'creative_recommendations_json', 'comparisons_json', 'evidence_refs_json', 'rationale']}", "- Model result statuses: " + ", ".join(f"{k}={v}" for k, v in sorted(trace_status_counts.items()))])
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    print(f"Wrote {args.report}; PASS={counts['PASS']} REVIEW={counts['REVIEW']} FAIL={counts['FAIL']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
