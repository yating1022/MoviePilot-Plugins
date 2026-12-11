# 技术设计：changes.list 增量入树

## 1. 模块

新增 `plugins.v3/gdrivetree/changes_ingest.py`（纯逻辑为主）：

| 函数 | 职责 |
| --- | --- |
| `normalize_cursor(raw)` | 游标状态默认值/脏值处理 |
| `resolve_cursor(cursor, webhook_state, notification)` | 4 级游标回退 |
| `page_token_from_resource_uri(uri)` | 从消息 resource_uri 取 pageToken |
| `change_identity(change)` | 日志/去重辅助 |
| `node_from_file(raw, parent_path, depth)` | 文件元数据 → TreeNodeData |
| `rewrite_subtree_path(path, old_prefix, new_prefix)` | 子树路径重写 |
| `is_trashed_removal(raw, include_trashed)` | 回收站语义 |

客户端新增：

```python
def list_changes(self, *, page_token, page_size=1000, max_pages=20,
                 stop_event=None) -> Tuple[List[Dict[str, Any]], str]:
    """返回 (changes, newStartPageToken)；分页未完成时抛错。"""
```

## 2. 游标

插件数据 `changes_cursor`：

```json
{"page_token": "", "updated_at": "", "last_sync_at": "",
 "last_error": "", "last_change_count": 0}
```

- 优先级：`changes_cursor` → `webhook_state.page_token` → 消息 `resource_uri.pageToken` → `getStartPageToken`。
- 只有 `changes.list` 完整分页并写库成功后才写 `newStartPageToken`。
- 与 `webhook_state.page_token` 完全分离。

## 3. 应用算法

```text
acquire refresh lock (non-blocking)
  cursor = resolve_cursor(...)
  changes, next = client.list_changes(cursor, ...)
  if len(changes) > max: fallback full refresh
  with session:
    for change in changes (oldest first):
      if changeType != "file": continue
      if removed: remove_node_and_subtree(fileId)
      else: upsert_node(change.file)
    recount stats
    commit
  publish tree.changed
  cursor.page_token = next
  save cursor
release lock
```

- 全量刷新运行中：返回 False，Kafka 稍后重试。
- 事务失败：回滚，游标不前进。
- 写游标失败：记录错误；重复应用由 upsert/删除幂等兜底。

## 4. 节点构建

- 根路径：`normalize_root_path(source["root_path"])`；根节点 ID：`tree_meta.root_file_id`。
- 父路径：
  - `parent_file_id == root_file_id` → 根路径；
  - 查 `tree_node.file_id`；
  - 缺失 → `files.get` 向上补建（最多 20 层，`parents` 链），超出回退全量。
- `TreeNodeData` 复用 `_parse_size` / `_parse_time` / `_is_native_doc` / `_join_path`。
- 目录快捷方式、快捷方式目标变化、根节点自身变化 → 回退全量刷新。
- 回收站：`trashed=true` 且 `include_trashed=false` → 按删除处理。

## 5. 移动/重命名（已确认增量重算）

- 更新节点 `name` / `parent_file_id` / `path` / `depth`。
- 若是目录且路径变化：

```text
old_prefix = old_path + "/"
new_prefix = new_path + "/"
for row with path LIKE old_prefix + "%":
    row.path = new_prefix + row.path[len(old_prefix):]
    row.depth += (new_depth - old_depth)
```

- 删除目录：按 `parent_file_id` 迭代收集子树，先记录 `(id, path)` 再删除。

## 6. 事件与统计

- `change_from_nodes("changes", added, updated, removed)`；
- `_publish_tree_change` 复用现有事件与载荷上限；
- `_recount_meta()` 更新统计与 `last_success_at`。

## 7. 回退

触发全量刷新的条件：

- 游标 410/无效；
- 分页数或变更数超限；
- 父链不可达、快捷方式/根变化；
- 结构无法安全增量处理。

回退流程：调用现有 `start_refresh()`；全量成功后 `getStartPageToken` 重置 `changes_cursor`。

## 8. 测试

- 新增文件、修改文件；
- 删除文件、删除目录（子树）；
- 文件移动/重命名、目录移动/重命名（子树路径）；
- 回收站开关；
- 游标优先级与失败不前进；
- 410/超限回退；
- 事件 added/updated/removed。
