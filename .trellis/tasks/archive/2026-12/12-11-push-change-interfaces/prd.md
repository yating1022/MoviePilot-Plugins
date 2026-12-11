# 实现 changes.watch webhook 注册与自动续期

## Goal

在 `GDriveTree` 插件内调用 Google Drive `changes.watch`，把变更通知渠道注册到用户已有的中转站，并自动续期。中转站把通知转成 Kafka 消息；后续由插件内的 Kafka 消费者收到消息后调用 `changes.list` 获取明细。**本次不实现 Kafka 消费者。**

## Background / Evidence

- 调研结论见 `research/push-change-interfaces.md`：`changes.watch` 渠道有效期默认 1 小时、最大 7 天，没有自动续期，必须在到期前用新的 channel id 重新调用。
- 中转站契约已确认：Google 发送空 body 的 POST，Header 携带 `X-Goog-Channel-ID`、`X-Goog-Channel-Token`、`X-Goog-Resource-State`、`X-Goog-Message-Number` 等；中转站校验 Token、幂等后投递 Kafka 并快速返回 2xx。
- `X-Goog-Channel-ID` 每次续期都会变化，不能作为 Kafka 稳定路由标识；使用配置项 `webhook_token` 作为稳定标识随通知回传。
- 插件复用 `GDriveStorage` 的 OAuth 凭据，现有 `drive` scope 已覆盖 `changes.watch` / `channels.stop`。

## Requirements

- 新增 webhook 配置项：启用开关、中转站 URL、路由 Token、渠道有效期、提前续期时间、本地检查周期。
- 首次订阅：调用 `changes.getStartPageToken` 取游标，再调用 `changes.watch` 注册渠道；`page_token` 只在首次获取，续期时保留。
- 续期：渠道到期前创建新 channel，成功后调用 `channels.stop` 停止旧渠道；失败时保留旧渠道并在下一周期重试。
- 持久化渠道状态到插件数据 `webhook_state`，不新增数据库表；`webhook_token` 不落盘。
- 配置变化（URL、Token）触发重建渠道。
- 插件启用且 webhook 开启时，启动后立即维护一次，并注册定时检查服务。
- 插件停用或 webhook 关闭时，best-effort 停止渠道并清理状态。
- 提供 webhook 状态查询与手动重建 API；页面展示摘要。
- URL 必须是 HTTPS；非法配置只记录错误，不崩溃。
- 本次不实现 Kafka 消费者、不调用 `changes.list`、不改目录树。

## Acceptance Criteria

- [ ] 启用并配置中转站后，Google 返回渠道信息，中转站收到 `sync` 通知。
- [ ] 到达续期窗口后自动创建新渠道，旧渠道被 `channels.stop` 停止。
- [ ] `page_token` 在续期后保持不变。
- [ ] 配置 URL/Token 变化时触发重建，而不是普通续期。
- [ ] 停用插件或关闭 webhook 后旧渠道被停止，状态清理。
- [ ] 非法 URL、OAuth 失败、watch 失败、stop 失败均被记录且不影响插件其他功能。
- [ ] 新增纯逻辑与客户端单测通过；现有 gdrivetree 测试全部通过。

## Notes

- 运行环境：MoviePilot V3，插件热重载；不得在 `init_plugin` 同步发起网络请求。
- 相关代码：`plugins.v3/gdrivetree/__init__.py`、`gdrive_tree_client.py`；新增 `webhook_subscriber.py`。
- 消费者边界：Kafka 消费者后续读取 `webhook_state.page_token` 调用 `changes.list`，本次只负责保存游标。
