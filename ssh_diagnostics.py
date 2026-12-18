"""Classify OpenSSH stderr without returning any of its text."""

import re


_DEBUG = re.compile(r"^debug[123]:\s*")
_DEBUG_ERRORS = re.compile(
    r"^(?:read_passphrase:|ssh_askpass:|sign_and_send_pubkey:\s*signing failed\b|"
    r"createprocessw failed\b|posix_spawnp:|(?:exec|shell) request failed\b)"
)
_PREFIX = re.compile(r"^(?:ssh(?:\.exe)?|error|fatal):\s*")
_MAX_LINE = 4096
_AUTHENTICATED = re.compile(r"^(?:authenticated to\b|authentication succeeded\s*\()", re.MULTILINE)
_COMMAND_SENT = re.compile(r"^sending command:", re.MULTILINE)
_EXEC_FAILED = re.compile(r"^(?:exec|shell) request failed\b", re.MULTILINE)
_PROXY = re.compile(r"^(?:executing proxy command:|setting implicit proxycommand from proxyjump:)", re.MULTILINE)
_EXIT_STATUS = re.compile(r"^(?:exit status 0[ \t]*$|client_input_channel_req:[^\n]*\brtype exit-status\b)", re.MULTILINE)
_EXIT_FAILURE = re.compile(r"^exit status ([0-9]{1,10})[ \t]*$", re.MULTILINE)
_EXIT_SIGNAL = re.compile(
    r"^(?:client_input_channel_req:[^\n]*\brtype exit-signal\b|"
    r"killed by signal\b|remote (?:command|process) (?:was )?(?:killed|terminated) by signal\b)",
    re.MULTILINE,
)


