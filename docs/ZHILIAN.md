# 智联投递流程

一句话：**搜索页 → 一次读 20 条（带完整 JD）→ 本地初筛 → 入队等 AI 判 → 按所选档位及正式申请建议投递 → 三步投递 → 记状态 → 翻页。**

和 BOSS 最大的区别：智联把 JD 放在列表数据里，判定不用点开岗位；投递是直接交简历，不可撤回。

## 0. 前置条件

- 应聘专用 Edge 已启动（`tools/launch_job_seeker.py`，调试端口 9238），并登录智联
- 页面停在 `www.zhaopin.com` 任意页
- 控制台「抓取条件」里的平台选「智联招聘」，方向/关键词/城市/薪资已确认

## 1. 拼搜索链接

```
https://www.zhaopin.com/jobs/?pageMode=search&jl=801&kw=文本评测&el=4&page=2
```

| 参数 | 含义 | 说明 |
|---|---|---|
| `kw` | 关键词 | 按用户已确认的 `search_terms` 依次搜索；旧配置没有时用方向作为搜索词 |
| `jl` | 城市码 | 全国 0、成都 801、北京 530、上海 538、广州 763、深圳 765、杭州 653、重庆 551、武汉 736、西安 854 |
| `sl` | 薪资（元） | 搜索链接省略此项，本地根据展示薪资跳过明确低于底线的岗位 |
| `el` | 学历 | 大专 5、本科 4、硕士 3、博士 1；智联是多选，这里只带一个 |
| `page` | 页码 | 第 1 页不带 |

城市不在表里直接报错，不猜——搜错城市比搜不到更糟。

## 2. 读列表（不点页面）

一次 `Runtime.evaluate` 读 `window.__INITIAL_STATE__.positionList`，每条取出：

```
job_id(number)  title  company  salary(salary60)  city  district
education  experience  work_type  industry  company_size
publish_time  applied(hasAppliedPosition)  job_url  hr_name
jd_text = jobDetailData.position.desc.description   ← 完整 JD，实测 106–1003 字
```

20 条一次拿全，**不需要逐条点开**，这是智联比 BOSS 省事的地方。

## 3. 本地初筛（零页面操作）

按顺序判断，命中就跳过并记一条 info 日志：

| 条件 | 处理 |
|---|---|
| `job_id` 本轮已见过 | 跳过 |
| `applied` 为真 | 「平台显示已经投过」跳过 |
| 薪资完全低于可接受下限 | 跳过 |
| 薪资完全高于可接受上限 | 照常评估核心职责与入场要求，匹配且获授权时可投递 |
| JD 为空 | 「没有 JD」跳过 |
| 按小时/天结算、面议 | 不参与薪资过滤，放行给 AI |

## 4. 入队等判定

写入 `job_tasks`，状态 `waiting`，页面显示「正在判定」。
Agent 通过 MCP 领取（`claim_job_task`）并回写（`submit_job_verdict`）。
**超时不硬判**：抛错、写状态、停下，避免拿错档位去投。

## 5. 按发送类型与正式申请建议执行

```
level 在 auto_send_levels 中，且 decision == PASS
且 verdict.first_contact_requires_review 不为真
且 本轮有效发送 sent + unverified 小于 batch_limit
且 该岗位尚无沟通、投递或待核实占位
```

完美符合和综合符合可单选或双选；未选档位、待确定及不符合只保存判定，不投。需要正式申请人工确认的 `REVIEW` 岗位不自动提交简历，也不充自动发送目标。

## 6. 投递三步（不可撤回）

1. **点卡片**：`document.querySelectorAll('.job-card')[index].click()`
   等右侧标题 `.job-detail-summary__title-text` **等于**岗位标题，对不上就报错，不投。
2. **点立即投递**：`button.job-detail-summary__apply`（文字「立即投递」）。
   如果文字已经是「继续沟通」，说明投过，按 `already` 处理，不重复点。
