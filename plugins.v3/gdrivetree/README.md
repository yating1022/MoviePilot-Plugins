# Google Drive 目录树（GDriveTree）

复用 [Google Drive 存储](../gdrivestorage/) 插件的 OAuth 配置，一次性拉取 Google Drive
文件元数据，在本地按根目录裁剪建树，并把目录树持久化到插件自有数据库。

## 功能

- **配置复用**：不重复授权。通过宿主公开方法 `get_config("GDriveStorage")` 读取
  `client_id`、`client_secret`、`refresh_token`、`root_folder_id`、`root_path` 等。
- **快速建树**：使用 Drive REST `files.list` 分页（每页最多 1000 条）全量拉取，
  再在本地按 `parents` 关系从根目录 BFS 裁剪，避免逐层递归造成的请求膨胀。
- **持久化**：节点存入插件自有表 `tree_node`，刷新状态与统计存入 `tree_meta`。
- **刷新方式**：详情页「立即刷新」+ 可配置间隔的定时刷新。
- **增量写库**：全量刷新后按 `file_id` 对比数据库，只删除缺失、插入新增、更新变化行。
- **归档增量**：监听整理完成事件，并定时对比宿主归档记录；通过 `archive_link` 表去重，
  把新归档到 Google Drive 的文件及其父目录增量加入目录树。归档目标存储同时识别
  `gdrive` 类型名、显示名与宿主系统存储实例 ID（`storage-xxx`）。归档名称与云端名称存在
  全角/半角标点、大小写、空白或零宽字符差异时，会取回目录子项做归一化匹配，
  唯一命中才采用云端真实名称；多个候选时报歧义并记录候选名。
- **STRM 联动**：可选中开启「通知 STRM 插件」，刷新/归档/清空后向指定插件发送
  `tree.changed` 事件，供 Google STRM 管理插件秒级增量生成 STRM。
- **变更通知订阅**：可选调用 Google Drive `changes.watch`，把变更通知注册到自建中转站，
  自动提前续期；通知只表示「有变化」，后续由 Kafka 消费者调用 `changes.list` 拉明细。
- **监控仪表盘**：详情页按模块展示定时刷新、STRM 通知、Webhook、Kafka、增量同步与目录树快照，
  并显示最近入树事件与最近变更节点；`/search` API 仍支持按名称/路径关键字搜索。

## 前置条件

1. MoviePilot V3（`>= 3.0.0`）。
2. 已安装、启用并完成 **GDriveStorage** 的 Google OAuth 授权。
3. GDriveStorage 的根目录配置（`root_folder_id` / `root_path`）就是本插件要抓取的树根。
   如果 GDriveStorage 使用共享盘或文件夹快捷方式，本插件会自动解析。
4. 使用 Kafka 消费时，插件目录的 `requirements.txt` 会由 MoviePilot 自动安装
   `kafka-python`；若宿主未执行自动安装，可在容器内手动执行
   `pip install kafka-python`。安装了 `confluent-kafka` 时会优先使用它。

