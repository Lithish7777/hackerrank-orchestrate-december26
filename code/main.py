#!/usr/bin/env python3
"""Generate one evidence-grounded plan per marketing request."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from agent import CampaignAgent, EvidenceStore, GeminiClient, write_output


def load_local_env(repo_root: Path) -> None:
    """Load local-only KEY=value settings without ever printing their values."""
    env_file = repo_root / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip().strip("\"'")
        if name and name not in os.environ:
            os.environ[name] = value


def write_usage_report(path: Path, traces: list[dict], model: str) -> None:
    usage = [t.get("model_result", {}).get("usage", {}) for t in traces]
    input_tokens = sum(int(x.get("promptTokenCount", 0)) for x in usage)
    output_tokens = sum(int(x.get("candidatesTokenCount", 0)) for x in usage)
    calls = sum(1 for t in traces if t.get("model_result", {}).get("status") in ("ok", "cached") and t.get("model_result", {}).get("usage"))
    count = len(traces)
    free = os.environ.get("GEMINI_FREE_TIER", "0").strip().lower() in ("1", "true", "yes")
    input_rate = float(os.environ.get("GEMINI_INPUT_USD_PER_MILLION", "0.75"))
    output_rate = float(os.environ.get("GEMINI_OUTPUT_USD_PER_MILLION", "3.75"))
    cost = 0.0 if free else (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"""# Full-run model usage and cost

- Provider: Google Gemini API
- Model: `{model}`
- Requests in output run: {count}
- Successful model calls represented in the run: {calls}
- Input tokens: {input_tokens:,}
- Output tokens: {output_tokens:,}
- Total tokens: {input_tokens + output_tokens:,}
- Average total tokens per request: {(input_tokens + output_tokens) / count if count else 0:.2f}
- Estimated total API cost (USD): {cost:.6f}
- Estimated API cost per request (USD): {cost / count if count else 0:.8f}
- Pricing basis: {'Gemini free tier selected with GEMINI_FREE_TIER=1; billed cost estimated as $0.00.' if free else f'Estimated at ${input_rate}/1M input tokens and ${output_rate}/1M output tokens, configurable with GEMINI_INPUT_USD_PER_MILLION and GEMINI_OUTPUT_USD_PER_MILLION.'}
- Note: Gemini usage metadata is used when available. Cached results are included because they contributed to the generated CSV; fallback cases have no model tokens.
"""
    path.write_text(text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate the campaign recommendation CSV.")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).resolve().parents[1] / "dataset")
    parser.add_argument("--requests", type=Path, default=None, help="Defaults to dataset/marketing_requests.csv")
    parser.add_argument("--output", type=Path, default=None, help="Defaults to repository-root output.csv")
    parser.add_argument("--limit", type=int, default=None, help="Process only the first N requests (for a development run).")
    parser.add_argument("--workers", type=int, default=12, help="Concurrent workers; Gemini request starts remain rate-limited.")
    parser.add_argument("--no-api", action="store_true", help="Use the conservative evidence-based fallback without an LLM call.")
    parser.add_argument("--traces", type=Path, default=None)
    parser.add_argument("--cache", type=Path, default=None)
    args = parser.parse_args()
    repo_root = args.dataset.resolve().parent
    load_local_env(repo_root)
    request_path = args.requests or (args.dataset / "marketing_requests.csv")
    output_path = args.output or (repo_root / "output.csv")
    trace_dir = args.traces or (Path(__file__).resolve().parent / "traces")
    cache_dir = args.cache or (repo_root / ".agent_cache")
    import csv
    with request_path.open(encoding="utf-8-sig", newline="") as f:
        requests = list(csv.DictReader(f))
    # Read the participant examples and blank template as part of input preflight.
    sample_requests_path = args.dataset / "sample_marketing_requests.csv"
    sample_output_path = args.dataset / "sample_output.csv"
    template_path = args.dataset / "output.csv"
    with sample_requests_path.open(encoding="utf-8-sig", newline="") as f:
        sample_requests = list(csv.DictReader(f))
    with sample_output_path.open(encoding="utf-8-sig", newline="") as f:
        sample_plans = list(csv.DictReader(f))
    with template_path.open(encoding="utf-8-sig", newline="") as f:
        template_columns = next(csv.reader(f))
    if template_columns != ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]:
        raise SystemExit("The supplied blank output template does not match the published output contract.")
    sample_ids = {r["case_id"] for r in sample_requests}
    plan_ids = {r["case_id"] for r in sample_plans}
    if sample_ids != plan_ids:
        raise SystemExit("The supplied sample requests and worked plans do not align by case_id.")
    print(f"Loaded {len(sample_requests)} sample requests and {len(sample_plans)} worked plans for format/calibration checks.")
    if args.limit:
        requests = requests[:args.limit]
    gemini = GeminiClient()
    output_rows = [None] * len(requests)
    traces = [None] * len(requests)
    worker_local = threading.local()
    stores = []
    stores_lock = threading.Lock()

    def process_one(request):
        agent = getattr(worker_local, "agent", None)
        if agent is None:
            store = EvidenceStore(args.dataset)
            agent = CampaignAgent(store, gemini, trace_dir, cache_dir)
            worker_local.agent = agent
            with stores_lock:
                stores.append(store)
        return agent.run_case(request, use_api=not args.no_api)

    try:
        total = len(requests)
        if not gemini.api_key and not args.no_api:
            print("GEMINI_API_KEY is not set; using conservative data-derived fallback for this run.", file=sys.stderr)
        first_error_reported = False
        completed = 0
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            future_indexes = {pool.submit(process_one, request): i for i, request in enumerate(requests)}
            for future in as_completed(future_indexes):
                index = future_indexes[future]
                row, trace = future.result()
                output_rows[index] = row
                traces[index] = trace
                completed += 1
                status = trace.get("model_result", {}).get("status")
                if not first_error_reported and index == 0 and gemini.api_key and not args.no_api and status != "ok":
                    detail = trace.get("model_result", {}).get("error") or trace.get("model_result", {}).get("code") or status
                    print(f"First Gemini call did not complete ({status}): {str(detail)[:300]}", file=sys.stderr)
                    first_error_reported = True
                if completed == 1 or completed % 10 == 0 or completed == total:
                    failures = sum(1 for t in traces if t and t.get("model_result", {}).get("status") != "ok")
                    print(f"Processed {completed}/{total}; API failures/fallbacks: {failures}", flush=True)
    finally:
        for store in stores:
            store.close()
    output_rows = [row for row in output_rows if row is not None]
    traces = [trace for trace in traces if trace is not None]
    api_failed = sum(1 for trace in traces if trace.get("model_result", {}).get("status") != "ok")
    write_output(output_rows, output_path)
    write_usage_report(Path(__file__).resolve().parent / "evaluation" / "usage_report.md", traces, gemini.model)
    print(f"Wrote {len(output_rows)} rows to {output_path}")
    print(f"Model calls: {gemini.calls}; fallbacks: {api_failed}; model: {gemini.model}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
