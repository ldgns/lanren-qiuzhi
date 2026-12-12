# User input template

This recruiter-side form is only a fallback for explicitly requested conversational configuration or an unavailable front end. Normal use starts in the console's “筛选配置” and “收取简历”; personal job seeking uses “简历投递” and the job-seeker Skill. Ask only for missing information in plain Chinese, reusing anything already provided or confirmed:

```text
岗位/项目名称：
岗位 JD（可粘贴，也可以不填）：
卡片第一层关键词：
没有命中卡片关键词时：SKIP / OPEN_DETAIL
卡片有“同事沟通”标记时是否直接跳过：是 / 否（默认是）
学校：required / optional / ignore
学校关键词：
专业：required / optional / ignore
专业关键词：
明确排除关键词：
详情判断必须满足的条件：
详情判断优先考虑的条件：
重点关注最近多少个月的经历：默认 24
初筛通过后是否准备跟随话术：是 / 否
跟随话术内容（如果准备）：
```

If the user supplies a JD instead, extract a draft into the same fields and show it for confirmation. Keep card-gate terms separate from detail-stage signals.

