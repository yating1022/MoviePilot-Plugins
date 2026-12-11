# 执行计划：Kafka 通知驱动的增量入树

## 1. 顺序

- [x] 1. `webhook_subscriber.py` / `__init__.py`：状态增加 `previous_channel_id`，续期时保留旧渠道 ID。
- [x] 2. 新增 `kafka_consumer.py`：配置归一化、双后端适配、消息解析/过滤/幂等、合并触发。
- [x] 3. `__init__.py`：Kafka 配置表单、线程启停、定时/状态 API。
- [x] 4. 新增 `changes_ingest.py`：游标、`changes.list` 分页、变更→树节点、子树路径重写。
- [x] 5. `gdrive_tree_client.py`：新增 `list_changes()`。
- [x] 6. `__init__.py`：增量应用事务、删除子树、统计、事件、全量回退。
- [x] 7. 页面与状态 API。
- [x] 8. 单测与全量回归。

## 完成记录

- 终检：`python -m pytest tests/v3 -q` → 332 passed。
- 独立检查修复：`init_plugin` 停止事件复用导致增量永久失效；分页超限未回退；停止后仍启动回退刷新；线程内读取可替换字段；事务回滚测试缺口。
- 补充：节点移出根范围时删除旧节点；子树收集分批查询。
- 依赖：插件目录新增 `requirements.txt`（`kafka-python>=2.0.2`），由宿主依赖安装器自动安装，不要求镜像预装。
- 状态：首次通知前显示订阅游标可用，不再误报「尚未建立游标」。
- 版本：GDriveTree `1.2.9 → 1.3.0`。

## 2. 验证命令

```bash
python -m pytest tests/v3/gdrivetree -q
python -m pytest tests/v3 -q
```

## 3. 人工验证

1. 配置 broker/topic/group，启用 Kafka。
2. 在中转站/Google Drive 制造一次新增、一次删除、一次目录重命名。
3. 观察日志：收到消息 → `changes.list` → 写库 → `tree.changed`。
4. 页面 `/changes/status` 游标前进；`tree_node` 与云端一致。
5. 断开 Kafka 后恢复，消息能重试；游标不倒退。
6. 关闭插件，消费者线程退出。

## 4. 检查点

| 检查点 | 要求 |
| --- | --- |
| 线程安全 | 消费线程可停止；增量与全量互斥 |
| 游标安全 | 失败不前进；不覆盖 `webhook_state.page_token` |
| 幂等 | 重复通知/重放不重复插入 |
| 事件契约 | 三键 envelope；`tree.changed` 上限不变 |
| 依赖隔离 | Kafka 库缺失不影响插件启动 |
| 安全 | 不记录 Kafka 密码与完整 Token |

## 5. 回滚点

- 子任务 1 完成可独立验证消费与过滤，不接增量逻辑。
- 子任务 2 可用假消费者/假客户端独立验证。
- 集成失败时关闭 `kafka_enabled`，保留现有全量与归档增量。
