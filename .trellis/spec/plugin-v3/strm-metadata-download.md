# Scenario: STRM 元数据下载（nfo / 图片 / 字幕）

### 1. Scope / Trigger

适用于 GDriveStrm 及任何「把目录树中的非视频小文件下载到 STRM 输出目录」的实现：

- 新增/修改元数据后缀、授权来源、下载通道；
- 排查「只有 .strm、没有 nfo/封面/字幕」「元数据重复下载」「授权失败拖垮 STRM」「同名文件被覆盖」类问题。

### 2. Signatures

```python
# plugins.v3/gdrivestrm/metadata_mapper.py
DEFAULT_METADATA_EXTENSIONS = "nfo jpg jpeg png webp srt ass ssa sub"

parse_metadata_extensions(raw: Any) -> FrozenSet[str]
    # None -> 默认；""/空序列 -> 空集合（关闭）；永远剔除 strm

@dataclass(frozen=True, slots=True)
class MetadataTarget:
    rel_path: str
    source_file_id: str          # 目录树节点自身 ID
    source_path: str
    size: int
    modified_time: float
    shortcut_target_id: str
    @property
    def download_file_id(self) -> str   # shortcut_target_id or source_file_id

build_metadata_targets(
    files, root_path, extensions, *, scopes: Iterable[str] = ()
) -> Dict[str, MetadataTarget]

# plugins.v3/gdrivestrm/gdrive_download.py
GDriveDownloadError / GDriveDownloadAuthError

GDriveDownloadClient(client_id, client_secret, refresh_token,
                     timeout=60.0, transport=None, ...)
    .refresh_access_token(force=False, stop_event=None) -> str
    .download(file_id, target: Path, *, stop_event=None,
              max_bytes=None) -> int

# plugins.v3/gdrivestrm/metadata_syncer.py
MetadataSyncer(root, downloader, *, cleanup=True, max_workers=4,
                stop_event=None)
    .full_sync(targets, records) -> MetadataOutcome
    .apply_changes(added, updated, removed, *, root_path, extensions,
                   records, scopes=()) -> MetadataOutcome
```

配置键：

| 键 | 类型 | 默认 | 约束 |
| --- | --- | --- | --- |
| `metadata_enabled` | bool | `True` | 关闭时整阶段跳过 |
| `metadata_extensions` | str | 默认后缀 | 缺失键用默认；显式空串关闭；剔除 `strm` |
| `source_plugin_id` | str | `GDriveStorage` | 只读复用其 OAuth 字段 |

### 3. Contracts

- 元数据与 `.strm` 同输出根、同相对路径；两种 STRM 内容模式（`url` / `path`）都必须下载。
- 授权：`get_config(source_plugin_id)` 读 `client_id` / `client_secret` / `refresh_token`，不写回；缺失时只让元数据阶段 `failed`，不影响 `.strm`。
- 下载：`GET {DRIVE_API}/files/{quote(id)}?alt=media&supportsAllDrives=true`；300s 读超时；`iter_bytes(1MB)`；固定短临时名 `.gdrivestrm-meta-<uuid>.tmp` + `os.replace`。
- 重试：429/500/502/503/504 指数退避 3 次；401 强制刷新 token 后重试一次，二次 401 → `GDriveDownloadAuthError`；token 接口的 5xx/网络异常同样重试，其余非 200 立即授权失败。
- 差量：记录 `size` + `modified_time`（容差 1e-6）一致且本地文件存在 → skip；变化或缺失 → download；记录存在但源文件 ID 变化（同路径换 ID）→ 强制 download 覆盖。
- 无记录但本地同名文件：`st_size == source.size` → adopt（记录但不下载）；否则 error「未记录同名文件，未覆盖」。
- 清理：只删 `metadata_record` 内、源已消失、后缀非 `strm` 的文件；回收空目录；`cleanup=False` 计入 skipped；用户未记录文件不碰。
- 事件：`added/updated` 按生效目录过滤，`removed` 无条件清理；同 ID 改名先删旧路径；快捷方式用 `download_file_id` 下载、记录保留节点自身 ID。
- 并发：全量/差量 `max_workers=4`；结果按 `rel_path` 排序后写入；授权失败中止本批，已落盘未记录的文下次按 size 接管（自愈）。
- 可观测：阶段开始立即写入真实 `target_count` / `record_count` 并输出开始日志；下载期间每 5 秒输出
  `元数据进度：done/total（新增、更新、跳过、错误、下载流量、耗时）`，并把同一组字段写回
  `metadata_meta`，详情页显示 `进度 done/target`；`MetadataSyncer` 通过 `progress` 回调上报，
  回调异常不得影响同步。目标为 0 时必须输出目录树后缀分布与生效目录内文件数，
  避免用户只看到旧统计而无法定位配置问题。
