# 推送式变更接口调研

> 调研日期：2026-12-11
> 结论：两种推送方式都要求公网可达的 HTTPS 回调；典型自部署 MoviePilot 不满足，默认不采用。

## 1. `changes.watch`（Drive API v3）

- 方法：`changes.watch`
- 端点：`POST https://www.googleapis.com/drive/v3/changes/watch?pageToken={startPageToken}`
- 请求体 `Channel`：

| 字段 | 要求 |
| --- | --- |
| `id` | 唯一渠道标识，最大 64 字符 |
| `type` | 固定 `web_hook` |
| `address` | HTTPS 回调地址 |
| `token` | 可选，最大 256 字符，回显在 `X-Goog-Channel-Token` |
| `expiration` | 可选，Unix 毫秒时间戳 |

- 响应：`Channel`（`id`、`resourceId`、`resourceUri`、`expiration`）。
- 回调要求：
  - 必须是 HTTPS，证书有效；自签名、不受信、吊销或主机名不匹配都会被拒绝。
  - 需快速返回 `200/201/202/204/102`；否则 Google 会重试。
- 通知语义：请求体为空（`Content-Length: 0`），只表示「有变更」；收到后仍要调用 `changes.list` 拉取明细。
- 回调头：
  - 必带：`X-Goog-Channel-ID`、`X-Goog-Message-Number`、`X-Goog-Resource-ID`、`X-Goog-Resource-State`、`X-Goog-Resource-URI`
  - 可能带：`X-Goog-Changed`、`X-Goog-Channel-Expiration`、`X-Goog-Channel-Token`
- 有效期：`changes` 最大 604800 秒（7 天），缺省 3600 秒；**无自动续期**，需在到期前用新的 `id` 重新 `watch`。
- Scope：Drive 系 scope 之一，`drive` 即可。

## 2. Google Workspace Events API

- 方法：`subscriptions.create`
- 端点：`POST https://workspaceevents.googleapis.com/v1/subscriptions`
- `targetResource`：
  - `//drive.googleapis.com/files/{FILE}`
  - `//drive.googleapis.com/drives/{DRIVE}`
- Drive 文件事件类型：

```text
google.workspace.drive.file.v3.created
google.workspace.drive.file.v3.moved
google.workspace.drive.file.v3.contentChanged
google.workspace.drive.file.v3.deleted
google.workspace.drive.file.v3.trashed
google.workspace.drive.file.v3.untrashed
google.workspace.drive.file.v3.renamed
```

- 订阅生命周期：
  - 不含资源数据：最长 7 天
  - 含资源数据：最长 4 小时
  - 到期自动删除；通过 `subscriptions.patch` 更新/续期
  - 其他方法：`get`、`list`、`delete`、`reactivate`
- 权限：订阅者需对目标文件/共享盘有权限；文档表述允许 Google Workspace 账户或 Google 账户授权。
- 限制：共享盘根目录的变更不会触发事件。

## 3. 与拉取式的配合

两种推送方式都只是「触发器」，真正的变更明细仍来自 `changes.list`：

```text
changes.watch / subscriptions → 收到变更信号 → changes.list(pageToken) → 更新 token
```

因此推送层的价值是降低轮询频率，而不是替代拉取层。

## 4. 部署可行性（MoviePilot 场景）

- MoviePilot 插件通常跑在 NAS/内网容器中，没有稳定公网域名与有效证书。
- 推送式接口要求 Google 能主动访问回调 URL；内网地址、非 443 端口、自签名证书均不可行。
- 即使具备公网入口，还需处理渠道/订阅续期、回调幂等、重放与安全校验。
- 结论：**默认不采用推送式**；若未来支持外网回调，可作为可选加速层，核心同步仍用 `changes.list` 轮询。

## 5. 来源

- https://developers.google.com/workspace/drive/api/reference/rest/v3/changes/watch
- https://developers.google.com/workspace/drive/api/guides/push
- https://developers.google.com/workspace/events/guides/events-drive
- https://developers.google.com/workspace/events/reference/rest/v1/subscriptions
- https://developers.google.com/workspace/events/reference/rest/v1/subscriptions/create
