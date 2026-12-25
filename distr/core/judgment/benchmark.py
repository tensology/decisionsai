"""Routing benchmarks: clean parity set + noisy (typo/morphology) set where keyword FTS is weak."""

from __future__ import annotations

# Mirror of skills/evals/router.json assertions + a few eval positives (clean parity check).
CLEAN_BENCHMARK: tuple[dict, ...] = (
    {"prompt": "Write a failing test for the bug before fixing it", "expect_any": ["test-driven-development"], "top_k": 3},
    {"prompt": "Review this pull request before I merge it", "expect_any": ["code-review-and-quality"], "top_k": 3},
    {"prompt": "Summarize what this Google Cloud WAF says about cost optimization",
     "expect_any": ["google-cloud-waf-cost-optimization"], "top_k": 4},
    {"prompt": "Design system tokens and UI polish for the app", "expect_any": ["ui-ux-system"], "top_k": 3},
    {"prompt": "Create calendar events from a sheet", "expect_any": ["recipe-create-events-from-sheet"], "top_k": 3},
    {"prompt": "Send an email with Gmail", "expect_any": ["gws-gmail-send"], "top_k": 3},
    {"prompt": "Query a BigQuery dataset table", "expect_any": ["bigquery-basics"], "top_k": 3},
    {"prompt": "Download a YouTube video transcript with yt-dlp", "expect_any": ["decisions-yt-dlp"], "top_k": 3},
    {"prompt": "Check for drift between the design docs and the code",
     "expect_any": ["decisions-drift-report"], "top_k": 3},
)

# Noisy queries: deletions/duplications/word-order changes in the distinctive tokens.
# Keyword FTS (porter prefix) misses degraded tokens; a char n-gram model trained on the clean
# prompts + skill descriptions still recognises them.
NOISY_BENCHMARK: tuple[dict, ...] = (
    {"prompt": "Send an emal with Gmal", "expect_any": ["gws-gmail-send"], "top_k": 3},
    {"prompt": "Revew this pull requst before I marge it", "expect_any": ["code-review-and-quality"], "top_k": 3},
    {"prompt": "Wrte a faling tst, then make it pss (red gren refactor)", "expect_any": ["test-driven-development"], "top_k": 3},
    {"prompt": "Debg a faling tst and fnd the root cause",
     "expect_any": ["systematic-debugging", "debugging-and-error-recovery"], "top_k": 3},
    {"prompt": "Deploi a contaner to Cluod Run", "expect_any": ["cloud-run-basics"], "top_k": 3},
    {"prompt": "GKE bascs: create a Kubrnetes clster and node pools", "expect_any": ["gke-basics"], "top_k": 3},
    {"prompt": "Create calender events from a shet", "expect_any": ["recipe-create-events-from-sheet"], "top_k": 3},
    {"prompt": "Query a BigQery datashet table", "expect_any": ["bigquery-basics"], "top_k": 3},
    {"prompt": "Downlod a YouTub vidoe transcrip with yt-dlp", "expect_any": ["decisions-yt-dlp"], "top_k": 3},
    {"prompt": "Run UI ideaton before implementing: research real product paterns and output DESIGN.md",
     "expect_any": ["decisions-ui-ideation"], "top_k": 3},
    {"prompt": "Prove completness of the migration with an affected-surface invntory",
     "expect_any": ["completion-protocol"], "top_k": 3},
    {"prompt": "Use the Gemni API with the Python SDK", "expect_any": ["gemini-api"], "top_k": 3},
    {"prompt": "Internat research on competitors: social posts, articles, GitHub and RSS scns",
     "expect_any": ["decisions-agent-reach"], "top_k": 3},
    {"prompt": "Design systm tokens and UI polsh for the app", "expect_any": ["ui-ux-system"], "top_k": 3},
    {"prompt": "Executvie assistant: manage my calender and inbox", "expect_any": ["persona-exec-assistant"], "top_k": 3},
    {"prompt": "Checkng the code graph for callers and blast radius", "expect_any": ["decisions-codegraph"], "top_k": 3},
    {"prompt": "Capturing a design system from URL and producing a design contract",
     "expect_any": ["decisions-design-capture"], "top_k": 3},
    {"prompt": "Turning this ticket into an actionable implementation plan",
     "expect_any": ["recipe-ticket-to-plan"], "top_k": 3},
    {"prompt": "Emailng a client through Gmail", "expect_any": ["gws-gmail-send"], "top_k": 3},
    {"prompt": "Creatng a drift report for stale docs and tickets",
     "expect_any": ["decisions-drift-report"], "top_k": 3},
)

ALL_CLEAN = CLEAN_BENCHMARK
ALL_NOISY = NOISY_BENCHMARK
