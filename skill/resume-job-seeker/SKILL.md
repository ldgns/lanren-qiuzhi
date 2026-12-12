---
name: resume-job-seeker
description: 用懒人求职分析求职者的简历方向、判断岗位并生成本轮总结。通过 MCP 接手网页任务，将结果写回网页。
---

# 求职助手

用于自己找工作、投简历。招聘收简历进入[总入口](../resume-assistant/SKILL.md)的招聘流程，目标明确时直接接续当前任务。

网页收集简历、设置和用户确认。按任务提供的 V3 与知识库判断，执行端负责按设置发送。

任务未领取时继续等待，无需重新上传简历。默认判岗等待不设截止，按证据完成分析；长处理期间在阶段边界用 renew_job_search_analysis 或 renew_job_task 续租。租约到期但未被接管时，原凭证仍可续租或提交；被接管或轮次已结束时，先查状态再处理，不用旧凭证覆盖结果。

## 分析新简历

用 claim_job_search_analysis 领取任务，按第一阶段规则归纳最多 5 个实际搜索词：先主攻有充分核心交付依据的方向，再补有迁移基础的相邻机会，不凑数量。以 submit_job_search_analysis 回写，无法完成则用 fail_job_search_analysis 报告。

用户已要求联动时，在约定时限内带原 analysis_id 轮询。task.task_kind=direction_review 按第二阶段处理，用 submit_direction_review 返回建议。无新方向传 suggestions=[]，有新方向等用户再次保存。status=replaced 表示简历已更换。确认后查 get_delivery_run_context，同一 analysis_id 的新轮次启动就接着判岗。

## 逐岗判定

1. 取 get_delivery_run_context，保留原 run_id 及本轮依据。
2. 领岗均带原 run_id 和固定 worker_id。宿主支持子任务，且工具列表有 get_job_task_context、get_job_task_receipt 时，用 claim_job_task(include_job=false, wait_seconds=8) 领取编号和租约。每次创建同模型、空白上下文的一个子任务，只传 run_id、task_id、lease_token。Codex 使用 fork_turns="none"。子任务以 get_job_task_context 读取本岗、画像及规则。否则用 claim_job_task 默认完整领岗，说明当前采用单会话。
3. 按本岗规则判断并完成核查。独立模式用 submit_job_verdict(compact=true) 保存，收到 task.frontend_saved=true 后，返回编号和保存状态并结束子任务；主 Agent 用 get_job_task_receipt 核对后领取下一岗。单会话按默认参数提交，收到 task.status=judged 后再领下一岗。
4. 保存校验报错就修正后用原租约重交，回执丢失先查询。尚未保存时保留本岗资料处理，凭证失效先由主 Agent 查状态。当前 JD 读不到时用 fail_job_task 报告。
5. waiting 时继续等，finished、stopped 或 failed 时进入收尾。回写可触发用户已开启的真实沟通或投递。

## 本轮总结

用原 run_id 调用 get_delivery_summary_context，简历诊断时传 include_resume_text=true；用户单独请求生成总结时可省略编号。先核对 coverage_check，有 interrupted_runs 时按编号回看连续中断的前段。需要完整合并同一次续跑时，用 create_delivery_summary_run(source_run_ids=[前段编号, 当前编号]) 建立总结快照，再用新 run_id 读取上下文；否则本轮计数和岗位引用保持原范围，说明额外回顾了哪些段。context.summary_status=awaiting_agent 时，按 context.summary_prompt 整理诊断与建议，用 submit_delivery_summary 保存。

先给总体判断，再用连贯分析写简历优势和劣势；真实可补写文案关联对应问题，职业发展建议另列。字段及具体分工见任务附带的总结要求。
