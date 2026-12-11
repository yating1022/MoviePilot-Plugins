# 实现 Kafka 消费者运行时与消息过滤

## Goal

在 GDriveTree 内提供可启停的 Kafka 消费者：读取中转站消息，过滤本插件关心的 Google Drive 变更通知，做幂等与合并触发，并把「有变化」事件交给增量入树逻辑。

## Requirements

- 新增配置项：启用开关、broker 地址、topic、group id、client id、轮询超时/批量参数；认证参数按实际部署补充，默认关闭。
- 消费者必须在后台线程运行，`init_plugin` 不同步阻塞，`stop_service` 能在数秒内停止。
- 消息体按 JSON 解析；解析失败、缺少 `provider`/`resource_state` 的消息跳过并记录日志。
- 过滤规则：`provider == "google-drive"`；`resource_state == "sync"` 只记录不触发；其余状态视为变更。
- 渠道归属：
  - 配置了 `webhook_token` 时，优先匹配 `channel_token`；
  - 未配置或消息 Token 为空时，匹配 `webhook_state.channel_id`；
  - 都不匹配时按配置决定跳过或接受（需在设计中明确）。
- 幂等键：`channel_id + message_number`，保留时间覆盖渠道最长有效期。
- 合并触发：短窗口内的多条消息只触发一次增量同步；同步运行期间收到的新消息只标记一次「待补跑」，不并发。
- offset 语义：增量同步成功后才提交 offset；失败不提交，允许重试。重复消息由游标与幂等键兜底。
- 暴露状态 API：连接状态、最近消息时间、已处理/跳过计数、最近错误；不暴露 broker 密码。
- 不实现 `changes.list`、不改目录树；通过回调接口交给增量入树子任务。

## Acceptance Criteria

- [ ] 未启用时不创建消费者线程、不建立连接。
- [ ] 合法 `change` 消息触发一次回调；`sync` 消息不触发。
- [ ] 重复 `channel_id + message_number` 不重复触发。
- [ ] 突发 10 条消息只触发一次同步，运行中到达的消息在结束后补跑一次。
- [ ] 同步失败时不提交 offset；恢复后能重试。
- [ ] `stop_service` 后线程退出，无阻塞残留。
- [ ] 消费者库缺失或连接失败时插件其他功能不受影响，状态 API 可见错误。

## Notes

- 前置依赖：Kafka 客户端库在 MoviePilot 容器中的可用性待确认。
- 无前置子任务；接口约定需与 `12-11-changes-incremental-ingest` 对齐。
- 本轮不修改 gdrivestrm 与全量刷新逻辑。
