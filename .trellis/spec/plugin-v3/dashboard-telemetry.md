# Scenario: 插件详情页监控仪表盘与有界遥测日志

## 1. Scope / Trigger

适用于把 MoviePilot 插件详情页从「状态文本 + 列表」改为监控仪表盘，并为后台任务补充可观测状态。

触发条件：

- 详情页需要展示定时任务、Webhook、Kafka、增量同步等模块是否正常工作；
- 需要回答「最近一次入树是什么时候、怎么入的、为什么触发」；
- 需要在不改数据库表结构的前提下保存最近运行记录。

证据基线：`plugins.v3/gdrivetree` v1.4.2、MoviePilot V3.1.8、Vuetify 3.7.3。

## 2. 有界遥测日志

插件 data 使用三个独立键，读取失败时降级为空状态：

| 键 | 内容 | 上限 |
| --- | --- | --- |
| `ingest_status` | 最近入树事件 + 最近变更节点 | 事件 20 条、节点 100 条、单事件样例 50 条 |
| `strm_status` | 最近一次 `tree.changed` 发送结果 | 样例 10 条 |
| `scheduler_status` | 定时调度入口最近结果与累计次数 | 单条 |

### 2.1 `ingest_status`

```json
{
  "events": [{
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
  }],
  "recent_nodes": [{
    "time": "2026-12-11 18:00:01",
    "path": "/Movies/示例.mkv",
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
  }],
  "updated_at": "2026-12-11 18:00:02"
}
```

`recent_nodes` 的 `action`：

| action | 标签 |
| --- | --- |
| `added` | 新增 |
| `updated` | 更新 |
| `removed` | 删除 |
| `existing` | 已在树中（回退查询历史节点时使用） |

枚举必须稳定：

| trigger | 标签 |
| --- | --- |
| `manual` | 手动刷新 |
| `scheduler` | 定时刷新 |
| `fallback` | 增量回退全量 |
| `changes` | Kafka 变更 |
| `archive` | 归档入树 |
| `clear` | 清空数据 |

| mode | 标签 |
| --- | --- |
| `incremental` | 全量扫描 · 增量写库 |
| `replace` | 全量扫描 · 重建写库 |
| `changes` | 变更增量 |
| `archive` | 归档补录 |
| `clear` | 清空 |

规则：

1. 每个入树入口都要传播 trigger：手动、定时、回退、Kafka、归档、清空不能混用。
2. **只有实际发生新增/更新/删除时才写入事件。** 空通知、无变化刷新、刷新失败/中止不写入 `ingest_status`；失败通过 `tree_meta.error` 与页面异常告警展示，空通知通过 Kafka/增量同步卡片展示。
3. `replace` 模式只写事件与 `node_count`，不写 `recent_nodes`（避免把重建行当成新增）。
4. `clear` 事件的 `removed = node_count`、`full = true`，不写 `recent_nodes`。
5. 增量/变更/归档事件把新增、更新、删除节点写入 `recent_nodes`，单事件最多 50 条、总量最多 100 条。
6. 读取历史数据时过滤 0 变更事件；旧键 `recent_added` 兼容读取并归一化为 `action=added`。
7. 若 `recent_nodes` 为空，页面回退查询 `tree_node.created_at` 最新的 20 个节点，`trigger=history`、`action=existing`，显示“未记录来源”，并提示“监控日志没有逐条来源记录，无法确定具体触发方式”。
8. 读-改-写必须用独立 `threading.Lock` 串行化；写入失败只记日志，不影响主流程。
9. 所有字符串按上限截断（路径 1024、详情 512、错误 500、file_id 128）。

### 2.1.1 增量变更日志与跳过原因

- 收到 Kafka 通知后，INFO 日志输出 `changes.list` 返回条数及前 20 条变更摘要
  （`changeType`、`fileId`、`removed`、`name`、`mimeType`、`parents`、`trashed`）；
  超过 20 条时省略，DEBUG 可查看前 200 条。
- 应用后输出 `变更=N，新增/更新/删除` 与跳过原因统计。
- 跳过原因枚举必须稳定：

