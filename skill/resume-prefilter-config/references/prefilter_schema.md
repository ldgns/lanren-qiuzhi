# Prefilter configuration reference

The Resume Assistant expects `config/prefilter.json` with these fields:

| Field | Type | Required | Meaning |
|---|---|---:|---|
| `version` | integer | yes | Configuration format version. Use `1`. |
| `job_name` | string | yes | Human-readable job or project name. |
| `include_keywords` | string array | yes | Job-related signals searched across all visible card fields, such as skills, directions, titles, major, or school. |
| `exclude_keywords` | string array | yes | Explicit job-related signals that allow an early skip. |
| `major_keywords` | string array | yes | Major terms used when `major_policy` is not `ignore`. |
| `school_keywords` | string array | yes | School terms used when `school_policy` is not `ignore`. |
| `major_policy` | `required`, `optional`, or `ignore` | yes | Whether the major participates in the first-stage filter. |
| `school_policy` | `required`, `optional`, or `ignore` | yes | Whether the school participates in the first-stage filter. |
| `non_match_action` | `OPEN_DETAIL` or `SKIP` | yes | Action when no other include keyword is found. |
| `min_include_hits` | integer >= 1 | yes | Number of other include signals required. |
| `skip_colleague_contacted` | boolean | no, defaults to `true` | Skip a card when BOSS exposes an explicit colleague-contact marker. |

Field policy behavior:

- `required`: a visible mismatch can skip; a missing field opens the detail page.
- `optional`: a match helps, but a missing or non-matching field does not skip.
- `ignore`: the field is not used for the first-stage filter.

Recommended default:

```json
{
  "version": 1,
  "job_name": "",
  "include_keywords": [],
  "exclude_keywords": [],
  "major_keywords": [],
  "school_keywords": [],
  "major_policy": "optional",
  "school_policy": "optional",
  "non_match_action": "OPEN_DETAIL",
  "min_include_hits": 1,
  "skip_colleague_contacted": true
}
```

Use `OPEN_DETAIL` when the card may omit the candidate's major, school, or experience. Use `SKIP` only when the relevant card field is known to be complete and the user explicitly accepts that tradeoff.

When `non_match_action` is `SKIP`, provide at least one positive gate: `include_keywords`, or a non-empty `required` school/major keyword list. An empty positive rule set with `SKIP` would skip every candidate and is rejected by validation.

An ellipsis shown by CSS is not enough to conclude that the value is incomplete. The browser adapter should first try the full DOM text or a stable `title`, `aria-label`, or data attribute. Set `school_complete` or `major_complete` to `false` only when the full value cannot be recovered; then use `OPEN_DETAIL`.

When `skip_colleague_contacted` is enabled, the colleague marker is evaluated before school, major, or keyword rules. A positive card marker returns `SKIP` with the reason `卡片标记已有同事沟通，直接跳过`; a card saying `从未向同事投递` is treated as a negative marker and is not skipped for this reason. If the page exposes an unfamiliar or ambiguous marker, pause for review rather than guessing.
