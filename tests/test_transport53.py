from hashlib import sha256
import hmac
from io import BytesIO
import os
from pathlib import Path
import platform
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import transport53 as transport


_WORKER = '''
from hashlib import sha256
import os
from pathlib import Path
import signal
import stat
import zipfile
from gpt_migrate import MigrationError
from ssh_app_server import VerificationError

def run(request, bundle):
    mode = stat.S_IMODE(Path(__file__).parent.stat().st_mode)
    print("private stdout")
    os.write(2, b"private stderr")
    if request.get("fail"):
        raise RuntimeError("private worker exception")
    if request.get("diagnostic"):
        raise MigrationError("选择实际目录\\n\\x1b\\u202e" + "x" * 500)
    if request.get("verification"):
        raise VerificationError("请核对远端 Codex 环境。")
    if request.get("interrupt"):
        os.kill(os.getpid(), signal.SIGTERM)
    result = dict(request=request, directory_mode=mode)
    if bundle is not None:
        with zipfile.ZipFile(bundle) as archive:
            result["digest"] = sha256(archive.read("message.txt")).hexdigest()
        result["bundle_mode"] = stat.S_IMODE(bundle.stat().st_mode)
    return result
'''

_SOURCES = {
    "remote53.py": _WORKER,
    "gpt_migrate.py": "class MigrationError(Exception): pass\n",
    "ssh_app_server.py": "class VerificationError(Exception): pass\n",
}

_FAKE_SSH = '''
import os
import select
import shlex
import subprocess
import sys
import time

args = sys.argv[1:]
if args == ["-V"]:
    print("OpenSSH_for_Windows_8.1p1, private extra version text", file=sys.stderr)
    sys.exit(0)
if any(arg.lower().startswith("stdinnull") for arg in args):
    print("command-line: line 0: Bad configuration option: stdinnull", file=sys.stderr)
    sys.exit(255)
assert args[-3:-1] == ["--", "gpu-test"]
assert "-T" in args
assert "BatchMode=yes" in args
assert "StrictHostKeyChecking=yes" in args
assert "ClearAllForwardings=yes" in args
assert "ForwardAgent=no" in args
assert "ForwardX11=no" in args
assert "PermitLocalCommand=no" in args
assert "\\n" not in args[-1] and "\\r" not in args[-1]
assert len(args[-1].encode("ascii")) < 300
remote = shlex.split(args[-1])
assert remote[:-1] == ["python3", "-I", "-S", "-B", "-u", "-c"]
if "GPTM_TEST_SSH_ERROR" in os.environ:
    print(os.environ["GPTM_TEST_SSH_ERROR"], file=sys.stderr)
    sys.exit(255)
if "GPTM_TEST_SSH_SLEEP" in os.environ:
    time.sleep(10)
if "GPTM_TEST_SSH_NOISE" in os.environ:
    os.write(1, b"private login banner\\n")
if "GPTM_TEST_SSH_WAIT_FOR_EOF" in os.environ:
    process = subprocess.run([sys.executable, *remote[1:]], stdout=subprocess.PIPE, check=True)
    assert not select.select([0], [], [], 0)[0], "SSH stdin closed before the reply"
    sys.stdout.buffer.write(process.stdout[:1])
    sys.stdout.buffer.flush()
    time.sleep(0.02)
    assert not select.select([0], [], [], 0)[0], "SSH stdin closed after a partial reply"
    sys.stdout.buffer.write(process.stdout[1:])
    sys.stdout.buffer.flush()
    assert sys.stdin.buffer.read(1) == b""
    if "GPTM_TEST_SSH_LATE_NOISE" in os.environ:
        os.write(1, b"private trailing output")
    sys.exit(0)
os.execv(sys.executable, [sys.executable, *remote[1:]])
'''


def _worker_reply(response, nonce):
    frame = transport._MAGIC + struct.pack(">I", len(response)) + response
    return frame + hmac.digest(nonce, frame, "sha256")


