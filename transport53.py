"""Run the v5.3 migration worker via an existing OpenSSH host alias."""

from contextlib import ExitStack
import errno
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic
from typing import Optional

import ssh_diagnostics


_SOURCE_DIR = Path(__file__).resolve().parent
_WORKER_FILES = (
    "image_remote54.py", "images54.py", "image_patch54.py", "desktop53.py", "ssh_desktop.py",
    "remote53.py", "history53.py", "gpt_migrate.py", "cli_migration.py", "path_repair.py",
    "ssh_migration.py", "ssh_app_server.py", "ssh_server_prepare.py", "ssh_receipt.py",
)
_MAGIC = b"GPTM53\x00\x02"
_NONCE_SIZE = 32
_MAX_METADATA = 32 * 1024 * 1024
_MAX_SOURCE = 1024 * 1024
_MAX_RESULT = 32 * 1024 * 1024
_MAX_DIAGNOSTIC = 400
_BLOCK = 1024 * 1024
_REMOTE_TIMEOUT = 600
_SSH_TIMEOUT = _REMOTE_TIMEOUT + 30
_CHECK_TIMEOUT = 30
_VERSION_TIMEOUT = 5
_SSH_DIAGNOSTIC_READ = 128 * 1024
_MAX_FRAME = len(_MAGIC) + 4 + _MAX_RESULT + 32
_INPUT_ERROR = 65
_NO_EXIT_STATUS = (-1, 0xFFFFFFFF)
_EXIT_STATUS_WARNING = "警告：Windows OpenSSH 返回退出码 -1（4294967295），已按本次请求通过校验的远端响应判断结果。"


class TransportError(RuntimeError):
    """The local SSH invocation or remote worker protocol failed."""


def valid_host_alias(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}", value) is not None


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


