---
name: resume-assistant
description: 懒人求职统一入口。用户要使用懒人求职、收取和筛选候选人简历，或用自己的简历找岗投递时，先按目标进入对应前端与 Skill；只有目标不明时询问收简历还是投简历。
metadata:
  short-description: 区分收简历与投简历，优先使用前端
---

# 懒人求职使用入口

## 先分清目标，再使用前端

- 用户明确说招聘、招人、收简历或筛候选人，进入收简历流程；说自己找工作、投简历、分析自己的简历或开始判岗，进入求职流程。
- 目标已由当前对话或用户正在使用的页面明确时直接继续，不重复问用途；只有确实不明时问一次“你是招聘收简历，还是用自己的简历找工作投简历？”
- 两类流程优先使用同一个前端，默认地址为 `http://127.0.0.1:8770/console`；如实际服务地址不同，采用已提供的真实地址。具备打开网页的能力时直接打开，否则提供链接及要点击的栏目，不声称已经打开。服务未启动时引导启动懒人求职桌面程序或项目中的 `tools/win/START_WEB.cmd`。
- 前端已有表单提示、保存和确认操作。复用已填写或已确认的配置，仅补真正缺失且影响任务的信息，不再在对话里重复整套配置问答。打开前端本身不启动收取或投递，执行沿用用户在页面的操作、明确要求和现有开关。

## 收简历：招聘端

打开前端后进入“筛选配置”填写或确认岗位、关键词和运行设置，再到“收取简历”按页面提示开始。已完成配置时直接进入对应任务，不再询问 JD / 关键词来源或重新生成配置。招聘任务使用招聘端已接入的 MCP 或执行脚本，不能调用求职分析、判岗工具来处理候选人。

仅当用户明确要求在对话中生成、解释或修改配置，或前端不可用时，才读取 [预筛配置 Skill](../resume-prefilter-config/SKILL.md)；需要评估已打开的候选人详情时读取 [详情筛选 Skill](../resume-detail-screening/SKILL.md)。下方 Phase 1–4 是招聘端的备用配置与执行参考，不用于正常前端流程的重复提问，也不用于求职端。

## 投简历：求职端

打开前端的“简历投递”，按页面提示上传简历、开始分析、确认方向和关键词，再启动找岗。后续按 [求职助手 Skill](../resume-job-seeker/SKILL.md) 和本轮 V3 处理；已创建任务或确认配置时从当前阶段继续。不要读取招聘端预筛模板来筛选招聘岗位，也不要用招聘端 `start_run` 启动求职任务。

## 备用招聘配置与执行参考

The following recruiter-only phases apply when the user explicitly needs conversational configuration or a fallback without the front end. Reuse information already provided. The Python execution engine and these internal skills handle the corresponding work:

- [resume-prefilter-config](../resume-prefilter-config/SKILL.md) creates the first-stage card rules;
- [resume-detail-screening](../resume-detail-screening/SKILL.md) evaluates an opened detail view;
- `src/resume_assistant/` owns browser-session and workflow code.

Use plain Chinese with a beginner. Do not ask the user to edit Python source for an ordinary job change.

## Phase 1: collect and confirm the job profile

Only in fallback configuration, ask for a missing input source. If the user already supplied a JD or keywords, continue with that input instead of asking again:

1. Direct keywords;
2. A pasted or uploaded JD;
3. Both, using explicit user keywords first and the JD as a supplement.

Extract and show a draft profile with these separate sections:

- job name and short JD;
- card keywords for the first-stage gate;
- school policy and school keywords;
- major policy and major keywords;
- explicit exclusions;
- whether a visible BOSS colleague-contact marker should cause an immediate skip (default yes);
- detail-stage required signals;
- detail-stage preferred signals;
- the recent-work window to emphasize.
- optional role-fit checks: expected position, engagement type (for example part-time or project work), availability, location, and compensation range;
- whether a follow-up message draft is needed after a confirmed greeting, and the exact draft text;

Do not silently infer a hard requirement from a preference. Ask when the JD is ambiguous. Do not use age, gender, marital status, appearance, ethnicity, religion, disability, health, or other unrelated personal attributes.

Honor the user's actual hiring rule. If the user says that one explicit skill mention is enough, keep that skill as the only hard signal; treat projects, prior roles, education, and recent-work detail as supporting evidence unless the user explicitly makes them required.

Before saving, show the complete preview and ask whether to save, revise, or cancel. Write:

- `config/prefilter.json` for the card stage;
- `config/detail_screening.json` for the detail stage.

If a follow-up draft is provided, save it under `followup`. Treat it as a draft only: `requires_manual_confirmation` stays true and the profile step does not authorize sending it.

