---
name: resume-prefilter-config
description: 为招聘端生成或修改候选人卡片预筛配置，仅在用户明确要求对话配置或前端不可用时使用。正常收简历优先在懒人求职前端配置；求职找岗转 resume-job-seeker。
metadata:
  short-description: Ask for JD or keywords and build validated prefilter rules
---

# Resume prefilter configuration

Use this skill to configure the cheap first-stage filter for the Resume Assistant. The result is a small JSON configuration; do not rewrite the browser automation code for each job.

## Front end first; conversational configuration is a fallback

This is a recruiter-side configuration skill. Use the user's stated goal or current page to choose the workflow; ask once only if the goal is unclear. For personal job seeking, use [resume-job-seeker](../resume-job-seeker/SKILL.md) instead.

For normal recruiting, open or link to the actual local console (default `http://127.0.0.1:8770/console`), use “筛选配置”, then “收取简历”. Reuse saved or confirmed settings; do not repeat the form as a chat questionnaire. Continue below only if the user explicitly requests conversational configuration or the front end is unavailable.

If the input is still missing in this fallback, ask the user to choose one of these paths; otherwise use the JD or keywords already provided:

1. **直接填写关键词**：用户按下面的模板填写。
2. **上传岗位 JD**：读取 JD 后提取岗位相关条件。
3. **两者都提供**：以用户明确填写的内容为优先，再用 JD 补充并标出差异。

Use this template when asking for direct input:

```text
岗位/项目名称：
学校是否参与筛选：required / optional / ignore
学校关键词：
专业是否参与筛选：required / optional / ignore
专业关键词：
其他卡片关键词（技能、方向、职位等）：
明确排除关键词：
未命中其他关键词时：OPEN_DETAIL / SKIP
至少命中几个其他关键词：
卡片有“同事沟通”标记时是否直接跳过：yes / no（默认 yes）
```

If the user uploads a JD, extract school requirements, major requirements, and other visible candidate-card signals into the same categories. Show the extracted list before writing the configuration. Treat school and major separately because a job may care about one and ignore the other.

## Clarify and validate before writing

Check the proposed rules and ask focused follow-up questions when needed:

- The user has not said whether school or major matters.
- A term appears in both include and exclude lists.
- A term is vague, unrelated to the job, or cannot be matched reliably in visible card text.
- A field is marked `required` but has no keywords.
- The user provided no positive terms and selected `SKIP`.
- `min_include_hits` is larger than the number of other positive keywords.
- The JD contains requirements that were not represented in the proposed rules.
- The user's wording could mean either a hard requirement or a preference.
- Whether a visible BOSS colleague-contact marker should skip the candidate before other card rules; default to `yes` when the user wants to avoid duplicate colleague outreach.

Field policies mean:

- `required`: if the card visibly contains the field and it does not match, skip; if the field is missing or incomplete, open the detail page.
- `optional`: a match is useful evidence, but a missing or non-matching field does not skip the candidate.
- `ignore`: do not use that field for the first-stage filter, even if it is visible.

If the user does not want keywords yet, allow empty lists and use `OPEN_DETAIL`. Never use age, gender, marital status, appearance, ethnicity, religion, disability, or other unrelated personal attributes as rules. If the user includes one, explain that it is excluded and ask for a job-related replacement or confirmation to remove it.

Explain the difference between these cases: a candidate card has visible text but no keyword match (a strict gate may `SKIP`), versus the card does not expose enough text (prefer `OPEN_DETAIL`), versus the job has no positive keywords at all (do not silently skip everyone; ask for a keyword or use `OPEN_DETAIL`).

## Preview and confirmation

Before writing the file, show:

- school policy and school keywords;
- major policy and major keywords;
- other positive keywords;
- explicit exclusions;
- the action for an unmatched card;
- the minimum hit count;
- any assumptions or unresolved items.

Ask whether to save, revise, or cancel. A user confirmation saves the current configuration; a correction restarts validation from the changed fields.

## Output and execution

After confirmation, write only `config/prefilter.json` in the Resume Assistant project. Do not modify the Python source unless the user separately asks for a code change.

Validate the JSON against [references/prefilter_schema.md](references/prefilter_schema.md). If validation fails, explain the field error, repair it, and show the preview again.

The browser layer consumes the validated JSON and returns `OPEN_DETAIL` or `SKIP` for each visible candidate card. The default for missing or incomplete school/major text is `OPEN_DETAIL` so the prefilter does not silently discard candidates.

If `skip_colleague_contacted` is enabled, evaluate that signal first. A reliable card icon, explicit colleague-contact attribute, or positive colleague-contact status text returns `SKIP` before opening the detail view. The negative status `从未向同事投递` does not trigger the skip. Do not infer colleague contact from generic words such as `沟通` in a candidate's self-description.

## Output contract

Use this shape:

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

`major_policy` and `school_policy` must be `required`, `optional`, or `ignore`. `non_match_action` must be `OPEN_DETAIL` or `SKIP`. Prefer `OPEN_DETAIL` when the candidate card may not show a complete field.

## Execution boundary

This skill configures the prefilter; it does not log in, scrape candidate lists, send messages, bypass verification, or evade platform controls. The browser project consumes the validated JSON separately.

Recommended runtime boundary: let the user start the dedicated browser, log in manually, open the intended BOSS candidate page, and explicitly continue after checking that the page is correct. The browser adapter may then read the currently visible cards and apply the saved rules. Pause for manual handling when a verification page, unexpected dialog, missing field, or other uncertain state appears. Do not ask this skill to collect or store a password.

Card-field caveat: a visual ellipsis by itself is not proof that the underlying value is truncated. The browser adapter should first read the full DOM text or a stable `title`, `aria-label`, or data attribute. Set `school_complete` or `major_complete` to `false` only when the full value cannot be recovered; then use `OPEN_DETAIL`.
