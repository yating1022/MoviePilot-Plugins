# GDriveTree 监控仪表盘 — 实施计划

## 0. 前置检查

- [ ] 确认当前分支与工作区：`git status --short`，不要提交 `.claude/`、`.trellis/` 之外的无关改动。
- [ ] 读取 `prd.md`、`design.md`、`research/code-map.md`。
- [ ] 确认不修改 `plugin_version`、`package.v3.json` 的 `version/history`。

## 1. 纯逻辑：telemetry.py

- [ ] 新建 `plugins.v3/gdrivetree/telemetry.py`，只依赖标准库。
- [ ] 定义常量：`INGEST_STATUS_KEY`、`STRM_STATUS_KEY`、`SCHEDULER_STATUS_KEY`、`MAX_EVENTS=20`、`MAX_RECENT_NODES=100`、`MAX_SAMPLE_PER_EVENT=50`、文本截断常量。
- [ ] 定义 `TRIGGER_LABELS`、`MODE_LABELS`、`SCHEDULER_RESULT_LABELS`。
- [ ] 实现 `empty_ingest_status()`、`parse_ingest_status(raw)`。
- [ ] 实现 `append_ingest_event(status, ...)`：最新在前、裁剪到 20 条、更新 `updated_at`。
- [ ] 实现 `append_recent_nodes(status, nodes, ...)`：支持 `dict` 与带属性的节点对象；每事件最多 50 条、总量最多 100 条、最新在前。
- [ ] 实现 `build_ingest_event(...)`、`build_node_sample(...)`、`trigger_label()`、`mode_label()`。
- [ ] 实现 `empty_scheduler_status()`、`parse_scheduler_status(raw)`、`merge_scheduler_run(...)`。
- [ ] 实现 `estimate_next_run(last_attempt_at, registered_at, interval_seconds, now)` 与 `is_scheduler_stale(...)`。
- [ ] 实现 `empty_strm_status()`、`parse_strm_status(raw)`、`build_strm_status(change, target, ok, error, time_text)`。
- [ ] 所有公开函数写类型注解与中文 docstring。
- [ ] 新建 `tests/v3/gdrivetree/test_telemetry.py`，覆盖 Design §9.1。

**验证**

```bash
python -m py_compile plugins.v3/gdrivetree/telemetry.py
pytest tests/v3/gdrivetree/test_telemetry.py -q
```

**回滚点 A**：仅新增文件，回滚删除即可。

## 2. 插件接入：状态与触发来源

### 2.1 初始化与状态键

- [ ] 在 `__init__.py` 导入 telemetry 常量与函数。
- [ ] `__init__` 新增 `self._telemetry_lock = threading.Lock()`、`self._scheduler_registered_at: Optional[datetime] = None`。
- [ ] 在 `get_service()` 注册刷新服务时设置 `self._scheduler_registered_at = datetime.now()`（不要替换锁）。

### 2.2 trigger 传播

- [ ] `start_refresh(self, trigger: str = "manual")`。
- [ ] `_run_refresh(self, stop_event, lock, trigger)`。
- [ ] `_save_snapshot(..., trigger: str = "manual")`。
- [ ] `api_refresh()` 调用 `start_refresh("manual")`。
- [ ] `refresh_from_scheduler()` 调用 `start_refresh("scheduler")`，按结果写 `scheduler_status`。
- [ ] `_run_changes_ingest()` 回退调用 `start_refresh("fallback")`。

### 2.3 入树记录

- [ ] 新增 `_record_ingest(trigger, change, *, mode, duration=0.0, detail="", error="")`：
  - 锁内读取/追加/裁剪/保存 `ingest_status`。
  - 0 新增/0 更新/0 删除且无全量计数时直接返回，不写事件。
  - `recent_nodes` 仅在 `mode in {"incremental", "changes", "archive"}` 且无错误时追加新增/更新/删除节点（动作分别为 added/updated/removed），单事件合计最多 50 条。
  - `replace` 模式不追加节点，`added=change.node_count_hint`。
