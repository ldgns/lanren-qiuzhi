# Resume Assistant workflow reference

## State machine

```text
INPUT_REQUESTED
  -> PROFILE_DRAFTED
  -> USER_CONFIRMED
  -> CONFIG_SAVED
  -> BROWSER_MANUAL_LOGIN
  -> PAGE_CONFIRMED
  -> CARD_PREFILTER
      -> SKIP_COLLEAGUE_CONTACT
      -> SKIP_CARD
      -> OPEN_DETAIL
  -> DETAIL_EXTRACTED
  -> AI_DETAIL_JUDGMENT
      -> PASS
      -> REVIEW
      -> REJECT
  -> PRACTICAL_FIT_CHECK
      -> ROLE_OR_SKILL_MATCH
      -> ENGAGEMENT_AVAILABILITY_REVIEW
      -> COMPENSATION_REVIEW
  -> REVIEW_QUEUE
      -> USER_DECISION
          -> OPTIONAL_GREETING
  -> OPTIONAL_FOLLOWUP_DRAFT
  -> AUDIT_ROW
```

## Stage responsibilities

| Stage | Responsible part | Result |
|---|---|---|
| Job input and clarification | user-facing Skill | confirmed profile |
| Card keyword and colleague deduplication gate | `prefilter.py` | `OPEN_DETAIL` or `SKIP` with an auditable reason |
| Browser interaction | `CandidateBrowserAdapter` | card/detail fields |
| Detail judgment | detail-screening Skill or model callback | `PASS`, `REVIEW`, or `REJECT` |
| Practical fit | detail-screening evaluator | expected role, engagement, availability, location, and comparable compensation evidence |
| Message sending | separate explicit flow | requires explicit human confirmation |
| Human review table | `data/review_queue.csv` | evidence, missing information, and user `合适`/`不合适` decision |
| Audit table | `data/screening_log.csv` | one row per candidate and action status |

The card stage is deliberately deterministic and auditable. The detail stage may use an AI model, but it must receive structured text and return validated JSON rather than clicking the page itself.

