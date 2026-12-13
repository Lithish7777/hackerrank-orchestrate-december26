"""Evidence-first campaign planning with optional Gemini reasoning."""
from __future__ import annotations

import base64
import csv
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any


OUTPUT_COLUMNS = [
    "case_id", "allocations_json", "unallocated_budget_usd",
    "decision_metrics_json", "creative_recommendations_json",
    "comparisons_json", "evidence_refs_json", "rationale",
]
DBS = ["delivery_report", "outcome_reports", "secondary_reports", "ad_limits", "ab_tests", "ads", "video_segment_metrics"]


def compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def latest_by_date(rows: list[dict], cutoff: str, date_key: str = "reported_on") -> dict | None:
    eligible = [r for r in rows if r.get(date_key) and r[date_key] <= cutoff]
    return max(eligible, key=lambda r: r[date_key]) if eligible else None


class EvidenceStore:
    def __init__(self, dataset: Path):
        self.dataset = dataset
        # Each worker owns its connection; allowing cross-thread close lets the
        # main thread clean up worker connections after the pool has stopped.
        self.conn = sqlite3.connect(str(dataset / "case_scopes.sqlite"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        for db in DBS:
            self.conn.execute(f"ATTACH DATABASE ? AS {db}", (str(dataset / f"{db}.sqlite"),))
        self.briefs: dict[str, str] = {}
        self.brief_names: dict[str, str] = {}
        for path in sorted((dataset / "campaign_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            match = re.search(r"Campaign ID\*{0,2}\s*`([^`]+)`", text)
            if match:
                self.briefs[match.group(1)] = text
                self.brief_names[match.group(1)] = path.stem
        self.ads = {r["ad_id"]: dict(r) for r in self._query("SELECT * FROM ads.ads")}
        self.media_cache: dict[str, dict] = {}

    def close(self) -> None:
        self.conn.close()

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return list(self.conn.execute(sql, args))

    def _as_dicts(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._query(sql, args)]

    def read_requests(self, path: Path) -> list[dict]:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def _reports(self, delivery_id: str, table: str, key: str, value: str, cutoff: str) -> tuple[dict | None, dict | None]:
        stage_filter = " AND stage='outcome'" if table == "outcome_reports" else ""
        rows = self._as_dicts(f"SELECT * FROM {table}.{table} WHERE delivery_id=? AND {key}=?{stage_filter} ORDER BY reported_on", (delivery_id, value))
        seen = latest_by_date(rows, cutoff)
        future = next((r for r in rows if r["reported_on"] > cutoff), None)
        return seen, future

    def _media_info(self, media_path: str) -> dict | None:
        if not media_path:
            return None
        path = (self.dataset / media_path).resolve()
        if not path.is_file():
            return {"path": media_path, "available": False}
        key = str(path)
        if key in self.media_cache:
            return self.media_cache[key]
        raw = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        info = {"path": media_path, "available": True, "mime_type": mime, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        # Include the actual image/video bytes in Gemini requests for visual tasks.
        # The model receives at most two assets per case to keep payloads bounded.
        if mime.startswith("image/") or mime == "video/mp4":
            info["inline_data"] = base64.b64encode(raw).decode("ascii")
        self.media_cache[key] = info
        return info

    def build_case(self, request: dict, include_media: bool = False) -> tuple[dict, set[str]]:
        case_id = request["case_id"]
        campaign_id = request["campaign_id"]
        cutoff = request["as_of"]
        scopes = self._as_dicts("SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (case_id,))
        scope_ids = [s["scope_id"] for s in scopes]
        campaign_ads = [a for a in self.ads.values() if a["campaign_id"] == campaign_id]
        campaign_ad_ids = {a["ad_id"] for a in campaign_ads}
        deliveries: list[dict] = []
        if scope_ids:
            marks = ",".join("?" for _ in scope_ids)
            deliveries = self._as_dicts(
                f"SELECT d.* FROM delivery_report.delivery_report d WHERE d.scope_id IN ({marks}) AND d.delivery_date<=? ORDER BY d.delivery_id",
                tuple(scope_ids) + (cutoff,),
            )
        # Case prompts sometimes name a historical reference delivery outside the active scopes.
        referenced_delivery_ids = set(re.findall(r"delivery[_-]\d+", request.get("question", "")))
        if referenced_delivery_ids:
            marks = ",".join("?" for _ in referenced_delivery_ids)
            extra = self._as_dicts(f"SELECT * FROM delivery_report.delivery_report WHERE delivery_id IN ({marks}) AND delivery_date<=?", tuple(sorted(referenced_delivery_ids)) + (cutoff,))
            existing = {d["delivery_id"] for d in deliveries}
            deliveries.extend(d for d in extra if d["delivery_id"] not in existing)
        # Once a relevant completed test is found, retrieve every in-cutoff assigned arm delivery,
        # including arms in a related scope that was not itself selected for rollout.
        seed_ids = {d["delivery_id"] for d in deliveries}
        if seed_ids:
            marks = ",".join("?" for _ in seed_ids)
            relevant_tests = self._as_dicts(f"SELECT DISTINCT comparison_id FROM ab_tests.ab_tests WHERE reported_on<=? AND delivery_id IN ({marks})", (cutoff, *sorted(seed_ids)))
            for test in relevant_tests:
                arm_ids = {r["delivery_id"] for r in self._as_dicts("SELECT DISTINCT delivery_id FROM ab_tests.ab_tests WHERE comparison_id=? AND reported_on<=?", (test["comparison_id"], cutoff))}
                missing = arm_ids - {d["delivery_id"] for d in deliveries}
                if missing:
                    arm_marks = ",".join("?" for _ in missing)
                    arm_deliveries = self._as_dicts(f"SELECT * FROM delivery_report.delivery_report WHERE delivery_id IN ({arm_marks}) AND delivery_date<=?", (*sorted(missing), cutoff))
                    deliveries.extend(arm_deliveries)

        known_ids: set[str] = {case_id, campaign_id, *scope_ids, *campaign_ad_ids}
        ads_by_id: dict[str, dict] = {a["ad_id"]: dict(a) for a in campaign_ads}
        delivery_items: list[dict] = []
        by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for d in deliveries:
            ad = self.ads.get(d["ad_id"])
            if not ad:
                continue
            ads_by_id[ad["ad_id"]] = ad
            outcome, future_outcome = self._reports(d["delivery_id"], "outcome_reports", "event", request["success_event"], cutoff)
            secondary, future_secondary = self._reports(d["delivery_id"], "secondary_reports", "metric", request["secondary_metric"], cutoff)
            if outcome and outcome.get("count") is not None:
                outcome_status = "confirmed"
            elif outcome and outcome.get("settles_on"):
                outcome_status = "pending"
            elif outcome:
                outcome_status = "unavailable"
            elif future_outcome:
                outcome, outcome_status = future_outcome, "pending"
            else:
                outcome_status = "unavailable"
            if secondary and secondary.get("numerator") is not None and secondary.get("denominator") not in (None, 0):
                secondary_status = "confirmed"
                secondary_value = 100.0 * secondary["numerator"] / secondary["denominator"]
            elif secondary and secondary.get("settles_on"):
                secondary_status = "pending"
                secondary_value = None
            elif secondary:
                secondary_status = "unavailable"
                secondary_value = None
            elif future_secondary:
                secondary, secondary_status, secondary_value = future_secondary, "pending", None
            else:
                secondary_status, secondary_value = "unavailable", None
            item = {
                "delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "ad_source": ad["ad_source"],
                "campaign_id": ad["campaign_id"], "scope_id": d["scope_id"], "delivery_date": d["delivery_date"],
                "spend_usd": d["spend_usd"], "impressions": d["impressions"], "clicks": d["clicks"],
                "interactions": d["interactions"], "video_starts": d["video_starts"],
                "outcome_report": outcome, "outcome_status": outcome_status,
                "secondary_report": secondary, "secondary_status": secondary_status,
                "secondary_value_pct": round(secondary_value, 4) if secondary_value is not None else None,
                "ad_copy": ad.get("ad_copy"), "cta": ad.get("cta"), "media_path": ad.get("media_path"),
            }
            known_ids.add(d["delivery_id"])
            if outcome: known_ids.add(outcome["report_id"])
            if secondary: known_ids.add(secondary["report_id"])
            if ad["ad_source"] == "campaign":
                known_ids.add(ad["ad_id"])
                by_pair[(ad["ad_id"], d["scope_id"])].append(item)
            delivery_items.append(item)

        # Ad inventory and spend limits relevant to the current request.
        limits = self._as_dicts("SELECT * FROM ad_limits.ad_limits WHERE scope_id IN ({}) AND effective_on<=? AND reported_on<=? ORDER BY scope_id,ad_id,effective_on,reported_on,limit_id".format(",".join("?" for _ in scope_ids) or "NULL"), tuple(scope_ids) + (cutoff, cutoff)) if scope_ids else []
        limits_by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for lim in limits:
            limits_by_pair[(lim["ad_id"], lim["scope_id"])].append(lim)
            known_ids.add(lim["limit_id"])

        candidates = []
        candidate_pairs = set(by_pair)
        # Include inventory-only choices so the LLM can propose a bounded test, while marking no outcome evidence.
        for scope in scopes:
            if not scope["eligible"]:
                continue
            for ad in campaign_ads:
                candidate_pairs.add((ad["ad_id"], scope["scope_id"]))
        for ad_id, scope_id in sorted(candidate_pairs):
            scope = next((s for s in scopes if s["scope_id"] == scope_id), None)
            if not scope:
                continue
            rows = by_pair.get((ad_id, scope_id), [])
            confirmed_outcomes = [r for r in rows if r["outcome_status"] == "confirmed"]
            spend = round(sum(number(r["spend_usd"]) for r in rows), 4)
            count = sum(int(r["outcome_report"]["count"]) for r in confirmed_outcomes if r.get("outcome_report"))
            outcome_status = "confirmed" if rows and len(confirmed_outcomes) == len(rows) else ("partial_window" if confirmed_outcomes else ("pending" if any(r["outcome_status"] == "pending" for r in rows) else "unavailable"))
            secondary_rows = [r for r in rows if r["secondary_status"] == "confirmed"]
            num = sum(int(r["secondary_report"]["numerator"]) for r in secondary_rows)
            den = sum(int(r["secondary_report"]["denominator"]) for r in secondary_rows)
            secondary_pct = (100.0 * num / den) if den else None
            secondary_status = "confirmed" if rows and len(secondary_rows) == len(rows) and den else ("partial_window" if secondary_rows else ("pending" if any(r["secondary_status"] == "pending" for r in rows) else "unavailable"))
            pair_limits = limits_by_pair.get((ad_id, scope_id), [])
            latest_limit = pair_limits[-1] if pair_limits else None
            cap = scope.get("max_spend_usd")
            if latest_limit and latest_limit.get("max_spend_usd") is not None:
                cap = min(number(cap, float("inf")), number(latest_limit["max_spend_usd"])) if cap is not None else latest_limit["max_spend_usd"]
            confirmed_spend = round(sum(number(r["spend_usd"]) for r in confirmed_outcomes), 4)
            cpo = (confirmed_spend / count) if count else None
            remaining_capacity = latest_limit.get("remaining_capacity") if latest_limit else None
            capacity_cap = (number(remaining_capacity) * cpo) if remaining_capacity is not None and cpo is not None else None
            if capacity_cap is not None:
                cap = min(number(cap, float("inf")), capacity_cap) if cap is not None else capacity_cap
            candidates.append({
                "ad_id": ad_id, "scope_id": scope_id,
                "scope": {k: scope.get(k) for k in ["country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band", "eligible", "max_spend_usd"]},
                "ad_source": "campaign", "ad_copy": ads_by_id.get(ad_id, {}).get("ad_copy"),
                "cta": ads_by_id.get(ad_id, {}).get("cta"), "media_path": ads_by_id.get(ad_id, {}).get("media_path"),
                "historical_spend_usd": spend, "confirmed_spend_usd": confirmed_spend, "qualifying_outcomes": count,
                "cost_per_outcome_usd": round(cpo, 4) if cpo is not None else None, "primary_status": outcome_status,
                "secondary": {"name": request["secondary_metric"], "value_pct": round(secondary_pct, 4) if secondary_pct is not None else None,
                              "numerator": num if secondary_pct is not None else None, "denominator": den if secondary_pct is not None else None,
                              "status": secondary_status, "operator": request["secondary_operator"], "limit_pct": number(request["secondary_limit_pct"])},
                "scope_spend_cap_usd": scope.get("max_spend_usd"),
                "ad_spend_cap_usd": latest_limit.get("max_spend_usd") if latest_limit else None,
                "remaining_capacity": latest_limit.get("remaining_capacity") if latest_limit else None,
                "capacity_cap_estimate_usd": round(capacity_cap, 2) if capacity_cap is not None else None,
                "active_limit_id": latest_limit.get("limit_id") if latest_limit else None,
                "limit_reason": latest_limit.get("reason") if latest_limit else None,
                "delivery_ids": [r["delivery_id"] for r in rows],
            })

        # Completed A/B records are assembled at the test level and only if the test was published by cutoff.
        delivery_ids = {d["delivery_id"] for d in delivery_items}
        tests = []
        if delivery_ids:
            marks = ",".join("?" for _ in delivery_ids)
            comps = self._as_dicts(f"SELECT DISTINCT comparison_id FROM ab_tests.ab_tests WHERE reported_on<=? AND delivery_id IN ({marks}) ORDER BY comparison_id", (cutoff, *sorted(delivery_ids)))
            for c in comps:
                arms = self._as_dicts("SELECT * FROM ab_tests.ab_tests WHERE comparison_id=? AND reported_on<=? ORDER BY arm_id,delivery_id", (c["comparison_id"], cutoff))
                arm_rows = []
                for a in arms:
                    d = next((x for x in delivery_items if x["delivery_id"] == a["delivery_id"]), None)
                    if d:
                        arm_rows.append({"arm_id": a["arm_id"], "delivery_id": a["delivery_id"], "assignment_method": a["assignment_method"], "changed_element": a["changed_element"], "held_fixed": a["held_fixed"], "delivery": d})
                    known_ids.add(a["delivery_id"])
                tests.append({"comparison_id": c["comparison_id"], "arms": arm_rows})
                known_ids.add(c["comparison_id"])

        video_segments = []
        if delivery_ids:
            marks = ",".join("?" for _ in delivery_ids)
            video_segments = self._as_dicts(f"SELECT * FROM video_segment_metrics.video_segment_metrics WHERE reported_on<=? AND delivery_id IN ({marks}) ORDER BY delivery_id,segment_start_ms", (cutoff, *sorted(delivery_ids)))
            known_ids.update(v["segment_report_id"] for v in video_segments)

        assets = []
        if include_media:
            for ad in campaign_ads:
                m = self._media_info(ad.get("media_path", ""))
                if m:
                    assets.append({"ad_id": ad["ad_id"], **{k: v for k, v in m.items() if k != "inline_data"}})
        evidence = {
            "request": request,
            "brief": self.briefs.get(campaign_id, "Brief not found."),
            "campaign_name": self.brief_names.get(campaign_id),
            "eligible_scopes": scopes,
            "ads": [{k: a.get(k) for k in ["ad_id", "campaign_id", "ad_copy", "cta", "media_path", "ad_source", "brand"]} for a in campaign_ads],
            "candidates": candidates,
            "deliveries": delivery_items,
            "completed_comparisons": tests,
            "video_segments": video_segments,
            "local_media_assets": assets,
        }
        return evidence, known_ids


_PROMPT_TEXT = (Path(__file__).resolve().parent / "prompts" / "campaign_agent.md").read_text(encoding="utf-8")
SYSTEM_PROMPT, OUTPUT_GUIDE = _PROMPT_TEXT.split("\n\n## Output details\n\n", 1)


class GeminiClient:
    def __init__(self, model: str | None = None):
        self.api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.model = model or os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
        self.input_tokens = 0
        self.output_tokens = 0
        self.calls = 0
        self.last_call = 0.0
        self._rate_lock = threading.Lock()
        self._stats_lock = threading.Lock()

    def generate(self, evidence: dict, media_parts: list[dict] | None = None) -> tuple[dict | None, dict]:
        if not self.api_key:
            return None, {"status": "no_api_key"}
        parts = [{"text": SYSTEM_PROMPT + "\n\nOUTPUT DETAILS:\n" + OUTPUT_GUIDE + "\n\nEVIDENCE JSON:\n" + compact(evidence)}]
        parts.extend(media_parts or [])
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": {"temperature": 0.15, "responseMimeType": "application/json"}}
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        for attempt in range(5):
            # Reserve request start times globally so concurrent workers stay under
            # the configured API rate even when individual responses are slow.
            with self._rate_lock:
                wait = max(0.0, 7.1 - (time.time() - self.last_call))
                if wait:
                    time.sleep(wait)
                self.last_call = time.time()
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=120) as response:
                    raw = response.read().decode("utf-8")
                result = json.loads(raw)
                usage = result.get("usageMetadata", {})
                with self._stats_lock:
                    self.input_tokens += int(usage.get("promptTokenCount", 0))
                    self.output_tokens += int(usage.get("candidatesTokenCount", 0))
                    self.calls += 1
                text = "".join(p.get("text", "") for p in result.get("candidates", [{}])[0].get("content", {}).get("parts", []))
                plan = json.loads(text)
                return plan, {"status": "ok", "model": self.model, "usage": usage, "response": plan}
            except urllib.error.HTTPError as exc:
                body_text = exc.read().decode("utf-8", "replace")[:1500].replace(self.api_key, "[REDACTED]")
                if exc.code == 429 or exc.code >= 500:
                    time.sleep(min(2 ** attempt * 3, 30))
                    continue
                return None, {"status": "http_error", "code": exc.code, "error": body_text}
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as exc:
                if attempt < 4:
                    time.sleep(min(2 ** attempt * 2, 20))
                    continue
                return None, {"status": "error", "error": str(exc).replace(self.api_key, "[REDACTED]")}
        return None, {"status": "retries_exhausted"}


class CampaignAgent:
    def __init__(self, store: EvidenceStore, gemini: GeminiClient, trace_dir: Path, cache_dir: Path):
        self.store, self.gemini, self.trace_dir, self.cache_dir = store, gemini, trace_dir, cache_dir
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.api_failed = 0

    def _fallback(self, evidence: dict) -> dict:
        """Data-derived backup for service outages; normal scored runs use Gemini."""
        request = evidence["request"]
        candidates = evidence["candidates"]
        op = request["secondary_operator"]
        limit = number(request["secondary_limit_pct"])
        safe = []
        for c in candidates:
            sec = c["secondary"]
            val = sec["value_pct"]
            meets = val is not None and ((val <= limit) if op in ("<=", "<") else (val >= limit))
            if c["primary_status"] == "confirmed" and sec["status"] == "confirmed" and meets and c["qualifying_outcomes"] > 0:
                safe.append(c)
        objective = request["objective"]
        if objective == "net_value":
            safe.sort(key=lambda c: ((c["qualifying_outcomes"] / c["historical_spend_usd"]) if c["historical_spend_usd"] else 0, c["qualifying_outcomes"]), reverse=True)
        elif objective == "max_confirmed_outcomes":
            safe.sort(key=lambda c: (c["qualifying_outcomes"], -(c["cost_per_outcome_usd"] or float("inf"))), reverse=True)
        else:
            safe.sort(key=lambda c: (c["cost_per_outcome_usd"] or float("inf"), -c["qualifying_outcomes"]))
        budget = number(request["budget_usd"])
        allocations = []
        scope_left = {s["scope_id"]: number(s.get("max_spend_usd"), budget) for s in evidence["eligible_scopes"] if s["eligible"]}
        for c in safe:
            remaining = budget - sum(a["allocation_usd"] for a in allocations)
            caps = [remaining, scope_left.get(c["scope_id"], 0)]
            caps.extend(number(c[k]) for k in ("ad_spend_cap_usd", "capacity_cap_estimate_usd") if c.get(k) is not None)
            cap = min(caps)
            # This fallback only uses a conservative tenth of past spend when no explicit cap is available.
            if c.get("ad_spend_cap_usd") is None and c.get("scope_spend_cap_usd") is None:
                cap = min(cap, max(0, c["historical_spend_usd"] * 0.1))
            amount = round(max(0, cap), 2)
            if amount:
                allocations.append({"ad_variant_id": c["ad_id"], "scope_id": c["scope_id"], "allocation_usd": amount})
                scope_left[c["scope_id"]] -= amount
        return {"allocations": allocations, "decision_metrics": [], "creative_recommendations": [], "comparisons": [], "evidence_refs": [], "rationale": "Conservative data-derived fallback used because the configured language model was unavailable; only placements with confirmed outcomes and a measured passing secondary metric were considered."}

    def _media_parts(self, evidence: dict) -> list[dict]:
        if not self.gemini.api_key:
            return []
        question = evidence["request"].get("question", "").lower()
        if not any(k in question for k in ["creative", "edit", "image", "video", "opening", "framing", "shot", "visual", "clip", "copy", "what exactly should we keep"]):
            return []
        parts = []
        # Inspect assets for the strongest eligible, evidence-bearing candidates first.
        ad_map = {a["ad_id"]: a for a in evidence["ads"]}
        candidates = sorted(
            evidence["candidates"],
            key=lambda c: (c["primary_status"] == "confirmed" and c["secondary"]["status"] == "confirmed",
                           -(c["cost_per_outcome_usd"] if c["cost_per_outcome_usd"] is not None else float("inf")), c["qualifying_outcomes"]),
            reverse=True,
        )
        chosen = []
        for c in candidates:
            ad = ad_map.get(c["ad_id"])
            if ad and ad.get("media_path") and ad["ad_id"] not in [x["ad_id"] for x in chosen]:
                chosen.append(ad)
            if len(chosen) >= 2:
                break
        if len(chosen) < 2:
            chosen.extend(a for a in evidence["ads"] if a.get("media_path") and a["ad_id"] not in [x["ad_id"] for x in chosen])
        for ad in chosen[:2]:
            info = self.store._media_info(ad.get("media_path") or "")
            if info and info.get("inline_data"):
                parts.append({"text": f"Local asset for {ad['ad_id']} ({info['path']}); inspect only for relevant visible/audio-visual creative details."})
                parts.append({"inlineData": {"mimeType": info["mime_type"], "data": info["inline_data"]}})
        return parts

    def _validate(self, plan: dict, evidence: dict, known_ids: set[str]) -> dict:
        request = evidence["request"]
        budget = round(number(request["budget_usd"]), 2)
        candidates = {(c["ad_id"], c["scope_id"]): c for c in evidence["candidates"]}
        eligible = {s["scope_id"] for s in evidence["eligible_scopes"] if s.get("eligible") == 1}
        scope_left = {s["scope_id"]: number(s.get("max_spend_usd"), budget) for s in evidence["eligible_scopes"] if s.get("eligible") == 1}
        ad_left = {}
        for pair, c in candidates.items():
            caps = [number(c[k]) for k in ("ad_spend_cap_usd", "capacity_cap_estimate_usd") if c.get(k) is not None]
            if caps:
                ad_left[pair] = min(caps)
        economics_rows = plan.get("economics", []) if isinstance(plan.get("economics", []), list) else []
        economics = {e.get("ad_variant_id"): number(e.get("unit_contribution_usd"), None) for e in economics_rows if isinstance(e, dict) and e.get("ad_variant_id")}
        cleaned = []
        for alloc in plan.get("allocations", []) if isinstance(plan.get("allocations"), list) else []:
            ad_id = str(alloc.get("ad_variant_id", ""))
            scope_id = str(alloc.get("scope_id") or (alloc.get("scope") or {}).get("scope_id", ""))
            pair = (ad_id, scope_id)
            if pair not in candidates or scope_id not in eligible:
                continue
            c = candidates[pair]
            sec = c["secondary"]
            value = sec["value_pct"]
            passes = value is not None and ((value <= number(sec["limit_pct"])) if sec["operator"] in ("<=", "<") else (value >= number(sec["limit_pct"])))
            has_unit_value = request.get("outcome_value_usd") not in (None, "") or ad_id in economics
            if c["primary_status"] != "confirmed" or sec["status"] != "confirmed" or not passes or (request["objective"] == "net_value" and not has_unit_value):
                continue
            amount = max(0.0, round(number(alloc.get("allocation_usd")), 2))
            remaining_budget = budget - sum(x["allocation_usd"] for x in cleaned)
            amount = min(amount, remaining_budget, scope_left.get(scope_id, 0), ad_left.get(pair, amount))
            amount = round(max(amount, 0), 2)
            if amount <= 0:
                continue
            cleaned.append({"ad_variant_id": ad_id, "scope_id": scope_id, "allocation_usd": amount})
            scope_left[scope_id] = round(scope_left.get(scope_id, 0) - amount, 2)
            if pair in ad_left: ad_left[pair] = round(ad_left[pair] - amount, 2)
        plan["allocations"] = cleaned
        existing_metrics = plan.get("decision_metrics", []) if isinstance(plan.get("decision_metrics", []), list) else []
        metric_keys = {(m.get("ad_variant_id"), m.get("scope_id") or (m.get("scope") or {}).get("scope_id")) for m in existing_metrics if isinstance(m, dict)}
        metric_keys.update((a["ad_variant_id"], a["scope_id"]) for a in cleaned)
        metrics = []
        for ad_id, scope_id in sorted(metric_keys):
            c = candidates.get((ad_id, scope_id))
            if not c:
                continue
            primary_status = c["primary_status"]
            primary_name = request["objective"]
            primary_value = None
            primary_unit = "count"
            if request["objective"] == "cost_per_outcome":
                primary_value, primary_unit = c["cost_per_outcome_usd"], "USD per qualifying outcome"
            elif request["objective"] == "max_confirmed_outcomes":
                primary_value = c["qualifying_outcomes"] if primary_status in ("confirmed", "partial_window") else None
            else:
                unit_value = economics.get(ad_id)
                if unit_value is None and request.get("outcome_value_usd") not in (None, ""):
                    unit_value = number(request.get("outcome_value_usd")) - number(request.get("incentive_cost_usd"))
                if unit_value is not None and primary_status in ("confirmed", "partial_window"):
                    primary_value = round(c["qualifying_outcomes"] * unit_value - c["confirmed_spend_usd"], 2)
                primary_name, primary_unit = "net_value", "USD"
            sec = c["secondary"]
            sec_value = sec["value_pct"]
            op = request["secondary_operator"]
            lim = number(request["secondary_limit_pct"])
            meets = None if sec_value is None else (sec_value <= lim if op in ("<=", "<") else sec_value >= lim)
            metrics.append({
                "ad_variant_id": ad_id, "scope": {"scope_id": scope_id},
                "spend_usd": c["confirmed_spend_usd"], "qualifying_outcomes": c["qualifying_outcomes"],
                "unit_contribution_usd": economics.get(ad_id) if primary_name == "net_value" else None,
                "primary": {"name": primary_name, "value": primary_value, "unit": primary_unit, "status": primary_status if primary_value is not None else "unavailable"},
                "secondary": {"name": request["secondary_metric"], "value": sec_value, "unit": "percent", "status": sec["status"], "operator": op, "limit": lim, "meets_limit": meets},
            })
        plan["decision_metrics"] = metrics
        refs = plan.get("evidence_refs", []) if isinstance(plan.get("evidence_refs", []), list) else []
        plan["evidence_refs"] = [e for e in refs if isinstance(e, dict) and e.get("source_id") in known_ids]
        cited_ids = {e.get("source_id") for e in plan["evidence_refs"]}
        for allocation in cleaned:
            ad_id, scope_id = allocation["ad_variant_id"], allocation["scope_id"]
            if any((row.get("ad_id"), row.get("scope_id")) == (ad_id, scope_id) and row.get("outcome_report") for row in evidence.get("deliveries", [])):
                for record in evidence.get("deliveries", []):
                    if (record.get("ad_id"), record.get("scope_id")) != (ad_id, scope_id):
                        continue
                    outcome = record.get("outcome_report") or {}
                    secondary = record.get("secondary_report") or {}
                    if outcome.get("report_id") and outcome["report_id"] not in cited_ids:
                        detail = (f"{ad_id} in {scope_id}: qualifying-outcome report remains pending as of {request['as_of']}; expected {outcome.get('settles_on')}." if record.get("outcome_status") == "pending" else f"{ad_id} in {scope_id}: {outcome.get('count')} qualifying outcomes reported by {request['as_of']}.")
                        plan["evidence_refs"].append({"source_id": outcome["report_id"], "detail": detail})
                        cited_ids.add(outcome["report_id"])
                    if secondary.get("report_id") and secondary["report_id"] not in cited_ids:
                        detail = (f"{ad_id} in {scope_id}: secondary report remains pending as of {request['as_of']}; expected {secondary.get('settles_on')}." if record.get("secondary_status") == "pending" else f"{ad_id} in {scope_id}: secondary metric counts {secondary.get('numerator')} of {secondary.get('denominator')} by {request['as_of']}.")
                        plan["evidence_refs"].append({"source_id": secondary["report_id"], "detail": detail})
                        cited_ids.add(secondary["report_id"])
            candidate = candidates.get((ad_id, scope_id), {})
            limit_id = candidate.get("active_limit_id")
            if limit_id and limit_id not in cited_ids:
                plan["evidence_refs"].append({"source_id": limit_id, "detail": candidate.get("limit_reason") or "Current placement spending limit."})
                cited_ids.add(limit_id)
        if not isinstance(plan.get("creative_recommendations"), list):
            plan["creative_recommendations"] = []
        if not isinstance(plan.get("comparisons"), list):
            plan["comparisons"] = []
        plan.setdefault("rationale", "No eligible, evidence-supported placement passed the client constraints at the reporting cutoff.")
        return plan

    def run_case(self, request: dict, use_api: bool = True) -> tuple[dict, dict]:
        creative_question = any(k in request.get("question", "").lower() for k in ["creative", "edit", "image", "video", "opening", "framing", "shot", "visual", "clip", "copy"])
        evidence, known_ids = self.store.build_case(request, include_media=creative_question)
        cache_path = self.cache_dir / f"{request['case_id']}.json"
        cached = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else None
        cached_status = (cached or {}).get("api_log", {}).get("status")
        cache_usable = cached is not None and (cached_status == "ok" or not (use_api and self.gemini.api_key))
        if cache_usable:
            plan = cached.get("plan")
            api_log = cached.get("api_log", {"status": "cached"})
            media_assets_sent = cached.get("media_assets_sent", [])
        else:
            media_parts = self._media_parts(evidence) if use_api else []
            media_assets_sent = [p["text"] for p in media_parts if isinstance(p, dict) and p.get("text", "").startswith("Local asset for ")]
            plan, api_log = self.gemini.generate(evidence, media_parts) if use_api else (None, {"status": "api_disabled"})
            if plan is None:
                self.api_failed += 1
                plan = self._fallback(evidence)
            plan = self._validate(plan, evidence, known_ids)
            cache_path.write_text(json.dumps({"plan": plan, "api_log": api_log, "media_assets_sent": media_assets_sent}, ensure_ascii=False), encoding="utf-8")
        trace = {"case_id": request["case_id"], "retrieved_evidence": evidence, "valid_evidence_ids": sorted(known_ids), "media_assets_sent": media_assets_sent, "model_result": api_log, "final_plan": plan}
        (self.trace_dir / f"{request['case_id']}.jsonl").write_text(compact(trace) + "\n", encoding="utf-8")
        row = {
            "case_id": request["case_id"],
            "allocations_json": compact([{"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]}, "allocation_usd": round(number(a["allocation_usd"]), 2)} for a in plan["allocations"]]),
            "unallocated_budget_usd": f"{max(0, round(number(request['budget_usd']) - sum(number(a['allocation_usd']) for a in plan['allocations']), 2)):.2f}",
            "decision_metrics_json": compact(plan.get("decision_metrics", [])),
            "creative_recommendations_json": compact(plan.get("creative_recommendations", [])),
            "comparisons_json": compact(plan.get("comparisons", [])),
            "evidence_refs_json": compact(plan.get("evidence_refs", [])),
            "rationale": str(plan.get("rationale", "")),
        }
        return row, trace


def write_output(rows: list[dict], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