# The short shell argument checks the bootstrap before running it from stdin.
_BOOTSTRAP = (
    f"MAGIC = {_MAGIC!r}\n"
    f"NONCE_SIZE = {_NONCE_SIZE}\n"
    f"INPUT_ERROR = {_INPUT_ERROR}\n"
    f"WORKER_FILES = {_WORKER_FILES!r}\n"
    f"MAX_METADATA = {_MAX_METADATA}\n"
    f"MAX_SOURCE = {_MAX_SOURCE}\n"
    f"MAX_RESULT = {_MAX_RESULT}\n"
    f"MAX_DIAGNOSTIC = {_MAX_DIAGNOSTIC}\n"
    f"BLOCK = {_BLOCK}\n"
    f"TIMEOUT = {_REMOTE_TIMEOUT}\n"
    + r'''
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import signal
import sqlite3
import struct
import sys
import tempfile
from zipfile import BadZipFile


class InvalidRequest(Exception):
    pass


class Interrupted(BaseException):
    pass


def interrupt(signum, frame):
    raise Interrupted()


def read_exact(count):
    data = sys.stdin.buffer.read(count)
    if len(data) != count:
        raise InvalidRequest()
    return data


def receive(temp):
    if read_exact(len(MAGIC)) != MAGIC:
        raise InvalidRequest()
    size = struct.unpack(">I", read_exact(4))[0]
    if not 0 < size <= MAX_METADATA:
        raise InvalidRequest()
    metadata = read_exact(size)
    if sha256(metadata).digest() != read_exact(32):
        raise InvalidRequest()
    try:
        manifest = json.loads(metadata)
    except (ValueError, RecursionError):
        raise InvalidRequest() from None
    if not isinstance(manifest, dict) or set(manifest) != {"request", "sources", "bundle_size", "nonce_digest"}:
        raise InvalidRequest()
    request, sources, bundle_size = (manifest[key] for key in ("request", "sources", "bundle_size"))
    if not isinstance(request, dict) or not isinstance(sources, dict) or set(sources) != set(WORKER_FILES):
        raise InvalidRequest()
    for name in WORKER_FILES:
        length = sources[name]
        if type(length) is not int or not 0 < length <= MAX_SOURCE:
            raise InvalidRequest()
        source = read_exact(length)
        if sha256(source).digest() != read_exact(32):
            raise InvalidRequest()
        (temp / name).write_bytes(source)
    bundle = None
    if bundle_size is not None:
        if type(bundle_size) is not int or not 0 < bundle_size:
            raise InvalidRequest()
        bundle = temp / "bundle.zip"
        digest = sha256()
        with bundle.open("xb") as stream:
            remaining = bundle_size
            while remaining:
                block = read_exact(min(BLOCK, remaining))
                stream.write(block)
                digest.update(block)
                remaining -= len(block)
        if digest.digest() != read_exact(32):
            raise InvalidRequest()
    nonce = read_exact(NONCE_SIZE)
    if sha256(nonce).hexdigest() != manifest["nonce_digest"]:
        raise InvalidRequest()
    return request, bundle, nonce


def execute(request, bundle):
    from gpt_migrate import MigrationError
    from remote53 import run
    from ssh_app_server import VerificationError

    try:
        result = run(request, bundle)
    except (MigrationError, VerificationError) as exc:
        text = str(exc)[:MAX_DIAGNOSTIC]
        detail = "".join(char if char.isprintable() else " " for char in text).strip()
        return {"error": "diagnostic", "detail": detail} if detail else {"error": "worker"}
    except BadZipFile:
        return {"error": "zip"}
    except sqlite3.Error:
        return {"error": "db"}
    except OSError:
        return {"error": "filesystem"}
    if not isinstance(result, dict):
        raise TypeError()
    return {"result": result}


def main():
    os.umask(0o077)
    output = os.fdopen(os.dup(1), "wb")
    with open(os.devnull, "wb") as devnull:
        os.dup2(devnull.fileno(), 1)
        os.dup2(devnull.fileno(), 2)

    signals = (signal.SIGALRM, signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        signal.signal(sig, interrupt)
    workspace = None
    nonce = None
    signal.alarm(TIMEOUT)
    try:
        workspace = tempfile.TemporaryDirectory(prefix="gpt-migrate-53-")
        request, bundle, nonce = receive(Path(workspace.name))
        if sys.version_info < (3, 9):
            envelope = {"error": "python"}
        else:
            sys.path.insert(0, workspace.name)
            envelope = execute(request, bundle)
        response = json.dumps(envelope, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(response) > MAX_RESULT:
            response = b'{"error":"size"}'
    except InvalidRequest:
        response = b'{"error":"input"}'
    except Interrupted:
        response = b'{"error":"interrupted"}'
    except BaseException:
        response = b'{"error":"worker"}'
    finally:
        signal.alarm(0)
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        if workspace is not None:
            try:
                workspace.cleanup()
            except OSError:
                response = b'{"error":"cleanup"}'
    with output:
        if nonce is None:
            sys.exit(INPUT_ERROR)
        frame = MAGIC + struct.pack(">I", len(response)) + response
        output.write(frame + hmac.digest(nonce, frame, "sha256"))


main()
'''
).encode("ascii")
_REMOTE_COMMAND = (
    "python3 -I -S -B -u -c 'import hashlib,sys;"
    f'b=sys.stdin.buffer.read({len(_BOOTSTRAP)});'
    f'sys.exit({_INPUT_ERROR}) if len(b)!={len(_BOOTSTRAP)} or '
    f'hashlib.sha256(b).hexdigest()!="{sha256(_BOOTSTRAP).hexdigest()}" else exec(b)\''
)
_CHECK_MARKER = b"\x00\r\n\x1a\x80\xff"
_CHECK_SIZE = len(_CHECK_MARKER) + _NONCE_SIZE
_CHECK_COMMAND = (
    "python3 -I -S -B -u -c 'import hashlib,socket,sys;"
    f'b=sys.stdin.buffer.read({_CHECK_SIZE});'
    f'sys.exit({_INPUT_ERROR}) if len(b)!={_CHECK_SIZE} else None;'
    'r=b+("\\n"+sys.version.split()[0]+"\\n"+socket.gethostname()).encode();'
    'r=len(r).to_bytes(2,"big")+r;sys.stdout.buffer.write(r+hashlib.sha256(r).digest())\''
)


