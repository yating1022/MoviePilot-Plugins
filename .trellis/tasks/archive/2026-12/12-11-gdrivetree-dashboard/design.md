# GDriveTree 监控仪表盘 — 技术设计

## 1. 范围与目标

本设计覆盖 `plugins.v3/gdrivetree` 的三处改造：

1. 新增有界可观测状态（入树事件、最近变更节点、STRM 通知结果、定时调度记录）。
2. 在现有刷新/归档/增量入口中传播触发来源并落状态。
3. 重写 `get_page()` 为卡片仪表盘，移除常驻提示条与节点列表。

不修改数据库表结构，不引入新依赖，不调整版本号。

## 2. 模块边界

| 文件 | 职责 |
| --- | --- |
| `plugins.v3/gdrivetree/telemetry.py`（新增） | 纯逻辑：有界日志的解析/追加/裁剪、触发来源与方式标签、调度时间估算与超期判断、STRM 状态构造。不依赖 `app.*`，不访问数据库。 |
| `plugins.v3/gdrivetree/dashboard.py`（新增） | 纯逻辑：把页面快照字典渲染为 Vuetify 组件树。只使用仓库已验证的组件（`VRow/VCol/VBtn/VChip/VTable/VAlert`）和 `div` + 主题 CSS 变量。 |
| `plugins.v3/gdrivetree/__init__.py` | 采集数据、读写插件 data、触发来源传播、组装快照、调用 `dashboard.build_dashboard()`。 |
| `tests/v3/gdrivetree/test_telemetry.py`（新增） | 有界日志与调度估算单测。 |
| `tests/v3/gdrivetree/test_dashboard.py`（新增） | 仪表盘组件树结构单测。 |
| `tests/v3/gdrivetree/test_plugin_runtime.py` | 补充触发来源、STRM 状态、失败状态、页面结构回归。 |
| `.trellis/spec/plugin-v3/` | 沉淀仪表盘布局与有界日志契约。 |

依赖方向：`__init__.py` → `telemetry.py` / `dashboard.py` / `tree_events.py` → 标准库。两个新模块之间不互相依赖。

## 3. 插件 data 状态模型

三个新增键，全部通过 `save_data/get_data` 持久化。读取失败或旧版本缺失时返回空状态，页面按空状态渲染。

### 3.1 `ingest_status`

```json
{
  "events": [
    {
      "time": "2026-12-11 18:00:01",
      "trigger": "scheduler",
      "trigger_label": "定时刷新",
      "mode": "incremental",
      "mode_label": "全量扫描 · 增量写库",
      "kind": "refresh",
      "added": 12,
      "updated": 3,
      "removed": 1,
      "full": false,
      "node_count": 16,
      "duration_seconds": 148.5,
      "detail": "定时调度触发（间隔 6 小时）",
      "error": ""
    }
  ],
  "recent_nodes": [
    {
      "time": "2026-12-11 18:00:01",
      "path": "/Movies/示例 (2026)/示例.mkv",
      "file_id": "1AbC...",
      "is_dir": false,
      "size": 123456789,
      "action": "added",
      "action_label": "新增",
      "trigger": "changes",
      "trigger_label": "Kafka 变更",
      "mode": "changes",
      "mode_label": "变更增量",
      "detail": "Kafka topic=changes，channel=abcd1234"
    }
  ],
  "updated_at": "2026-12-11 18:00:02"
}
```

- `events`：最多 20 条，最新在前；0 变更事件与失败事件不写入，读取时也会过滤。
- `recent_nodes`：最多 100 条，最新在前；单个事件最多追加 50 条（新增+更新+删除合计）。
- `action`：`added` / `updated` / `removed` / `existing`，页面显示为新增/更新/删除/已在树中。
- 字符串统一截断：路径 1024、详情 512、错误 500、file_id 128。
- `trigger` 枚举与标签：

| trigger | 标签 | 入口 |
| --- | --- | --- |
| `manual` | 手动刷新 | `api_refresh()` |
| `scheduler` | 定时刷新 | `refresh_from_scheduler()` |
| `fallback` | 增量回退全量 | `_run_changes_ingest()` 回退分支 |
| `changes` | Kafka 变更 | `_run_changes_ingest()` 成功分支 |
| `archive` | 归档入树 | `_upsert_nodes()` |
| `clear` | 清空数据 | `api_clear()` |

- `mode` 枚举与标签：

| mode | 标签 |
| --- | --- |
| `incremental` | 全量扫描 · 增量写库 |
| `replace` | 全量扫描 · 重建写库 |
| `changes` | 变更增量 |
| `archive` | 归档补录 |
| `clear` | 清空 |

### 3.2 `strm_status`

