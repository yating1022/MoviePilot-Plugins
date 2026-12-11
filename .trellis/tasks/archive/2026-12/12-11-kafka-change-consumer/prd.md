# 消费 Kafka 变更通知并增量更新目录树

## Goal

GDriveTree 新增 Kafka 消费者：收到中转站转发的 Google Drive 变更通知后，按通知携带的 `pageToken` 调用 `changes.list` 拉取增量，把文件新增/修改/删除/移动/重命名/回收站变化应用到目录树，并推进增量游标。现有全量刷新保留为兜底。

## Background / Evidence

- 上一个任务已使插件能调用 `changes.watch` 把通知注册到中转站；该任务已归档。
- 中转站已打通，能发出真实消息；样例见 `research/kafka-notification-contract.md`。
- 消息不包含 `fileId` / 文件名，只表示「有变化」；明细必须调用 `changes.list`。
- 插件已有 `tree_node` / `tree_meta`、增量写库、`tree.changed` 事件与 `gdrivestrm` 消费方，本轮复用。

## Requirements

- 新增 Kafka 消费配置：broker、topic、group、客户端标识及必要的认证参数；默认关闭。
- 消费端必须过滤：`provider=google-drive`、`resource_state != sync`、渠道归属匹配；重复消息幂等。
- 增量游标必须独立于 webhook 订阅 token；禁止每条消息重新 `getStartPageToken`。
- 每条（合并后的）通知触发一次 `changes.list` 增量同步，分页拉完后才推进游标。
- 正确应用变更：新增/修改/移动/重命名/回收站/删除；根目录范围外的变更忽略。
- 同步成功后发送 `tree.changed` 事件，载荷复用现有 `added/updated/removed` 契约。
- 同步失败或游标无效时不得推进游标；必要时回退全量刷新。
- 插件停用/重载时消费者线程能及时退出，不阻塞宿主。
- 本次不实现中转站或 Kafka 生产端；不修改 `gdrivestrm`；不重写全量刷新。

## Task Map

| 子任务 | 范围 | 依赖 |
| --- | --- | --- |
| `12-11-kafka-consumer-runtime` | Kafka 配置、消费者线程、消息校验/过滤、幂等、批量触发、offset 语义 | 无 |
| `12-11-changes-incremental-ingest` | `changes.list` 增量拉取、游标推进、目录树增删改移动、`tree.changed`、回退 | 需要 Kafka 运行时提供触发回调 |

父任务负责汇总两个子任务的接口约定与最终集成验收，不直接实现。

## Acceptance Criteria

- [ ] 开启 Kafka 消费并发送真实通知后，插件调用 `changes.list` 并只应用新增/变更的文件。
- [ ] 删除与移动/重命名能反映到目录树，不依赖全量刷新。
- [ ] 一次通知触发一次合并同步；突发多条消息不会并发重复拉取。
- [ ] 同步成功后游标推进；失败时游标保持不变，消息可重试。
- [ ] `tree.changed` 事件携带的 added/updated/removed 与目录树实际变化一致。
- [ ] 停用插件后消费者线程退出，无残留后台任务。
- [ ] 现有 gdrivetree 测试全部通过，新增逻辑有单测覆盖。

## Notes

- 技术方案待用户确认：Kafka 客户端库、`channel_token` 为空时的路由方式、文件夹移动/重命名的增量处理策略。
- 运行环境：MoviePilot V3 容器；Kafka 依赖是否预装需要确认。
