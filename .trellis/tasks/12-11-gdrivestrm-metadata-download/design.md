# 元数据下载 — 技术设计

## 1. 模块与依赖边界

| 模块 | 职责 | 宿主/网络 |
| --- | --- | --- |
| `metadata_mapper.py` | 后缀解析、作用域过滤、`MetadataTarget` 构建 | 无 |
| `gdrive_download.py` | token 刷新、流式下载、重试、原子写 | 延迟导入 httpx2/httpx，可注入传输层 |
| `metadata_syncer.py` | 对账、差量、清理、并发、统计 | 无 |
| `__init__.py` | 配置、表、调度、持久化、详情页 | 宿主 |

与子任务 A 的契约：`build_metadata_targets(..., scopes=())` 使用 `path_scope.matches_path_prefix`；事件 `added/updated` 过滤，`removed` 仍清理。

## 2. 数据模型

```python
class MetadataRecord(_PluginDBBase):
    __tablename__ = "metadata_record"
    id: Mapped[int]                       # PK
    rel_path: Mapped[str]                 # String(2048), unique, index
    source_file_id: Mapped[str]           # String(128), index
    source_path: Mapped[str]              # String(2048)
    size: Mapped[int]                     # BigInteger
    modified_time: Mapped[float]          # Float
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]

class MetadataMeta(_PluginDBBase):
    __tablename__ = "metadata_meta"       # 固定 id=1
    id: Mapped[int]
    status: Mapped[str]
    last_started_at / last_finished_at / last_success_at: Optional[datetime]
    target_count / record_count / added_count / updated_count /
    removed_count / skipped_count / error_count: Mapped[int]
    downloaded_bytes: Mapped[BigInteger]
    duration_seconds: Mapped[float]
    error: Mapped[Text]
    updated_at: Mapped[datetime]
```

`get_database_models()` 返回四个模型。不改 `strm_record` / `strm_meta`。

## 3. 映射

```python
DEFAULT_METADATA_EXTENSIONS = "nfo jpg jpeg png webp srt ass ssa sub"

parse_metadata_extensions(raw) -> FrozenSet[str]
    # 与 parse_extensions 同风格；永远剔除 strm

@dataclass(frozen=True, slots=True)
class MetadataTarget:
    rel_path: str
    source_file_id: str
    source_path: str
    size: int
    modified_time: float
    shortcut_target_id: str

build_metadata_targets(
    files, root_path, extensions, *, scopes=(),
) -> Dict[str, MetadataTarget]
```

- `relative = strip_root_path(path, root_path)`；`is_safe_rel_path`。
- 落盘相对路径 = `shorten_rel_path(relative)`（保留原后缀；超长名按现有规则截断）。
- `source_file_id` 保留节点自身 ID；下载时用 `shortcut_target_id or file_id`。
- 同一路径同名冲突按 `rel_path` 去重（后写覆盖），与 STRM 行为一致。

## 4. 下载客户端

```python
class GDriveDownloadError(Exception): ...
class GDriveDownloadAuthError(GDriveDownloadError): ...

class GDriveDownloadClient:
    def __init__(self, client_id, client_secret, refresh_token,
                 timeout=60.0, transport=None): ...
    def refresh_access_token(self, force=False) -> str: ...
    def download(self, file_id: str, target: Path,
                 stop_event=None, max_bytes=None) -> int: ...
    def close(self): ...
```

- token：`POST https://oauth2.googleapis.com/token`，`grant_type=refresh_token`；内存缓存 + expires_in 安全余量。
- 下载：`GET https://www.googleapis.com/drive/v3/files/{quote(id)}`，`alt=media&supportsAllDrives=true`，300s 超时。
- 重试：429/500/502/503/504 最多 3 次，指数退避 1s/2s/4s；401 强制刷新后重试一次。
- 原子写：目标目录下 `.gdrivestrm-meta-<uuid>.tmp` → `os.replace`；失败删除临时文件；不拼接原文件名。
- 停止信号：连接前、每个 1MB 块后检查；停止时抛 `InterruptedError`。
- `max_bytes`：可选保护，超过源 `size` 的 110% + 1MB 时中止并告警（防异常响应撑爆磁盘）。