The profile may include timing values for page/model stability: a 2–3 second detail-review wait and a 1–2 second wait after the user confirms a greeting before preparing the follow-up draft. These values must never be used to disguise automation or authorize sending.

If the user has no positive card keywords, use `OPEN_DETAIL` or ask for a keyword. Never create an empty strict `SKIP` gate that would reject every candidate.

## Phase 2: prepare the browser session

Explain that the user must:

1. Start the dedicated Edge session from `tools/win/START_HERE.cmd` in the project;
2. Log in manually in that window;
3. Open the intended BOSS candidate page;
4. Confirm that the page is correct before continuing.

The assistant must not request, read, or store the password. Pause if a verification page, unexpected dialog, missing page, or ambiguous state appears. The project may reuse the local browser session, but that is a browser session cookie, not a password managed by this skill.

## Phase 3: run the two-stage screening

The browser adapter should follow this order:

1. Read currently visible candidate cards.
2. If the card has a reliable colleague-contact marker and the profile option is enabled, record `SKIP_COLLEAGUE_CONTACT` and do not open the detail view.
3. Apply the remaining deterministic prefilter before opening details.
4. When a strict card gate has no match, record `SKIP_CARD` and move to the next visible card.
5. When the card passes or is incomplete, open the detail view and verify that it belongs to the same candidate.
6. Extract only job-related fields, especially recent work, projects, skills, education, school, and major.
7. Give the extracted fields and the confirmed job profile to the detail-screening evaluator.
8. Record `PASS`, `REVIEW`, or `REJECT` with evidence and missing information.
9. Close the detail view before continuing.
10. Append one row to `data/screening_log.csv` with the decision, greeting status, follow-up status, reason, error, and elapsed time.
11. Write `data/review_queue.csv` for rows needing human review, including evidence, missing information, and a blank `user_decision` field.

The detail evaluator should separate checks into four groups:

- hard job requirements: required major/education, required technical skills, and explicit exclusions that are genuinely job-related;
- evidence of capability: recent relevant work, projects, tools, and concrete outcomes;
- practical fit: expected position, part-time/project/remote preference, availability, location, and compensation alignment when the job profile provides a comparable budget;
- uncertainty: missing or conflicting information that needs a human question.

Practical-fit checks are compatibility signals. A missing salary, availability, or engagement preference should normally produce `REVIEW` with a specific missing item, not an automatic rejection. A clearly incompatible expectation can also remain `REVIEW` when the page does not establish whether the candidate is flexible. Use the same criteria for every candidate and keep reasons tied to the job profile.  
Do not infer a candidate's willingness to do part-time or project work merely from having project experience; require an explicit preference or ask the user to confirm it.

Default actions:

- `REJECT`: close and continue;
- `REVIEW`: pause for the user;
- `PASS`: record the result and wait for the user to mark `合适` in `data/review_queue.csv` before the separate manual greeting flow.

When a greeting or follow-up action is explicitly authorized elsewhere, update the same audit row with whether it was attempted, whether it was confirmed, and the reason for any failure. Do not infer success from a click alone.

The user may fill `user_decision` as `合适` or `不合适` in the review table. Only rows marked `合适` enter the manual-review helper. The helper may open the detail, display or copy the draft, and wait for the user to click the BOSS send controls; it must not click those controls itself.

Do not send greetings, replies, or other messages as part of this skill. Do not bypass verification or attempt to hide automation from the platform.

## Phase 4: explain uncertainty

Use `REVIEW` instead of guessing when:

- the card or detail text is missing;
- dates or recent-work order cannot be established;
- the JD is vague or contradictory;
- the browser adapter finds zero or multiple expected elements;
- an AI result is invalid or does not include evidence.

A visual CSS ellipsis alone is not proof that a school or major value is incomplete. The adapter should first try full DOM text, `title`, `aria-label`, or another stable attribute. Mark a field incomplete only when the full value cannot be recovered.

The colleague-contact marker is a card-level deduplication signal. Treat only an explicit BOSS icon/attribute or a positive colleague-contact status as a match. A candidate's self-description mentioning ordinary teamwork or communication is not enough. Record the skip reason in the audit row.

## Files and commands

For a local configuration run:

```powershell
cd "C:\path\to\Resume-Assistant"
python -m src.resume_assistant configure
python -m src.resume_assistant detail-config
```

To prepare the dedicated browser session:

```powershell
.\tools\win\START_HERE.cmd
```

The project includes the live BOSS adapter. Verify its selectors against the user's current page when diagnosing a layout change; installing the Skill alone does not verify a browser connection.
