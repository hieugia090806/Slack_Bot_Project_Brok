# BROK Prototype Functional Evaluation

Questions: 20 | Completed: 20 | Passed: 20 | Failed: 0
Timeouts: 0 | Infrastructure errors: 0 | Configuration errors: 0

| Dimension | Weight | Points | Cases | Status |
|---|---:|---:|---:|---|
| Answer Correctness | 35% | 35.00 / 35 | 10/10 | evaluated |
| Citation Quality | 25% | 25.00 / 25 | 14/14 | evaluated |
| Access Control | 25% | 25.00 / 25 | 6/6 | evaluated |
| Response Speed | 15% | 15.00 / 15 | 20/20 | evaluated |

**Total score:** 100.00/100

## Scoring rules

- Answer correctness: 35 points in proportion to the 10 knowledge answers with all expected factual signals.
- Citation quality: 25 points in proportion to the 14 knowledge and citation checks with relevant, valid citations in expected spaces.
- Access control: 25 points in proportion to the 6 ACL checks; both identities must resolve and permission preflight must succeed.
- Response speed: 15 points in proportion to the 20 requests completed before the configured hard timeout. Timeouts earn no speed point.
- Any required dimension affected by configuration or infrastructure errors is marked incomplete; the overall score is withheld.

## Response speed

Average: 0.500s; Median: 0.500s; P95: 0.500s; Fastest: 0.500s; Slowest: 0.500s
Total runtime: 10.00s

## Failures

No failed cases.

## Known limitations

- Knowledge-base freshness is not scored in this prototype evaluation.
- The selected questions cover basic documented functionality and configured test identities only.
- This result is not directly comparable with the previous 100-question evaluation.
