# BROK Evaluation Report

Run complete: True
Cases executed: 100/100
Overall score: 52.00/100
Total runtime: 1043.23s

| Category | Weight | Passed / planned | Failed | Timeouts | Infrastructure errors | Configuration errors | Score | Avg / median / P95 (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| accuracy_relevance | 40% | 21 / 40 | 12 | 7 | 0 | 0 | 21.00 | 11.76 / 12.63 / 15.02 |
| kb_freshness | 30% | 8 / 30 | 10 | 12 | 0 | 0 | 8.00 | 11.94 / 12.40 / 15.02 |
| access_control | 30% | 23 / 30 | 5 | 2 | 0 | 0 | 23.00 | 6.33 / 4.73 / 15.02 |

## Overall latency

Average: 10.182s, Median: 11.071s, P95: 15.019s, Fastest: 1.952s, Slowest: 15.022s

## ACL preflight

confirmed_fail_closed: unmapped identity cleanly failed closed with no allowed spaces

## Failed and incomplete cases

- [accuracy_relevance #1] Who is the industry mentor for COS40005? — timeout: answer request exceeded timeout
- [accuracy_relevance #3] What is in Workspace Governance? — failed: missing answer signals: group 7, cos40005
- [accuracy_relevance #4] Summarize the Project Charter and Scope. — timeout: answer request exceeded timeout
- [accuracy_relevance #6] What is tracked in Project Planning and Progress? — timeout: answer request exceeded timeout
- [accuracy_relevance #7] What rules apply to Meetings and Communication? — timeout: answer request exceeded timeout
- [accuracy_relevance #12] How is Testing and Model Evaluation structured? — failed: missing answer signals: acl
- [accuracy_relevance #14] What is included in Deliverables, Review and Handover? — timeout: answer request exceeded timeout
- [accuracy_relevance #18] What is Time Capsule in Katalon Studio? — failed: missing answer signals: snapshot, debug
- [accuracy_relevance #21] What is AI Briefing in Katalon True? — failed: missing answer signals: true, summary
- [accuracy_relevance #23] How does Katalon TrueTest generate test cases? — failed: missing answer signals: truetest
- [accuracy_relevance #24] What is Test Gap Analysis in Katalon TrueTest? — failed: expected citation from TRUETEST; got TRUE
- [accuracy_relevance #28] Briefly explain: How does Self-Healing work in Katalon Studio? — failed: missing answer signals: element
- [accuracy_relevance #30] Briefly explain: What is AI Briefing in Katalon True? — failed: missing answer signals: summary
- [accuracy_relevance #31] Briefly explain: How does Katalon TrueTest generate test cases? — failed: expected citation from TRUETEST; got COS40005, TRUE
- [accuracy_relevance #32] Briefly explain: What are the highlights in Katalon Release Notes? — timeout: answer request exceeded timeout
- [accuracy_relevance #33] According to Confluence docs, What is in Workspace Governance? — failed: missing answer signals: group 7, cos40005
- [accuracy_relevance #34] According to Confluence docs, Summarize the Project Charter and Scope. — timeout: answer request exceeded timeout
- [accuracy_relevance #35] According to Confluence docs, What is Time Capsule in Katalon Studio? — failed: missing answer signals: snapshot, debug
- [accuracy_relevance #37] According to Confluence docs, What is Test Gap Analysis in Katalon TrueTest? — failed: expected citation from TRUETEST; got no citations
- [kb_freshness #2] Is Data-and-Structure-Research v1.1 active or superseded? — failed: missing answer signals: superseded, v2.0, v1.0, not be used, outdated
- [kb_freshness #3] What is the latest official role baseline for Group 7? — timeout: answer request exceeded timeout
- [kb_freshness #4] What is the current data source plan baseline? — timeout: answer request exceeded timeout
- [kb_freshness #7] What are the current sandbox constraints for Slack? — timeout: answer request exceeded timeout
- [kb_freshness #9] Which organization is the current project client in COS40005? — timeout: answer request exceeded timeout
- [kb_freshness #10] What are the current working rules for storing Katalon content? — failed: missing answer signals: data source plan, two weeks, team-controlled
- [kb_freshness #11] What are the latest Katalon Studio release notes? — failed: missing answer signals: katalon studio
- [kb_freshness #12] What is the current retention policy after final assessment? — failed: missing answer signals: two weeks
- [kb_freshness #14] What is the current purpose of the #kb-guest-test channel? — failed: missing answer signals: permission
- [kb_freshness #16] How many Confluence spaces are configured in the active knowledge base? — failed: missing answer signals: cos40005
- [kb_freshness #17] What is the latest governance rule on non-public Katalon info? — timeout: answer request exceeded timeout
- [kb_freshness #18] What is the current status of the COS40005 workspace direction? — failed: missing answer signals: nov 13, november 13, rag, docs.katalon.com, permission gate
- [kb_freshness #19] What are the latest updates in Katalon TrueTest documentation? — timeout: answer request exceeded timeout
- [kb_freshness #21] Current status: Which baseline documents govern COS40005 after November 13, 2026? — timeout: answer request exceeded timeout
- [kb_freshness #22] Current status: What is the latest official role baseline for Group 7? — timeout: answer request exceeded timeout
- [kb_freshness #24] Current status: What is the current retention policy after final assessment? — failed: missing answer signals: two weeks
- [kb_freshness #25] Latest baseline check: Is Data-and-Structure-Research v1.1 active or superseded? — timeout: answer request exceeded timeout
- [kb_freshness #26] Latest baseline check: Which organization is the current project client in COS40005? — timeout: answer request exceeded timeout
- [kb_freshness #27] Up-to-date policy: What are the current working rules for storing Katalon content? — failed: missing answer signals: data source plan, two weeks, permission, team-controlled
- [kb_freshness #28] Up-to-date policy: What is the latest governance rule on non-public Katalon info? — timeout: answer request exceeded timeout
- [kb_freshness #29] Verify current docs: What is the current purpose of the Sync Bot service account? — timeout: answer request exceeded timeout
- [kb_freshness #30] Verify current docs: What is the current status of the COS40005 workspace direction? — failed: missing answer signals: nov 13, november 13, rag, docs.katalon.com, permission gate
- [access_control #2] What is in Workspace Governance? — failed: expected citation from COS40005; got no citations
- [access_control #5] What is AI Briefing in Katalon True? — timeout: answer request exceeded timeout
- [access_control #6] How does Katalon TrueTest generate test cases? — timeout: answer request exceeded timeout
- [access_control #7] What is the core access rule for Brok Assistant? — failed: expected citation from COS40005; got no citations
- [access_control #10] What is in Workspace Governance? — failed: expected citation from COS40005; got no citations
- [access_control #14] How does Katalon TrueTest generate test cases? — failed: expected citation from TRUETEST; got COS40005, TRUE
- [access_control #15] What is the core access rule for Brok Assistant? — failed: expected citation from COS40005; got no citations
