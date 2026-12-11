# 中转站 Kafka 消息契约

> 来源：用户提供的真实中转站消息样例（2026-12-11）。
> 结论：消息只是「有变化」信号，明细必须调用 `changes.list`。

## 1. 样例

```json
{
  "provider": "google-drive",
  "channel_token": "",
  "channel_id": "35207f16fa094c6ebf950bc0cc025dea",
  "resource_id": "JQZYyr2W5fm4qSylX7nUA-YBGII",
  "resource_uri": "https://www.googleapis.com/drive/v3/changes?alt=json&includeItemsFromAllDrives=true&pageToken=26089&supportsAllDrives=true",
  "resource_state": "change",
  "message_number": 1277920,
  "channel_expiration": "Sat, 12 Dec 2026 02:37:23 GMT",
  "received_at": "2026-12-11T02:58:42.936192Z",
  "raw_headers": {
    "x-goog-channel-expiration": "Sat, 12 Dec 2026 02:37:23 GMT",
    "x-goog-channel-id": "35207f16fa094c6ebf950bc0cc025dea",
    "x-goog-message-number": "1277920",
    "x-goog-resource-id": "JQZYyr2W5fm4qSylX7nUA-YBGII",
    "x-goog-resource-state": "change",
    "x-goog-resource-uri": "https://www.googleapis.com/drive/v3/changes?alt=json&includeItemsFromAllDrives=true&pageToken=26089&supportsAllDrives=true"
  }
}
```

## 2. 字段语义

| 字段 | 用途 |
| --- | --- |
| `provider` | 固定 `google-drive`，用于过滤其他来源消息 |
| `channel_token` | 注册渠道时传入的 Token；样例为空，说明该渠道未配置 Token |
| `channel_id` | 本次渠道 ID；续期会变化，不能作为跨续期的稳定路由键 |
| `resource_id` | Google 渠道资源 ID，停止渠道时使用 |
| `resource_uri` | **包含 `pageToken=26089`**，即注册 `changes.watch` 时传入的游标 |
| `resource_state` | `change` 表示有变更；`sync` 是订阅握手 |
| `message_number` | 渠道内消息序号，递增但不连续；用于幂等 |
| `channel_expiration` | 渠道到期时间，可用于判断订阅是否过期 |
| `received_at` | 中转站接收时间（UTC） |

## 3. 关键结论

1. 消息**没有** `fileId`、文件名、删除标志；必须调用 `changes.list` 获取明细。
2. `resource_uri` 里的 `pageToken=26089` 是注册渠道时的游标，可作为消费端首次游标的兜底来源。
3. 样例 `channel_token` 为空：
   - 说明该渠道注册时没有配置 `webhook_token`；
   - 消费端不能只依赖 Token 路由，需要支持 `channel_id` 匹配；
   - 后续建议配置非空 `webhook_token`，中转站需把它透传进 Kafka 消息。
4. `resource_state=sync` 是订阅握手，不应触发 `changes.list`。
5. 续期重叠期可能出现重复消息；幂等键使用 `channel_id + message_number`。
6. 一次通知可能对应多条变更；消费端应合并触发，避免每条消息都全量拉取。
7. `message_number` 不应作为「是否漏消息」的判断依据。

## 4. 消费端必须区分

```text
sync                    → 握手，忽略（最多记录订阅已生效）
change / changed / ...  → 视为「有变化」，触发 changes.list
```

其他 `resource_state` 值（`add/remove/update/trash/untrash`）也按「有变化」处理，不做严格枚举校验。

## 5. 游标来源优先级

1. 插件独立的增量游标 `changes_cursor.page_token`（消费端推进后的最新值）；
2. 订阅状态 `webhook_state.page_token`（首次订阅时保存）；
3. 消息 `resource_uri` 的 `pageToken` 查询参数；
4. 以上都缺失时才调用 `changes.getStartPageToken`，并记录「可能漏变更」。

**不得**在每次收到消息时重新 `getStartPageToken`，否则会跳过通知与消费之间的变更。

## 6. 仍未确认

- Kafka 客户端库与容器依赖；
- Kafka broker / topic / group 的配置形态；
- `channel_token` 为空时的路由策略（channel_id 匹配 vs 接受全部 google-drive 消息）。
