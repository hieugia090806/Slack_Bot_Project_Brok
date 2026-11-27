# Development log

## 2026-11-27 - Incremental sync and permission hardening

- Implemented tri-state space and page permission handling, cache-first reads, request contexts, bounded page cache, and fake-service injection hooks.
- Added Confluence REST client, page restriction lookups, incremental per-space sync, status handling, safe pruning, sync audit rows, and Slack sync command parsing/authorization/cooldown.
- Restored Gemini fallback behavior, embedding normalization/retries, hybrid RPC fallback, diagnostic script, and offline tests.
- Verified in the workspace `.venv`: all `src/`, `scripts/`, `tests/`, and `test_bot.py` files compile; every application/diagnostic/test module imports; all 8 offline tests pass.
- Not verified: live Supabase schema/RPC, Atlassian endpoint behavior for this tenant, token permissions, Slack scopes, Render configuration, and production sync behavior. No live diagnostic was run.
- Known risks: Confluence email lookup can be blocked by Atlassian privacy settings; checking another user may require Confluence Administrator rights; space homepage permission is a probe approximation; REST v1 restriction visibility can be limited by token scopes.
- Manual confirmations: validate Jira user-search access (`Browse users and groups`) and email visibility, Confluence permission-check rights, restriction endpoint scope, Slack `users:read.email`, and the live Supabase schema/index definitions. `CONFLUENCE_ACCOUNT_ID_OVERRIDES` is only a test aid if privacy rules prevent lookup; do not treat it as production identity resolution.

## 2026-11-27 - Confluence-only resolution and sync diagnostics

- Replaced mandatory Jira identity lookup with an ordered override, optional Confluence group, optional organization, and default-off Jira strategy chain. Added bounded process-local outcome caching and an explicit short-lived static test fallback that cannot override a clean live denial.
- Space candidates now include configured Confluence keys as well as indexed sources. Static fallback page filtering retains only chunks with an explicit `has_restrictions=false` value.
- Added ancestor-aware effective restriction reads, sync-local restriction memoization, unchanged-page refresh, restriction counters, and safe unknown handling.
- Corrected superseded/restored page decisions and restored chunk re-embedding; added sync skip states, dry-run path, embedding pacing/error type, query and database helper scripts, diagnostic bootstrap, config settings, and offline tests.
- Phase 1 checks and Phase 2 live diagnostics are pending for this pass. No SQL, `.env`, deployments, or git history operations were used.
- Organization admin API strategy is UNVERIFIED and remains isolated behind both `ATLASSIAN_ORG_ID` and `ATLASSIAN_ADMIN_API_KEY`.
