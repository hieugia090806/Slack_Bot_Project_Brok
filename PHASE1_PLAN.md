# Phase 1 plan
1. Inspect all requested source, script, test, config, and documentation files without opening `.env` or executing SQL.
2. Implement Confluence-only identity strategies, explicit static fallback, candidate-space union, and fail-closed permission behavior.
3. Correct effective restriction tracking, ingestion lifecycle/dry-run/throttling behavior, and Slack/scheduler details.
4. Add local diagnostic/sync/query/report helpers, config/documentation updates, and offline regression tests.
5. Run compile, imports, and pytest in the project venv. Only after all pass, begin the explicitly authorized Phase 2 live steps in order.