def _write_input(stream, request, bundle):
    nonce = os.urandom(_NONCE_SIZE)
    sources = {}
    for name in _WORKER_FILES:
        data = (_SOURCE_DIR / name).read_bytes()
        if not 0 < len(data) <= _MAX_SOURCE:
            raise TransportError("远端执行组件的大小无效。")
        sources[name] = data

    bundle_path = Path(bundle) if bundle is not None else None
    if bundle_path is not None and not bundle_path.is_file():
        raise TransportError("迁移 ZIP 必须是非空普通文件。")
    with (bundle_path.open("rb") if bundle_path is not None else open(os.devnull, "rb")) as package:
        size = None
        if bundle_path is not None:
            info = os.fstat(package.fileno())
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                raise TransportError("迁移 ZIP 必须是非空普通文件。")
            size = info.st_size
        manifest = _encode({"request": request, "sources": {name: len(data) for name, data in sources.items()},
                            "bundle_size": size, "nonce_digest": sha256(nonce).hexdigest()})
        if len(manifest) > _MAX_METADATA:
            raise TransportError("迁移请求元数据过大。")
        stream.write(_BOOTSTRAP)
        stream.write(_MAGIC + struct.pack(">I", len(manifest)) + manifest + sha256(manifest).digest())
        for data in sources.values():
            stream.write(data)
            stream.write(sha256(data).digest())
        if size is not None:
            digest = sha256()
            remaining = size
            while remaining:
                block = package.read(min(_BLOCK, remaining))
                if not block:
                    raise TransportError("读取过程中迁移 ZIP 的大小发生变化。")
                stream.write(block)
                digest.update(block)
                remaining -= len(block)
            if package.read(1):
                raise TransportError("读取过程中迁移 ZIP 的大小发生变化。")
            stream.write(digest.digest())
        stream.write(nonce)
    stream.seek(0)
    return nonce


def _ssh_arguments(executable, host, command=_REMOTE_COMMAND):
    diagnostics = ["-v"] if sys.platform == "win32" else []
    return [
        executable, *diagnostics, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=15", "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no", "-o", "PermitLocalCommand=no", "-o", "RemoteCommand=none",
        "-o", "ControlPath=none", "-o", "UpdateHostKeys=no", "--", host, command,
    ]


def _windows_directory():
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buffer, len(buffer))
    return Path(buffer.value) if 0 < length < len(buffer) else None


def _ssh_executable():
    if sys.platform != "win32":
        executable = shutil.which("ssh")
        if executable:
            return os.path.abspath(executable)
    else:
        windows = _windows_directory()
        # Sysnative reaches the native System32 directory from a WOW64 Python.
        if windows is not None:
            for directory in ("Sysnative", "System32"):
                executable = windows / directory / "OpenSSH" / "ssh.exe"
                if executable.is_file():
                    return str(executable)
        for entry in os.get_exec_path():
            directory = Path(entry.strip('"'))
            if directory.is_absolute():
                executable = directory / "ssh.exe"
                if executable.is_file():
                    return str(executable)
    raise TransportError("找不到系统 OpenSSH 客户端。请安装或启用 OpenSSH Client，并确认 ssh 在 PATH 中。")


def _copy_ssh_stream(source, target, limit, failures, on_output=None):
    try:
        with source, target:
            while block := source.read(_BLOCK):
                if limit is not None:
                    block = block[:limit]
                    limit -= len(block)
                pending = memoryview(block)
                while pending:
                    written = target.write(pending)
                    if not written:
                        raise OSError("could not write SSH pipe")
                    pending = pending[written:]
                if on_output is not None:
                    on_output(block)
    except OSError as exc:
        if limit is not None or exc.errno not in (errno.EPIPE, errno.EINVAL):
            failures.append(exc)


def _reply_completion(command, payload, output, held_input):
    if command == _CHECK_COMMAND:
        payload.seek(0)
        challenge = payload.read(_CHECK_SIZE)
        parse = _read_check
        header_size = 2
    else:
        payload.seek(-_NONCE_SIZE, os.SEEK_END)
        challenge = payload.read(_NONCE_SIZE)
        parse = _read_output
        header_size = len(_MAGIC) + 4
    payload.seek(0)
    header = bytearray()
    received = 0

    def release_input(block):
        nonlocal received
        if held_input.closed:
            return
        received += len(block)
        header.extend(block[:header_size - len(header)])
        if len(header) != header_size or received != header_size + int.from_bytes(header[-4:], "big") + 32:
            return
        output.flush()
        try:
            parse(output, challenge)
        except TransportError:
            pass
        else:
            held_input.close()
        finally:
            output.seek(0, os.SEEK_END)

    return release_input


