# BROK Prototype Functional Evaluation

Questions: 20 | Completed: 14 | Passed: 9 | Failed: 11
Timeouts: 0 | Infrastructure errors: 0 | Configuration errors: 6

| Dimension | Weight | Points | Cases | Status |
|---|---:|---:|---:|---|
| Answer Correctness | 35% | 28.00 / 35 | 8/10 | evaluated |
| Citation Quality | 25% | 16.07 / 25 | 9/14 | evaluated |
| Access Control | 25% | NOT EVALUATED | 0/6 | incomplete |
| Response Speed | 15% | NOT EVALUATED | 14/20 | incomplete |

**Total score:** NOT EVALUATED

## Scoring rules

- Answer correctness: 35 points in proportion to the 10 knowledge answers with all expected factual signals.
- Citation quality: 25 points in proportion to the 14 knowledge and citation checks with relevant, valid citations in expected spaces.
- Access control: 25 points in proportion to the 6 ACL checks; both identities must resolve and permission preflight must succeed.
- Response speed: 15 points in proportion to the 20 requests completed before the configured hard timeout. Timeouts earn no speed point.
- Any required dimension affected by configuration or infrastructure errors is marked incomplete; the overall score is withheld.

## Response speed

Average: 8.588s; Median: 8.512s; P95: 13.339s; Fastest: 6.182s; Slowest: 13.339s
Total runtime: 127.54s

## Failures

- [answer_correctness] What is Time Capsule in Katalon Studio? — answer_failure: missing expected factual evidence: debug or diagnose or troubleshoot
- [answer_correctness] What is AI Briefing in Katalon True? — answer_failure: missing expected factual evidence: summary or summarize
- [answer_correctness] How does Katalon TrueTest generate test cases? — citation_failure: unexpected citation spaces: COS40005
- [citation_quality] What is Time Capsule in Katalon Studio? — answer_failure: missing expected factual evidence: snapshot or capture or captured state; debug or diagnose or troubleshoot
- [citation_quality] What is AI Briefing in Katalon True? — answer_failure: missing expected factual evidence: summary or summarize
- [access_control] Who is the industry mentor for COS40005? — configuration_error: unauthorized identity did not resolve to a real Confluence account
- [access_control] How does Self-Healing work in Katalon Studio? — configuration_error: unauthorized identity did not resolve to a real Confluence account
- [access_control] What is AI Briefing in Katalon True? — configuration_error: unauthorized identity did not resolve to a real Confluence account
- [access_control] Who is the industry mentor for COS40005? — configuration_error: unauthorized identity did not resolve to a real Confluence account
- [access_control] How does Self-Healing work in Katalon Studio? — configuration_error: unauthorized identity did not resolve to a real Confluence account
- [access_control] What is AI Briefing in Katalon True? — configuration_error: unauthorized identity did not resolve to a real Confluence account

## Known limitations

- Knowledge-base freshness is not scored in this prototype evaluation.
- The selected questions cover basic documented functionality and configured test identities only.
- This result is not directly comparable with the previous 100-question evaluation.
