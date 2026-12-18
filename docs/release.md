# 发布到 GitHub

建议仓库名 `codex-migrate`。可将下句用于仓库的 About 栏。

> Noncommercial use only. Move local ChatGPT and Codex projects, conversations and images across macOS, Windows and Linux, including Linux SSH hosts. GUI and CLI.

建议 Topics 为 `codex`、`chatgpt`、`migration`、`ssh`、`python`、`tkinter`、`sqlite`。

本项目采用[自定义非商业许可](../LICENSE)。请将仓库描述为“源码可见，仅限非商业使用”。发布时保留完整许可，免费提供与发行包一致的源码和构建脚本。

## 第一次上传

1. 在 GitHub 创建空仓库，保持 README、License 和 .gitignore 初始化选项为空。仓库中已经包含这些文件。先选择私有仓库也可以，核对后再设置公开可见性。
2. 解压源码包，在含 `README.md`、`.github` 和 `gpt_migrate.py` 的目录打开终端。不要在包含真实项目或聊天数据的上级目录初始化 Git。
3. 用以下命令检查暂存文件。确保包含隐藏的 `.github/` 和 `.gitignore`。请勿提交任何迁移数据 ZIP 或下载的源码 ZIP。

```bash
git init -b main
git add .
git update-index --chmod=+x -- 启动_GUI_Linux.sh 启动_Linux.sh 启动_GUI_Mac.command 启动_Mac.command
git status --short
git diff --cached --stat
```

4. 确认文件清单后，复制自己空仓库的 HTTPS 地址，替换下方的 `YOUR_ACCOUNT` 和仓库名。不要把访问令牌写入 URL。

```bash
git commit -m "Prepare Codex Migrate v5.4.0 for GitHub"
git remote add origin https://github.com/YOUR_ACCOUNT/codex-migrate.git
git push -u origin main
```

也可使用 GitHub Desktop 添加本地仓库、检查变更、提交并发布。若用网页上传，请确认隐藏文件和子目录一并上传，仓库首页能直接显示 README。通过网页上传可能丢失 Unix 可执行位。

## 打包与验收

1. 确认 `gpt_migrate.VERSION`、两份 README、手册和更新记录版本匹配。运行 `python3 -B scripts/check.py`，在 Linux 运行 `python3 -B scripts/test.py`。待 GitHub Actions 检查通过。
2. 运行 `python3 -B scripts/build.py`。脚本按固定清单生成 `dist/` 下的用户包及 SHA-256 校验文件，不打包测试数据、Git 目录或本机配置。
3. 在新目录解压，核对版本、终端帮助和图形界面启动。可用 `sha256sum`、`shasum -a 256` 或 PowerShell 的 `Get-FileHash -Algorithm SHA256` 比对摘要。
4. 在 GitHub Releases 创建与版本对应的标签，例如 `v5.4.0`。从 [变更记录](../CHANGELOG.md) 摘录发布说明，附上用户 ZIP 和校验文件。保留与发行版对应的完整源代码和构建脚本，随发行版提供对应源码下载与许可。不要将用户数据迁移包当作发布附件。

仓库 CI 仅执行检查和本地打包，不会自动发布、推送或要求仓库写权限。可在仓库设置中启用私密漏洞报告。