def _run_ssh_pipes(arguments, payload, response, errors, timeout):
    # The Win32 OpenSSH client gets binary pipes. Separate pumps let it consume
    # large requests while both output streams are drained.
    deadline = monotonic() + timeout
    with ExitStack() as setup:
        source = setup.enter_context(os.fdopen(os.dup(payload.fileno()), "rb"))
        output = setup.enter_context(os.fdopen(os.dup(response.fileno()), "r+b"))
        diagnostic = setup.enter_context(os.fdopen(os.dup(errors.fileno()), "wb"))
        process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, bufsize=0,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        transfers = (
            (source, process.stdin, None),
            (process.stdout, output, _MAX_FRAME + 1),
            (process.stderr, diagnostic, _SSH_DIAGNOSTIC_READ + 1),
        )
        setup.pop_all()
        failures = []
        pumps = []
        held_input = on_output = None
        try:
            if arguments[-1] in (_CHECK_COMMAND, _REMOTE_COMMAND):
                # Keep stdin open after sending, then release it when the
                # complete reply arrives or the SSH process exits.
                held_input = os.fdopen(os.dup(process.stdin.fileno()), "wb")
                on_output = _reply_completion(arguments[-1], payload, output, held_input)
            for transfer in transfers:
                hook = on_output if transfer[0] is process.stdout else None
                pump = Thread(target=_copy_ssh_stream, args=(*transfer, failures, hook), daemon=True)
                pump.start()
                pumps.append(pump)
            status = process.wait(timeout=max(deadline - monotonic(), 0))
            for pump in pumps:
                pump.join(max(deadline - monotonic(), 0))
            if any(pump.is_alive() for pump in pumps):
                raise subprocess.TimeoutExpired(arguments, timeout)
            if failures and status in (0, *_NO_EXIT_STATUS):
                raise failures[0]
            return status
        finally:
            try:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            finally:
                if held_input is not None:
                    held_input.close()
                for source, target, _ in transfers[len(pumps):]:
                    source.close()
                    target.close()


def _run_ssh(arguments, payload, response, errors, timeout):
    if sys.platform == "win32":
        return _run_ssh_pipes(arguments, payload, response, errors, timeout)
    return subprocess.run(arguments, stdin=payload, stdout=response, stderr=errors,
                          timeout=timeout, check=False).returncode


def _ssh_error_detail(status, error):
    return ssh_diagnostics.error_detail(status, error)


def _ssh_error(status, error):
    detail = _ssh_error_detail(status, error)
    if status in _NO_EXIT_STATUS:
        return f"Windows OpenSSH 会话失败（32 位退出码 -1，显示为 4294967295 / 0xffffffff）。{detail}"
    return detail


def _read_ssh_error(status, errors, response=None):
    errors.seek(0)
    error = errors.read(_SSH_DIAGNOSTIC_READ)
    detail = _ssh_error(status, error)
    if (sys.platform == "win32" and response is not None
            and (status in _NO_EXIT_STATUS or detail == _ssh_error(status, b""))):
        detail += " " + ssh_diagnostics.failure_summary(error, response.seek(0, os.SEEK_END))
    return detail


def _check_ssh_status(status, errors, response, *, writing=False):
    if not status:
        return None
    detail = _read_ssh_error(status, errors, response)
    if writing:
        detail += "请先重新预检并核对远端状态，再决定是否再次迁移。"
    if sys.platform == "win32" and status in _NO_EXIT_STATUS:
        errors.seek(0)
        diagnostic = errors.read(_SSH_DIAGNOSTIC_READ + 1)
        if len(diagnostic) <= _SSH_DIAGNOSTIC_READ and not ssh_diagnostics.fatal_diagnostic(diagnostic):
            return detail
    raise TransportError(detail)


