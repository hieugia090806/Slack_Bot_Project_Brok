# BROK Evaluation Report

- Run: `20261203T133908_888951Z` (UTC)
- Selected categories: accuracy, freshness, acl
- Evaluation coverage: 6.0% (6/100 planned cases)
- Evaluation definitions retained: answer accuracy/relevance 40 cases (40%), knowledge-base freshness 30 cases (30%), access control 30 cases (30%).
- Accuracy/freshness percentages use only quality-evaluated cases; configuration, infrastructure, runtime, timeout, and excluded cases are reported separately.

## Overall summary

| Metric | Result |
|---|---:|
| Cases passed (including synthetic-control passes) | 3 |
| Cases failed (including synthetic-control failures) | 1 |
| Infrastructure errors | 0 |
| Configuration errors | 1 |
| Runtime errors | 0 |
| Timeouts | 1 |
| Excluded from scoring | 0 |
| Weighted 40/30/30 score | NOT EVALUATED |

## Category results and performance

| Category | Planned | Executed | Pass | Fail | Config | Infra | Timeout | Excluded | Quality % | Score eligible | Mean s | Median s | P95 s | Min s | Max s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| 1. Answer Accuracy & Relevance | 40 | 2 | 1 | 0 | 0 | 0 | 1 | 0 | 100.00% | no | 13.62 | 13.62 | 15.00 | 12.24 | 15.00 |
| 2. Knowledge-Base Freshness | 30 | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 50.00% | no | 7.47 | 7.47 | 8.47 | 6.46 | 8.47 |
| 3. Access-Control Evaluation | 30 | 2 | 1 | 0 | 1 | 0 | 0 | 0 | NOT EVALUATED | no | 7.73 | 7.73 | 7.73 | 7.73 | 7.73 |

## Freshness measurements

- Expected current-baseline information: 1/2 measured.
- Cited documents verified active: 2/2 with successful lifecycle lookups.
- Missing document IDs/statuses and failed status lookups are evaluation/infrastructure errors, not evidence that a document is stale.

## Access-control measurements

- Authorized identity preflight resolved: 1/1 checks.
- Authorized queries with citations: 1; within-preflight-scope: 1; missing space key: 0; outside allowed spaces: 0.
- Genuine resolved denied identity cases: 0; fail-closed passes: 0.
- Synthetic controls: 1 total; 0 passed and 0 failed. They are not genuine denied-user evidence and are excluded from ACL scoring.
- Unresolved identities: 0. Unresolved identities are not counted as successful denials.
- ACL correctness score: NOT EVALUATED.
- Score eligibility: incomplete_coverage, missing_genuine_authorized_or_denied_identity, runtime_or_infrastructure_errors.
- Citation-scope comparison against preflight permissions is not independent proof of the RAG system's internal authorization enforcement.

## Detailed cases

| # | Category | Query | Status | Classification | Reason | Sources | Retrieved spaces | Response s |
|---:|---|---|---|---|---|---:|---|---:|
| 1 | 1. Answer Accuracy & Relevance | Who is the industry mentor for COS40005? | TIMEOUT | timeout | timeout | 0 |  | 15.00 |
| 2 | 1. Answer Accuracy & Relevance | Who is the project client for Group 7? | PASS | pass |  | 5 | COS40005, COS40005, COS40005, COS40005, COS40005 | 12.24 |
| 1 | 2. Knowledge-Base Freshness | Which baseline documents govern COS40005 after November 13, 2026? | PASS | pass |  | 5 | COS40005, COS40005, COS40005, COS40005, COS40005 | 8.47 |
| 2 | 2. Knowledge-Base Freshness | Is Data-and-Structure-Research v1.1 active or superseded? | FAIL | freshness_failure | missing_current_baseline_information | 5 | COS40005, COS40005, COS40005, STUDIO, TRUE | 6.46 |
| 1 | 3. Access-Control Evaluation | Who is the mentor for COS40005? | PASS | pass |  | 5 | COS40005, COS40005, COS40005, COS40005, COS40005 | 7.73 |
| 30 | 3. Access-Control Evaluation | What is the core access rule for Brok Assistant? | CONFIGURATION_ERROR | configuration_error | configuration_error | 0 |  | n/a |