# More specific terminal errors precede the secondary errors they can cause.
# Only the optional numeric fields in the config and Win32 messages are emitted.
_RULES = tuple((name, re.compile(pattern, re.MULTILINE), message) for name, pattern, message in (
    ("host_key", r"^(?:@+\s*)?(?:warning:\s*)?(?:host key verification failed\b|"
     r"remote host identification has changed\b|revoked host key detected\b|possible dns spoofing detected\b|"
     r"no [a-z0-9-]+ host key is known for [^\n]+ and you have requested strict checking\b|"
     r"host key for [^\n]+ has changed and you have requested strict checking\b)",
     "SSH 主机密钥校验失败。请在核对指纹后更新本机的 known_hosts。"),
    ("option", r"^(?:(?P<location>[^\n]+?):[ \t]+)?"
     r"(?:bad configuration option|unknown configuration option|unsupported option):?[ \t]*"
     r"(?P<option>[a-z][a-z0-9]{0,47})\b",
     "当前 OpenSSH 版本不识别 SSH 配置选项{line}。请检查客户端版本、SSH 配置及 Include 文件。"),
    ("config", r"^(?:[^\n]+?:[ \t]+)?(?:bad owner or permissions\b|bad permissions\.|"
     r"can't open user config\b|bad configuration\b|terminating, [0-9]+ bad configuration options?\b|"
     r"missing argument\b|no argument after keyword\b)|^.+ line [0-9]+:\s*(?:missing argument\b|"
     r"no argument after keyword\b)",
     "本机 SSH 配置有语法或权限问题。请检查 SSH 配置及 Include 文件的内容、所有者和访问权限。"),
    ("integrity", r"^(?:ssh_dispatch_run_fatal:[^\n]*:[ \t]+)?(?:corrupted mac on input\b|"
     r"message authentication code incorrect\b|incorrect signature\b)",
     "SSH 会话完整性校验失败。请核对客户端、服务端和跳板的 SSH 日志。"),
    ("private_key", r"^(?:@+\s*)?(?:warning:\s*)?(?:unprotected private key file\b|"
     r"permissions for the private key\b|permissions [0-7]+ for [^\n]+ are too open\b)",
     "OpenSSH 无法读取或使用 SSH 密钥。请检查 IdentityFile、密钥权限以及 SSH agent 中的密钥。"),
    ("python", r"^(?:[^:\n]+:[ \t]+){0,2}[\"'‘]?(?:[^:\n]*[/\\])?python3(?:\.[0-9]+)?[\"'’]?:[ \t]*"
     r"[^\n]*\b(?:not found|no such file|unknown option|illegal option|permission denied)\b",
     "远端 SSH 会话需要可直接运行的 Python 3.9 或更新版本。请检查非交互会话的 PATH。"),
    ("proxy_start", r"^(?:createprocessw failed(?: error)?|win32 error)(?:[ \t:#=]+(?P<code>[0-9]{1,6})\b)?|"
     r"^(?:posix_spawnp:|stdio forwarding failed\b)|"
     r"^proxy(?:command|jump)\b[^\n]*\b(?:failed|not found|no such file|permission denied)\b",
     "SSH 代理或跳板启动或连接失败{code}。请检查该别名的 ProxyCommand、ProxyJump 及其程序的 PATH。"),
    ("interaction", r"^(?:read_passphrase:[ \t]*can't open\b|ssh_askpass:|can't open /dev/tty\b|"
     r"interaction required\b)",
     "SSH 认证需要交互。请先解锁 SSH agent 中的密钥，或为该别名配置可非交互使用的公钥认证。"),
    ("auth", r"^(?:[^\s@]+@[^\n]+?:[ \t]+)?(?:permission denied\b|authentication failed\b|"
     r"too many authentication failures\b)|^(?:received disconnect from|disconnecting from)\b[^\n]*"
     r"\btoo many authentication failures\b",
     "SSH 身份验证失败。请检查该别名的用户名、公钥和 SSH agent，确认无需输入密码或验证码。"),
    ("exec", _EXEC_FAILED.pattern,
     "SSH 会话未能启动远端命令。请检查服务端是否允许非交互远端命令，以及远端强制命令设置。"),
    ("signal", _EXIT_SIGNAL.pattern,
     "SSH 会话或远端命令被信号中止。请检查服务端和跳板状态。"),
    ("dns", r"^(?:could not resolve hostname\b|name or service not known\b|no such host\b)",
     "SSH 无法解析该别名指向的主机。请检查本机 SSH 配置和 DNS。"),
    ("network", r"^(?:connect to (?:host|address) [^\n]+?:[ \t]*)?(?:connection refused\b|"
     r"(?:connection |operation )?timed out\b|no route to host\b|(?:network is |host is )?unreachable\b)",
     "SSH 无法连接远端主机。请检查 SSH 配置、网络和服务端状态。"),
    ("proxy_closed", r"^(?:connection (?:closed|reset) by |[^\n]*:[ \t]+connection (?:closed|reset) by )?"
     r"unknown port 65535\b",
     "SSH 代理或跳板连接被提前断开。请检查该别名的 ProxyCommand、ProxyJump 及其程序的 PATH。"),
    ("identity", r"^(?:warning:[ \t]*)?(?:load key\s|no such identity\b|identity file [^\n]+ not accessible\b)",
     "OpenSSH 无法读取或使用 SSH 密钥。请检查 IdentityFile、密钥权限以及 SSH agent 中的密钥。"),
    ("agent", r"^(?:sign_and_send_pubkey:[ \t]*signing failed\b|agent refused operation\b)",
     "SSH 身份验证失败。请检查该别名的用户名、公钥和 SSH agent，确认无需输入密码或验证码。"),
    ("disconnect", r"^(?:connection (?:closed|reset)\b|broken pipe\b|"
     r"(?:kex_exchange_identification|ssh_exchange_identification|ssh_dispatch_run_fatal):|"
     r"client_loop:[ \t]*send disconnect:)",
     "SSH 会话被提前断开。请检查跳板、服务端是否允许非交互远端命令，以及登录脚本。"),
))

_FATAL = frozenset(("host_key", "option", "config", "integrity", "private_key", "auth", "exec", "signal"))
_PYTHON_MESSAGE = next(message for name, _, message in _RULES if name == "python")