def _client_identity(executable):
    with tempfile.TemporaryFile() as payload, tempfile.TemporaryFile() as response, tempfile.TemporaryFile() as errors:
        status = _run_ssh([executable, "-V"], payload, response, errors, _VERSION_TIMEOUT)
        if status:
            raise TransportError(_read_ssh_error(status, errors))
        response.seek(0)
        errors.seek(0)
        for stream in (errors, response):
            version = re.search(rb"(?m)^OpenSSH(_for_Windows)?_([0-9.]{1,20}(?:p[0-9]{1,4})?)(?=[,\s]|$)",
                                stream.read(_SSH_DIAGNOSTIC_READ))
            if version:
                client = "OpenSSH for Windows" if version[1] else "OpenSSH"
                return client, version[2].decode("ascii")
    raise TransportError("无法确认当前 SSH 程序的 OpenSSH 版本。请检查系统 OpenSSH Client 和 PATH。")


def _display_ssh_path(executable):
    path = "".join(char if char.isprintable() else "?" for char in executable)
    if len(path) > 512:
        path = path[:240] + "…" + path[-240:]
    return path


def _client_hint(executable, identity):
    if sys.platform == "win32" and executable is not None:
        version = " ".join(identity) if identity else "版本未识别"
        return f" 当前客户端为 {_display_ssh_path(executable)}（{version}）。"
    return ""


def _identify_on_failure(executable):
    if sys.platform == "win32" and executable is not None:
        try:
            return _client_identity(executable)
        except (OSError, TransportError, subprocess.TimeoutExpired):
            return None
    return None


_WORKER_ERRORS = {
    "python": "远端需要 Python 3.9 或更新版本。",
    "interrupted": "远端迁移请求执行超时或被中断。",
    "size": "远端迁移结果过大。",
    "worker": "远端迁移组件执行失败。请检查远端环境后重新预检。",
    "cleanup": "无法清理远端迁移临时目录。请检查服务端文件权限。",
    "zip": "远端无法读取迁移 ZIP。请核对源文件后重新预检。",
    "db": "远端 Codex 状态库无法读取或写入。请检查数据库和远端迁移状态后重新预检。",
    "filesystem": "远端文件操作失败。请检查访问权限、磁盘空间和当前迁移状态后重新预检。",
}


def _read_output(stream, nonce):
    message = "远端返回了无效的迁移响应。请检查 SSH 二进制通道、远端强制命令或向标准输出打印文字的登录脚本。"
    stream.seek(0)
    header = stream.read(len(_MAGIC) + 4)
    if len(header) != len(_MAGIC) + 4 or not header.startswith(_MAGIC):
        raise TransportError(message)
    size = struct.unpack(">I", header[-4:])[0]
    if not 0 < size <= _MAX_RESULT:
        raise TransportError(message)
    response = stream.read(size)
    signature = stream.read(32)
    if (len(response) != size or stream.read(1)
            or not hmac.compare_digest(signature, hmac.digest(nonce, header + response, "sha256"))):
        raise TransportError(message)
    try:
        envelope = json.loads(response)
        if _encode(envelope) != response:
            raise ValueError()
    except (ValueError, RecursionError):
        raise TransportError(message) from None
    if isinstance(envelope, dict):
        if set(envelope) == {"result"} and isinstance(envelope["result"], dict):
            return envelope
        if set(envelope) == {"error", "detail"} and envelope["error"] == "diagnostic":
            detail = envelope["detail"]
            if isinstance(detail, str) and 0 < len(detail) <= _MAX_DIAGNOSTIC and detail.isprintable():
                return envelope
        if set(envelope) == {"error"} and isinstance(envelope["error"], str):
            if envelope["error"] in _WORKER_ERRORS:
                return envelope
    raise TransportError(message)


def _read_check(stream, challenge):
    stream.seek(0)
    reply = stream.read(1025)
    header, body, signature = reply[:2], reply[2:-32], reply[-32:]
    match = re.fullmatch(rb"\n((\d{1,3})\.(\d{1,3})\.\d{1,4}(?:(?:a|b|rc)\d{1,3})?)[+]?"
                         rb"\n([A-Za-z0-9_][A-Za-z0-9_.-]{0,252})", body[_CHECK_SIZE:])
    if (len(body) != int.from_bytes(header, "big") or not body.startswith(challenge)
            or not match or not hmac.compare_digest(signature, sha256(header + body).digest())):
        raise TransportError("SSH 二进制回显校验失败。请检查跳板、远端强制命令或向标准输出打印文字的登录脚本。")
    return match


