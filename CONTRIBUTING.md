# 参与开发 · Contributing

请用最小的合成项目说明问题。提交 PR 前阅读 [数据安全](SECURITY.md)。提交前请确认你有权按[本项目的非商业许可](LICENSE)发布贡献。未经许可不要引入要求允许商用或与本协议不兼容的第三方代码。

Contribute only material you have the right to distribute under the [noncommercial license](LICENSE).

## 开发环境

Python 3.9+，无第三方 Python 运行依赖。在仓库根目录执行以下命令。Windows 可用 `py -3`。

```bash
python3 -B scripts/check.py
python3 -B scripts/test.py
python3 -B scripts/build.py
```

- `check.py` 检查 Python 源码、入口、CLI 参数、文档相对链接、启动脚本和发布文件清单，可在 Windows、macOS 和 Linux 运行。
- `test.py` 在 Linux 上依次运行 `tests/test_*.py`，覆盖脚本式测试和 unittest。每个测试文件使用独立的临时 HOME、CODEX_HOME 与临时目录。部分桌面测试使用模拟进程表，不会关闭本机应用。测试中包含合成数据库、进程、日志、归档和 SSH 传输替身。正常运行不需要真实 SSH、账号或 API 密钥。请勿启用 Python 的 `-O` 选项。
- 真实 Codex 兼容性测试默认跳过。只在隔离的 Linux 测试环境中主动开启，使用绝对路径指向可信的 Codex 可执行文件。不同版本可能不支持所需的项目或分页协议。

```bash
CODEX_TEST_BINARY=/opt/codex/bin/codex GPT_TEST_REAL_CODEX53=1 python3 -B scripts/test.py
```

For cross-platform checks, run `python scripts/check.py`. Run `python3 scripts/test.py` on Linux for the complete offline suite. Keep test fixtures synthetic and do not include real account state.

## 代码地图

| 文件 | 职责 |
| --- | --- |
| `gpt_migrate.py` / `gpt_migrate_gui.py` | 桌面迁移、参数、终端菜单和 Tk 图形界面 |
| `cli_migration.py` / `path_repair.py` | CLI 迁移和跨平台路径转换 |
| `flow53.py` / `transport53.py` / `remote53.py` | SSH 预检、上传、恢复和状态核验 |
| `desktop53.py` / `history53.py` | 桌面关联、历史解析和副本生成 |
| `ssh_*.py` | 诊断、app-server、收据及分步操作 |
| `images54.py` / `image_*54.py` | 图片收集、远端修补与后续消息保护 |

模块名中的版本数字保留兼容关系。添加远端模块时也要更新 `transport53._WORKER_FILES` 和 `scripts/build.py` 的发布清单。CLI、GUI 应复用预检与确认逻辑。

## 提交前检查

1. 同时覆盖成功、取消、冲突和重试。涉及会话写入时，增加预检后续聊、备份核验、目标已变更和重复运行的回归测试。
2. 不降低路径、目标身份、ZIP 或 SSH 的校验强度。不要为了通过测试在生产入口添加禁用检查的开关。
3. 保留 `.bat` 的 CRLF，以及 Unix 启动脚本的 LF 和执行权限。更新对应语言的文档与变更记录。
4. 阅读 `git diff --cached`，确认没有导出包、截图、数据库、聊天内容和个人路径。

从便携包下载的用户如需运行测试，请使用完整仓库源码。维护者发布步骤见 [发布指南](docs/release.md)。
