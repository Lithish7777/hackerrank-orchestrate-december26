# Evidence-Grounded Campaign Agent

This solution reads each marketing request, the campaign brief, eligible case scopes, ad and delivery reports, outcome and secondary-metric reports, current spending limits, completed A/B assignments, and available video-segment reports. It uses Gemini to interpret the request, weigh the retrieved evidence, produce a campaign plan, and explain what would change it. Local image/video assets are read and attached to creative-focused requests when available. Python independently checks budget arithmetic, eligible scopes, and recorded spend caps before writing the CSV.

## Setup

Python 3.10 or newer is sufficient; the runner uses only the standard library. Create a Gemini API key in [Google AI Studio](https://aistudio.google.com/app/apikey), then set `GEMINI_API_KEY` in the environment used to run the script. The default model is `gemini-3.8-flash`; override it with `GEMINI_MODEL` if your account exposes a different model. You can configure the estimated paid rates with `GEMINI_INPUT_USD_PER_MILLION` and `GEMINI_OUTPUT_USD_PER_MILLION`. Set `GEMINI_FREE_TIER=1` when the run is actually covered by free-tier access.

As a local alternative, create an ignored `.env` file in the repository root with `GEMINI_API_KEY=...` and optional settings on separate lines. The runner reads it locally; `.env` is excluded from version control and code packaging. Do not copy the key into source files, traces, or chat.

On Windows PowerShell, enter a key without placing it in command history:

```powershell
$secret = Read-Host "Gemini API key" -AsSecureString
$env:GEMINI_API_KEY = [System.Net.NetworkCredential]::new("", $secret).Password
Remove-Variable secret
```

## Reproduce the scored output

From the repository root:

```powershell
python code/main.py
python code/evaluation/main.py
```

The first command writes `output.csv`, per-case agent traces under `code/traces/`, and the token/cost summary at `code/evaluation/usage_report.md`. It caches model results under `.agent_cache/` so an interrupted run can resume. For a short development run, use `python code/main.py --limit 5`; use `--no-api` only to exercise the conservative evidence-based outage fallback. The scored run should use the API and include all 500 requests.

## Decision and evaluation design

The prompt makes the client's qualifying outcome the primary objective and treats a secondary-metric limit as a hard decision constraint. The agent receives only records available by `as_of`, plus pending settlement information so it can defer a decision. It can use completed assigned-arm evidence or propose a future test with a decision rule. It must leave unsupported spend unallocated. The verifier clips any model allocation to the request budget and the latest eligible scope/ad caps, rejects ineligible or unmeasured failing placements, and removes citations that were not retrieved for that case.

The evaluator emits one verdict for every scored case. It checks CSV coverage and JSON shapes, budget reconciliation, eligible scopes and recorded caps, evidence references against the case trace, and whether the model ran for the plan. Its checks are intentionally mechanical; the per-case trace preserves the retrieved evidence and model result for human review of claims, creative interpretation, and comparison quality.

The runner uses a bounded worker pool (`--workers`, default 12) for slower model responses while spacing request starts to stay under the local rate target. Reuse the local `.agent_cache/` to resume; successful plans are retained, while failed API cases can be retried when the service is available.

Model output can vary. The per-case cache preserves the first result for reproducibility; delete a specific cache file or use a fresh cache directory to regenerate a case. API keys are read only from the environment and are never written into traces or submission files.