def _check_alias(host):
    if not valid_host_alias(host):
        raise TransportError("请输入单独的 SSH 主机别名，只能包含英文字母、数字、点、下划线或连字符。")


def check_connection(host: str) -> dict:
    """Check the local OpenSSH client and remote Python with a binary echo."""
    _check_alias(host)
    executable = identity = None
    try:
        executable = _ssh_executable()
        identity = _client_identity(executable)
        challenge = _CHECK_MARKER + os.urandom(_NONCE_SIZE)
        with tempfile.TemporaryFile() as payload, tempfile.TemporaryFile() as response, tempfile.TemporaryFile() as errors:
            payload.write(challenge)
            payload.seek(0)
            status = _run_ssh(_ssh_arguments(executable, host, _CHECK_COMMAND), payload, response, errors,
                              _CHECK_TIMEOUT)
            status_error = _check_ssh_status(status, errors, response)
            try:
                match = _read_check(response, challenge)
            except TransportError as exc:
                if status_error is None:
                    raise
                raise TransportError(f"{status_error} {exc}") from None
            if status_error is not None:
                print(_EXIT_STATUS_WARNING, flush=True)
    except TransportError as exc:
        raise TransportError(str(exc) + _client_hint(executable, identity)) from None
    except subprocess.TimeoutExpired:
        message = "等待 SSH 连接自检超时。请检查 SSH 别名、跳板和远端非交互登录。"
        raise TransportError(message + _client_hint(executable, identity)) from None
    except OSError:
        message = "无法启动系统 OpenSSH 或准备连接自检。请检查本机 OpenSSH Client 和临时目录权限。"
        raise TransportError(message + _client_hint(executable, identity)) from None

    if (int(match[2]), int(match[3])) < (3, 9):
        message = "远端需要 Python 3.9 或更新版本。请检查非交互会话实际使用的 python3。"
        raise TransportError(message + _client_hint(executable, identity))
    connection = {"client": _display_ssh_path(executable), "version": " ".join(identity),
                  "python": match[1].decode("ascii"), "hostname": match[4].decode("ascii")}
    if status_error is not None:
        connection["exit_status_warning"] = True
    return connection


def call(host: str, request: dict, bundle: Optional[Path] = None) -> dict:
    """Call the temporary remote worker; supply a ZIP only after approval."""
    _check_alias(host)
    if not isinstance(request, dict):
        raise TransportError("迁移请求必须为字典。")
    if bundle is not None and (request.get("dry_run") is not False or not isinstance(request.get("approved_plan"), dict)):
        raise TransportError("请先完成远端预检并确认方案，再发送迁移 ZIP。")
    executable = None
    try:
        executable = _ssh_executable()
        with tempfile.TemporaryFile() as payload, tempfile.TemporaryFile() as response, tempfile.TemporaryFile() as errors:
            nonce = _write_input(payload, request, bundle)
            status = _run_ssh(_ssh_arguments(executable, host), payload, response, errors, _SSH_TIMEOUT)
            status_error = _check_ssh_status(status, errors, response, writing=bundle is not None)
            try:
                envelope = _read_output(response, nonce)
            except TransportError as exc:
                if status_error is None:
                    raise
                raise TransportError(f"{status_error} {exc}") from None
            if status_error is not None:
                print(_EXIT_STATUS_WARNING, flush=True)
            if "result" in envelope:
                return envelope["result"]
            if "detail" in envelope:
                raise TransportError(envelope["detail"])
            raise TransportError(_WORKER_ERRORS[envelope["error"]])
    except TransportError as exc:
        hint = _client_hint(executable, _identify_on_failure(executable))
        raise TransportError(str(exc) + hint) from None
    except subprocess.TimeoutExpired:
        hint = _client_hint(executable, _identify_on_failure(executable))
        raise TransportError("等待 SSH 迁移结果超时。请检查远端迁移状态后重新预检。" + hint) from None
    except (TypeError, ValueError, RecursionError):
        raise TransportError("迁移请求无法编码。") from None
    except OSError:
        hint = _client_hint(executable, _identify_on_failure(executable))
        raise TransportError("无法准备迁移输入或启动系统 OpenSSH 客户端。请检查文件访问权限和磁盘空间。" + hint) from None
