import unittest

from ssh_diagnostics import error_detail, failure_summary, fatal_diagnostic


_WINDOWS_LOG = rb"""OpenSSH_for_Windows_9.5p2, LibreSSL 3.8.2
debug1: Reading configuration data C:\Users\private-user\.ssh\config
debug1: Setting implicit ProxyCommand from ProxyJump: ssh -W '[private-host]:22' private-jump
debug1: Executing proxy command: exec ssh -W '[private-host]:22' private-jump
debug1: identity file C:\Users\private-user\.ssh\id_ed25519 type -1
debug1: load_hostkeys: fopen C:\Users\private-user\.ssh\known_hosts2: No such file or directory
debug1: get_agent_identities: ssh_get_authentication_socket: No such file or directory
debug1: sign_and_send_pubkey: signing using ssh-ed25519 SHA256:private-fingerprint
"""
_COMMAND_LOG = rb"""Authenticated to private-host (via proxy) using "publickey".
debug1: Sending command: python3 -c 'print("private-command: permission denied; python3 not found")'
"""


class SshDiagnosticsTests(unittest.TestCase):
    def test_verbose_win32_noise_does_not_mask_a_real_connection_error(self):
        diagnostic = _WINDOWS_LOG + b"ssh: connect to host private-host port 22: Connection timed out\r\n"
        detail = error_detail(0xFFFFFFFF, diagnostic)
        self.assertIn("无法连接远端主机", detail)
        self.assertNotIn("private-", detail)
        self.assertFalse(fatal_diagnostic(diagnostic))

    def test_authenticated_windows_failure_has_no_credential_hint(self):
        diagnostic = _WINDOWS_LOG + (
            b"debug1: sign_and_send_pubkey: signing failed for private-key from agent: agent refused operation\n"
        ) + _COMMAND_LOG + b"debug1: Exit status -1\r\n"
        self.assertFalse(fatal_diagnostic(diagnostic))
        detail = error_detail(-1, diagnostic)
        self.assertIn("非交互命令", detail)
        self.assertNotIn("口令", detail)
        summary = failure_summary(diagnostic, 0)
        for clue in ("已尝试通过代理或跳板连接", "已记录 SSH 认证成功", "已发送远端命令请求",
                     "未记录远端退出状态", "未收到标准输出"):
            self.assertIn(clue, summary)
        self.assertNotIn("private-", detail + summary)

    def test_real_exit_status_and_short_output_are_distinct_from_no_status_or_output(self):
        diagnostic = _WINDOWS_LOG + _COMMAND_LOG + (
            b"debug1: client_input_channel_req: channel 0 rtype exit-status reply 0\n"
            b"debug1: Exit status 0\n"
        )
        self.assertFalse(fatal_diagnostic(diagnostic))
        summary = failure_summary(diagnostic, 5)
        self.assertIn("已记录远端退出状态", summary)
        self.assertIn("收到 5 字节标准输出", summary)
        self.assertNotIn("private-", summary)

    def test_explicit_signal_and_exec_rejection_are_fatal(self):
        cases = (
            (b"debug1: client_input_channel_req: channel 0 rtype exit-signal reply 0\n", "退出信号", "被信号中止"),
            (b"Killed by signal 1.\n", "退出信号", "被信号中止"),
            (b"exec request failed on channel 0\n", "远端命令请求失败", "未能启动远端命令"),
        )
        for error, phase, detail in cases:
            with self.subTest(error=error):
                diagnostic = _WINDOWS_LOG + _COMMAND_LOG + error
                self.assertTrue(fatal_diagnostic(diagnostic))
                self.assertIn(phase, failure_summary(diagnostic, 0))
                self.assertIn(detail, error_detail(-1, diagnostic))

    def test_nonzero_debug_exit_status_prevents_fallback_to_stdout(self):
        for status in (1, 255, 4294967294):
            with self.subTest(status=status):
                diagnostic = _WINDOWS_LOG + f"debug1: Exit status {status}\r\n".encode("ascii")
                self.assertTrue(fatal_diagnostic(diagnostic))
                self.assertIn("非零远端退出状态", error_detail(-1, diagnostic))
                self.assertIn("非零远端退出状态", failure_summary(diagnostic, 33))
        for ending in (b"debug1: Exit status 0", b"debug1: Exit status -1",
                       b"debug1: Exit status 4294967295", b"Exit status 1"):
            with self.subTest(ending=ending):
                self.assertFalse(fatal_diagnostic(_WINDOWS_LOG + ending))

    def test_real_errors_remain_actionable_with_verbose_noise(self):
        cases = (
            (b"private-config line 17: Bad configuration option: private-setting", "第 17 行", True),
            (b"command-line: line 0: Bad configuration option: StdinNull", "不识别 StdinNull", True),
            (b"Bad owner or permissions on private-config", "权限问题", True),
            (b"Host key verification failed. private-host", "主机密钥校验失败", True),
            (b"No ED25519 host key is known for private-host and you have requested strict checking.",
             "主机密钥校验失败", True),
            (b"@ WARNING: UNPROTECTED PRIVATE KEY FILE! @", "读取或使用 SSH 密钥", True),
            (b"Load key private-key: error in libcrypto", "读取或使用 SSH 密钥", False),
            (b"debug1: CreateProcessW failed error:2 private-proxy", "Win32 错误 2", False),
            (b"debug1: read_passphrase: can't open CONIN$: private-detail", "认证需要交互", False),
            (b"private-user@private-host SECRET: Permission denied (publickey,keyboard-interactive)",
             "身份验证失败", True),
            (b"sh: python3: Permission denied: private-file", "Python 3.9", False),
            (b"ssh: Could not resolve hostname private-host: No such host is known.", "无法解析", False),
            (b"Connection reset by private-host", "提前断开", False),
        )
        for error, hint, fatal in cases:
            with self.subTest(hint=hint):
                diagnostic = _WINDOWS_LOG + error
                detail = error_detail(0xFFFFFFFF, diagnostic)
                self.assertIn(hint, detail)
                self.assertNotIn("private-", detail)
                self.assertNotIn("SECRET", detail)
                self.assertIs(fatal_diagnostic(diagnostic), fatal)

    def test_ignores_innocent_debug_lines_that_look_like_errors(self):
        diagnostic = b"\n".join((
            b"debug1: Executing proxy command: private-shell 'Permission denied'",
            b"debug1: identity file /private-path/Host key verification failed type -1",
            b"debug1: load_hostkeys: fopen /private-path/private-proxyjump: No such file or directory",
            b"debug1: get_agent_identities: ssh_get_authentication_socket: Permission denied",
            b"debug1: sign_and_send_pubkey: signing using private-signature",
        ))
        self.assertEqual(error_detail(-1, diagnostic), error_detail(-1, b""))
        self.assertFalse(fatal_diagnostic(diagnostic))

    def test_utf16_diagnostics_and_status_only_explanations(self):
        diagnostic = "Host key verification failed. 私有主机".encode("utf-16")
        self.assertIn("主机密钥校验失败", error_detail(-1, diagnostic))
        self.assertNotIn("私有主机", error_detail(-1, diagnostic))
        self.assertTrue(fatal_diagnostic(diagnostic))
        self.assertIn("二进制输入未通过校验", error_detail(65, b""))
        self.assertIn("Python 3.9", error_detail(127, b""))

    def test_long_unrecognized_lines_are_ignored(self):
        diagnostic = (b"private: " * 14895)[:128 * 1024]
        self.assertEqual(error_detail(-1, diagnostic), error_detail(-1, b""))
        self.assertFalse(fatal_diagnostic(diagnostic))
        self.assertEqual(failure_summary(diagnostic, 0), failure_summary(b"", 0))


if __name__ == "__main__":
    unittest.main()
