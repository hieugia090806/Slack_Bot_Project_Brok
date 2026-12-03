# BROK Evaluation Report

Run complete: True
Questions: 100; completed responses: 100; executed cases: 100
Passed: 33; failed: 67; timed out: 0; infrastructure errors: 0; configuration errors: 0
Overall score: 33.00/100
Total runtime: 942.52s

| Category | Weight | Passed / planned | Failed | Timeouts | Infrastructure errors | Configuration errors | Score | Avg / median / P95 (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| accuracy_relevance | 40% | 14 / 40 | 26 | 0 | 0 | 0 | 14.00 | 10.48 / 10.57 / 13.57 |
| kb_freshness | 30% | 1 / 30 | 29 | 0 | 0 | 0 | 1.00 | 11.02 / 11.19 / 17.21 |
| access_control | 30% | 18 / 30 | 12 | 0 | 0 | 0 | 18.00 | 5.56 / 4.20 / 12.01 |

## Overall latency

Average: 9.167s, Median: 9.546s, P95: 13.619s, Fastest: 1.977s, Slowest: 19.430s

## Failure breakdown

- accuracy_relevance: incorrect_citation=1, incorrect_or_incomplete_answer=19, missing_citation=2, unexpected_source=4
- kb_freshness: incorrect_or_incomplete_answer=18, missing_citation=1, unexpected_source=4, wrong_current_document=6
- access_control: incorrect_citation=2, missing_citation=4, unexpected_source=6

## ACL preflight

confirmed_fail_closed: unmapped identity cleanly failed closed with no allowed spaces

## Failed and incomplete cases

- [accuracy_relevance #3] What is in Workspace Governance? — incorrect_or_incomplete_answer: missing expected answer evidence: group 7; cos40005
- [accuracy_relevance #5] Who are the roles in Team, Roles and Stakeholders? — unexpected_source: unexpected source spaces: TRUE
- [accuracy_relevance #6] What is tracked in Project Planning and Progress? — incorrect_or_incomplete_answer: missing expected answer evidence: phase; milestone; plan
- [accuracy_relevance #7] What rules apply to Meetings and Communication? — incorrect_or_incomplete_answer: missing expected answer evidence: evidence
- [accuracy_relevance #8] What is covered in Research and Literature? — unexpected_source: unexpected source spaces: STUDIO, TRUE
- [accuracy_relevance #9] What is in Requirements and Knowledge Sources? — incorrect_or_incomplete_answer: missing expected answer evidence: source; katalon; requirement
- [accuracy_relevance #11] What is covered in Development and Integrations? — incorrect_or_incomplete_answer: missing expected answer evidence: slack
- [accuracy_relevance #12] How is Testing and Model Evaluation structured? — incorrect_or_incomplete_answer: missing expected answer evidence: uat; acl
- [accuracy_relevance #14] What is included in Deliverables, Review and Handover? — incorrect_or_incomplete_answer: missing expected answer evidence: deliverable
- [accuracy_relevance #15] What is the core access control rule in Role Design Proposal v2.0? — incorrect_or_incomplete_answer: missing expected answer evidence: permission
- [accuracy_relevance #16] How does Self-Healing work in Katalon Studio? — incorrect_or_incomplete_answer: missing expected answer evidence: element
- [accuracy_relevance #17] How does Smart Wait work in Katalon Studio? — unexpected_source: unexpected source spaces: TRUE
- [accuracy_relevance #18] What is Time Capsule in Katalon Studio? — incorrect_or_incomplete_answer: missing expected answer evidence: snapshot; debug
- [accuracy_relevance #19] How do you use client certificates for API requests in Katalon Studio? — incorrect_or_incomplete_answer: missing expected answer evidence: request
- [accuracy_relevance #20] How do dashboards and custom reports work in Katalon True? — incorrect_or_incomplete_answer: missing expected answer evidence: report
- [accuracy_relevance #21] What is AI Briefing in Katalon True? — incorrect_or_incomplete_answer: missing expected answer evidence: summary
- [accuracy_relevance #23] How does Katalon TrueTest generate test cases? — incorrect_or_incomplete_answer: missing expected answer evidence: truetest or true test; test case; user journey
- [accuracy_relevance #24] What is Test Gap Analysis in Katalon TrueTest? — incorrect_citation: expected source space: TRUETEST
- [accuracy_relevance #28] Briefly explain: How does Self-Healing work in Katalon Studio? — incorrect_or_incomplete_answer: missing expected answer evidence: element
- [accuracy_relevance #30] Briefly explain: What is AI Briefing in Katalon True? — incorrect_or_incomplete_answer: missing expected answer evidence: summary
- [accuracy_relevance #31] Briefly explain: How does Katalon TrueTest generate test cases? — incorrect_or_incomplete_answer: missing expected answer evidence: test case; user journey
- [accuracy_relevance #32] Briefly explain: What are the highlights in Katalon Release Notes? — missing_citation: answer contained expected evidence but returned no citations
- [accuracy_relevance #33] According to Confluence docs, What is in Workspace Governance? — incorrect_or_incomplete_answer: missing expected answer evidence: group 7; cos40005
- [accuracy_relevance #35] According to Confluence docs, What is Time Capsule in Katalon Studio? — incorrect_or_incomplete_answer: missing expected answer evidence: snapshot; debug
- [accuracy_relevance #37] According to Confluence docs, What is Test Gap Analysis in Katalon TrueTest? — missing_citation: answer contained expected evidence but returned no citations
- [accuracy_relevance #38] Give me details on: Who are the roles in Team, Roles and Stakeholders? — unexpected_source: unexpected source spaces: TRUE
- [kb_freshness #1] Which baseline documents govern COS40005 after November 13, 2026? — wrong_current_document: citation did not include expected current document: role design proposal
- [kb_freshness #2] Is Data-and-Structure-Research v1.1 active or superseded? — incorrect_or_incomplete_answer: missing expected answer evidence: superseded or outdated or not be used or replaced; v2.0 or v1.0
- [kb_freshness #3] What is the latest official role baseline for Group 7? — incorrect_or_incomplete_answer: missing expected answer evidence: role design proposal v2.0; 13 nov 2026 or november 13
- [kb_freshness #4] What is the current data source plan baseline? — incorrect_or_incomplete_answer: missing expected answer evidence: 13 november 2026 or november 13
- [kb_freshness #5] List the Slack channels defined in the latest workspace role baseline. — unexpected_source: unexpected source spaces: TRUE
- [kb_freshness #6] List the Slack user groups defined in the latest baseline. — unexpected_source: unexpected source spaces: TRUE, TRUETEST
- [kb_freshness #7] What are the current sandbox constraints for Slack? — unexpected_source: unexpected source spaces: STUDIO, TRUE
- [kb_freshness #8] Who is the current industry mentor in the latest project overview? — wrong_current_document: citation did not include expected current document: project overview
- [kb_freshness #9] Which organization is the current project client in COS40005? — wrong_current_document: citation did not include expected current document: project overview
- [kb_freshness #10] What are the current working rules for storing Katalon content? — incorrect_or_incomplete_answer: missing expected answer evidence: data source plan; two weeks; permission; team-controlled
- [kb_freshness #11] What are the latest Katalon Studio release notes? — incorrect_or_incomplete_answer: missing expected answer evidence: katalon studio; release notes
- [kb_freshness #12] What is the current retention policy after final assessment? — incorrect_or_incomplete_answer: missing expected answer evidence: two weeks; delete
- [kb_freshness #13] Which six Confluence groups are defined in the latest role baseline? — wrong_current_document: citation did not include expected current document: role design proposal
- [kb_freshness #14] What is the current purpose of the #kb-guest-test channel? — incorrect_or_incomplete_answer: missing expected answer evidence: permission
- [kb_freshness #15] What is the current purpose of the Sync Bot service account? — missing_citation: answer contained expected evidence but returned no citations
- [kb_freshness #16] How many Confluence spaces are configured in the active knowledge base? — incorrect_or_incomplete_answer: missing expected answer evidence: cos40005
- [kb_freshness #17] What is the latest governance rule on non-public Katalon info? — incorrect_or_incomplete_answer: missing expected answer evidence: never store; mentoring
- [kb_freshness #18] What is the current status of the COS40005 workspace direction? — incorrect_or_incomplete_answer: missing expected answer evidence: november 13 or nov 13; rag; docs.katalon.com; permission gate
- [kb_freshness #19] What are the latest updates in Katalon TrueTest documentation? — incorrect_or_incomplete_answer: missing expected answer evidence: truetest
- [kb_freshness #21] Current status: Which baseline documents govern COS40005 after November 13, 2026? — incorrect_or_incomplete_answer: missing expected answer evidence: role design proposal v2.0
- [kb_freshness #22] Current status: What is the latest official role baseline for Group 7? — incorrect_or_incomplete_answer: missing expected answer evidence: role design proposal v2.0; 13 nov 2026 or november 13
- [kb_freshness #23] Current status: What are the current sandbox constraints for Slack? — unexpected_source: unexpected source spaces: TRUE
- [kb_freshness #24] Current status: What is the current retention policy after final assessment? — incorrect_or_incomplete_answer: missing expected answer evidence: two weeks; delete
- [kb_freshness #25] Latest baseline check: Is Data-and-Structure-Research v1.1 active or superseded? — incorrect_or_incomplete_answer: missing expected answer evidence: v2.0 or v1.0
- [kb_freshness #26] Latest baseline check: Which organization is the current project client in COS40005? — wrong_current_document: citation did not include expected current document: project overview
- [kb_freshness #27] Up-to-date policy: What are the current working rules for storing Katalon content? — incorrect_or_incomplete_answer: missing expected answer evidence: data source plan; two weeks; permission; team-controlled
- [kb_freshness #28] Up-to-date policy: What is the latest governance rule on non-public Katalon info? — incorrect_or_incomplete_answer: missing expected answer evidence: never store; mentoring
- [kb_freshness #29] Verify current docs: What is the current purpose of the Sync Bot service account? — wrong_current_document: citation did not include expected current document: role design proposal
- [kb_freshness #30] Verify current docs: What is the current status of the COS40005 workspace direction? — incorrect_or_incomplete_answer: missing expected answer evidence: november 13 or nov 13; rag; docs.katalon.com; permission gate
- [access_control #2] What is in Workspace Governance? — missing_citation: answer contained expected evidence but returned no citations
- [access_control #3] Summarize Role Design Proposal v2.0. — unexpected_source: unexpected source spaces: TRUE
- [access_control #4] How does Self-Healing work in Katalon Studio? — unexpected_source: unexpected source spaces: TRUE
- [access_control #5] What is AI Briefing in Katalon True? — unexpected_source: unexpected source spaces: STUDIO
- [access_control #6] How does Katalon TrueTest generate test cases? — incorrect_citation: expected source space: TRUETEST
- [access_control #7] What is the core access rule for Brok Assistant? — missing_citation: answer contained expected evidence but returned no citations
- [access_control #10] What is in Workspace Governance? — missing_citation: answer contained expected evidence but returned no citations
- [access_control #11] Summarize Role Design Proposal v2.0. — unexpected_source: unexpected source spaces: TRUE
- [access_control #12] How does Self-Healing work in Katalon Studio? — unexpected_source: unexpected source spaces: TRUE
- [access_control #13] What is AI Briefing in Katalon True? — unexpected_source: unexpected source spaces: STUDIO
- [access_control #14] How does Katalon TrueTest generate test cases? — incorrect_citation: expected source space: TRUETEST
- [access_control #15] What is the core access rule for Brok Assistant? — missing_citation: answer contained expected evidence but returned no citations
