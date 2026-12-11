# GDriveStrm 元数据下载与生效目录过滤 — 技术设计

## 1. 现状与边界

当前同步主链路（`plugins.v3/gdrivestrm/__init__.py::_execute_locked`）：

```
读配置 → 校验内容模式/输出目录 → 判断输出目录/树是否变化 → read_snapshot / 事件载荷
       → build_targets / StrmSyncer.apply_changes
       → _persist(outcome) → _write_meta(...) → _notify_additions(...)
```

纯逻辑分层：

- `strm_mapper.py`：树文件 → `.strm` 目标（无宿主、无文件系统）。
- `strm_syncer.py`：目标 → 文件系统写入/删除（无宿主）。
- `strm_notify.py`：前缀解析/匹配、通知分组（无宿主）。
- `tree_source.py`：只读 GDriveTree 数据库。

设计必须保持这层边界：新增模块同样「纯逻辑 + 可注入传输层」，便于临时目录单测。

## 2. 目标链路

```
read_snapshot / event payload
   │
   ├─ path_scope.allowed(path, scopes) ── 未命中：added/updated 直接跳过
   │                                      removed 仍进入清理
   ├─ strm_mapper.build_targets(..., scopes=...)            → StrmTarget
   └─ metadata_mapper.build_metadata_targets(..., scopes=...) → MetadataTarget
   │
   ├─ StrmSyncer.full_sync / apply_changes      → SyncOutcome（现状）
   └─ MetadataSyncer.full_sync / apply_changes  → MetadataOutcome（新增）
   │
   ├─ _persist_strm(outcome)        （现状，表不变）
   ├─ _persist_metadata(outcome)    （新表）
   └─ _write_meta / _write_metadata_meta → 详情页
```

两种同步共享同一个后台工作线程与停止信号；先写 `.strm`，再下载元数据。元数据失败不回滚 STRM，也不把整次作业标记为失败。

## 3. 共享前缀语义（子任务 A）

新增 `path_scope.py`：

```python
parse_path_prefixes(raw: Any) -> Tuple[str, ...]
matches_path_prefix(path: str, prefixes: Iterable[str]) -> bool
```

- 实现直接迁移 `strm_notify.parse_source_prefixes` / `matches_source_prefix` 的现有逻辑，语义一字不改。
- `strm_notify.py` 改为从 `path_scope` 导入并保留原名符号，避免测试与外部引用断裂。
- 配置键：`scope_prefixes`（str），默认空。空 = 全部生效。
- 过滤点：
  - `build_targets(..., scopes=())`：对 `TreeFile.path` 做完整源路径匹配。
  - `StrmSyncer.apply_changes(..., scopes=())`：只过滤 `added` / `updated`；`removed` 必须继续清理，否则移出生效范围的旧文件永远删不掉。
- 配置从「有值」改为「空」或新增目录时，本次同步不会自动触发；由下一次定时/手动/事件同步按整树对账收敛。README 明确该行为。

## 4. 元数据下载（子任务 B）

### 4.1 模块

| 模块 | 职责 | 宿主依赖 |
| --- | --- | --- |
| `metadata_mapper.py` | 后缀解析、`TreeFile` → `MetadataTarget`、作用域过滤 | 无 |
| `gdrive_download.py` | OAuth 刷新、`files/{id}?alt=media` 流式下载、重试、原子写 | 无（传输层注入） |
| `metadata_syncer.py` | 目标集合对账、差量判断、清理、结果统计 | 无 |

### 4.2 数据模型（新表，不动 `strm_record`）

```python
class MetadataRecord(_PluginDBBase):
    __tablename__ = "metadata_record"
    id: int
    rel_path: str          # 唯一，相对输出根，保留原后缀
    source_file_id: str    # 索引
    source_path: str
    size: int
    modified_time: float   # 源 modifiedTime（epoch 秒）
    downloaded_at: datetime
    updated_at: datetime

class MetadataMeta(_PluginDBBase):
    __tablename__ = "metadata_meta"
    id = 1
    status: str
    last_started_at / last_finished_at / last_success_at
    target_count / record_count / added_count / updated_count / removed_count / skipped_count / error_count
    duration_seconds: float
    error: str
```