```json
{
  "time": "2026-12-11 18:00:02",
  "ok": true,
  "target": "GDriveStrm",
  "kind": "refresh",
  "added": 12,
  "updated": 3,
  "removed": 1,
  "full": false,
  "node_count": 16,
  "sample": ["/Movies/示例.mkv"],
  "error": ""
}
```

- 只在 `_strm_notify=True` 且目标插件非空时写入。
- `sample` 最多 10 条；`full=True` 时为空，页面显示“全量信号（无逐条明细）”。
- `ok` 表示 `eventmanager.send_event` 未抛异常，不代表消费方处理成功。

### 3.3 `scheduler_status`

```json
{
  "registered_at": "2026-12-11 12:00:00",
  "last_attempt_at": "2026-12-11 18:00:00",
  "last_result": "started",
  "last_error": "",
  "run_count": 3,
  "updated_at": "2026-12-11 18:00:00"
}
```

- `registered_at` 为内存字段 `self._scheduler_registered_at`，在 `get_service()` 注册刷新服务时更新；只用于估算，不必持久化到 data（页面从内存读，进程重启后 `get_service()` 会重新设置）。
- `last_result`：`started` / `busy` / `error`。
- 只记录调度器入口，不记录手动刷新。

## 4. 触发来源传播

### 4.1 刷新

```python
def start_refresh(self, trigger: str = "manual") -> bool:
    ...
    args=(self._run_refresh, event, self._refresh_lock, trigger)
```

- `api_refresh()` → `start_refresh("manual")`
- `refresh_from_scheduler()` → `start_refresh("scheduler")`，并按返回值写 `scheduler_status`
- `_run_changes_ingest()` 回退 → `start_refresh("fallback")`
- `_run_refresh(stop_event, lock, trigger)` → `_save_snapshot(..., trigger=trigger)`

`_save_snapshot()` 在写库成功后：

```python
mode = "incremental" if self._incremental_write else "replace"
self._record_ingest(trigger, change, mode=mode, duration=duration)
self._publish_tree_change(change)  # 内部写 strm_status
```

- `incremental` 模式：把 `change.added` / `change.updated` / `change.removed` 以动作
  `added` / `updated` / `removed` 追加到 `recent_nodes`，单事件合计最多 50 条。
- `replace` 模式：只写事件，`added = change.node_count_hint`，不写 `recent_nodes`，`detail` 标注“全量重建，不记录逐条新增”。
- 空事件（新增/更新/删除均为 0 且无全量计数）直接返回，不写 `events`。

刷新失败/取消：不写入 `ingest_status`，只更新 `tree_meta.error`，由页面异常提示与目录树快照卡片展示。

### 4.2 Kafka 变更

`_run_changes_ingest()` 成功写游标后：

- `_log_changes_received()`：INFO 输出 `changes.list` 条数与前 20 条变更摘要
  （changeType/fileId/removed/name/mimeType/parents/trashed），DEBUG 可看前 200 条。
- `_apply_changes(..., stats=skip_stats)`：统计 `non_file` / `no_file` / `no_id` /
  `outside_root` / `not_in_tree` / `unchanged` / `invalid_node` / `invalid_payload`。
- `merge_cursor(..., applied=..., skip_counts=...)`：把 `last_added` / `last_updated` /
  `last_removed` / `last_skip_counts` 写入 `changes_cursor`，供仪表盘展示。
- INFO 日志输出“变更/新增/更新/删除 + 跳过原因”。

### 4.2.1 快捷方式目标目录

- 建树时快捷方式会被展开，其子节点的 `parent_file_id` 指向快捷方式节点，目标目录本身不入树。
- `_tree_parent_context()` 在 `file_id` 未命中时，按 `shortcut_target_id` 查快捷方式节点，
  返回快捷方式路径/文件 ID/深度。
- 目标目录下的普通文件变更使用该上下文增量入树，不再误判“不在树根范围”。
- 快捷方式自身、目标目录自身变化（改名/移动/删除/回收站）仍回退全量刷新，避免重复节点与路径不一致。

```python
detail = f"Kafka 通知 topic={self._kafka_settings.topic}"
channel = str(notification.get("channel_id") or "")
if channel:
    detail += f"，channel={channel[:8]}"
self._record_ingest("changes", change_set, mode="changes", detail=detail)
```

失败/回退时：
- 回退分支本身会调用 `start_refresh("fallback")`，由刷新路径记录事件；
- 其他失败只更新游标 `last_error`，不写入入树事件。

### 4.3 归档

`_upsert_nodes(nodes, *, detail: str = "")` 增加可选参数；提交后：

```python
change = change_from_nodes("archive", added=added, updated=updated)
self._record_ingest("archive", change, mode="archive", detail=detail)
self._publish_tree_change(change)
```

调用方：
- `scan_archive()`：`detail=f"归档记录 #{record.history_id} → {record.dest}"`
- `_handle_event_target()`：`detail=f"整理完成事件 → {path or file_id}"`

