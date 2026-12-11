# 执行计划：changes.list 增量入树

- [x] 1. `changes_ingest.py`：游标归一化/回退、resource_uri 解析、节点构建、路径重写。
- [x] 2. `gdrive_tree_client.py`：`list_changes()` 分页与字段裁剪。
- [x] 3. `__init__.py`：增量事务（增/改/删/子树/移动/回收站）、统计、事件、游标写入。
- [x] 4. 全量回退：410/超限/父链不可达/快捷方式。
- [x] 5. 状态 API 与页面摘要。
- [x] 6. 单测与回归：`python -m pytest tests/v3/gdrivetree -q`。

检查点：

- 游标独立于 `webhook_state.page_token`；
- 失败不推进游标；
- 删除目录清理子树；
- 目录移动/重命名后后代路径正确；
- `tree.changed` 与数据库变化一致；
- 与全量刷新互斥。
