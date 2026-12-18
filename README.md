# DigitalTwin2026Pages

数字孪生记录展示页面。当前有效工作目录为 [`v2026/12/`](v2026/12/README.md)，项目目标、技术方案、对话记录与完整约定见该目录的 README。

## 新克隆必读：必须先手动挂载 Git Hooks

**Git 不会随克隆自动挂载仓库里的 hook。** 新电脑、新克隆在挂载之前，修改后直接 `git commit` 不会校验对话记录，也不会自动推送。首次使用请在仓库根目录手动挂载一次（需要 Python 3）：

```powershell
python v2026/12/hooks/install_hooks.py
```

macOS / Linux 若没有 `python` 命令，改用 `python3 v2026/12/hooks/install_hooks.py`。脚本等价于手动执行 `git config --local core.hooksPath v2026/12/hooks`。

验证：

```powershell
git config --get core.hooksPath
```

看到输出 `v2026/12/hooks` 即已挂载；新克隆未挂载时没有输出。挂载只写入当前工作区的本地配置，每个新克隆执行一次即可，之后 `git pull` 不需要重新挂载。详细规则与边界见 [`v2026/12/README.md`](v2026/12/README.md) 的「Git Hooks（硬性约束）」一节。