### 4.4 清空

`api_clear()` 成功后记录：

```python
self._record_ingest(
    "clear",
    full_signal("clear", deleted),
    mode="clear",
    detail=f"清空 {deleted} 条节点",
)
```

## 5. 并发与写入

- 新增 `self._telemetry_lock = threading.Lock()`，在 `__init__` 创建，`init_plugin` 不替换。
- `_record_ingest` 在锁内执行 `get_data → parse → append → trim → save_data`，避免刷新、归档、Kafka 并发丢事件。
- `_save_strm_status` 同样在锁内执行。
- telemetry 写入失败只记 debug 日志，不影响刷新/归档主流程。
- 单次写入 JSON 上限：事件 20 条、节点 100 条、每事件样例 50 条，估算 < 100 KB。

## 6. 页面快照与渲染

### 6.1 快照组装

`get_page()` 先调用 `_dashboard_snapshot()`，返回：

```python
{
  "enabled": bool,
  "source": {"configured": bool, "detail": str, "plugin_id": str},
  "meta": _meta_summary(meta),
  "scheduler": {
    "enabled": bool, "interval_hours": float,
    "status": {...}, "registered_at": str, "next_run_at": str, "stale": bool,
  },
  "strm": {"enabled": bool, "target": str, "status": {...}},
  "webhook": {
    "enabled": bool, "expiration_seconds": int,
    "check_interval_seconds": int, "renew_before_seconds": int,
    "state": {...state_summary...},
  },
  "kafka": {
    "enabled": bool, "topic": str, "status": {...}, "config_error": str,
    "runtime_alive": bool,
  },
  "changes": {"status": {...}},
  "archive": {
    "enabled": bool, "interval_minutes": int,
    "counts": {"done": int, "failed": int, "pending": int},
    "last_scan": {"time": str, "scanned": int, "processed": int, "failed": int, "error": str},
  },
  "ingest": {"events": [...], "recent_nodes": [...]},
  "actions": {"archive": bool, "webhook": bool},
}
```

所有子读取独立 try/except，单点失败返回空状态，不影响其它卡片。

### 6.2 页面结构

```
div (max-height: 72vh; overflow: auto; padding-bottom: 84px)
├─ 异常提示（最多一条 VAlert，仅异常时出现）
├─ 顶部操作区（VBtn：立即刷新 / 刷新仪表盘 / 扫描归档 / 重建 Webhook / 清空数据）
├─ 概览行（VRow：总状态、最后成功、节点数、总大小）
├─ 监控卡片（VRow，VCol cols=12 md=6 lg=4）
│   ├─ 定时刷新
│   ├─ STRM 通知
│   ├─ Webhook
│   ├─ Kafka
│   ├─ 增量同步
│   ├─ 归档增量
│   └─ 目录树快照
└─ 最新入树（全宽卡片）
    ├─ 最近 5 条事件摘要
    └─ 最近 20 个新增节点 VTable（时间 / 路径 / 来源 / 类型 / 大小）
```

### 6.3 组件安全策略

- 不使用仓库中未出现过的 `VCard/VProgressLinear/VIcon`。
- 卡片：`div` + 内联样式：
  `background: rgba(var(--v-theme-surface-variant), 0.35); border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); border-radius: 12px; padding: 12px 14px; height: 100%;`
- 进度条：外层 `div`（高 6px、圆角、浅色背景）+ 内层 `div`（宽度百分比、主题色）。
- 状态标签：`VChip`，`color` 取 `success/warning/error/info`，`variant=tonal`，`size=small`。
- 表格：沿用现有 `VTable` + sticky `thead` 模式。
- 长文本：`title` 属性保留全文，显示用省略号样式。

### 6.4 卡片内容

| 卡片 | 行内容 |
| --- | --- |
| 定时刷新 | 状态 chip；间隔；上次调度；上次结果；预计下次；超期警告 |
| STRM 通知 | 状态 chip；目标插件；最近发送；事件类型；新增/更新/删除；全量标记；样例路径；错误 |
| Webhook | 状态 chip；渠道；到期；剩余 + 进度条；pageToken；续期提前量；最近错误 |
| Kafka | 状态 chip（未开启/配置错误/未连接/已连接）；后端；topic；已处理/跳过；最近消息；最近触发；错误 |
| 增量同步 | 状态 chip（已保存/未建立/错误）；最近同步；最近变更；错误 |
| 归档增量 | 状态 chip（未开启/等待扫描/正常/扫描失败）；间隔；最近扫描；扫描/新增/失败；已处理/失败/待处理 |
| 目录树快照 | 节点/目录/文件；总大小；最大深度；页数；耗时；最后成功 |

### 6.5 空状态与异常

