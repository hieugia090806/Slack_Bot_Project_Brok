# BROK Prototype Functional Evaluation

Questions: 20 | Completed: 14 | Passed: 0 | Failed: 20
Timeouts: 0 | Infrastructure errors: 0 | Configuration errors: 6

| Dimension | Weight | Points | Cases | Status |
|---|---:|---:|---:|---|
| Answer Correctness | 35% | 17.50 / 35 | 5/10 | evaluated |
| Citation Quality | 25% | 0.00 / 25 | 0/14 | evaluated |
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

Average: 9.752s; Median: 10.286s; P95: 14.029s; Fastest: 6.758s; Slowest: 14.029s
Total runtime: 143.61s

## Failures

- [answer_correctness] Who is the industry mentor for COS40005? — citation_failure: citation title is not relevant to the question: Team Member & Academic Operations Hub
- [answer_correctness] Who is the project client for Group 7? — citation_failure: citation title is not relevant to the question: Project Proposal
- [answer_correctness] How does Self-Healing work in Katalon Studio? — citation_failure: unexpected citation spaces: TRUE
- [answer_correctness] How does Smart Wait work in Katalon Studio? — citation_failure: unexpected citation spaces: TRUE
- [answer_correctness] What is Time Capsule in Katalon Studio? — answer_failure: missing expected factual evidence: snapshot; debug
- [answer_correctness] How do you use client certificates for API requests in Katalon Studio? — answer_failure: missing expected factual evidence: request
- [answer_correctness] How do dashboards and custom reports work in Katalon True? — answer_failure: missing expected factual evidence: report
- [answer_correctness] What is AI Briefing in Katalon True? — answer_failure: missing expected factual evidence: summary
- [answer_correctness] How does Katalon TrueTest generate test cases? — answer_failure: missing expected factual evidence: truetest or true test; test case; user journey
- [answer_correctness] What is Test Gap Analysis in Katalon TrueTest? — citation_failure: citations are outside expected spaces TRUETEST
- [citation_quality] How does Self-Healing work in Katalon Studio? — citation_failure: unexpected citation spaces: TRUE
- [citation_quality] What is Time Capsule in Katalon Studio? — answer_failure: missing expected factual evidence: snapshot; debug
- [citation_quality] What is AI Briefing in Katalon True? — answer_failure: missing expected factual evidence: summary
- [citation_quality] What is Test Gap Analysis in Katalon TrueTest? — citation_failure: missing citation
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
