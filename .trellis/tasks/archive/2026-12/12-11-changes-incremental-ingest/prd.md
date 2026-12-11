# 实现 changes.list 增量入树与游标推进

## Goal

收到 Kafka 变更通知后，用独立增量游标调用 `changes.list` 拉取明细，把新增/修改/删除/移动/重命名/回收站变化正确应用到目录树，推进游标并发送 `tree.changed`。

## Requirements

- 独立游标状态（不得复用/覆盖 `webhook_state.page_token`）：
  - 优先读取消费端自己的 `page_token`；
  - 首次运行依次回退到 `webhook_state.page_token`、消息 `resource_uri` 的 `pageToken`；
  - 都缺失时调用 `getStartPageToken` 并记录「可能漏变更」告警。
- 调用 `changes.list`：
  - `pageToken` 必填；`pageSize` 取配置上限；
  - `includeRemoved=true`、`supportsAllDrives=true`、`includeItemsFromAllDrives=true`，与订阅范围一致；
  - 分页拉完后再持久化 `newStartPageToken`。
- 变更应用：
  - `changeType=file` 且 `removed=true`：按 `fileId` 删除节点；目录删除时同时删除子树。
  - 文件仍在：按 `fileId` 新增或更新；`trashed=true` 且未开启「包含回收站」时视为删除。
  - 移动/重命名：更新节点路径；目录变化时同步修正子树路径。
  - 父目录尚未入树：按 `parents` 向上补建可达目录，或回退全量刷新（策略待确认）。
  - 根目录范围外的变更忽略。
- 统计与事件：同步后重算 `tree_meta` 统计；发送 `tree.changed`（added/updated/removed），复用现有契约与上限。
- 可靠性：
  - 单页/总变更数超上限、游标失效、结构无法安全增量处理时，回退一次全量刷新；
  - 拉取或写库失败时不推进游标、不提交 Kafka offset；
  - 并发触发由上游合并，本子任务保证单实例串行。
- 不实现 Kafka 消费；不修改 gdrivestrm；不重写全量刷新。

## Acceptance Criteria

- [ ] 新增文件只插入对应节点，不触发全量刷新。
- [ ] 删除文件/目录后节点（及子树）消失，统计同步更新。
- [ ] 文件移动/重命名后路径正确，父子关系不变。
- [ ] 回收站文件按「包含回收站」配置决定保留或删除。
- [ ] 一次通知对应多条变更时按时间顺序应用，游标最终推进到 `newStartPageToken`。
- [ ] 拉取失败/写库失败时游标不前进，重试后不重复插入。
- [ ] 超过分页或节点上限、游标无效时能回退全量刷新。
- [ ] `tree.changed` 的 added/updated/removed 与实际变化一致。

## Notes

- 前置：`12-11-kafka-consumer-runtime` 提供触发回调；本子任务可先用假触发器独立开发。
- 文件夹移动/重命名的子树路径处理策略待用户确认：增量重算 vs 回退全量。
- 现有 `archive_source.py` / `tree_builder.py` / `tree_events.py` 可复用，但需避免与全量快照事务冲突。