- 未启用：整体 chip “未启用”，操作按钮禁用，仍展示最近数据。
- 源配置不可用：一条 warning 提示，定时刷新卡片标注“源配置不可用”。
- 最近刷新失败：一条 warning 提示，包含时间与错误摘要。
- 无入树记录：最新入树区域显示“暂无入树记录，点击「立即刷新」生成目录树。”
- Webhook 过期/无渠道：红/黄 chip + “已过期/未建立”。
- Kafka 配置错误：优先显示配置错误，不显示“未连接”。

## 7. 调度时间估算

```python
base = max(last_attempt_at, registered_at)
next_run = base + interval
stale = now > next_run + grace
```

- `grace = max(10 分钟, interval * 10%)`，避免刷新任务耗时导致误报。
- 从未触发：`next_run = registered_at + interval`，页面显示“等待首次调度（预计 ...）”。
- 执行中（`meta.status == "running"`）：显示“刷新中”，不显示超期警告。
- 插件未启用或 `auto_refresh=False`：不计算、不告警。

## 8. 兼容与回滚

- 新增 data 键是附加状态；旧版本插件读到这些键会忽略，回滚无需清理。
- 既有 API 路径和响应 envelope 不变；只新增内部读取。
- 不修改表结构；回滚只需回退代码，数据库无需迁移。
- 页面渲染失败时 `get_page()` 捕获异常并返回单条错误提示，避免详情页 500。

## 9. 测试策略

### 9.1 纯逻辑

- `telemetry.parse_ingest_status(None/{})` 返回空结构。
- 追加 25 条事件只保留最新 20 条。
- 追加 3 批节点后 `recent_nodes` 最多 100 条且最新在前。
- 单事件最多 50 条（新增+更新+删除合计）。
- 0 变更事件在写入/读取时被过滤。
- 触发来源/方式/动作标签映射完整。
- `estimate_next_run`：有/无上次触发、注册时间兜底。
- `is_scheduler_stale`：正常、超期、运行中、未启用。
- `build_strm_status`：普通变更、全量信号、错误。

### 9.2 仪表盘结构

- 正常快照生成 7 个监控卡片 + 最新入树区块。
- 正常状态不包含 `VAlert`。
- 异常快照只生成 1 条 `VAlert`。
- 无入树数据时包含空状态文案。
- 所有按钮 `events.click.api` 以 `plugin/GDriveTree` 开头。

### 9.3 插件运行时

- `start_refresh("manual")` 后 `ingest_status.events[0].trigger == "manual"`。
- `refresh_from_scheduler()` 后 `scheduler_status.last_result == "started"`，且刷新事件 trigger 为 `scheduler`。
- 刷新失败只更新 `meta.error`，不写 `ingest_status`。
- `recent_nodes` 为空时回退查询 `tree_node` 最近入库节点，`trigger=history`、`action=existing`。
- `_run_changes_ingest` 空变更不写入 `changes` 事件；有变更时写入 trigger=`changes` 事件。
- `_publish_tree_change` 在 STRM 开启时写 `strm_status`，关闭时不写。
- 归档 `_upsert_nodes(detail=...)` 写入 trigger=`archive` 事件。
- `api_clear()` 写入 trigger=`clear` 事件。
- `get_page()` 正常状态下无 `VAlert`、无分页按钮，包含“最新入树”。

### 9.4 回归命令

```bash
python -m py_compile plugins.v3/gdrivetree/__init__.py plugins.v3/gdrivetree/telemetry.py plugins.v3/gdrivetree/dashboard.py
pytest tests/v3/gdrivetree -q
python -c "import json; json.load(open('package.v3.json', encoding='utf-8'))"
```

## 10. 实施顺序

1. 新增 `telemetry.py` + 单测。
2. 在 `__init__.py` 接入状态键、trigger 传播、STRM/调度/入树记录。
3. 新增 `dashboard.py` + 单测。
4. 重写 `get_page()`，删除旧提示条/表格代码。
5. 更新运行时测试与契约测试。
6. 更新 README 与 spec。
7. 全量回归。

## 11. 取舍与备选

| 方案 | 结论 |
| --- | --- |
| 给 `tree_node` 加 `ingest_source/ingest_at` | 可追溯任意节点，但需要 Alembic 迁移、改造所有写入路径，升级风险高；本任务不做。 |
| 只靠 `created_at` 推断 | 无法回答“为什么触发”，不满足需求。 |
| 读取宿主 APScheduler 精确下次触发 | 未通过公开 SDK 暴露，兼容性未知；使用估算 + 超期告警。 |
| 让 GDriveStrm 回写处理结果 | 需要改造另一个插件与事件契约，超出本次范围。 |
| 使用 `VCard/VProgressLinear` | 仓库无使用证据；用 `div` + 主题变量降低渲染风险。 |