def _check_reply(challenge):
    reply = challenge + b"\n3.12.0\ngpu-test"
    frame = struct.pack(">H", len(reply)) + reply
    return frame + sha256(frame).digest()


class HostAliasTests(unittest.TestCase):
    def test_only_literal_aliases_reach_ssh(self):
        for valid in ("gpu-01", "GPU_linux.core", "127.0.0.1"):
            self.assertTrue(transport.valid_host_alias(valid))
        with patch.object(transport.shutil, "which") as which:
            for invalid in (None, "", "-oProxyCommand=sh", "user@gpu", "gpu:22", "gpu\n", "gpu -oX", "gpu;whoami", "*", "./gpu"):
                with self.subTest(host=invalid), self.assertRaises(transport.TransportError):
                    transport.call(invalid, {})
                with self.subTest(host=invalid), self.assertRaises(transport.TransportError):
                    transport.check_connection(invalid)
            which.assert_not_called()

    def test_zip_requires_a_confirmed_request(self):
        with patch.object(transport.shutil, "which") as which:
            for request in ({}, {"dry_run": True}, {"dry_run": False}, {"dry_run": True, "approved_plan": {}}):
                with self.subTest(request=request), self.assertRaisesRegex(transport.TransportError, "确认方案"):
                    transport.call("gpu-test", request, Path("local.zip"))
            which.assert_not_called()

    def test_reports_missing_client(self):
        with patch.object(transport.shutil, "which", return_value=None), self.assertRaisesRegex(transport.TransportError, "OpenSSH"):
            transport.call("gpu-test", {})

    def test_response_rejects_bad_digest_and_stdout_noise(self):
        nonce = bytes(transport._NONCE_SIZE)
        response = b'{"result":{"ready":true}}'
        frame = _worker_reply(response, nonce)
        for reply in (frame[:-32] + bytes(32), b"notice\n" + frame, frame + b"notice\n", frame[:-1]):
            with self.subTest(reply=reply), self.assertRaisesRegex(transport.TransportError, "无效的迁移响应"):
                transport._read_output(BytesIO(reply), nonce)

    def test_signed_response_rejects_wrong_nonce_and_malformed_json(self):
        nonce = bytes(transport._NONCE_SIZE)
        valid = b'{"result":{"ready":true}}'
        for reply in (_worker_reply(valid, b"x" * transport._NONCE_SIZE),
                      _worker_reply(b'{"error":"worker","error":"python"}', nonce),
                      _worker_reply(b'{"result":{"ready":NaN}}', nonce),
                      _worker_reply(b'{"error":"unknown"}', nonce)):
            with self.subTest(reply=reply), self.assertRaisesRegex(transport.TransportError, "无效的迁移响应"):
                transport._read_output(BytesIO(reply), nonce)
        self.assertEqual(transport._read_output(BytesIO(_worker_reply(valid, nonce)), nonce),
                         {"result": {"ready": True}})

    def test_windows_prefers_native_client_to_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "path").mkdir()
            (root / "path" / "ssh.exe").touch()
            native = root / "System32" / "OpenSSH" / "ssh.exe"
            wow64 = root / "Sysnative" / "OpenSSH" / "ssh.exe"
            with patch.object(transport.sys, "platform", "win32"), \
                    patch.object(transport, "_windows_directory", return_value=root), \
                    patch.object(transport.os, "get_exec_path", return_value=[str(root / "path")]):
                self.assertEqual(transport._ssh_executable(), str(root / "path" / "ssh.exe"))
                native.parent.mkdir(parents=True)
                native.touch()
                self.assertEqual(transport._ssh_executable(), str(native))
                wow64.parent.mkdir(parents=True)
                wow64.touch()
                self.assertEqual(transport._ssh_executable(), str(wow64))

    def test_windows_32_bit_failure_explains_status_without_stderr(self):
        for status in (-1, 4294967295):
            with self.subTest(status=status):
                message = transport._ssh_error(status, b"")
                self.assertIn("32 位退出码 -1", message)
                self.assertIn("0xffffffff", message)
                self.assertIn("4294967295", message)

    def test_windows_failure_includes_client_without_retrying_migration(self):
        executable = "C:\\Windows\\Syste\u202em32\\OpenSSH\\ssh.exe"

        def fail_once(arguments, payload, response, errors, timeout):
            if arguments[-1] == "-V":
                errors.write(b"OpenSSH_for_Windows_9.5p1, private version annotation\n")
                return 0
            return 4294967295

        with patch.object(transport.sys, "platform", "win32"), \
                patch.object(transport, "_ssh_executable", return_value=executable), \
                patch.object(transport, "_run_ssh", side_effect=fail_once) as run:
            with self.assertRaisesRegex(transport.TransportError, "32 位退出码 -1") as failure:
                transport.call("gpu-test", {"dry_run": True})
        message = str(failure.exception)
        self.assertIn("C:\\Windows\\Syste?m32\\OpenSSH\\ssh.exe", message)
        self.assertIn("OpenSSH for Windows 9.5p1", message)
        self.assertNotIn("private", message)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[0], [executable, "-V"])

    def test_windows_missing_exit_status_with_the_current_connection_reply(self):
        def ssh(arguments, payload, response, errors, timeout):
            if arguments[-1] == "-V":
                self.assertEqual(arguments, ["ssh.exe", "-V"])
                errors.write(b"OpenSSH_for_Windows_9.5p2\n")
                return 0
            self.assertIn("-v", arguments)
            response.write(_check_reply(payload.read()))
            return 0xFFFFFFFF

        with patch.object(transport.sys, "platform", "win32"), \
                patch.object(transport, "_ssh_executable", return_value="ssh.exe"), \
                patch.object(transport, "_run_ssh", side_effect=ssh), patch("builtins.print") as report:
            result = transport.check_connection("gpu-test")
        self.assertTrue(result["exit_status_warning"])
        self.assertEqual((result["python"], result["hostname"]), ("3.12.0", "gpu-test"))
        report.assert_called_once_with(transport._EXIT_STATUS_WARNING, flush=True)

    def test_connection_fallback_rejects_invalid_or_ambiguous_replies(self):
        for status, diagnostic, damage in (
            (-1, b"", lambda frame: frame[:-1]),
            (-1, b"", lambda frame: b""),
            (-1, b"", lambda frame: _check_reply(b"x" * transport._CHECK_SIZE)),
            (-1, b"", lambda frame: frame + b"x"),
            (-1, b"Host key verification failed.\n", lambda frame: frame),
            (-1, b"x" * (transport._SSH_DIAGNOSTIC_READ + 1), lambda frame: frame),
            (255, b"", lambda frame: frame),
        ):
            def ssh(arguments, payload, response, errors, timeout):
                if arguments[-1] == "-V":
                    errors.write(b"OpenSSH_for_Windows_9.5p2\n")
                    return 0
                response.write(damage(_check_reply(payload.read())))
                errors.write(diagnostic)
                return status

            with self.subTest(status=status, diagnostic=diagnostic[:40]), \
                    patch.object(transport.sys, "platform", "win32"), \
                    patch.object(transport, "_ssh_executable", return_value="ssh.exe"), \
                    patch.object(transport, "_run_ssh", side_effect=ssh), patch("builtins.print") as report:
                with self.assertRaises(transport.TransportError):
                    transport.check_connection("gpu-test")
                report.assert_not_called()

    def test_windows_worker_fallback_accepts_verified_result_and_failure_without_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / "bundle.zip"
            bundle.write_bytes(b"local test bundle")
            for status, request, package, body in (
                (-1, {"dry_run": True}, None, b'{"result":{"ready":true}}'),
                (0xFFFFFFFF, {"dry_run": False, "approved_plan": {}}, bundle, b'{"result":{"ready":true}}'),
                (-1, {"dry_run": True}, None, b'{"error":"worker"}'),
            ):
                def ssh(arguments, payload, response, errors, timeout):
                    if arguments[-1] == "-V":
                        errors.write(b"OpenSSH_for_Windows_9.5p2\n")
                        return 0
                    self.assertIn("-v", arguments)
                    payload.seek(-transport._NONCE_SIZE, os.SEEK_END)
                    response.write(_worker_reply(body, payload.read()))
                    return status

                with self.subTest(status=status, request=request, body=body), \
                        patch.object(transport.sys, "platform", "win32"), \
                        patch.object(transport, "_ssh_executable", return_value="ssh.exe"), \
                        patch.object(transport, "_run_ssh", side_effect=ssh) as run, \
                        patch("builtins.print") as report:
                    if body.startswith(b'{"error"'):
                        with self.assertRaisesRegex(transport.TransportError, "执行失败"):
                            transport.call("gpu-test", request, package)
                    else:
                        self.assertEqual(transport.call("gpu-test", request, package), {"ready": True})
                report.assert_called_once_with(transport._EXIT_STATUS_WARNING, flush=True)
                invocations = [entry for entry in run.call_args_list if entry.args[0][-1] != "-V"]
                self.assertEqual(len(invocations), 1)

    def test_worker_fallback_rejects_replayed_reply_and_other_statuses(self):
        saved_reply = []
        for system, status, expected in (
            ("win32", 0xFFFFFFFF, None),
            ("win32", 0xFFFFFFFF, "无效的迁移响应"),
            ("win32", 255, "退出码 255"),
            ("linux", -1, "32 位退出码 -1"),
        ):
            def ssh(arguments, payload, response, errors, timeout):
                if arguments[-1] == "-V":
                    errors.write(b"OpenSSH_for_Windows_9.5p2\n")
                    return 0
                payload.seek(-transport._NONCE_SIZE, os.SEEK_END)
                nonce = payload.read()
                fresh = _worker_reply(b'{"result":{"ready":true}}', nonce)
                if expected is None:
                    saved_reply.append(fresh)
                response.write(saved_reply[0] if status == 0xFFFFFFFF else fresh)
                return status

            with self.subTest(system=system, status=status, expected=expected), \
                    patch.object(transport.sys, "platform", system), \
                    patch.object(transport, "_ssh_executable", return_value="ssh.exe"), \
                    patch.object(transport, "_run_ssh", side_effect=ssh), patch("builtins.print") as report:
                if expected is None:
                    self.assertEqual(transport.call("gpu-test", {"dry_run": True}), {"ready": True})
                    report.assert_called_once()
                else:
                    with self.assertRaisesRegex(transport.TransportError, expected):
                        transport.call("gpu-test", {"dry_run": True})
                    report.assert_not_called()

    def test_classifies_ssh_diagnostics_without_disclosing_stderr(self):
        cases = (
            (255, b"private-config line 17: Bad configuration option: private-secret", "第 17 行"),
            (255, b"command-line: Bad configuration option: StdinNull", "不识别 StdinNull"),
            (255, b"Bad owner or permissions on private-config", "权限问题"),
            (255, b"Load key private-secret: error in libcrypto", "读取或使用 SSH 密钥"),
            (255, b"CreateProcessW failed error:2 private-proxy-command", "Win32 错误 2"),
            (255, b"Permission denied (publickey,keyboard-interactive). private-host", "身份验证失败"),
            (255, b"read_passphrase: can't open /dev/tty: private-file", "认证需要交互"),
            (126, b"sh: python3: Permission denied: private-file", "Python 3.9"),
            (255, b"sh: python3: Permission denied: private-file", "Python 3.9"),
            (255, b"Connection reset by private-host", "提前断开"),
        )
        for status, diagnostic, hint in cases:
            with self.subTest(hint=hint):
                message = transport._ssh_error(status, diagnostic)
                self.assertIn(hint, message)
                self.assertNotIn("private", message)


