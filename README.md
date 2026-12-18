# Git Hooks 挂载

本仓库用 Git Hooks 在提交时检查对话记录，并在提交成功后自动推送。**新电脑、新克隆不会自动挂载，首次提交前请先确认已挂载。**

## 提交前需要确认已挂载

检查是否挂载的方法为：在仓库根目录执行

```powershell
git config --get core.hooksPath
```

- 输出 `v2026/12/hooks`：已挂载，可以正常提交。
- 没有输出：未挂载。此时 `git commit` 不会检查对话记录，也不会自动推送，请先完成下面的挂载。

## 挂载的方法为：

在仓库根目录执行一次，只需要 Git：

```powershell
git config --local core.hooksPath v2026/12/hooks
```

挂载后，再执行一次上面的检查命令，看到输出 `v2026/12/hooks` 即成功。每个新克隆或新电脑只需挂载一次，以后 `git pull` 不需要重新挂载。

> 注意：挂载不需要运行 Python；但当前 hook 内部的校验逻辑使用 Python 3，提交时请确保本机有可用的 `python`、`py -3` 或 `python3`。

---

项目说明、技术方案与完整约定见 [`v2026/12/README.md`](v2026/12/README.md)。
