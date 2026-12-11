# 技术设计：changes.watch 订阅与续期

## 1. 边界

本任务只负责「让 Google 把变更通知持续发到中转站」，不负责消费通知、不拉取变更明细。

```text
GDriveTree 插件
  ├─ WebhookManager（本任务）
  │    ├─ changes.getStartPageToken
  │    ├─ changes.watch（注册/续期）
  │    └─ channels.stop（停止旧渠道）
  └─ Kafka 消费者（后续任务）
       └─ changes.list(page_token) → 更新目录树
```

## 2. 组件与文件

| 文件 | 职责 |
| --- | --- |
| `plugins.v3/gdrivetree/gdrive_tree_client.py` | 新增 `get_start_page_token()`、`watch_changes()`、`stop_channel()`；复用现有 OAuth 与重试 |
| `plugins.v3/gdrivetree/webhook_subscriber.py`（新增） | 无宿主依赖：配置归一化、URL 校验、渠道 ID、状态序列化、到期判断 |
| `plugins.v3/gdrivetree/__init__.py` | 配置表单、后台维护线程、定时服务、状态/重建 API、页面摘要、停用清理 |

## 3. Google 契约

### 3.1 取游标

```http
GET /drive/v3/changes/startPageToken?supportsAllDrives=true
```

响应 `startPageToken`。只在没有已保存 `page_token` 时调用。

### 3.2 注册/续期

```http
POST /drive/v3/changes/watch
  ?pageToken={page_token}
  &supportsAllDrives=true
  &includeItemsFromAllDrives=true
```

```json
{
  "id": "<uuid4 hex>",
  "type": "web_hook",
  "address": "<webhook_url>",
  "token": "<webhook_token>",
  "expiration": "<now_ms + expiration_seconds * 1000>"
}
```

响应 `id`、`resourceId`、`resourceUri`、`expiration`。以响应 `expiration` 为准。

### 3.3 停止旧渠道

```http
POST /drive/v3/channels/stop
```

```json
{"id": "<old channel id>", "resourceId": "<old resource id>"}
```

Google 要求续期使用新的 channel id；先建新、再停旧，重叠期由中转站按 `channel_id + message_number` 去重。

## 4. 配置

| 字段 | 默认 | 约束 |
| --- | --- | --- |
| `webhook_enabled` | false | 开关 |
| `webhook_url` | "" | 空或 `https://` |
| `webhook_token` | "" | ≤256 字符，作为 Kafka 稳定路由标识 |
| `webhook_expiration_hours` | 24 | 1～168 |
| `webhook_renew_before_minutes` | 60 | 5～1440，且不超过有效期一半 |
| `webhook_check_interval_minutes` | 5 | 1～60 |

## 5. 状态模型

插件数据键：`webhook_state`。

```json
{
  "channel_id": "",
  "resource_id": "",
  "resource_uri": "",
  "expiration_ms": 0,
  "page_token": "",
  "config_fingerprint": "",
  "created_at": "",
  "renewed_at": "",
  "last_attempt_at": "",
  "last_error": ""
}
```

- `page_token` 只在首次订阅获取；续期不得覆盖。
- `config_fingerprint = sha256(url | token)[:16]`。
- `webhook_token` 不落盘，续期时从当前配置读取。
- `last_error` 持久化，便于页面与 API 展示。

## 6. 运行时流程

### 6.1 启动

`init_plugin`：

- 归一化配置，设置运行时字段；
- 若启用且 webhook 开启：启动 daemon 线程执行一次 maintain；
- 若停用或 webhook 关闭且存在渠道状态：启动 daemon 线程执行 teardown；
- 不在 `init_plugin` 内同步调用网络。

### 6.2 定时

`get_service` 在 webhook 开启时注册 `GDriveTreeWebhook` interval 服务：

- 每 `check_interval` 秒触发；
- 本地判断：无渠道、渠道过期、配置指纹变化、进入续期窗口时才调用 Google；
- 非阻塞锁：已有任务运行则跳过本轮。

### 6.3 维护决策

```text
state 无 channel            → subscribe
fingerprint 与当前配置不同  → subscribe（并停止旧渠道）
now >= expiration           → subscribe（并停止旧渠道）
expiration - now <= renew_before → subscribe（并停止旧渠道）
否则                        → no-op
```

订阅失败：保留旧状态，只更新 `last_attempt_at` / `last_error`，下轮重试。

### 6.4 停用

`init_plugin` 检测到停用或 webhook 关闭：

- 有 `resource_id` → 调 `channels.stop`；
- 成功或返回 404 → 清理 `webhook_state`；
- OAuth 不可用 → 保留状态并记录错误，渠道自然过期。

## 7. 并发与生命周期

- `self._webhook_lock`：非阻塞获取，避免重复订阅；
- `self._webhook_stop_event`：`stop_service` 设置并 join，线程内网络调用可中止；
- 复用 `GDriveTreeClient` 的 OAuth 刷新与 429/5xx 退避；
- 每次维护创建独立客户端，任务结束 `close()`。

## 8. API 与页面

- `/webhook/status`：返回开关、URL、渠道 ID、到期时间、剩余秒数、`page_token` 是否存在、上次续期、`last_error`；不返回 Token 与 `page_token` 明文。
- `/webhook/resubscribe`：强制重建渠道，便于验证中转站。
- 页面：webhook 开启时增加一条状态告警和「重建 Webhook」按钮。

## 9. 兼容与回滚

- 不改现有 `files.list` 全量刷新、归档增量、事件契约。
- 新配置字段缺省关闭，老配置行为不变。
- 回滚：关闭 `webhook_enabled` 即停止渠道；删除新增文件与配置字段可完全恢复。

## 10. 风险

| 风险 | 处理 |
| --- | --- |
| 中转站 URL 不可达 / 证书非法 | Google 拒绝注册，记录 `last_error` |
| 续期失败导致渠道过期 | 提前 1 小时续期，每 5 分钟重试 |
| 状态写盘失败 | 记录日志；下一轮重建，旧渠道自然过期 |
| 本地状态丢失 | 重新取 `startPageToken`，消费方可能漏变更，记录告警 |
| 续期重叠重复通知 | 中转站按 `channel_id + message_number` 幂等 |
| 网络重试导致渠道注册幂等性缺失 | 注册成功后响应丢失时可能留下孤儿渠道；渠道到期自然失效，记录日志 |
