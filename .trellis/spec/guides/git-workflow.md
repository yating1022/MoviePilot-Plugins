# Git Workflow（项目强制约定）

适用范围：本仓库内所有 AI 助手与开发者的提交、推送、合并操作。

## 规则

1. **所有改动直接在 `main` 上开发、提交、推送。**
2. **禁止自行创建功能分支、git worktree 或 Pull Request。**
3. 只有用户明确要求「开分支 / 提 PR / 走评审」时，才允许创建分支或 PR。
4. 提交前运行受影响测试；至少：
   - `pytest tests/v3 -q`
   - `python -m py_compile <改动的插件模块>`
   - `python -c "import json; json.load(open('package.v3.json', encoding='utf-8'))"`
5. 推送目标固定为 `origin main`。
6. 不要提交与本次改动无关的本地配置或临时文件（例如 `.claude/`、本地 `.trellis` 初始化文件、`mp_logging.py`），除非任务明确要求。
7. 如果误建了分支：立即 fast-forward 合并回 `main`，推送 `main`，并删除本地与远端误建分支。

## 背景

用户明确要求仓库只使用 `main` 作为开发分支。助手默认的「在默认分支上先切功能分支」行为不适用于本项目，已由本规范覆盖。

## Wrong vs Correct

### Wrong

```bash
git checkout -b feat/some-change
git commit -m "..."
git push -u origin feat/some-change
```

### Correct

```bash
git checkout main
git add <本次改动的文件>
git commit -m "..."
git push origin main
```