不向 `StrmMeta` 加列，避免宿主对既有表做迁移的不确定性。`get_database_models()` 追加两个模型。

### 4.3 差量规则

对一个 `MetadataTarget`：

1. 路径越界 / 含 `..` / 绝对路径 → error，跳过。
2. 有记录且 `size`、`modified_time` 一致且文件存在 → `skipped += 1`。
3. 有记录但源变化或文件缺失 → 下载覆盖 → `updated` 或 `added`。
4. 无记录但文件已存在：
   - 本地 size == 源 size → 接管为记录（`added`，不下载）。
   - 否则跳过并记 error（「未记录同名文件，未覆盖」），除非未来增加显式覆盖开关。
5. 下载使用固定短临时名 `.gdrivestrm-<uuid>.tmp` + `os.replace`，避免长文件名 `ENAMETOOLONG`。

### 4.4 下载客户端

- 复用 `GDriveStorage` 配置：`client_id` / `client_secret` / `refresh_token`。
- POST `https://oauth2.googleapis.com/token`，`grant_type=refresh_token`；access token 内存缓存，带过期安全余量。
- GET `https://www.googleapis.com/drive/v3/files/{id}`，参数 `alt=media&supportsAllDrives=true`，`Authorization: Bearer`。
- 429/500/502/503/504 重试 3 次，指数退避；401 强制刷新 token 后重试一次；其余直接失败。
- 并发：`ThreadPoolExecutor(max_workers=4)`；每个任务开始前检查停止信号；下载中按块检查。
- 快捷方式：使用 `TreeFile.shortcut_target_id or file_id`。

### 4.5 失败隔离

- 元数据阶段异常只写 `MetadataMeta.status=failed` 与错误摘要。
- `.strm` 结果照常持久化并写 `StrmMeta.status=success`；详情页分别展示。
- 授权配置缺失时跳过元数据阶段并给出可读提示，不影响 STRM（直链模式不需要授权的前提仍成立）。

## 5. 配置项增量

| 键 | 类型 | 默认 | 所属子任务 |
| --- | --- | --- | --- |
| `scope_prefixes` | str | 空（全部生效） | A |
| `metadata_enabled` | bool | `True` | B |
| `metadata_extensions` | str | `nfo jpg jpeg png webp srt ass ssa sub` | B |
| `source_plugin_id` | str | `GDriveStorage` | B |

旧配置缺少这些键时由 `_normalize_config` 补默认值；`get_form()` 默认值同步补齐。

## 6. 兼容性与回滚

- 新增表由宿主按 `get_database_models()` 自动建立；不改旧表结构，降级回旧版本时多出的表不影响运行。
- 回滚：回退插件文件即可；已下载的元数据文件属于记录内文件，旧版本不会清理，但也不影响 STRM。
- `scope_prefixes` 留空保持旧行为；`metadata_enabled` 默认开启会在升级后首次同步批量下载，README 需提示先用「生效目录」圈定媒体库。

## 7. 可观测性

详情页新增：

- 元数据状态行：状态、目标/记录数、新增/更新/删除/跳过/错误、耗时。
- 最近错误。
- 可选：分页表格「元数据路径 / 源路径 / 大小 / 更新时间」，与 STRM 表格分开或合并（实现时以页面高度可控为准）。

## 8. 测试策略

- 纯逻辑：前缀语义、后缀解析、路径裁剪、同名接管规则。
- 文件系统：临时目录全量/事件同步、清理、空目录回收、原子写、幂等。
- 下载客户端：注入 fake transport，覆盖 200/401/429/500、停止信号、半截临时文件清理。
- 契约测试：确认新增 API/配置键、`get_database_models` 包含新表、没有新增禁用 import。
