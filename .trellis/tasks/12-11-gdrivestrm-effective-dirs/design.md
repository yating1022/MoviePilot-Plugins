# 生效目录过滤 — 技术设计

## 1. 共享模块 `path_scope.py`

```python
PREFIX_SPLIT = re.compile(r"[,;\n\r]+")

parse_path_prefixes(raw: Any) -> Tuple[str, ...]
matches_path_prefix(path: str, prefixes: Iterable[str]) -> bool
```

直接迁移 `strm_notify.parse_source_prefixes` / `matches_source_prefix` 实现与文档：

- 支持字符串或序列；逗号/分号/换行分隔。
- `\` → `/`，补前导 `/`，压缩重复 `/`，去掉尾 `/`，去重。
- 单独 `/` 或空 → 空元组（全部生效）。
- 匹配：`target == prefix or target.startswith(prefix + "/")`。

`strm_notify.py` 改为：

```python
from .path_scope import matches_path_prefix, parse_path_prefixes

parse_source_prefixes = parse_path_prefixes
matches_source_prefix = matches_path_prefix
```

保留原名以避免测试/外部引用断裂；文档同步说明这是别名。

## 2. 配置

| 键 | 类型 | 默认 | 归一化 |
| --- | --- | --- | --- |
| `scope_prefixes` | str | 空 | `str(...).strip()`；解析在 `init_plugin` 存入 `self._scope_prefixes: Tuple[str, ...]` |

`_normalize_config`、`get_form` 默认值、`init_plugin` 三处同步。

## 3. 纯逻辑签名变更

```python
# strm_mapper.py
build_targets(
    files, root_path, extensions, url_template, *,
    content_mode=DEFAULT_CONTENT_MODE,
    path_prefix=DEFAULT_PATH_PREFIX,
    scopes: Iterable[str] = (),
) -> Dict[str, StrmTarget]

# strm_syncer.py
StrmSyncer.apply_changes(
    added, updated, removed, *,
    root_path, extensions, url_template, records,
    content_mode=DEFAULT_CONTENT_MODE,
    path_prefix=DEFAULT_PATH_PREFIX,
    scopes: Iterable[str] = (),
) -> SyncOutcome
```

- `build_targets`：`if not matches_path_prefix(tree_file.path, scopes): continue`。
- `apply_changes`：`added` / `updated` 在 `is_video_name` 判断前后均可，但必须在 `_apply_node` 之前跳过；`removed` 无条件进入 `_remove_matches`。
- 元数据子任务的 `build_metadata_targets` 使用同一 `scopes` 参数。

`scopes` 默认值 `()` 保证旧调用兼容；空元组返回 True。

## 4. 调用点

`_execute_locked`：

- 整树：`build_targets(..., scopes=self._scope_prefixes)`。
- 事件：`syncer.apply_changes(..., scopes=self._scope_prefixes)`。

## 5. 清理收敛

- 整树对账天然收敛：移除前缀后 targets 不含旧路径，`full_sync` 删除记录。
- 事件路径只增删事件节点，不会主动扫描范围外旧记录；这是既有事件模型，README 注明「修改生效目录后建议执行一次立即同步」。
- `cleanup=False` 时不删除，`skipped` 计数。

## 6. 错误与边界

| 条件 | 行为 |
| --- | --- |
| `scope_prefixes` 为空/`/` | 全部通过，零行为变化 |
| 路径含 `..`/绝对路径源路径 | 仍由 `is_safe_rel_path` 拒绝，作用域不改变安全边界 |
| 前缀指向不存在的目录 | 无目标，不报错 |
| 根路径本身命中前缀 | `strip_root_path` 后为空，现有 mapper 已跳过 |

## 7. 测试

- `parse_path_prefixes`：空、`/`、多分隔符、尾斜杠、反斜杠、去重。
- `matches_path_prefix`：自身、子路径、近邻 `电影2`、大小写（保持大小写敏感）。
- `build_targets`：范围内外混合输入。
- `StrmSyncer.apply_changes`：added/updated 过滤，removed 仍清理。
- `full_sync`：前缀移除后旧文件与空目录清理；`cleanup=False` 保留。
- 回归：现有通知前缀测试通过（别名后行为不变）。