- [ ] `_save_snapshot()` 成功路径记录事件：
  - `mode = "incremental" if self._incremental_write else "replace"`
  - `detail`：手动/定时/回退的说明。
- [ ] `_run_refresh()` 失败/取消只更新 `tree_meta.error`，不写入 `ingest_status`。
- [ ] `_run_changes_ingest()` 有变更时记录 `trigger="changes"`，detail 带 topic 与 channel 前缀；空变更不写事件，失败只更新游标错误。
- [ ] 新增 `_log_changes_received()`：INFO 输出拉取条数与前 20 条变更摘要，DEBUG 可看前 200 条。
- [ ] `_apply_changes(..., stats=...)` 统计 `non_file/no_file/no_id/outside_root/not_in_tree/unchanged/invalid_node/invalid_payload`。
- [ ] `changes_cursor` 增加 `last_added` / `last_updated` / `last_removed` / `last_skip_counts`；`merge_cursor` 支持 `applied` 与 `skip_counts`。
- [ ] 仪表盘「增量同步」卡片增加「本次应用」与「跳过原因」。
- [ ] `_tree_parent_context()` 支持按 `shortcut_target_id` 解析快捷方式目标目录；目标目录下的普通变更增量入树，目标目录自身变化回退全量。
- [ ] `_upsert_nodes(nodes, *, detail="")` 记录 `trigger="archive"`；更新 `scan_archive()` 与 `_handle_event_target()` 的调用。
- [ ] `api_clear()` 记录 `trigger="clear"` 事件。
- [ ] 新增 `_latest_tree_nodes(limit=20)`：`recent_nodes` 为空时按 `created_at desc` 回退查询，`trigger=history`、`action=existing`。

### 2.4 STRM 状态

- [ ] `_publish_tree_change()` 在发送成功/失败后调用 `_save_strm_status(change, ok, error)`。
- [ ] 未开启或目标为空时不写 `strm_status`。
- [ ] `_save_strm_status` 锁内读改写，异常只记 debug。

### 2.5 调度记录

- [ ] 新增 `_record_scheduler_run(result, error="")`，锁内读改写 `scheduler_status`。
- [ ] `refresh_from_scheduler()`：
  - `start_refresh` 返回 True → `started`
  - 返回 False → `busy`
  - 异常 → `error` 并保留原有日志/异常处理
- [ ] 调度记录不写 `ingest_status`。

**验证**

```bash
python -m py_compile plugins.v3/gdrivetree/__init__.py
pytest tests/v3/gdrivetree/test_plugin_runtime.py -q
```

**回滚点 B**：`__init__.py` 改动可用 `git diff` 单独回退；新 data 键不会被旧代码读取。

## 3. 纯逻辑：dashboard.py

- [ ] 新建 `plugins.v3/gdrivetree/dashboard.py`，只依赖标准库。
- [ ] 实现 `build_dashboard(snapshot, api_prefix) -> List[dict]`。
- [ ] 实现辅助函数：
  - `_overall_chip(status)`
  - `_card(title, chip, rows, progress=None, hint="")`
  - `_metric_row(label, value, title="")`
  - `_progress(percent, color)`
  - `_table(headers, rows)`
  - `_format_size`、`_format_seconds`、`_format_remaining`
- [ ] 卡片顺序：定时刷新、STRM 通知、Webhook、Kafka、增量同步、归档增量、目录树快照。
- [ ] 最新入树：最近 5 条事件摘要 + 最近 20 个节点表格 + 空状态。
- [ ] 只使用 `VRow/VCol/VBtn/VChip/VTable/div/span/table` 组件。
- [ ] 卡片高度 `height: 100%`，容器内部滚动。
- [ ] 新建 `tests/v3/gdrivetree/test_dashboard.py`，覆盖 Design §9.2。

**验证**

```bash
python -m py_compile plugins.v3/gdrivetree/dashboard.py
pytest tests/v3/gdrivetree/test_dashboard.py -q
```

**回滚点 C**：仅新增文件。

## 4. 重写 get_page()

