# 执行计划：changes.watch 订阅与续期

## 1. 实现顺序

- [x] 1. 新增 `webhook_subscriber.py` 纯逻辑：配置归一化、URL 校验、指纹、channel id、状态解析、到期判断。
- [x] 2. `gdrive_tree_client.py` 新增 `get_start_page_token()`、`watch_changes()`、`stop_channel()`，JSON body + Content-Type。
- [x] 3. `__init__.py` 增加配置字段、默认值、表单。
- [x] 4. `__init__.py` 增加运行时字段、启动维护线程、定时服务、停用清理。
- [x] 5. 增加状态与手动重建 API、页面告警/按钮。
- [x] 6. 补单测：纯逻辑、客户端请求契约、续期决策。
- [x] 7. 跑 gdrivetree 全量测试与任务质量检查。

## 完成记录

- 版本：GDriveTree `1.2.8 → 1.2.9`，`package.v3.json` 历史已补。
- 独立检查代理发现并修复：未到期时不应读取源配置/构造客户端；已加回归测试。
- 终检：`python -m pytest tests/v3 -q` → 287 passed。

## 2. 验证命令

```bash
python -m pytest tests/v3/gdrivetree -q
python -m pytest tests/v3/gdrivetree/test_webhook_subscriber.py tests/v3/gdrivetree/test_gdrive_tree_client.py -q
```

如项目使用其他测试入口，以仓库实际配置为准。

## 3. 人工验证

1. 配置 `webhook_enabled=true`、合法的 HTTPS 中转站 URL、`webhook_token=gdrivetree:<实例>`。
2. 保存配置后观察日志：应出现 `startPageToken`、`changes.watch` 成功与渠道到期时间。
3. 中转站应收到 `X-Goog-Resource-State: sync`、`X-Goog-Message-Number: 1`。
4. 页面 `/webhook/status` 显示渠道有效、`page_token_present=true`。
5. 调用 `/webhook/resubscribe`，应生成新 channel id 并停止旧渠道。
6. 关闭 `webhook_enabled`，旧渠道被停止，状态清理。

## 4. 检查点

| 检查点 | 要求 |
| --- | --- |
| 配置兼容 | 老配置不带新字段时行为不变，webhook 默认关闭 |
| 线程安全 | 非阻塞锁；stop_service 能中止并等待线程 |
| 网络隔离 | `init_plugin` 不直接发起网络请求 |
| 状态契约 | `page_token` 续期不变；Token 不落盘 |
| 错误隔离 | 任何 webhook 失败不影响全量刷新/归档增量 |
| 日志安全 | 不输出完整 Token 或 `page_token` |

## 5. 回滚点

- 步骤 1-2 完成后可先跑单测，不接宿主。
- 步骤 3-5 完成后如出现启动异常：关闭 `webhook_enabled` 或回退 `__init__.py` 改动。
- 新增文件独立，删除即可恢复原行为。