def _lines(error: bytes) -> tuple[str, str]:
    encoding = "utf-16" if error.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    errors, phases = [], []
    for line in error.decode(encoding, errors="replace").lower().splitlines():
        # Keep prefixes useful while bounding scans of unexpected remote stderr.
        line = _PREFIX.sub("", line.strip()[:_MAX_LINE])
        debug = _DEBUG.match(line)
        if debug:
            line = line[debug.end():]
            phases.append(line)
            if not _DEBUG_ERRORS.match(line):
                continue
        elif _AUTHENTICATED.match(line) or _EXIT_SIGNAL.match(line):
            phases.append(line)
        errors.append(line)
    return "\n".join(errors), "\n".join(phases)


def fatal_diagnostic(error: bytes) -> bool:
    """Detect explicit security, authentication, configuration or execution failures."""
    errors, phases = _lines(error)
    return bool(_EXIT_SIGNAL.search(phases) or _has_failed_exit(phases) or any(
        name in _FATAL and pattern.search(errors) for name, pattern, _ in _RULES
    ))


def _has_failed_exit(phases: str) -> bool:
    # Windows may print the unsigned sentinel when no remote status arrived.
    return any(0 < int(status[1]) < 0xFFFFFFFF for status in _EXIT_FAILURE.finditer(phases))


def error_detail(status: int, error: bytes) -> str:
    """Return a localized explanation based on known SSH error patterns."""
    errors, phases = _lines(error)
    authenticated = _AUTHENTICATED.search(phases)
    for name, pattern, message in _RULES:
        if authenticated and name in ("identity", "agent", "interaction"):
            continue
        match = pattern.search(phases if name == "signal" else errors)
        if not match:
            continue
        if name == "option":
            if match["option"] == "stdinnull":
                return "当前 OpenSSH 版本不识别 StdinNull。请检查 SSH 配置及 Include 文件中的该选项。"
            number = re.search(r"(?:^|\s)(?:line|行) ([0-9]{1,6})$", match["location"] or "")
            return message.format(line=f"（第 {number[1]} 行）" if number else "")
        if name == "proxy_start":
            return message.format(code=f"（Win32 错误 {match['code']}）" if match["code"] else "")
        return message
    if _has_failed_exit(phases):
        return "SSH 日志记录到非零远端退出状态。请检查非交互命令和远端 Python 3。"
    if status in (126, 127):
        return _PYTHON_MESSAGE
    if status == 65:
        return "SSH 二进制输入未通过校验。请检查别名的 StdinNull、跳板或远端强制命令设置。"
    if status in (-1, 0xFFFFFFFF):
        if _COMMAND_SENT.search(phases):
            return "请检查服务端是否允许通过该别名运行非交互命令，以及跳板能否保持二进制通道。"
        if authenticated:
            return "请检查该别名对应的服务端和跳板是否允许建立非交互 SSH 会话。"
        return "请在同一 Windows 用户下检查系统 OpenSSH、该别名的跳板设置，以及是否需要交互输入密码或密钥口令。"
    return f"SSH 会话失败（退出码 {status}）。请检查该别名能否运行非交互远端命令，以及远端 Python 3。"


def failure_summary(error: bytes, output_size: int) -> str:
    """Report observed SSH phases and the count of bytes captured from stdout."""
    errors, phases = _lines(error)
    clues = []
    if _PROXY.search(phases):
        clues.append("已尝试通过代理或跳板连接")
    if _AUTHENTICATED.search(phases):
        clues.append("已记录 SSH 认证成功")
    if _COMMAND_SENT.search(phases):
        clues.append("已发送远端命令请求")
    if _EXEC_FAILED.search(errors):
        clues.append("远端命令请求失败")
    if _EXIT_SIGNAL.search(phases):
        clues.append("日志记录到退出信号")
    elif _has_failed_exit(phases):
        clues.append("已记录非零远端退出状态")
    elif _EXIT_STATUS.search(phases):
        clues.append("已记录远端退出状态")
    else:
        clues.append("未记录远端退出状态")
    clues.append(f"收到 {output_size} 字节标准输出，响应可能不完整或未通过校验" if output_size else "未收到标准输出")
    return "SSH 诊断：" + "，".join(clues) + "。"
