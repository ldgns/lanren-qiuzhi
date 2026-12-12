# 简历详情初筛提示词

项目代码中的 `resume_assistant.detail_screening.build_detail_prompt()` 会根据岗位配置和候选人详情生成提示词。调用模型时，把候选人详情作为数据传入，要求模型只返回 JSON，并用 `DetailScreeningResult.from_value()` 校验结果。

模型只负责判断岗位相关证据，不负责登录、点击、关闭页面或发送消息。详情读取失败、字段缺失或判断不确定时，应返回 `REVIEW`。