## 5. 同步器

```python
@dataclass
class MetadataOutcome:
    added: List[MetadataRecordData]
    updated: List[MetadataRecordData]
    removed: List[str]
    skipped: int
    errors: List[str]
    cancelled: bool
    downloaded_bytes: int

class MetadataSyncer:
    def __init__(self, root: Path, downloader, *,
                 cleanup=True, max_workers=4, stop_event=None): ...
    def full_sync(targets, records) -> MetadataOutcome: ...
    def apply_changes(added, updated, removed, *,
                      root_path, extensions, records, scopes=()) -> MetadataOutcome: ...
```

差量判定（`_ensure`）：

1. 路径越界 → error。
2. 记录存在且 size/modified_time 一致且文件存在 → skipped。
3. 记录存在、源变化或文件缺失 → 下载 → updated/added。
4. 无记录但文件存在：
   - `stat().st_size == target.size` → 接管记录，added，不下载。
   - 否则 → error「存在未记录同名文件，未覆盖」，跳过。
5. 下载成功 → 原子替换 → added/updated。

清理：`full_sync` 对 records 中不在 targets 的路径，`cleanup=on` 时只删记录内的文件（后缀必须命中元数据集合），并 `_prune` 空目录；`cleanup=off` skipped。

并发：`ThreadPoolExecutor(max_workers=4)`；提交前检查停止信号；任一任务 `InterruptedError` 置 cancelled 并停止提交新任务。结果合并顺序稳定（按 rel_path 排序后再写库），避免非确定性测试。

## 6. 调度接入

`_execute_locked` 在 STRM 阶段成功后调用 `_execute_metadata(job, stop_event, root, cleanup)`：

- 读 `MetadataMeta`；写 running。
- `read_snapshot` 或事件载荷 → `build_metadata_targets` / `MetadataSyncer.apply_changes`。
- `_persist_metadata(outcome)`；`_write_metadata_meta(...)`。
- 捕获 `GDriveDownloadAuthError` → status=failed，error 提示检查 GDriveStorage 授权；捕获其他异常 → failed + 摘要。
- STRM 的 status 不受影响；整次作业仍按 STRM 结果返回。
- 输出目录/树插件变化时的记录重置同样作用于 `metadata_record`（`_reset_records` 扩展）。

## 7. 配置与表单

| 键 | 默认 | 表单 |
| --- | --- | --- |
| `metadata_enabled` | True | VSwitch「下载元数据」 |
| `metadata_extensions` | 默认后缀 | VTextField「元数据后缀」，hint 说明留空关闭 |
| `source_plugin_id` | GDriveStorage | VTextField「授权来源插件 ID」 |

`_normalize_config`、`get_form` 默认值、`init_plugin` 三处同步。授权配置不在表单重复填写，避免泄露。

## 8. 详情页

- 状态行：元数据「状态/目标/记录/新增/更新/删除/跳过/错误/耗时/下载流量」。
- 最近错误单独 VAlert。
- 记录表格保持现有 STRM 表格；元数据可选表格或合并在统计中（以页面高度可控为准，避免 flex 裁切）。

## 9. 测试

- `metadata_mapper`：默认后缀、留空、剔除 strm、作用域、超长名、快捷方式字段。
- `gdrive_download`：fake transport 覆盖 200、401→刷新成功、429 重试、500 耗尽、停止信号、临时文件清理、max_bytes。
- `metadata_syncer`：全量、事件、跳过、更新、清理、未记录同名文件两条分支、并发结果稳定。
- `__init__` 契约：新表在 `get_database_models`、新配置键在表单与默认值、无禁用 import。
- 回归：现有 STRM 测试全部通过。
