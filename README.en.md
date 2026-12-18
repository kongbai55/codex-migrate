![Codex Migrate](docs/banner.svg)

# Codex Migrate

Move a local ChatGPT or Codex project with its recoverable conversation history to another computer or a Linux SSH host. Use the desktop GUI or the terminal menu. Both interfaces currently use Chinese.

[简体中文](README.md) · [Chinese reference](docs/guide.zh-CN.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

**v5.4.0** · Python 3.9+ · Standard library only · macOS / Windows / Linux · [Noncommercial use only](LICENSE)

> [!WARNING]
> Independent project, unaffiliated with OpenAI. Some operations modify internal SQLite databases and session logs. Back up both ends, stop clients that may write to the same profile and run a preflight. Keep the original project until you verify the files and resume a conversation on the destination.

## Start

Download and extract the source ZIP outside your project. In the extracted directory run one of the following commands. On Windows use `py -3` in place of `python3`. The GUI requires Tkinter and a graphical desktop.

```bash
python3 -B gpt_migrate_gui.py
python3 -B gpt_migrate.py
python3 -B gpt_migrate.py --help
```

| Goal | Terminal menu | Notes |
| --- | --- | --- |
| Local desktop project | 2 export → 4 preflight → 3 import | Initialize compatible clients on both ends. Linux desktop support is experimental. |
| Standalone Codex CLI | 10 export → 12 preflight → 11 import | Use `codex resume` with the printed UUID. This route does not register an SSH sidebar project. |
| Local desktop to Linux SSH | 27 test → 26 migrate | Run on the original computer. One single-root project at a time. |
| Repair images in a migrated SSH copy | 28 | Run on the original computer with the previous run record. |

For a local transfer, copy the tool and the exported data ZIP to the destination. Keep the data ZIP compressed. Choose a new or empty project directory. Compare the preview with the source before confirming the import.

## Linux SSH example

Use a trusted OpenSSH alias and verify its fingerprint first. Configure non-interactive authentication. Both computers need Python 3.9+. The server needs an initialized Codex CLI with compatible project and thread APIs. Open the remote folder once in the desktop app under the same alias, then disconnect and disable automatic reconnection during migration.

Replace `lab-server` and `PROJECT_ID` with your own values. Run these commands locally.

```bash
python3 -B gpt_migrate.py ssh-test --ssh-host lab-server
python3 -B gpt_migrate.py scan
python3 -B gpt_migrate.py ssh-migrate --project PROJECT_ID --ssh-host lab-server --dry-run
```

Preflight sends a temporary worker and metadata. Check the resolved host, absolute path and ordinary conversation count. Remove `--dry-run` to proceed with confirmation. The tool uploads the working archive, creates separate remote copies, verifies recoverable text and uses the returned receipts to associate verified conversations with the local desktop sidebar. Reconnect and check the last exchange in each conversation.

## Recovery and limits

- If a previously migrated conversation has broken links, use `python3 -B gpt_migrate.py ssh-images --dry-run`. Check the selected batch, or pass `--run` with the original `run.json`. Supply a trusted image directory with `--extra-dir` if needed.
- The repair tool backs up the current log before edits, verifies the original migrated portion and checks that later bytes remain unchanged. When a link cannot be safely patched, recovered images may only appear in `GPT-Recovered-Images/index-*.md`. Missing image bytes cannot be reconstructed from a filename.
- Local SSH association undo leaves remote files and conversations in place. Avoid rolling back an active conversation. App storage changes, unavailable logs and incomplete projections can limit recovery.
- Cloud projects, project memory policies, account permissions, live tasks, environment dependencies and native attachments are outside the guaranteed scope. Review exported projects for secrets. Keep chat logs, archives and receipts out of Git and issue reports.

## License

Source is available under the custom [Codex Migrate Noncommercial License 1.0](LICENSE). **Commercial use is prohibited**, including paid migration, integration into commercial products and internal business use by for-profit organizations.

Noncommercial use, study and modification are permitted. Distribute only free of charge, under the same terms, with corresponding source, notices and dated descriptions of changes. Private noncommercial changes need not be published. Migrated user materials retain their own rights.
