# 生效目录过滤 — 执行清单

## 实现

- [ ] 新增 `plugins.v3/gdrivestrm/path_scope.py`，从 `strm_notify.py` 迁移解析/匹配逻辑与常量。
- [ ] `strm_notify.py` 改为导入别名，删除重复实现；运行现有通知测试确认零回归。
- [ ] `__init__.py`：`DEFAULT_SCOPE_PREFIXES = ""`，`__init__` 初始化 `self._scope_prefixes`，`_normalize_config` 与 `init_plugin` 接入。
- [ ] `get_form()` 新增「生效目录」文本框，hint 示例 `/我的网盘/影视/电影, /我的网盘/影视/电视剧`，说明与通知前缀同语义、留空全部生效。
- [ ] `strm_mapper.build_targets` 增加 `scopes` 参数并过滤。
- [ ] `strm_syncer.StrmSyncer.apply_changes` 增加 `scopes` 参数；只过滤 added/updated，removed 保持清理。
- [ ] `_execute_locked` 整树与事件路径传参。
- [ ] 详情页状态/日志显示生效目录数量（`len(self._scope_prefixes)`）。
- [ ] README 配置表、功能说明、FAQ「修改生效目录后旧文件仍在」→ 提示立即同步。

## 测试

- [ ] `tests/v3/gdrivestrm/test_gdrivestrm_scope.py`：解析、匹配、边界。
- [ ] `test_gdrivestrm_syncer.py` 增加 apply_changes 过滤与 removed 清理用例。
- [ ] `test_gdrivestrm_mapper.py` 增加混合目录过滤用例。
- [ ] `test_gdrivestrm_contract.py`：配置键/表单存在性、无禁用 import。
- [ ] 全量：`python -m pytest tests/v3/gdrivestrm -q`

## 验收

- [ ] 模拟树 `媒体库/电影`、`媒体库/电影2`、`其他`，配置 `/媒体库/电影` 后行为符合 PRD。
- [ ] 空配置回归通过。
- [ ] `python ./.trellis/scripts/task.py validate 12-11-gdrivestrm-effective-dirs` 通过。

## 回滚

- 删除 `path_scope.py` 与参数传递即可；配置键无副作用（未知键被忽略）。
