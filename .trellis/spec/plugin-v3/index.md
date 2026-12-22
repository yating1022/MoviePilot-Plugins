# MoviePilot V3 插件规范

> 本目录记录 MoviePilot V3 插件（`plugins.v3/<plugin>/__init__.py`）的宿主接口契约与实现约定。
> 证据基线：MoviePilot 主程序/前端 v3.1.8，Vuetify 3.7.3。

## 索引

| 文档 | 说明 |
| --- | --- |
| [Page API Envelope & Layout](./page-api-envelope.md) | 详情页（`get_page`）按钮 API 响应契约、页面事件刷新机制、Vuetify 布局陷阱 |
| [Custom Storage Backend](./storage-extension.md) | 通过插件注册自定义存储、`StorageOperSelection` 适配器、`get_module` 存储方法与严格查询语义 |
| [Plugin Database & Config Sharing](./plugin-database-and-config-sharing.md) | 通过 `get_config(plugin_id)` 复用其他插件配置、插件自有表、快照式刷新与后台线程/取消模式 |
| [Cross-plugin Events](./cross-plugin-events.md) | `EventType.PluginTriggered` 定向事件、载荷上限与 `tree.changed` 契约 |
| [Outbound Config Sync](./outbound-config-sync.md) | 向用户指定接口主动推送凭据/配置：定时+手动、非阻塞锁、四字段契约、2xx 判定与凭据安全 |
| [STRM Content Modes](./strm-content-modes.md) | `.strm` 内容模式（直链/本地路径）、路径前缀拼接契约、空前缀校验与切换重写语义 |
| [Archive Name Matching](./archive-name-matching.md) | 归档路径映射回目录树时的名称等价匹配：归一化层级、唯一命中、歧义拒绝与候选名错误输出 |
| [STRM Notification](./strm-notification.md) | 新增 STRM 后的媒体卡片通知：按剧集+季度分组、上限与汇总、海报来源、失败降级 |
| [STRM Scope Filtering](./strm-scope-filtering.md) | 生效目录/通知源路径前缀：完整源路径段匹配、整树与事件增量过滤、`removed` 仍清理 |
| [STRM Metadata Download](./strm-metadata-download.md) | 元数据下载：后缀白名单、OAuth 复用、差量/接管、原子写、重试、失败隔离与清理 |
| [Webhook Subscription](./webhook-subscription.md) | `changes.watch` 渠道注册/续期/停止、空 body 回调契约、稳定路由 Token 与 pageToken 语义 |
| [Kafka Change Consumer](./kafka-change-consumer.md) | 消费变更通知、独立游标、`changes.list` 增量入树、幂等/合并触发与全量回退 |
| [Dashboard Telemetry](./dashboard-telemetry.md) | 详情页监控仪表盘、有界遥测日志、触发来源传播、调度时间估算与无回执语义 |
| [Host Transfer Cancel](./host-transfer-cancel.md) | 请求取消宿主存储适配器的传输任务：`runtime_stop_state` 契约、分片边界生效、标记清理与降级 |