## 配置项

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| 启用插件 | 关 | 插件总开关 |
| 定时刷新 | 关 | 注册 interval 定时任务 |
| 刷新间隔（小时） | 24 | 1–168 |
| 源插件 ID | `GDriveStorage` | 使用插件分身时填分身 ID |
| 包含回收站 | 关 | 开启后 `trashed` 文件也入库 |
| 每页节点数 | 20 | 节点分页 API（`/nodes/page`、`/search`）的每页大小 |
| 最大拉取页数 | 2000 | 每页最多 1000 条；超限中止 |
| 最大入库节点数 | 200000 | 超限中止并保留旧数据 |
| 全量刷新时增量写库 | 开 | 只删除缺失、插入新增、更新变化节点 |
| 监控归档记录增量入树 | 开 | 监听整理完成事件 + 定时对比归档记录 |
| 归档轮询间隔（分钟） | 5 | 1–1440 |
| 通知 STRM 插件 | 关 | 目录树变化后发送 `tree.changed` 事件 |
| STRM 插件 ID | `GDriveStrm` | 目标插件实例 ID；分身填分身 ID |
| 启用 Webhook 订阅 | 关 | 向 Google 注册 `changes.watch` 渠道 |
| 中转站 Webhook URL | 空 | 必须是公网 HTTPS，且证书被 Google 信任 |
| Webhook 路由 Token | 空 | 通过 `X-Goog-Channel-Token` 回传，用于 Kafka 路由与来源校验 |
| 渠道有效期（小时） | 24 | 1–168；Google 上限 7 天 |
| 提前续期（分钟） | 60 | 5–1440，且不超过有效期一半 |
| 检查周期（分钟） | 5 | 1–60；只在临期时真正调用 Google |
| 消费 Kafka 变更通知 | 关 | 消费中转站输出的 Google Drive 变更消息 |
| Kafka Brokers | 空 | 逗号分隔，例如 `kafka:9092` |
| Topic | 空 | 中转站输出变更通知的 topic |
| 消费组 | `gdrivetree` | Kafka group.id |
| 客户端 ID | `gdrivetree` | Kafka client.id |
| 额外接受的 Channel ID | 空 | 逗号分隔；兼容手动注册的渠道 |
| 安全协议 | `PLAINTEXT` | PLAINTEXT / SSL / SASL_PLAINTEXT / SASL_SSL |
| SASL Mechanism / 用户名 / 密码 | 空 | SASL 模式必填，密码不写日志 |
| 合并窗口（毫秒） | 500 | 突发消息合并为一次增量同步 |
| Poll 超时（毫秒） | 1000 | Kafka 单次轮询超时 |
| 变更最大页数 | 20 | `changes.list` 分页上限，超限回退全量 |
| 单次最大变更数 | 20000 | 超限回退全量刷新 |

## 详情页仪表盘

详情页不再显示常驻状态文本和节点分页表格，改为监控仪表盘：

| 卡片 | 内容 |
| --- | --- |
| 定时刷新 | 开关、间隔、上次调度时间与结果、预计下次触发、累计触发次数；超期时提示「疑似未生效」 |
| STRM 通知 | 开关、目标插件、最近发送时间、事件类型、新增/更新/删除数量、样例路径与错误 |
| Webhook | 开关、渠道、到期时间、剩余时长与进度条、pageToken、续期提前量、检查间隔 |
| Kafka | 开关、运行线程、连接状态、后端、topic、已处理/跳过、最近消息与触发时间 |
| 增量同步 | 游标状态、最近同步时间、最近拉取条数、本次应用数量、跳过原因、最近错误 |
| 归档增量 | 开关、轮询间隔、最近扫描时间、扫描/新增/失败、已处理/失败/待处理 |
| 目录树快照 | 节点/目录/文件、总大小、最大深度、页数、耗时、最后成功 |

「最新入树」区域展示最近 5 次**实际发生新增/更新/删除**的入树事件，以及最近 20 个变更节点，
包含时间、路径、动作（新增/更新/删除）、触发来源（手动刷新、定时刷新、增量回退全量、
Kafka 变更、归档入树、清空数据）与入树方式。空通知、无变化刷新和刷新失败不会占用
「最新入树」事件，只在 Kafka/增量同步或异常提示中体现。

如果监控日志为空（例如节点在日志功能上线前已入库），页面会回退查询目录树中
`created_at` 最新的 20 个节点，来源显示为「未记录来源」，并明确提示无法确定触发原因。

限制：

- 「预计下次触发」= max(上次调度时间, 服务注册时间) + 间隔，是估算值，不是宿主调度器的
  精确 `next_run_time`；超过预计时间 + 宽限期仍未触发时会提示「疑似未生效」。
- STRM 卡片只表示事件已提交宿主事件总线；事件总线没有消费回执，无法确认 GDriveStrm
  是否已消费或处理成功。
- 入树日志只保留最近记录（事件 ≤ 20 条、变更节点 ≤ 100 条），不支持按历史节点追溯来源。
- 全量重建模式（关闭增量写库）不会把全部节点记为「最近变更」，只记录事件与节点数。

## 抓取原理与限制

参考文章「方法三」的本质是：**一次性全量拉取 + 本地建树**。

- Drive 查询语言只有 `'<id>' in parents`（匹配直接子项），没有递归子树条件。
- 因此插件不能只请求某个子树；它先按根节点确定可枚举范围：
  - 根在共享盘内 → `corpora=drive&driveId=...`；
  - 其它情况 → `corpora=allDrives`，覆盖「我的云端硬盘」「共享给我」的文件夹和可访问的共享盘。
