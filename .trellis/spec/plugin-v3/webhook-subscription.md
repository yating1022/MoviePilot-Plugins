# Scenario: Google Drive Webhook 变更通知订阅

## 1. Scope / Trigger

适用于需要**持续接收 Google Drive 变更通知**、但消费端位于自建中转站 / 消息队列的插件。

触发条件：

- 使用 Drive API v3 `changes.watch` 注册 `web_hook` 渠道；
- 需要通过 `X-Goog-Channel-Token` 做多实例路由；
- 需要在渠道过期前自动续期，或在插件停用时停止渠道。

证据基线：Google Drive API v3 `changes.watch` / `channels.stop` / `changes.getStartPageToken` 文档；参考实现 `plugins.v3/gdrivetree/`。

## 2. 渠道生命周期

```text
getStartPageToken → watch(新 channel id) → 有效期 → 到期前 watch(另一个新 id) → stop(旧 id)
```

规则：

1. `changes.watch` 的渠道**不会自动续期**。不传 `expiration` 时默认 1 小时，最大 7 天（604800 秒）。
2. 续期必须使用**新的、唯一的** channel id；Google 不会延长旧渠道。
3. 推荐顺序：先创建新渠道，成功后再 `channels.stop` 旧渠道。重叠期可能重复通知，由接收端幂等。
4. `channels.stop` 请求体为 `{"id": "...", "resourceId": "..."}`；旧渠道已过期返回 404/410 时按成功处理。
5. `X-Goog-Channel-ID` 每次续期都会变，**不得作为 Kafka/消息队列的稳定路由标识**。

## 3. 稳定路由

`changes.watch` 请求体可带可选 `token`（≤256 字符）：

```json
{"id": "<uuid>", "type": "web_hook", "address": "https://relay/hook", "token": "gdrivetree:main"}
```

Google 每次通知通过 `X-Goog-Channel-Token` 原样回传。接收端应把该值写入消息元数据，消费方据此过滤实例。

- Token 只用于路由与基础来源校验，不是强密钥；
- 续期时保持同一 Token，渠道 ID 变化不影响路由；
- 不要把 Token 明文写入普通日志。

## 4. 接收端契约

Google 发送的请求：

```http
POST <address>
Content-Type: application/json; utf-8
Content-Length: 0
X-Goog-Channel-ID: ...
X-Goog-Channel-Token: ...
X-Goog-Channel-Expiration: ...
X-Goog-Resource-ID: ...
X-Goog-Resource-URI: ...
X-Goog-Resource-State: sync | changed | ...
X-Goog-Message-Number: 1
```

- **请求体为空**，不要强制解析 JSON。
- 订阅成功后通常立即收到 `X-Goog-Resource-State: sync`、`X-Goog-Message-Number: 1`。
- 通知不包含 `fileId` / 文件名，只表示「有变更」；明细必须另调 `changes.list`。
- 接收端应快速返回 `200/201/202/204/102`；`500/502/503/504` 会被退避重试。
- 幂等键：`X-Goog-Channel-ID + X-Goog-Message-Number`；续期后渠道 ID 变化，键必须包含渠道 ID。

## 5. 游标 pageToken

- 首次订阅前调用 `changes.getStartPageToken`：
  - 用户级：不传 `driveId`，可带 `supportsAllDrives`；
  - 共享盘：传 `driveId` 与 `supportsAllDrives=true`。
- `pageToken` 只表示「获取之后发生的变更」，不能回补历史。
- 该游标要交给后续 `changes.list` 消费方；**续期时不得覆盖**，否则会漏掉两次续期之间的变更。
- 游标缺失时重新获取，并记录「可能漏变更」告警。

## 6. 订阅范围

- 用户级订阅：`changes.watch?pageToken=...&supportsAllDrives=true&includeItemsFromAllDrives=true`，覆盖 My Drive 与用户可访问的共享盘。
- 共享盘级订阅：传 `driveId`，不再传 `includeItemsFromAllDrives`。
- 订阅范围与 `getStartPageToken` 的范围必须一致。

## 7. 状态持久化

推荐保存在插件数据（非配置）中，字段：

```json
{
  "channel_id": "", "resource_id": "", "resource_uri": "",
  "expiration_ms": 0, "page_token": "", "config_fingerprint": "",
  "created_at": "", "renewed_at": "", "last_attempt_at": "", "last_error": ""
}
```

- `config_fingerprint` 覆盖 URL / Token / 共享盘范围，变化时重建渠道；
- 不持久化 Token 明文；
- 渠道到期判断使用 Google 返回的 `expiration`，不要用本地请求值。

## 8. HTTPS 与部署前提

- `address` 必须是公网可达的 HTTPS 地址，证书由公共 CA 签发并与主机名匹配；自签名证书会被拒绝。
- 内网 / NAS 部署没有公网入口时，不能使用推送式接口，应回退到 `changes.list` 轮询。
- 接收端必须快速返回；不要在回调线程里调用 `changes.list` 或做重活。

## 9. 参考实现

- `plugins.v3/gdrivetree/webhook_subscriber.py`：配置归一化、渠道 ID、状态与到期判断；
- `plugins.v3/gdrivetree/gdrive_tree_client.py`：`get_start_page_token` / `watch_changes` / `stop_channel`；
- `plugins.v3/gdrivetree/__init__.py`：后台维护线程、定时续期、停用清理、状态 API。
