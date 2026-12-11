# GDriveTree 仪表盘改造 — 代码地图与现状调研

## 1. 页面现状

- `plugins.v3/gdrivetree/__init__.py:3680` `get_page()`
  - 当前由 8 段 `VAlert` 文本 + `VTable` 节点分页 + 上/下一页按钮组成。
  - 所有信息平铺，没有模块级状态，也看不到“最近一次通知/最近入树来源”。
  - `_alert()`、`_page_button()`、`_text_cell()`、`_type_cell()` 位于 `3943-4014`。
- `plugins.v3/gdrivetree/__init__.py:3407` `get_api()`
  - 已注册 `/refresh`、`/status`、`/nodes/page`、`/search`、`/clear`、`/archive/scan`、`/archive/status`、`/webhook/status`、`/webhook/resubscribe`、`/kafka/status`、`/changes/status`。
  - 页面按钮事件统一走 `plugin/{class_name}{path}`。
- 页面 API envelope 必须恰好三键 `{success, message, data}`，见 `.trellis/spec/plugin-v3/page-api-envelope.md`。

## 2. 可复用的状态源

| 模块 | 状态来源 | 关键字段 |
| --- | --- | --- |
| 目录树快照 | `_load_meta()` 读 `TreeMeta` | status、last_started_at、last_finished_at、last_success_at、node/dir/file_count、total_size、max_depth、page_count、duration_seconds、error |
| 定时刷新 | `get_service()` 注册 interval 服务；`refresh_from_scheduler()` | 当前没有单独记录调度触发时间 |
| Webhook | `_load_webhook_state()` + `state_summary()` | channel_id、expires_at、remaining_seconds、page_token_present、last_error |
| Kafka | `_kafka_runtime.snapshot()` 或 `KAFKA_STATUS_KEY` | connected、backend、last_message_at、last_trigger_at、processed、skipped、last_error |
| 增量同步 | `_load_changes_cursor()` | page_token、last_sync_at、last_change_count、last_error |
| 归档 | `archive_status` + `ArchiveLink` 计数 | 最近扫描时间、扫描/处理/失败数量 |
| STRM 通知 | 无持久化，仅日志 | `_publish_tree_change()` 内 `eventmanager.send_event` |

## 3. 入树触发路径（需要补齐来源）

| 触发来源 | 入口 | 变更落点 |
| --- | --- | --- |
| 手动刷新 | `api_refresh()` → `start_refresh()` | `_run_refresh()` → `_save_snapshot()` |
| 定时刷新 | `refresh_from_scheduler()` → `start_refresh()` | 同上 |
| 增量回退全量 | `_run_changes_ingest()` finally 中 `start_refresh()` | 同上 |
| Kafka 变更 | `_on_kafka_change()` → `_run_changes_ingest()` | `_apply_changes()` → `change_from_nodes("changes", ...)` |
| 归档扫描/事件 | `scan_archive()` / `_on_archive_event()` → `_upsert_nodes()` | `_publish_tree_change(change_from_nodes("archive", ...))` |
| 清空 | `api_clear()` | `_publish_tree_change(full_signal("clear", deleted))` |

当前 `start_refresh()` 没有 trigger 参数，无法区分手动/定时/回退；`_upsert_nodes()` 也不知道归档记录 ID。

## 4. 变更集与通知

- `plugins.v3/gdrivetree/tree_events.py`
  - `TreeChangeSet(kind, added, updated, removed, full, node_count_hint)`
  - `change_from_nodes()` 在节点数超过 `MAX_EVENT_NODES=2000` 或 `full=True` 时只保留计数。
  - `full_signal()` 用于全量信号。
- `_publish_tree_change()`（`__init__.py:3049`）
  - `self._strm_notify` 关闭时直接 return；调用 `eventmanager.send_event(EventType.PluginTriggered, payload)`。
  - 事件总线没有回执，无法确认 GDriveStrm 已消费。
  - 目前只写日志，未保存“最近一次通知内容”。

## 5. 数据库与并发约束

- 表由宿主按 `get_database_models()` 建立；未声明 `get_database_migrations()` 时不会自动加列。
- 因此本任务不改 `tree_node` 表结构，新增状态全部写入插件 data（`save_data/get_data`）。
- 刷新、归档、Kafka 增量可能并发；telemetry 的读-改-写需要用独立 `threading.Lock` 串行化。
- 刷新锁、归档锁在 `__init__` 创建，`init_plugin` 不替换。

## 6. 页面可用组件（仓库内已有证据）

- 已在 `plugins.v3/gdrivetree`、`gdrivestorage`、`gdrivestrm` 中使用的组件：
  - `VRow` / `VCol`（响应式栅格）
  - `VBtn`（含 `prepend-icon`）
  - `VChip`（tonal 状态标签）
  - `VTable` / `thead` / `tbody` / `tr` / `th` / `td`
  - `VAlert`（本任务只保留异常时的紧凑提示）
- 未在仓库中使用过的组件（`VCard`、`VProgressLinear`、`VIcon` 等）不冒险引入；卡片与进度条用 `div` + Vuetify 主题 CSS 变量和内联样式实现。

## 7. 测试现状

- `tests/v3/gdrivetree/test_plugin_runtime.py`
  - 覆盖 `start_refresh()` 编排、失败保留旧节点、归档、Kafka/Webhook 状态等。
  - 多处 monkeypatch `start_refresh` 为无参 lambda；改为带 trigger 参数后需要同步更新。
- `tests/v3/gdrivetree/test_tree_events.py` 覆盖变更集载荷。
- 契约测试会检查 `get_api()` 三键 envelope。

## 8. 风险点

1. 全量重建模式（`incremental_write=False`）每次都删表重插，不能把全部行当作“新增”展示；只记录事件与计数，不写 recent_nodes。
2. 首次全量刷新可能新增数万节点；每个事件最多采样 50 条，recent_nodes 总量上限 100，避免插件数据膨胀。
3. 调度器精确 `next_run_time` 未通过公开 SDK 暴露；只能按“上次触发 + 间隔”估算，并做超期告警。
4. STRM 事件无回执；卡片文案必须写“已提交事件总线”，不能写“STRM 已处理”。
5. 插件停用后调度服务不再注册；卡片应显示“未开启”，不能误报“失效”。