- 根目录下如果还有团队盘/共享文件夹快捷方式，插件会展开快捷方式指向的目录。
- 拉取完成后，只保留从根目录可达的节点入库，根子树之外的元数据会被丢弃。
- 如果账号里无关文件很多，全量拉取会变慢。可参考原文建议：单独开一个 Google
  账号，只把目标文件夹共享给它，再让 GDriveStorage 使用该账号授权。

## 数据表

- `tree_meta`：单行（`id=1`）保存刷新状态、根信息、统计、错误。
- `tree_node`：目录树节点快照。刷新成功时在**单事务**内按配置整体替换或增量更新；
  刷新失败/中止只更新 `tree_meta`，旧节点保持不变。
- `archive_link`：归档记录处理状态。`history_id` 去重，成功记 `done`，失败记 `failed`
  并累计重试次数（最多 3 次）。

## API

| 路径 | 参数 | 说明 |
| --- | --- | --- |
| `/refresh` | 无 | 启动后台刷新 |
| `/status` | 无 | 刷新状态与源配置状态 |
| `/nodes/page` | `{"page": 1}` | 节点分页 |
| `/search` | `{"keyword": "x", "page": 1}` | 按名称/路径搜索 |
| `/clear` | 无 | 清空节点并重置统计；刷新进行中会被拒绝 |
| `/archive/scan` | 无 | 立即扫描归档记录 |
| `/archive/status` | 无 | 归档增量处理状态 |
| `/webhook/status` | 无 | Webhook 渠道状态、到期时间与最近错误 |
| `/webhook/resubscribe` | 无 | 立即重建 Webhook 渠道 |
| `/kafka/status` | 无 | Kafka 连接、后端、处理/跳过计数与最近错误 |
| `/changes/status` | 无 | 增量游标、最近同步、变更数与错误 |

所有接口返回恰好三键 `{success, message, data}`。

## Webhook 变更订阅

开启后，插件调用 `changes.getStartPageToken` 获取游标，再用 `changes.watch` 把渠道注册到
「中转站 Webhook URL」。Google 发往中转站的是**空 body 的 POST**，Header 携带
`X-Goog-Channel-ID`、`X-Goog-Channel-Token`、`X-Goog-Resource-State`、
`X-Goog-Message-Number` 等；中转站需快速返回 `200/201/202/204/102`。

- 渠道不会自动续期：插件在到期前用新渠道 ID 重新注册，成功后停止旧渠道。
- `X-Goog-Channel-ID` 每次续期都会变；Kafka 消息应以 `X-Goog-Channel-Token` 作为稳定路由标识。
- 通知不包含文件 ID / 文件名，只表示「有变化」；后续消费者需用 `changes.list` 拉取明细。
- `pageToken` 只在首次订阅时获取并保存在插件数据 `webhook_state` 中，续期不会覆盖。
- 中转站 URL 必须是公网 HTTPS 且证书有效；内网 / NAS 无公网入口时不要启用。

## Kafka 变更消费

开启后，插件作为 Kafka 消费者接收中转站输出的变更通知，再调用 `changes.list` 拉取明细：

```text
Google 变更 → 中转站 → Kafka 消息 → 插件消费者
  → changes.list(pageToken) → 增量写 tree_node → 推进 changes_cursor → tree.changed
```

- Kafka 客户端优先 `confluent-kafka`，缺失时回退 `kafka-python`；`kafka-python` 已声明在插件目录 `requirements.txt`，由宿主自动安装。都缺失时状态 API 报错，不影响其他功能。
- 消息只表示「有变化」，不包含文件信息；插件按 `channel_id` / `channel_token` 过滤，`sync` 消息不触发。
- 幂等键为 `channel_id + message_number`；短窗口内的多条消息合并为一次同步。
- 增量游标独立于 `webhook_state.page_token`，失败不前进；游标失效、分页/变更超限、父链不可达或快捷方式变化时回退全量刷新。
- 同步成功后发送 `tree.changed`，载荷与全量刷新一致。
- 删除目录会清理子树；目录移动/重命名会增量重算后代路径。
- **快捷方式目标目录**：目录树里快捷方式的子节点 `parent_file_id` 指向快捷方式节点。增量同步会把
  快捷方式目标目录 ID 映射回快捷方式路径，因此团队盘目标目录下新增/修改/删除文件可以增量入树，
  不需要每次全量重建。快捷方式本身或目标目录自身发生变化时，仍回退全量刷新。

### 增量变更日志与跳过原因