@unittest.skipUnless(os.name == "posix", "the remote bootstrap targets POSIX Linux")
class SshProtocolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote_tmp = self.root / "remote-tmp"
        self.remote_tmp.mkdir()
        for name in transport._WORKER_FILES:
            (self.root / name).write_text(_SOURCES.get(name, "# Dependency\n"), encoding="utf-8")

        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        fake_ssh = fake_bin / "ssh"
        fake_client = fake_bin / "fake_ssh.py"
        fake_client.write_text(_FAKE_SSH, encoding="utf-8")
        fake_ssh.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake_client))} \"$@\"\n", encoding="utf-8")
        fake_ssh.chmod(0o700)
        source_patch = patch.object(transport, "_SOURCE_DIR", self.root)
        environment_patch = patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                                                    "TMPDIR": str(self.remote_tmp)})
        for fixture_patch in (source_patch, environment_patch):
            fixture_patch.start()
            self.addCleanup(fixture_patch.stop)

    def test_preflight_sends_metadata_and_cleans_workspace(self):
        request = {"dry_run": True, "directory": "/tmp/项目 '$(literal)'\nnext"}
        result = transport.call("gpu-test", request)
        self.assertEqual(result, {"request": request, "directory_mode": 0o700})
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_connection_check_on_old_client_without_reading_migration_sources(self):
        with patch.object(transport, "_write_input", side_effect=AssertionError("must not prepare a migration")):
            result = transport.check_connection("gpu-test")
        self.assertEqual(result, {"client": str(self.root / "bin" / "ssh"),
                                  "version": "OpenSSH for Windows 8.1p1",
                                  "python": platform.python_version(),
                                  "hostname": socket.gethostname()})
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_connection_check_rejects_extra_stdout_without_disclosing_it(self):
        with patch.dict(os.environ, {"GPTM_TEST_SSH_NOISE": "yes"}):
            with self.assertRaisesRegex(transport.TransportError, "二进制回显校验失败") as failure:
                transport.check_connection("gpu-test")
        self.assertNotIn("private", str(failure.exception))

    def test_zip_stream_round_trip(self):
        payload = b"z" * (transport._BLOCK + 50)
        bundle = self.root / "本地 '$(literal)'.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("message.txt", payload)

        result = transport.call("gpu-test", {"dry_run": False, "approved_plan": {"ready": True}}, bundle)
        self.assertEqual(result["digest"], sha256(payload).hexdigest())
        self.assertEqual(result["bundle_mode"], 0o600)
        self.assertEqual(list(self.remote_tmp.iterdir()), [])
        self.assertTrue(bundle.exists())

    def test_remote_rejects_tampered_code_and_zip(self):
        bundle = self.root / "test.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("message.txt", "message")
        stream = BytesIO()
        transport._write_input(stream, {"dry_run": False, "approved_plan": {}}, bundle)
        data = stream.getvalue()
        header_size = len(transport._BOOTSTRAP) + len(transport._MAGIC) + 4
        metadata_size = struct.unpack(">I", data[header_size - 4:header_size])[0]
        source_position = header_size + metadata_size + 32
        zip_position = len(data) - transport._NONCE_SIZE - 32 - bundle.stat().st_size
        damaged_requests = [data[:-1]]
        for offset in (source_position, zip_position, len(data) - 1):
            damaged = bytearray(data)
            damaged[offset] ^= 1
            damaged_requests.append(damaged)
        for damaged in damaged_requests:
            completed = subprocess.run([sys.executable, *shlex.split(transport._REMOTE_COMMAND)[1:]],
                                       input=damaged, capture_output=True, check=False)
            self.assertEqual(completed.returncode, transport._INPUT_ERROR)
            self.assertEqual((completed.stdout, completed.stderr), (b"", b""))
            self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_remote_rejects_tampered_bootstrap_before_execution(self):
        stream = BytesIO()
        transport._write_input(stream, {"dry_run": True}, None)
        data = bytearray(stream.getvalue())
        data[0] ^= 1
        completed = subprocess.run([sys.executable, *shlex.split(transport._REMOTE_COMMAND)[1:]],
                                   input=data, capture_output=True, check=False)
        self.assertEqual(completed.returncode, transport._INPUT_ERROR)
        self.assertEqual((completed.stdout, completed.stderr), (b"", b""))
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_binary_pipe_relay_streams_large_zip_and_connection_check(self):
        payload = bytes(range(256)) * (transport._BLOCK // 128)
        bundle = self.root / "binary.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            archive.writestr("message.txt", payload)
        with patch.object(transport, "_run_ssh", wraps=transport._run_ssh_pipes), \
                patch.dict(os.environ, {"GPTM_TEST_SSH_WAIT_FOR_EOF": "yes"}), \
                patch.object(transport, "_CHECK_TIMEOUT", 5), patch.object(transport, "_SSH_TIMEOUT", 5):
            connected = transport.check_connection("gpu-test")
            result = transport.call("gpu-test", {"dry_run": False, "approved_plan": {"ready": True}}, bundle)
        self.assertEqual(connected["hostname"], socket.gethostname())
        self.assertEqual(result["digest"], sha256(payload).hexdigest())
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_pipe_relay_rejects_additional_output_after_releasing_stdin(self):
        fixture = {"GPTM_TEST_SSH_WAIT_FOR_EOF": "yes", "GPTM_TEST_SSH_LATE_NOISE": "yes"}
        with patch.object(transport, "_run_ssh", wraps=transport._run_ssh_pipes), \
                patch.dict(os.environ, fixture), patch.object(transport, "_SSH_TIMEOUT", 5):
            with self.assertRaisesRegex(transport.TransportError, "无效的迁移响应") as failure:
                transport.call("gpu-test", {"dry_run": True})
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_worker_exception_and_signal_clean_and_redact(self):
        for case, message in (("fail", "执行失败"), ("interrupt", "被中断")):
            with self.subTest(case=case), self.assertRaisesRegex(transport.TransportError, message) as failure:
                transport.call("gpu-test", {case: True, "dry_run": True})
            self.assertNotIn("private", str(failure.exception))
            self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_actionable_diagnostics_are_bounded_and_printable(self):
        with self.assertRaisesRegex(transport.TransportError, "选择实际目录") as failure:
            transport.call("gpu-test", {"diagnostic": True, "dry_run": True})
        detail = str(failure.exception)
        self.assertEqual(len(detail), transport._MAX_DIAGNOSTIC)
        self.assertTrue(detail.isprintable())
        with self.assertRaisesRegex(transport.TransportError, "请核对远端 Codex 环境"):
            transport.call("gpu-test", {"verification": True, "dry_run": True})
        self.assertEqual(list(self.remote_tmp.iterdir()), [])

    def test_ssh_error_reports_host_key_failure_without_raw_stderr(self):
        with patch.dict(os.environ, {"GPTM_TEST_SSH_ERROR": "Host key verification failed. private data"}):
            with self.assertRaisesRegex(transport.TransportError, "主机密钥校验失败") as failure:
                transport.call("gpu-test", {"dry_run": True})
        self.assertNotIn("private", str(failure.exception))

    def test_local_timeout_kills_ssh(self):
        with patch.object(transport, "_SSH_TIMEOUT", 0.1), patch.dict(os.environ, {"GPTM_TEST_SSH_SLEEP": "yes"}):
            with self.assertRaisesRegex(transport.TransportError, "等待 SSH 迁移结果超时"):
                transport.call("gpu-test", {"dry_run": True})


if __name__ == "__main__":
    unittest.main()
