# Scenario: Kafka 变更通知消费与增量入树

## 1. Scope / Trigger

适用于插件需要消费外部消息队列中的「Google Drive 有变化」通知，再调用
`changes.list` 拉取明细并增量更新本地目录树的场景。

触发条件：

- 已有 `changes.watch` 渠道把通知送到中转站，中转站转 Kafka；
- 需要独立于 webhook 订阅游标的增量同步；
- 需要处理新增/修改/删除/移动/重命名/回收站变化。

参考实现：`plugins.v3/gdrivetree/kafka_consumer.py`、`changes_ingest.py`。

## 2. 消息契约

```json
{
  "provider": "google-drive",
  "channel_token": "",
  "channel_id": "35207f16fa094c6ebf950bc0cc025dea",
  "resource_id": "...",
  "resource_uri": "https://www.googleapis.com/drive/v3/changes?pageToken=26089&...",
  "resource_state": "change",
  "message_number": 1277920,
  "channel_expiration": "...",
  "received_at": "..."
}
```

- 消息**不包含** `fileId` / 文件名；明细必须调用 `changes.list`。
- `resource_state == "sync"` 是订阅握手，不触发同步。
- `resource_uri` 中的 `pageToken` 可作为首次游标兜底。
- `message_number` 递增但不连续，不能用于判断漏消息。

## 3. 路由与幂等

- 过滤 `provider == "google-drive"`。
- 渠道归属：
  - 接受集合 = `webhook_state.channel_id` + `webhook_state.previous_channel_id`
    + 配置的额外 channel ID；
  - `channel_token` 非空且匹配时也接受。
- 幂等键：`channel_id + message_number`；内存 LRU + TTL（默认 1 小时）。
- 续期重叠期可能重复通知；重启后的重复由游标与 upsert 兜底。

## 4. 消费者运行时

- 插件目录声明 `requirements.txt`（`kafka-python>=2.0.2`），由 MoviePilot 依赖安装器自动安装；镜像不要求预装。
- 优先 `confluent_kafka`，缺失时回退 `kafka-python`；都缺失时状态报错、不启动。
- `enable.auto.commit=false`；回调成功后才提交 offset。
- 回调失败不提交，退避重试同一通知；期间不继续 poll，避免跳过。
- 短窗口（默认 500ms）合并突发消息，只触发一次同步。
- `max.poll.interval.ms` 设为 600000，容纳较大目录同步。
- 新消费组从 `earliest` 开始，避免插件停机期间的通知丢失。

## 5. 游标

独立插件数据键 `changes_cursor`，**不得覆盖** `webhook_state.page_token`：

```json
{"page_token": "", "updated_at": "", "last_sync_at": "", "last_error": "", "last_change_count": 0}
```

优先级：

1. `changes_cursor.page_token`
2. `webhook_state.page_token`
3. 通知 `resource_uri` 的 `pageToken`
4. `changes.getStartPageToken`（记录可能漏变更）

只有 `changes.list` 完整分页且写库成功后才推进游标；失败不前进。

## 6. changes.list

必须与订阅范围一致：

```text
pageToken, pageSize<=1000, includeRemoved=true,
supportsAllDrives=true, includeItemsFromAllDrives=true, spaces=drive
```

- 按时间顺序（旧→新）应用；分页结束取 `newStartPageToken`。
- 超过分页/变更上限时不应用半批，回退全量刷新。
- 410/无效游标回退全量刷新。

## 7. 树更新

- `removed=true`：按 `fileId` 删除；目录删除清理整棵子树。
- 文件存在：按 `fileId` upsert；父目录缺失时沿 `parents` 向上补建，最多 20 层。
- 根节点自身变化、快捷方式变化、快捷方式目标目录自身变化、父链不可达 → 回退全量刷新。
- 快捷方式目标目录下的普通文件变更：按 `shortcut_target_id` 把目标目录 ID 映射回快捷方式节点，
  使用快捷方式路径增量应用，不触发全量刷新。
- 目录移动/重命名：增量重写后代 `path` 与 `depth`。
- `trashed=true` 且未开启「包含回收站」→ 按删除处理。
- 成功后 `_recount_meta()` 并发送 `tree.changed`（`kind="changes"`）。

## 8. 回退全量刷新

以下情况回退：

- 游标 410/无效；
- 分页数或变更数超限；
- 父链不可达、根变化、快捷方式变化；
- 目录树尚无根节点。

回退由消费者回调触发；全量刷新成功后重新获取 `getStartPageToken` 并重置
`changes_cursor`。失败则保持旧游标，消息重试。

## 9. 并发与生命周期

- 增量同步与全量刷新共用刷新锁：全量运行中，增量返回失败让 Kafka 稍后重试。
- 消费者线程在 `init_plugin` 启动、`stop_service` 停止；调度器每 60 秒守护重启。
- Kafka 密码不写入插件数据、不写入日志。

## 10. 日志级别

- INFO：刷新/归档/Kafka 增量只输出汇总计数。
- DEBUG：逐条输出本次入树、更新、删除的节点路径与 `file_id`；单次最多 200 条，超出后提示省略数量。
- 通过宿主的插件日志级别设置切换，不新增配置项。
- 宿主用 `ContextVar` 绑定当前插件实例；刷新/归档/Kafka/Webhook 线程创建时必须 `contextvars.copy_context().run` 继承调用方上下文，否则日志级别过滤会回落到全局等级。

## 11. 验收

- 新增/修改/删除/移动/重命名/回收站变化正确反映到 `tree_node`。
- 一次通知只触发一次同步；失败不提交 offset。
- 游标失败不前进；回退后能恢复。
- `tree.changed` 的 added/updated/removed 与实际变化一致。
