# 技术设计：Kafka 通知驱动的增量入树

## 1. 总体结构

```text
中转站 → Kafka → KafkaConsumerRuntime（子任务 1）
                          │ on_change(channel_id, message)
                          ▼
                  ChangesIngest（子任务 2）
                          │ 1. 解析/获取 cursor
                          │ 2. changes.list 分页
                          │ 3. 单事务应用 tree_node 增删改移动
                          │ 4. 写回 newStartPageToken
                          │ 5. 发送 tree.changed
                          ▼
                  gdrivestrm / 页面
```

两个子任务的接口：

```python
# 子任务 1 调用，子任务 2 实现
def on_change_notification(self, notification: Dict[str, Any]) -> bool:
    """返回 True 表示处理成功可提交 offset；False 表示失败需重试。"""
```

Kafka 运行时只负责「何时调用」，增量入树只负责「调用后做什么」。

## 2. 消息与路由（已确认）

- 过滤 `provider == "google-drive"`；`resource_state == "sync"` 不触发。
- 路由使用 `channel_id`：
  - 接受集合 = `webhook_state.channel_id` + `webhook_state.previous_channel_id`（续期重叠）+ 配置的可选额外 ID。
  - 为支持续期重叠，`webhook_subscriber.build_state` 增加 `previous_channel_id` 字段，续期时记录旧渠道 ID。
  - `channel_token` 非空时也纳入匹配，但不作为唯一依据。
- 幂等键：`channel_id + message_number`；内存 LRU + TTL，重启后重复消息由游标兜底。

## 3. Kafka 客户端（已确认：双后端探测）

- 优先 `confluent_kafka.Consumer`，不可用时回退 `kafka.KafkaConsumer`。
- 统一适配接口：`poll(timeout)`、`commit()`、`close()`；消息统一为
  `{key, value, topic, partition, offset, error}`。
- 两者都缺失：状态 API 返回明确错误，不启动线程，不影响插件其他功能。
- 消费线程同步执行 `on_change_notification`：
  - 成功后同步提交 offset；
  - 失败不提交，退避后重试同一批，期间不继续 poll，避免跳过；
  - 设置较高的 `max.poll.interval.ms`（设计值 600000），容纳大目录同步。
- 合并触发：首个变更消息后等待 `debounce_ms`（默认 500ms）继续 poll，把窗口内消息合并为一次触发；同步期间的消息由 Kafka 保留，结束后再处理。

## 4. 配置项

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `kafka_enabled` | false | 消费开关 |
| `kafka_brokers` | 空 | 逗号分隔 |
| `kafka_topic` | 空 | 中转站输出 topic |
| `kafka_group_id` | `gdrivetree` | 消费组 |
| `kafka_client_id` | `gdrivetree` | 客户端标识 |
| `kafka_security_protocol` | `PLAINTEXT` | PLAINTEXT/SSL/SASL_PLAINTEXT/SASL_SSL |
| `kafka_sasl_mechanism` | 空 | 可选 |
| `kafka_username` / `kafka_password` | 空 | 可选，不写日志 |
| `kafka_extra_channel_ids` | 空 | 逗号分隔，手动渠道兜底 |
| `kafka_debounce_ms` | 500 | 合并窗口 |
| `kafka_poll_timeout_ms` | 1000 | 单次 poll 超时 |
| `kafka_max_changes_pages` | 20 | changes.list 分页上限 |
| `kafka_max_changes` | 20000 | 单次应用变更上限 |

## 5. 游标

独立插件数据键 `changes_cursor`，**不得覆盖** `webhook_state.page_token`：

```json
{"page_token": "", "updated_at": "", "last_sync_at": "", "last_error": "", "last_change_count": 0}
```

优先级：

1. `changes_cursor.page_token`
2. `webhook_state.page_token`
3. 消息 `resource_uri` 的 `pageToken` 查询参数
4. `getStartPageToken`（记录可能漏变更）

## 6. changes.list

```http
GET /drive/v3/changes
  ?pageToken=...
  &pageSize=1000
  &includeRemoved=true
  &supportsAllDrives=true
  &includeItemsFromAllDrives=true
  &spaces=drive
  &fields=nextPageToken,newStartPageToken,changes(changeType,fileId,removed,time,file(id,name,mimeType,parents,size,modifiedTime,createdTime,md5Checksum,trashed,driveId,shortcutDetails))
```

- 按时间顺序（旧→新）应用；分页拉完拿到 `newStartPageToken` 后才写回游标。
- 超过分页/变更上限：不应用半批，回退全量刷新，再取新游标。
- 410/无效游标：回退全量刷新，再取新游标。

## 7. 树更新（已确认：增量重算子路径）

单事务内：

1. `removed=true`：按 `file_id` 删除节点；目录用 `parent_file_id` 迭代收集子树后一并删除，记录 `(file_id, path)`。
2. 文件存在：
   - `trashed=true` 且未开启「包含回收站」→ 按删除处理。
   - 解析父路径：`parent_file_id == root_file_id` 用根路径；否则查 `tree_node`；
     缺失时通过 `files.get` 向上补建可达目录（最多 20 层），超出则回退全量。
   - 构建 `TreeNodeData`：复用 `_parse_size` / `_parse_time` / `_is_native_doc` / `_join_path`。
   - 目录快捷方式、根节点自身变化：回退全量刷新，保持与全量建树语义一致。
   - 新增或更新行；目录路径变化时，把后代 `path` 前缀与 `depth` 按增量重写。
3. 事务提交后：
   - `_recount_meta()` 更新统计；
   - `change_from_nodes("changes", added, updated, removed)` → `_publish_tree_change`；
   - 写 `changes_cursor`（`newStartPageToken`）。

并发：与全量刷新共用串行化约束（增量线程非阻塞获取刷新锁；全量运行中则返回 False 让 Kafka 稍后重试），避免快照替换与增量写库交叉。

## 8. 失败与回退

| 场景 | 行为 |
| --- | --- |
| Kafka 库缺失/连接失败 | 状态记录错误，不启动消费；其他功能正常 |
| 消息非法/非本渠道 | 跳过，提交 offset |
| changes.list 网络/5xx | 不写游标、不提交 offset，退避重试 |
| 游标 410/无效 | 全量刷新 → 取新 `getStartPageToken` |
| 分页/变更超限 | 全量刷新 → 取新游标 |
| 父链不可达/快捷方式/根变化 | 全量刷新 |
| 写库失败 | 事务回滚，游标不前进 |

## 9. 观测

- `/kafka/status`：开关、broker/topic/group、连接状态、最近消息/触发时间、处理/跳过计数、最近错误。
- `/changes/status`：游标是否存在、最近同步时间、最近变更数、最近错误。
- 页面增加 Kafka 与增量同步摘要。
- 日志不输出 Kafka 密码、SASL 凭据、完整 pageToken。

## 10. 测试

- 纯逻辑：消息解析/过滤/幂等键、游标优先级、子树路径重写、分页上限判断。
- 客户端：`changes.list` 请求参数与分页、410 处理。
- 树更新：新增/修改/删除/目录删除/移动/重命名/回收站；事件载荷。
- 运行时：双后端探测（mock import）、过滤、合并触发、失败不提交、停止线程。
- 现有 gdrivetree 测试全部通过。

## 11. 回滚

- 关闭 `kafka_enabled` 即停止消费；`changes_cursor` 可保留。
- 新增模块独立，回退 `__init__.py` 改动即可恢复原有全量/归档增量行为。
