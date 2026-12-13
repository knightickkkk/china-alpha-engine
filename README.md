# China Alpha Engine

A Windows runner for CHN equity research on WorldQuant BRAIN. Simulations and checks only. Submission stays manual. This is an independent Claude implementation of the [QIP](https://github.com/Gunin-Midha/QIP/tree/c1b6df740c186f343988c281991cf89e3d71355a/alpha_research) research loop, using scheduling, recovery, login and phone relay code adapted from [ASI Alpha Engine](https://github.com/knightickkkk/asi-alpha-engine/tree/9f885c6c1cd61029a7ee72573e6ff9cd3c762ae8).

## Windows quick start

Use Python 3.11 or newer. Keep the existing Downloads folder, alpha_v5_config.json, Windows keyring and ntfy subscription. Stop the previous runner with Ctrl+C and wait for shutdown before using the shared account or phone relay. Leave Tailscale running on both devices. In PowerShell run

```powershell
Set-Location "$HOME\Downloads"
Invoke-WebRequest "https://github.com/knightickkkk/china-alpha-engine/archive/refs/heads/main.zip" -OutFile china-alpha-engine.zip
Expand-Archive .\china-alpha-engine.zip -DestinationPath . -Force
Set-Location .\china-alpha-engine-main
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1
.\start.cmd models
.\start.cmd phone
.\start.cmd run
```

Setup installs dependencies into a local virtual environment and runs offline tests. Stop if setup fails. The models check lists available Claude models without generating text. Enter a direct Anthropic Console API key in the hidden prompt, or use ANTHROPIC_API_KEY in the process environment. This does not use Claude Pro subscription credentials. On Windows, models and run verify a newly entered key and save it in Windows Credential Manager for the current user. Subsequent launches load it automatically. ANTHROPIC_API_KEY overrides the stored key and is never copied automatically. Use `.\start.cmd set-key` to replace the saved key or `.\start.cmd forget-key` to remove it. Neither command changes environment variables. At the run prompt, Enter with no key runs reserve only. The phone check sends a test alert. In free mode tap it within 90 seconds.

For subsequent launches use only

```powershell
Set-Location "$HOME\Downloads\china-alpha-engine-main"
.\start.cmd run
```

Use `.\start.cmd catalog` to refresh metadata without simulations. Use `.\start.cmd run --no-web` to disable Anthropic web search. Set `--home D:\myfolder` to change the configuration and results parent. No ASI results are imported. Stop with Ctrl+C. In-flight HTTP requests and polling may take time to finish. Use a single runner per account.

## What runs

- BRAIN supplies CHN scopes and operators at startup. Per-dataset downloads collect field types and descriptions. Complete scope caches last 24 hours. Incomplete downloads are logged and retried on the next launch. The runner needs at least one usable scope.
- The reserve uses level, change, dispersion and relative-history variants on matrix or vector data. Claude can additionally see sampled group and event fields. Some syntax, field combinations and argument types can only be validated by BRAIN. Samplers alternate between underexplored datasets and weighted draws. Full coverage is a goal, not a guarantee.
- Weight = dataset multiplier times region-delay multiplier. Missing metadata defaults to 1. Optional numeric overrides in Downloads/results_china/multipliers.json look like `{"CHN-D0":1.0,"CHN-D1":1.0,"model175":1.0}`. Replace example values with current platform values.
- The scheduler targets eight concurrent simulations. Claude candidates get the next available launch. The reserve fills idle capacity even during model outages. Rate limits can reduce concurrency. Confirmed simulation locations survive restarts. Unconfirmed launches are held for manual reconciliation, never automatically reposted. They reserve capacity for 30 minutes.
- Opus researches public sources and reviews strategy hourly. Sonnet proposes and critiques batches, reviews up to eight results at once, and chooses KEEP, DISCARD or REPAIR. If only one family is available it serves both roles. Override discovered IDs with CHN_OPUS and CHN_SONNET. Model and search calls are billable and continuous with no spending cap. A successful models check does not verify credits or web search access.
- With Claude enabled, selected field metadata, expressions, descriptions, BRAIN results, checks, yearly data and PnL summaries go to Anthropic. Public web research runs separately with a generic prompt. Check your data permissions before use. Credentials, raw daily series and local files are not part of prompts.
- Only REGULAR payloads are generated. A saved failure blocks readiness. Otherwise the runner requests /check and requires core passes including self correlation, production correlation and regular submission. Any additional failed, missing or pending checks block READY. Informational warnings can remain. Results with unresolved tests are checked again after three minutes. READY is a local filter, not an assurance of platform acceptance. Verify on BRAIN before submitting.
- Competition analysis follows the December 7, 2026 through January 3, 2027 window in QIP's draft. At startup it looks for active regular CHN submissions in that window. For a precise comparison set, put one qualifying alpha ID per line in results_china/competition_ids.txt and restart. Where daily PnL overlaps for 60 observations or more, Claude receives maximum absolute correlation and equal-risk gross Sharpe estimates before and after addition. This does not reproduce the official after-cost ranking or verify competition eligibility.

## Output and troubleshooting

Downloads/results_china contains china_research.db, field and operator snapshots, daily series when available, director.txt when research succeeds, and alpha_results_china.xlsx. The workbook separates READY, PENDING, REPAIR, DISCARDED and Unconfirmed. It includes settings, formulas, draft descriptions, metrics, tests and decisions. Close Excel for replacement during exports. The database remains authoritative. Keep this folder private.

If an Anthropic HTTP error appears, check key permissions, credits and model IDs. The reserve continues independently. During a BRAIN login challenge, use the original Tailscale link workflow. Free ntfy alerts omit alpha details. When checks stay pending, inspect the Tests column before relying on any candidate. No descriptions or submissions are written back to the platform.

## Verification

Run `python -m unittest` with dependencies installed. The tests use a fake service, including a threaded eight-slot scheduling test. They do not use account credentials or send notifications. Live coverage, throughput, costs, account access and alpha quality depend on your environment.

## China review and eligibility update

Stop the runner before upgrading. Replace the source files together and restart with the same Downloads folder. No new dependencies or database reset are needed.

- Review batches share a universe and delay. One and two failed tests get priority. A second malformed response postpones the batch, letting other results move ahead. Missing reviews and invalid or duplicate repairs also stay eligible after a 5 to 60 minute cooldown.
- A REPAIR decision and a new linked child are committed in one SQLite transaction. Older repairs with no remaining viable child reopen automatically. Explicit DISCARD and KEEP decisions remain intact.
- Claude receives up to eight same-scope examples from the entire reviewed history, ranked by shared fields, datasets and failed tests. This is automatic local retrieval using research.search_memory. No external memory service is required.
- Expressions use required positional inputs and named optional settings. Operators without a readable signature or a supported fallback are skipped. Arity validation cannot guarantee type compatibility or BRAIN acceptance.
- READY additionally requires returns, robust universe Sharpe and returns, data diversity, D0 submission for delay zero, and a passing two-year or ladder Sharpe check. These requirements reflect the observed CHN workbook. If BRAIN changes the check names, incomplete evidence leaves the result pending. Startup rechecks previously READY records missing required evidence before sending alerts.

## Specialist research cycle

The same eight BRAIN slots serve a rotating queue of Claude research batches. Calls run sequentially in the research worker so reviews cannot race. The reserve continues during calls. With both model families available, the cycle is

1. Opus reviews production-correlation misses.
2. Opus reviews robust-universe Sharpe and return misses.
3. Sonnet explores independent hypotheses with no parent. Expressions matching a previous structure after whitespace and numerical parameter changes are filtered out.
4. Sonnet handles general feedback.

Each specialist reviews up to three same-scope parents with one or two failures. Previously reviewed REPAIR candidates qualify, including those generated before this update. Explicit discards are preserved. A specialist with no eligible work yields to general review. Without Opus, general review picks up those candidates. Unused review turns may go to discovery. One turn in four is reserved for discovery, not a fixed share of completed simulations. More frequent Opus calls may increase API charges.

The engine computes mutation outcomes from linked local records for the current delay and universe. It compares normalized gaps on the specialist's failed checks and penalizes extra failures. General research uses changes in failure count. Missing parent failure results and pending children receive no credit. The empirical score is (improvements minus regressions) divided by (comparable trials plus six). Scores guide prompts and candidate ordering. When six specialist proposals compete for four trials, selection covers each represented parent and leaves room for a less tested mutation. These are observational comparisons. A better score does not imply eligibility or future returns.

Excel appends Agent, Mutation and Prior score. Older rows keep their original lane labels. Use the entire updated project including strategy.py. Existing database, keyring, Tailscale setup and manual submission workflow remain in place.

## Session renewal

When BRAIN requires identity verification, the runner sends one notification and waits up to ten minutes for BRAIN to confirm verification. The separate advance warning is disabled. Tapping the link alone does not complete the check. Successful renewal resumes work. An unanswered or failed verification stops all workers, including Claude and the reserve, without starting another challenge. Existing requests can take time to exit. The SQLite database preserves progress and the runner attempts a final workbook export. Restart manually with `.\start.cmd run`. Notifications for submission-ready candidates are independent.
