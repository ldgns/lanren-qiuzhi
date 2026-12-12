# Detail screening result schema

The evaluator must return one JSON object:

```json
{
  "decision": "PASS",
  "score": 82,
  "confidence": 78,
  "evidence": [
    "最近一份工作包含 Python 后端接口开发"
  ],
  "missing": [],
  "reason": "近期经历与岗位要求匹配"
}
```

Rules:

- `decision` must be `PASS`, `REVIEW`, or `REJECT`.
- `score` and `confidence` are optional integers from 0 to 100.
- `evidence`, `missing`, and `reason` must refer to job-related facts.
- Use `REVIEW` when information is incomplete or ambiguous. Do not turn uncertainty into `REJECT`.
- Do not include sensitive or unrelated personal attributes.