收到 Kafka 通知后会调用 `changes.list`。INFO 日志会输出本次拉取到的变更条数，以及前 20 条
变更的摘要（`changeType`、`fileId`、`removed`、`name`、`mimeType`、`parents`、`trashed`）；
超过 20 条时其余条数会省略，DEBUG 级别可继续查看前 200 条。

应用变更后会输出类似：

```text
增量入树完成：变更=1，新增=0，更新=0，删除=0；跳过原因：不在树根范围=1
```

跳过原因统计也会写入 `changes_cursor` 并显示在「增量同步」卡片：

| 原因 | 含义 |
| --- | --- |
| 非文件变更 | `changeType != file` |
| 缺少文件元数据 | Change 中没有 `file` 对象 |
| 缺少文件 ID | `fileId` / `file.id` 为空 |
| 不在树根范围 | 变更文件不在配置的根目录子树内（`changes.list` 是账号级） |
| 不在目录树中 | 删除/进回收站的文件本来就不在树中 |
| 字段未变化 | 文件有变更，但插件跟踪的字段没有变化（如权限/描述） |
| 无效节点 | 缺少 `name` / `mimeType` 等必要字段 |
| 无效载荷 | Change 不是字典结构 |

## STRM 事件通知

开启「通知 STRM 插件」后，插件在以下时点通过
`EventType.PluginTriggered` 定向发送事件（`event_name = "tree.changed"`）：

- 全量/增量刷新成功写库后（`kind = "refresh"`）；
- 整理完成或归档轮询增量入树后（`kind = "archive"`）；
- 清空目录树后（`kind = "clear"`，`full = true`）。

事件 `data` 携带 `added` / `updated` / `removed` 节点明细；变更节点超过
2000 个或整体替换时只发送 `full = true` 的全量信号。目标是事件数据中的
`__mp_target_plugin_id`，只有该插件实例会收到。通知失败只记日志，不影响刷新。

## 常见错误

| 提示 | 处理 |
| --- | --- |
| 未找到插件 GDriveStorage 的配置 | 先启用并保存 GDriveStorage 配置 |
| 缺少 client_id/client_secret/refresh_token | 在 GDriveStorage 完成 OAuth 授权 |
| refresh_token 可能已失效 | 重新授权 GDriveStorage |
| 分页超过上限 / 节点数超过上限 | 缩小根目录范围，或调大 `max_pages` / `max_nodes` |
| 根目录不存在或无权限 | 检查 GDriveStorage 的根目录配置与共享盘权限 |
| 根目录不是文件夹 | 把 GDriveStorage 的 `root_folder_id` 指向文件夹，而不是文件 |
| 共享盘根解析失败 | 共享盘 ID 无效时不会再回退账号根；修正 `shared_drive_id` |
| 搜索结果不完整 | Google 返回 `incompleteSearch=true` 时本次刷新中止；缩小范围或重试 |
| 归档入树提示「云端未找到路径段」 | 归档文件名与云端名称存在全角/半角、空格、大小写等差异时，插件会自动做归一化匹配；仍失败时日志会给出该目录的候选名，按候选名修正即可。若提示「名称匹配存在歧义」，说明目录内有多个归一化后同名的文件（如 `A。mkv` 与 `A.mkv`），需手动清理其中一个 |
| 归档入树提示「目标文件不在云端（可能是整理时上传未真正完成）」 | 整理历史记录了「入库成功」，但 Google Drive 对应目录里并没有该文件。插件仍会把真实存在的上层目录补进树，并把该记录标为失败。常见原因是宿主整理时报出「元数据暂不可见，使用目标路径构造整理结果」——即上传未真正完成却按成功入库。请检查 GDriveStorage 上传日志并重新整理该文件 |

> `root_folder_id` 与 `shared_drive_id` 支持直接填文件夹分享链接或共享盘 URL，插件会自动提取纯 ID。

## 日志

- **INFO**：刷新、归档增量、Kafka 增量只输出汇总计数，行为与之前一致。
- **DEBUG**：额外逐条输出本次入树、更新、删除的路径与 `fileId`；单次最多 200 条，超出后提示省略数量。
- 日志级别由宿主「插件日志」设置切换为 INFO / DEBUG，无需改代码。

## 说明

- 本插件只读 Google Drive，不修改任何文件。
- 全量刷新仍保留为兜底；开启 Kafka 后，变更可按通知增量入树。
- 不下载文件内容；仅保存元数据。
