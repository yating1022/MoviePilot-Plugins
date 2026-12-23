# 执行计划：普通上传期间定时补做秒传探测

## 前置

- [x] 方案 A 已获用户确认（普通上传工作线程 + 宿主 `runtime_stop_state.stop_transfer` 取消）
- [x] 规划工件：`prd.md`、`design.md`、`research/host-upload-cancel.md`

## 实施清单

1. [ ] `plugins.v3/u115autoupload/__init__.py`
   - 增加常量 `NORMAL_UPLOAD_RAPID_REPROBE_INTERVAL = 600.0`、`RAPID_RESCUE_METHOD_PREFIX`。
   - 增加 `_request_transfer_stop` / `_clear_transfer_stop` 宿主取消封装。
   - 增加 `RapidUploadResult` NamedTuple。
   - 重构 `rapid_upload_with_retry` 普通上传阶段：工作线程执行 `api.upload`，
     主流程按 `reprobe_interval` 定时探测，处理未命中/异常/命中取消/竞态/取消接口不可用。
   - 更新 `__process_path`：使用 `RapidUploadResult`；`rapid_rescue` 写入
     `rapid_rescue:{minutes}:{rescue_attempt}`；调用通知时传入补探测信息。
   - 更新 `__notify_success` 和 `__method_text`，说明取消原因与最终上传方式。
   - 更新 `plugin_version` → `1.3.4`。
2. [ ] 测试：`tests/v3/u115autoupload/test_delayed_rapid_reprobe.py`
   - 覆盖 design.md 第 7 节 7 类场景。
   - 确保测试不发起真实 HTTP、不遗留线程。
3. [ ] 文档与版本
   - `plugins.v3/u115autoupload/README.md` 增加补探测/取消规则与通知说明。
   - `package.v3.json` `U115AutoUpload.version = 1.3.4`，`history` 增加 `v1.3.4` 说明。
4. [ ] 上下文清单
   - 维护 `implement.jsonl` / `check.jsonl`，校验路径存在。

## 验证命令

```bash
python -m py_compile plugins.v3/u115autoupload/__init__.py
pytest tests/v3/u115autoupload -q
pytest tests/v3 -q
python -c "import json; json.load(open('package.v3.json', encoding='utf-8'))"
python ./.trellis/scripts/task.py validate 12-22-u115-delayed-rapid-reprobe
```

## 评审门 / 回滚点

- 实施前：确认 jsonl 清单只含规范/调研文件（不含代码路径）。
- 测试后：检查无真实网络调用、无悬空线程、通知文案覆盖普通完成/初始秒传/补探测接管。
- 回滚点：改动集中在单文件 + 测试 + 元数据，可用 `git diff` 回退，无数据迁移。

## 完成标准

- 所有验证命令通过，PRD 验收项全部勾选。
- 任务归档前更新日志/提交（遵守 `main` 分支直推规范）。