3. **确认投递**：弹窗「请选择要投递的简历」沿用平台当前选中的简历类型。
   沿用弹窗当前选中的在线简历或附件，脚本不切换简历类型。
   用户应先在平台确认自己的默认简历设置。
   点 `a.a-attachment-select__action-btn__delivery`（投递简历）。

投完会弹「已向对方发送简历和打招呼语」——智联也会自动发一句招呼语。
**必须点「留在此页」关掉**：点「继续沟通」会跳聊天页，列表就没了；不关会挡住下一张卡的点击。

## 7. 成功判据

满足任一即算成功：

- 按钮文字变成 **继续沟通**（实测最稳）
- 出现「已向对方发送简历」弹窗
- `positionList[i].hasAppliedPosition === true`

成功后写库：

```
status = applied
contact_status = contacted
application_confirmed = 1
applied_at = 现在
```

## 8. 节奏与限制

**操作间隔**

| 动作 | 间隔 |
|---|---|
| 智联点「立即投递」前 | **8–15 秒**随机（直接交简历比 BOSS 打招呼重） |
| BOSS 点「立即沟通」前 | 1.5–3.5 秒随机 |
| 两个岗位之间 | 5–11 秒随机 |
| 停止响应 | 0.5 秒粒度，点「停止」最多等半秒 |

**次数限制**

| 限制 | 默认 | 说明 |
|---|---|---|
| 每次上限 `batch_limit` | 5 | 唯一目标 N（1–50）；只选完美就累计完美，双选就两档有效发送合计到 N |
| 整轮判定上限 | 70 个有效 JD | 所有搜索词累计，换词不重置；到上限仍未满目标则返回实际结果与缺口 |
| 等判定超时 `--timeout` | 0（不限时） | 默认等待回写、明确失败或用户停止；显式设置正数才限时，超时整轮失败，不硬判 |

每次启动重新计算本次有效发送量（`sent + unverified`），不扣减历史已投数。`eligible_target` / `summary_target` 仅为同一个 `batch_limit` 目标的兼容名；旧 `per_run_send_limit` / `daily_apply_limit` 只用于数值迁移，不再额外限制本轮。暂不自动发送时，改按本轮新增且可推进的完美＋综合合计筛选到 N，不执行投递。

## 9. 翻页

每个搜索词从第 1 页开始，最多搜索 5 页。有效样本达到切换阈值、空页、重复页或页数用尽时转到下一个确认搜索词；
所有搜索词共用本轮目标和 70 个有效 JD 判定上限，全部搜索词用尽后按实际结果收尾。

## 10. 失败处理

| 情况 | 记录 | 是否影响整轮 |
|---|---|---|
| 标题没切换过来 | `pending` + 原因 | 否，继续下一条 |
| 已点击投递，没等到弹窗且无法核实是否提交 | `unverified`，保留占位 | 是，停止并请用户核实 |
| 点了确认但没回执 | `unverified`，计入进度 | 是，停止并请用户核实 |
| 投递成功 | `applied` | — |
| 等判定超时 | 整轮 `failed` | **是**，直接停 |

## 已知限制

1. **城市码支持全国及 9 个城市**，其余城市会报错让人补，不会静默搜错。
2. **学历/经验是多选**，自动化只带一个码，不模拟点击（避免越点越多）。
3. **跟随话术未接**：智联投递自带一句系统招呼语，暂时不需要补发。
4. **投递不可撤回**，一旦确认就发出去了。

流程验证优先使用自动化测试中的模拟回执，或选择「暂不自动发送」检查完整判岗链路。

## 相关文件

- `tools/zhaopin.py`：拼链接、读列表、点卡片、投递、关弹窗
- `tools/deliver_run.py`：`_run_zhaopin()` 主循环，按 `deliver_config.run_platform(config)` 选择当前支持的执行平台
- `src/resume_assistant/deliver_config.py`：`VALID_PLATFORMS` / `IMPLEMENTED_PLATFORMS`
- `tests/test_zhaopin.py`：薪资解析、链接拼装、城市码
