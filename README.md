![Codex Migrate](docs/banner.svg)

# Codex Migrate · 本地项目迁移工具

**把项目文件和可恢复的聊天记录一起带到另一台电脑，或直接迁到 Linux SSH 主机。** 支持图形界面和终端，只有 SSH 终端的服务器也能使用。

简体中文 · [English](README.en.md) · [完整手册](docs/guide.zh-CN.md) · [版本记录](CHANGELOG.md) · [安全说明](SECURITY.md)

**v5.4.0** · Python 3.9+ · 仅用 Python 标准库 · macOS / Windows / Linux · [仅限非商业使用](LICENSE)

> [!WARNING]
> 非官方工具，独立于 OpenAI。部分操作会写入应用内部的 SQLite 数据库和会话日志。应用升级后格式可能改变。先备份两端数据，退出可能写入的客户端，先预检，再确认。请保留原电脑上的项目，直到在目标端验证过续聊。

## 选择迁移方式

| 想做什么 | 在哪里开始 | 终端菜单 |
| --- | --- | --- |
| 换电脑，保留本地桌面项目 | [桌面项目](docs/guide.zh-CN.md#local) · 源电脑导出，目标电脑预检和导入 | 2 → 4 → 3 |
| 在另一台机器用 Codex CLI 续聊 | [CLI 目录](docs/guide.zh-CN.md#local) · 适合没有桌面的服务器 | 10 → 12 → 11 |
| 在本机桌面打开远端项目和聊天 | [迁移到 SSH](docs/guide.zh-CN.md#ssh) · 在源电脑选项目和主机 | 27 测试，26 迁移 |
| SSH 迁移后图片加载失败，已经继续聊天 | [修复已迁移的图片](docs/guide.zh-CN.md#images) · 在原发起电脑预检 | 28 |

**用错模式时的典型现象**是能用 `codex resume` 找到聊天，桌面侧边栏却看不到。独立 CLI 导入只处理文件和可恢复日志。需要在桌面中关联远程项目，请使用「迁移到 SSH」。

## 快速开始

在仓库点 **Code → Download ZIP**，解压到项目目录之外。也可以使用已发布的便携包。无需运行 `pip install`，无需管理员权限。图形界面需要 Tkinter 和图形桌面。

| 系统 | 图形界面 | 终端菜单 |
| --- | --- | --- |
| Windows | 双击 `启动_GUI_Windows.bat` | 双击 `启动_Windows.bat` |
| macOS | `zsh ./启动_GUI_Mac.command` | `zsh ./启动_Mac.command` |
| Linux | `sh ./启动_GUI_Linux.sh` | `sh ./启动_Linux.sh` |

在解压后的目录中也可以直接运行以下命令。Windows PowerShell 将 `python3` 换成 `py -3`。

```bash
python3 -B gpt_migrate.py --version
python3 -B gpt_migrate.py --help
python3 -B gpt_migrate_gui.py
```

### 例一 · 换电脑

1. 在两端初始化兼容的桌面客户端，核对账号和工作区。等任务完成，完全退出客户端和相关扩展。
2. 源电脑运行 `python3 -B gpt_migrate.py scan`，用项目 ID 和完整路径区分同名项目。选择「桌面项目 → 导出」。
3. 将**工具和导出的数据 ZIP**复制到目标电脑。解压工具，保持数据 ZIP 原样。将数据 ZIP 存放在代码仓库之外。
4. 在目标电脑选择「桌面项目 → 导入」，为项目选择新的或空的目录。先预检会话数量、路径和兼容性，再确认导入。

### 例二 · 从电脑迁到 Linux SSH 主机

在源电脑使用系统 OpenSSH。两端都需要 Python 3.9+，目标 Linux 需要已初始化且支持项目和会话接口的 Codex CLI。远端无需安装本工具。先在桌面端用相同 SSH 别名打开目标目录，确认主机身份和非交互式登录可用，再退出客户端并暂停自动重连。

将 `lab-server` 和 `PROJECT_ID` 换成自己的 SSH 别名和扫描所得项目 ID。下面的命令只做连接测试和迁移预检。

```bash
python3 -B gpt_migrate.py ssh-test --ssh-host lab-server
python3 -B gpt_migrate.py scan
python3 -B gpt_migrate.py ssh-migrate --project PROJECT_ID --ssh-host lab-server --dry-run
```

确认主机、远端绝对路径、普通会话数和每条会话状态后，去掉最后的 `--dry-run` 再运行，按提示确认。预检会发送临时程序和必要的元数据，确认后才上传工作包。工具用独立 UUID 创建远端副本，验证后自动取回收据并更新本机桌面关联。

### 如何验收

- **桌面** · 核对目录、项目文件和最近一条问答，打开至少一条旧会话尝试续聊。
- **SSH** · 对照来源普通会话数、远端验证数和本机关联数。重新连接原别名，打开预检时确认的目录。内部记录单独统计。
- **CLI** · 进入目标工作目录，运行导入报告中的 `codex resume <UUID>` 命令。
- **图片** · 检查原聊天和项目内的 `GPT-Recovered-Images/index-*.md`。找到了图片文件，也可能没有可安全替换的原文链接。

## 遇到问题

| 现象 | 建议 |
| --- | --- |
| SSH 进程关闭后又出现 | 暂停自动重连，关闭使用同一账户的 Codex CLI 和 IDE 扩展。可在远端用菜单 14 查进程，保留普通 SSH 终端。 |
| SSH 已迁移，旧图仍加载失败 | 在原电脑运行 `python3 -B gpt_migrate.py ssh-images --dry-run`。有原图可加 `--extra-dir` 指定文件夹。已经续聊时不要先回滚。 |
| Windows OpenSSH 显示 4294967295 | [检查连接诊断和响应校验](docs/guide.zh-CN.md#windows)，先确认失败阶段。 |
| macOS 提示没有执行权限或空白窗口 | 用上表的 `zsh` 命令启动。检查 `python3 -m tkinter`，或直接使用终端菜单。 |
| 会话数比预期少 | 核对同名项目路径、内部记录与缺失日志。缺少原始日志时，SSH 模式可尝试从桌面分页历史恢复可核对的文字。 |

## 边界与数据安全

- macOS、Windows、Linux 支持本机 ZIP 和 CLI 路径转换。Linux 本机桌面适配仍属实验性功能。一站式 SSH 目标限 Linux，一次处理一个单根项目。
- 仅处理本地可识别的数据。云端项目、账户权限、项目记忆隔离、运行中的任务、依赖环境、全局配置和原生多模态附件无法保证还原。SSH 重建的历史以可核对的文字为主。
- 迁移包可能含聊天、图片、历史命令和项目内的密钥。**不要将数据包、数据库、原始日志或迁移收据提交到 GitHub。** 仓库的 `.gitignore` 不会过滤工具导出的项目内容。
- [备份与回滚](docs/guide.zh-CN.md#restore)有范围限制。撤销本机 SSH 侧边栏关联会保留远端文件和聊天。已续聊的副本请先保存现状。

## 开发与许可

[贡献指南](CONTRIBUTING.md) · [版本记录](CHANGELOG.md) · [安全报告](SECURITY.md)

本项目采用自定义的 [Codex Migrate 非商业许可协议 1.0](LICENSE)。源码可查看和修改。允许个人非商业使用、非商业教学和科研。**禁止商用**，包括收费代迁移、商业产品集成和营利性组织内部经营使用。

免费分发原版或修改版时，须保留许可及版权信息，标注改动和日期，并按相同条款向接收者免费提供对应源码。只在内部非商业使用的修改无需公开。用户迁移的项目、聊天及图片仍归各自权利人所有。