- [ ] 新增 `_dashboard_snapshot()`：按 Design §6.1 组装，各子项独立 try/except。
- [ ] 新增 `_page_alert()`：只在插件停用/源配置不可用/最近刷新失败时返回一条 `VAlert`。
- [ ] `get_page()` 改为：

```python
warnings = self._page_alert()
snapshot = self._dashboard_snapshot()
return [{
    "component": "div",
    "props": {"style": "max-height: 72vh; overflow: auto; padding-bottom: 84px;"},
    "content": ([warnings] if warnings else []) + build_dashboard(snapshot, api_prefix),
}]
```

- [ ] 删除旧代码：所有 `_alert()` 信息块、节点分页表格、上一页/下一页、`_page_nodes()` 调用。
- [ ] 保留 `_alert` 仅用于异常提示，或改名 `_page_alert` 后删除旧 `_alert`。
- [ ] 操作按钮沿用 `_page_button()`；未启用时按钮 `disabled`。
- [ ] `get_page()` 整体 try/except，渲染异常时返回单条错误提示，避免 500。

**验证**

```bash
python -m py_compile plugins.v3/gdrivetree/__init__.py
pytest tests/v3/gdrivetree/test_plugin_runtime.py -q
```

**回滚点 D**：`get_page()` 单独回退，telemetry 数据仍保留但不展示。

## 5. 测试补齐

- [ ] 更新 `tests/v3/gdrivetree/test_plugin_runtime.py`：
  - 将 monkeypatch 的 `start_refresh` lambda 改为接受 `trigger="manual"`。
  - 新增：手动/定时/回退触发来源。
  - 新增：失败刷新不写入入树事件，`meta.error` 可见。
  - 新增：范围外变更写入 `last_skip_counts.outside_root`，日志包含跳过原因。
  - 新增：INFO 日志输出变更摘要（fileId/name/parents）。
  - 新增：STRM 开启/关闭时 `strm_status` 写入差异。
  - 新增：归档 `_upsert_nodes(detail=...)` 事件。
  - 新增：Kafka 变更事件。
  - 新增：清空事件。
  - 新增：`get_page()` 正常状态无 `VAlert`、无分页、包含“最新入树”。
- [ ] 检查契约测试是否需要补充新 data 键的空状态断言。
- [ ] 确认测试不发起真实 HTTP、不遗留线程。

**验证**

```bash
pytest tests/v3/gdrivetree -q
```

## 6. 文档与规范

- [ ] 更新 `plugins.v3/gdrivetree/README.md`：
  - 仪表盘卡片说明。
  - “预计下次触发”的估算方式与超期告警。
  - “已提交事件总线（无消费回执）”的限制。
  - 入树日志只保留最近记录，不提供历史溯源。
- [ ] 更新 `.trellis/spec/plugin-v3/page-api-envelope.md` 或新增 `dashboard-telemetry.md`：
  - 卡片布局使用 `div` + 主题 CSS 变量的安全写法。
  - 有界日志的键名、上限、trigger/mode 枚举。
  - 三键 envelope 与页面重载仍是硬约束。
- [ ] 不修改版本号；如需发版，等待用户明确指令。

## 7. 全量回归

```bash
python -m py_compile plugins.v3/gdrivetree/__init__.py plugins.v3/gdrivetree/telemetry.py plugins.v3/gdrivetree/dashboard.py
pytest tests/v3/gdrivetree -q
python -c "import json; json.load(open('package.v3.json', encoding='utf-8'))"
git diff --check
```

- [ ] 检查 `git diff` 中没有任何 `plugin_version` / `package.v3.json` 版本变更。
- [ ] 检查页面代码中不再出现常驻信息提示与节点分页。
- [ ] 检查新增状态键读写都有异常保护。
- [ ] 确认 `ingest_status` / `strm_status` / `scheduler_status` 在空数据下页面可渲染。

## 8. 交付说明

- [ ] 汇总改动文件、测试结果、未覆盖项（精确调度时间、STRM 回执）。
- [ ] 提醒用户：是否发版与版本号由用户决定。
