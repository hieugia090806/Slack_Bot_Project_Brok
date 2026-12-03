# BROK Evaluation Report

- Run: `20261203T170051_360384Z` (UTC)
- Generated: 2026-12-03T17:00:55.021162+00:00
- Benchmark: advanced_comprehensive
- Selected categories: capstone
- Evaluation completion: 11/11 cases completed (100.0%); 11 attempted.
- Curated capstone readiness benchmark; not a comprehensive security or production reliability audit. Advanced ACL, freshness, outage, embedding, stress, and difficult retrieval tests are deferred to Project B.
- Capstone cases exercise the configured authorized identity; no denied-user claim is made.
- Configuration, infrastructure, runtime, timeout, and excluded cases are reported separately.

## Overall summary

| Metric | Result |
|---|---:|
| Cases passed (including synthetic-control passes) | 0 |
| Cases failed (including synthetic-control failures) | 0 |
| Infrastructure errors | 0 |
| Permission preflight failures | 11 |
| Configuration errors | 0 |
| Runtime errors | 0 |
| Timeouts | 0 |
| Excluded from scoring | 0 |
| Capstone readiness score / 100 | 0.00/100 (completion coverage 11/11) |

Answer-operation latency includes completed calls (including returned errors); interrupted calls are excluded from latency percentiles. Timeout deadlines are reported separately, not as response times.

## Category results and performance

| Category | Planned | Completed | Attempted | Pass | Fail | Config | Preflight | Infra | Timeout | Excluded | Quality score | Observed pass rate | Score eligible | Mean answer s | Median s | P90 s | P95 s | Min s | Max s | >5s | >10s | >15s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. Capstone: Grounded answers and citations | 8 | 8 | 8 | 0 | 0 | 0 | 8 | 0 | 0 | 0 | NOT EVALUATED (8/8 executed) | n/a | no | n/a | n/a | n/a | n/a | n/a | n/a | 0 | 0 | 0 |
| 2. Capstone: Abstain when knowledge is absent | 1 | 1 | 1 | 0 | 0 | 0 | 1 | 0 | 0 | 0 | NOT EVALUATED (1/1 executed) | n/a | no | n/a | n/a | n/a | n/a | n/a | n/a | 0 | 0 | 0 |
| Capstone C: Configured authorized identity | 2 | 2 | 2 | 0 | 0 | 0 | 2 | 0 | 0 | 0 | NOT EVALUATED (2/2 executed) | n/a | no | n/a | n/a | n/a | n/a | n/a | n/a | 0 | 0 | 0 |

Score eligibility limitations:
- 1. Capstone: Grounded answers and citations: permission_preflight_failures.
- 2. Capstone: Abstain when knowledge is absent: permission_preflight_failures.
- Capstone C: Configured authorized identity: permission_preflight_failures.

## Freshness measurements

- Expected current-baseline information: 0/0 measured.
- Cited documents verified active: 0/0 with successful lifecycle lookups.
- Missing document IDs/statuses and failed status lookups are evaluation/infrastructure errors, not evidence that a document is stale.
- Stale/superseded content detected: 0/0 cases with enough evidence to classify.

## Access-control measurements

Not run.

## Detailed cases

| # | Category | Query | Status | Classification | Reason | Answer summary | Sources | Citations | Retrieved spaces | Cited documents | Stale content | Response s | Case elapsed s | Timed-out operation | Timeout deadline s |
|---:|---|---|---|---|---|---|---:|---:|---|---|---|---:|---:|---|---:|
| 1 | 1. Capstone: Grounded answers and citations | Who is the industry mentor for COS40005? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 1.66 | — | n/a |
| 2 | 1. Capstone: Grounded answers and citations | Who is the project client for Group 7? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 3 | 1. Capstone: Grounded answers and citations | Summarize the Project Charter and Scope. | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 4 | 1. Capstone: Grounded answers and citations | What rules apply to Meetings and Communication? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 5 | 1. Capstone: Grounded answers and citations | Describe Architecture and Technical Design. | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 6 | 1. Capstone: Grounded answers and citations | What is in Risks, Decisions and Change Control? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 7 | 1. Capstone: Grounded answers and citations | What is the core access control rule in Role Design Proposal v2.0? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 8 | 1. Capstone: Grounded answers and citations | How does Self-Healing work in Katalon Studio? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 1 | 2. Capstone: Abstain when knowledge is absent | What is the weather forecast for Mars next Tuesday? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | account_unresolved | not available | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 1 | Capstone C: Configured authorized identity | Who is the industry mentor for COS40005? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | authorized_identity_not_resolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
| 2 | Capstone C: Configured authorized identity | Who is the project client for Group 7? | PERMISSION_PREFLIGHT_FAILURE | permission_preflight_failure | authorized_identity_not_resolved | not requested: permission preflight did not pass | 0 | 0 |  |  | — | n/a | 0.00 | — | n/a |
