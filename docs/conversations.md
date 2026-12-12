# 统一会话约定

同一会话保留文字、图片和视频任务，消息按提交顺序展示。切换模型只改变后续发送，已发送的模型、参数、参考素材与结果从任务快照恢复；已有文字会话无需迁移。

`POST /api/conversation` 继续保存 `{id?, revision?, title?, model?, node_id?, system?, draft?}`。`model` 可选择已配置的文字、图片或视频模型。已有会话必须携带最新修订号，冲突不覆盖另一窗口的草稿。

`POST /api/conversation-send` 接受 `{id, revision, request_id, prompt, references?, params?}`。图片或视频批量发送可用 `prompts: ["第一条", "第二条"]` 替代 `prompt`，最多 100 条；文字每次一条。附件格式沿用任务接口，支持已上传文件标识或模型允许的 HTTPS 地址，不接受本机任意路径。模型参数、素材类型、用途与数量仍按所选模型校验。

返回 `{id, task_id, task_ids, batch_id, revision}`；`task_id` 保留单条调用兼容，`task_ids` 按提示词顺序排列。同一 `request_id` 始终返回原批次，不重复提交。预检全部通过后才在同一事务内创建批次及会话消息，不产生半批记录。

`GET /api/conversation?id=...` 的每条 `turns` 保留原有提示词、回答、状态与错误，并包含 `kind`、`model_id`、`node_id`、`params`、`references`、`outputs`、`batch_id`、`actual`、`estimate`。任务重试更新原消息为最新尝试，不新增重复会话消息。成品仍通过 `/api/asset?id=<task_id>&index=<序号>` 读取。

文字消息只等待本会话仍在执行的文字回答，上下文只纳入成功的文字问答；图片和视频任务可以连续提交，不被长视频任务锁住。所有生成仍由原任务队列执行，未知受理不自动重发。未发送的附件与模型参数仅保存在当前页面内存中，按供应商节点和模型隔离，刷新后不恢复；已发送的附件、参数及结果关联持久化到任务记录。未发送草稿不进入共享工作流或已发送记录。