| reason | 标签 |
| --- | --- |
| `non_file` | 非文件变更 |
| `no_file` | 缺少文件元数据 |
| `no_id` | 缺少文件 ID |
| `outside_root` | 不在树根范围 |
| `not_in_tree` | 不在目录树中 |
| `unchanged` | 字段未变化 |
| `invalid_node` | 无效节点 |
| `invalid_payload` | 无效载荷 |

- `changes_cursor` 增加 `last_added` / `last_updated` / `last_removed` / `last_skip_counts`，
  仪表盘「增量同步」卡片展示「本次应用」与「跳过原因」。

### 2.2 `strm_status`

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

- `ok` 只表示 `eventmanager.send_event` 未抛异常，**不代表消费方处理成功**。
- 页面必须写「已提交事件总线（无消费回执）」，不能写「STRM 已处理」。
- 未开启或目标为空时不写该键。

### 2.3 `scheduler_status`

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

- `last_result`：`started` / `busy` / `error`。
- 只记录调度器入口，不记录手动刷新。
- `registered_at` 在首次注册服务时记录；宿主重复调用 `get_service()` 不应不断推后。

## 3. 页面布局契约

### 3.1 组件选择

- 只使用仓库中已有使用证据的组件：`VRow`、`VCol`、`VBtn`、`VChip`、`VTable`、`VAlert`、原生 `div/span/table`。
- 不使用未验证的 `VCard`、`VProgressLinear`、`VIcon` 等组件。
- 卡片：

```python
CARD_STYLE = (
    "height: 100%; width: 100%; padding: 12px 14px; border-radius: 12px; "
    "background: rgba(var(--v-theme-surface-variant), 0.35); "
    "border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity)); "
    "box-sizing: border-box;"
)
```

- 进度条用外层 `div` + 内层宽度百分比 `div`，颜色用 `rgb(var(--v-theme-success|warning|error|primary))`。
- 响应式栅格：`VCol cols=12 md=6 lg=4`；窄屏单列。
- 页面容器 `max-height: 72vh; overflow: auto;`，不要用固定高度 flex 列压扁卡片。

### 3.2 告警

- 删除常驻信息提示条。
- 只在插件停用、源配置不可用、最近刷新失败时显示一条 `VAlert`。
- `VAlert` 放在滚动容器内，样式加 `flex: 0 0 auto;`，避免被压扁。

### 3.3 空状态

- 无入树事件 / 无新增节点 / 无游标 / 未建立 Webhook 时显示明确文案，不堆叠 `-`。
- Kafka 配置错误优先于「未连接」展示。

## 4. 时间估算

```python
base = max(last_attempt_at, registered_at)
next_run = base + interval
stale = now > next_run + max(10 分钟, interval * 10%)
```

- 页面标注「预计下次触发」，不得声称是宿主调度器的精确时间。
- 刷新中、插件停用或定时刷新关闭时不显示超期告警。

## 5. Testing Required

1. 纯逻辑：空状态、事件/节点裁剪、枚举标签、下次触发估算、超期判断、STRM 全量信号。
2. 仪表盘结构：正常快照无 `VAlert`；异常时最多一条；六张卡片与「最新入树」存在；按钮 API 前缀正确。
3. 插件运行时：手动/定时/回退/Kafka/归档/清空分别写入正确 trigger；失败不写入事件；STRM 开关决定是否写状态。
4. `python -m py_compile` + `pytest tests/v3/gdrivetree` 通过。

## 6. Wrong vs Correct

### Wrong

```python
# 手动和定时共用同一个 trigger
self.start_refresh()
```

```python
# 把无回执的事件总线当成消费成功
text = "STRM 已处理通知"
```

```python
# 用全量重建的行填充 recent_nodes
if mode == "replace":
    status = append_recent_nodes(status, all_nodes, ...)
```

### Correct

```python
self.start_refresh(trigger="manual")
self.start_refresh(trigger="scheduler")
self.start_refresh(trigger="fallback")
```

```python
text = "已提交事件总线（无消费回执）"
```

```python
if mode == "replace":
    # 只写事件与 node_count，不写 recent_nodes
    ...
```
