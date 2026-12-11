# Scenario: STRM 生效目录过滤（完整源路径前缀）

### 1. Scope / Trigger

适用于 GDriveStrm 及任何「读取目录树、按路径前缀决定是否生成 STRM / 下载元数据」的插件：

- 新增或修改「生效目录」「通知源路径前缀」这类路径白名单；
- 修改整树对账或 `tree.changed` 事件增量的过滤行为；
- 排查「配置了目录但仍有文件生成」「移出目录后旧文件不删」类问题。

### 2. Signatures

```python
# plugins.v3/gdrivestrm/path_scope.py
PREFIX_SPLIT = re.compile(r"[,;\n\r]+")

parse_path_prefixes(raw: Any) -> Tuple[str, ...]
matches_path_prefix(path: str, prefixes: Iterable[str]) -> bool

# plugins.v3/gdrivestrm/strm_mapper.py
build_targets(
    files, root_path, extensions, url_template, *,
    content_mode=DEFAULT_CONTENT_MODE,
    path_prefix=DEFAULT_PATH_PREFIX,
    scopes: Iterable[str] = (),
) -> Dict[str, StrmTarget]

# plugins.v3/gdrivestrm/strm_syncer.py
StrmSyncer.apply_changes(
    added, updated, removed, *,
    root_path, extensions, url_template, records,
    content_mode=DEFAULT_CONTENT_MODE,
    path_prefix=DEFAULT_PATH_PREFIX,
    scopes: Iterable[str] = (),
) -> SyncOutcome
```

配置键：

| 键 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `scope_prefixes` | str | 空 | 生效目录；逗号/分号/换行分隔，空或 `/` 表示全部生效 |
| `notify_source_prefixes` | str | 空 | 通知范围；与生效目录共用 `path_scope` 语义 |

### 3. Contracts

- 匹配字段是 `tree_node.path` 的**完整源路径**，包含 `tree_meta.root_path` 层，不是输出根相对路径。
- 归一化规则：`\` → `/`，补前导 `/`，压缩重复 `/`，去掉尾 `/`，去重；单独 `/` 与空配置等价。
- 匹配规则：完整路径段。`/媒体库/动漫` 命中自身与 `/媒体库/动漫/X`，不命中 `/媒体库/动漫2/X`；大小写敏感。
- `scopes` 为空元组时 `matches_path_prefix` 恒 True，旧调用与旧配置零行为变化。
- 整树链路（diff/full）在 `build_targets` 过滤；不在 targets 中的旧记录由 `full_sync` 按 `cleanup` 清理。
- 事件链路（`tree.changed`）**只过滤 `added` / `updated`**；`removed` 必须无条件进入 `_remove_matches`，否则移出目录的旧文件成为孤儿。
- 配置修改不主动触发同步；由下一次定时/手动/事件同步收敛。事件增量本身不扫描范围外记录。
- `strm_notify.py` 保留 `parse_source_prefixes` / `matches_source_prefix` 作为 `path_scope` 的别名，禁止再复制一套实现。

### 4. Validation & Error Matrix

| 条件 | 行为 |
| --- | --- |
| `scope_prefixes` 为空 / 空白 / `/` / `///` | `()`，全部生效 |
| 前缀含反斜杠、重复斜杠、尾斜杠、前后空格 | 归一化后匹配 |
| 目标路径为空且有前缀 | 不命中；无前缀配置时恒 True |
| 命中近邻目录（`电影` vs `电影2`） | 不命中，按完整段比较 |
| 范围内节点被删除（事件 removed） | 照常清理记录与文件 |
| 范围外 added/updated | 跳过，不产生目标、不报错 |
| 移出前缀后下一次 diff/full | 旧记录按 `cleanup` 删除并回收空目录；`cleanup=False` 计入 skipped |
| 路径含 `..` / 绝对路径 / NUL | 仍由 `is_safe_rel_path` 拒绝，作用域不放宽安全边界 |

### 5. Good / Base / Bad Cases

- Good：`scope_prefixes="/我的网盘/影视/电影"`，树节点 `/我的网盘/影视/电影/A/a.mkv` 生成；`/我的网盘/影视/电影2/A/a.mkv` 忽略。
- Base：`scope_prefixes=""`，行为与改造前一致，整棵树生成。
- Bad：只过滤 `build_targets` 而忘记 `apply_changes`，事件增量会把范围外节点写进来。
- Bad：在 `apply_changes` 里连 `removed` 一起过滤，删除事件被吞掉，旧文件永久残留。

### 6. Tests Required

- `test_gdrivestrm_scope.py`：空/根斜杠、多分隔符、反斜杠、尾斜杠、去重、序列输入、近邻目录、大小写、目标归一化、多前缀任一命中。
- `test_gdrivestrm_mapper.py`：混合范围内外输入；空 scopes 回归。
- `test_gdrivestrm_syncer.py`：added/updated 过滤；removed 仍清理；前缀移除后 `full_sync` 清理；`cleanup=False` skipped。
- `test_gdrivestrm_runtime.py`：全量只写范围内；默认全量生效；前缀移除后下一次 diff 清理；事件 removed 不受范围限制；事件 added 受范围限制。
- `test_gdrivestrm_contract.py`：`scope_prefixes` 同时出现在 `_normalize_config`、`get_form` 控件 `model` 与默认值字典。

### 7. Wrong vs Correct

#### Wrong

```python
# 事件分支没有传 scopes：配置生效目录后事件仍写入范围外文件
outcome = syncer.apply_changes(
    payload.get("added") or [],
    payload.get("updated") or [],
    payload.get("removed") or [],
    root_path=root_path,
    extensions=self._extensions,
    url_template=self._url_template,
    records=records,
)
```

#### Correct

```python
outcome = syncer.apply_changes(
    payload.get("added") or [],
    payload.get("updated") or [],
    payload.get("removed") or [],
    root_path=root_path,
    extensions=self._extensions,
    url_template=self._url_template,
    records=records,
    content_mode=self._content_mode,
    path_prefix=self._path_prefix,
    scopes=self._scope_prefixes,
)
```

#### Wrong

```python
# 复制一份前缀解析，后续修 bug 只改一处
def parse_prefixes(raw):
    ...
```

#### Correct

```python
from .path_scope import matches_path_prefix, parse_path_prefixes
```

> **Warning**：`scope_prefixes` 与 `notify_source_prefixes` 必须共用 `path_scope`。
> 两处语义一旦分叉，用户会看到「通知命中了但 STRM 没生成」这类无法解释的行为。