- 状态：`metadata_meta` 固定 `id=1`，独立于 `strm_meta`；`/clear` 同时清两张记录表与统计，不删磁盘文件；输出目录/树切换时 `_reset_records` 同时清元数据记录。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| `metadata_enabled=False` 或后缀空 | 整阶段跳过，STRM 正常 |
| 授权缺失/refresh_token 失效 | 元数据 `failed`，STRM 保持原状态 |
| 401 首次 | 强制刷新 token 后重试一次 |
| 401 二次 / 403 / 400 | `GDriveDownloadAuthError` 或立即失败，不重试 |
| 429/5xx | 退避 1s/2s/4s，最多 3 次重试 |
| 单文件失败 | 记 error 并继续，其余文件照常；全部失败且无进展时阶段 `failed` |
| 下载体积 > size*1.1+1MB | 中止并记 error，临时文件删除 |
| 路径越界 / `..` / 绝对路径 | error，不写盘 |
| 记录存在但本地文件缺失 | 重新下载 |
| 同路径换源文件 ID | 强制重新下载，不被 size/mtime 或接管规则误跳过 |
| 停止信号 | 请求前、每 1MB、退避等待中均检查；已写临时文件删除 |
| 输出目录/树切换 | 重置记录并跳过本次清理 |

### 5. Good / Base / Bad Cases

- Good：`E01.mkv`、`E01.nfo`、`poster.jpg`、`E01.zh.srt` 同批同步，输出目录四种文件齐全；重复同步 nfo/jpg 不重写。
- Base：`metadata_enabled=False` 或后缀留空，只生成 `.strm`，与未提供功能时一致。
- Bad：事件 `updated` 不检查范围，把范围外元数据也下载进来。
- Bad：同路径换文件 ID 时先删旧记录，再被「未记录同名文件」规则拒绝，导致该文件永远无法更新。
- Bad：元数据阶段异常冒泡到工作线程，把已成功的 STRM 状态改写为 `failed`。

### 6. Tests Required

- `test_gdrivestrm_metadata_mapper.py`：默认/空串/剔除 strm、作用域、超长名、快捷方式。
- `test_gdrivestrm_download.py`：200 流式写盘、401 刷新一次/二次失败、429 重试、5xx 耗尽、非重试状态、stop 前置/中途、max_bytes、临时文件清理、token 瞬时故障重试。
- `test_gdrivestrm_metadata_syncer.py`：全量、幂等、源变化、缺失重下、无记录同名两条分支、事件 added/updated/removed、同路径换 ID、快捷方式 ID、清理、`cleanup=False`、进度回调递增与回调异常隔离。
- `test_gdrivestrm_runtime.py`：全量下载、幂等与源变化、部分/全部失败、授权失败、关闭开关/空后缀、清理、生效目录、事件新增、`/clear` 清元数据。
- `test_gdrivestrm_contract.py`：四张表、配置键在归一化/表单 model/默认值、无禁用 import。

### 7. Wrong vs Correct

#### Wrong

```python
# 同路径换文件 ID 时先删记录，随后走「未记录同名文件」分支被拒绝
replaced = old is not None and old.source_file_id != target.source_file_id
record = self._ensure_target(target, old, outcome)  # 可能 error 或误跳过
```

#### Correct

```python
replaced = old is not None and old.source_file_id != target.source_file_id
record = self._ensure_target(target, old, outcome, force=replaced)
if record is not None:
    if replaced and record.source_file_id != old.source_file_id:
        self._unindex(target.rel_path, old, by_file, by_path)
    records[target.rel_path] = record
    self._index_record(target.rel_path, record, by_file, by_path)
```

#### Wrong

```python
self._execute_metadata(...)  # 收尾异常会冒泡并改写 STRM 状态
```

#### Correct

```python
try:
    self._execute_metadata(...)
except Exception:
    logger.exception("【GDriveStrm】元数据阶段出现未预期异常")
    self._write_metadata_meta(status="failed", error="元数据阶段出现未预期异常")
```

> **Warning**：`metadata_record` 与 `strm_record` 必须分开。共用一张表或向
> `strm_meta` 加列会引入迁移风险，也会让「清空记录」「输出目录切换」产生歧义。
