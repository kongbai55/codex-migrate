"""Bounded Codex app-server stdio requests for SSH migration."""
import contextlib
import json
import os
from pathlib import Path
import queue
import subprocess
import threading


class VerificationError(Exception):
    """The app-server could not complete a metadata operation."""


class RpcError(VerificationError):
    def __init__(self, method, error):
        code = error.get('code') if isinstance(error, dict) else None
        self.code = code if type(code) is int else None
        label = str(self.code) if self.code is not None else '未知错误'
        super().__init__(f'Codex app-server 拒绝 {method} ({label})；请检查 CLI 版本与目标环境。')


class AppServer:
    def __init__(self, executable, home, cwd, timeout=30):
        self.executable = executable
        self.home = home
        self.cwd = cwd
        self.timeout = timeout
        self.sequence = 0
        self.responses = queue.Queue(maxsize=16)
        self.stopping = threading.Event()

    def __enter__(self):
        try:
            self.process = subprocess.Popen(
                [self.executable, 'app-server', '--listen', 'stdio://'],
                cwd=self.cwd, env={**os.environ, 'CODEX_HOME': str(self.home)},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise VerificationError(f'无法启动 Codex app-server ({exc.strerror})。') from exc
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()
        try:
            from gpt_migrate import VERSION

            info = self.request('initialize', {
                'clientInfo': {'name': 'gpt_migration_tool', 'title': 'GPT Project Migration', 'version': VERSION},
                'capabilities': {'experimentalApi': True},
            })
            codex_home = info.get('codexHome')
            if not isinstance(codex_home, str) or not Path(codex_home).is_absolute() or Path(codex_home).resolve() != self.home:
                raise VerificationError('Codex app-server 未能确认使用所选 CODEX_HOME。')
            self.send({'method': 'initialized', 'params': {}})
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        self.stopping.set()
        try:
            with contextlib.suppress(OSError):
                self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        self.process.kill()
                    self.process.wait(timeout=2)
        finally:
            self.reader.join(timeout=2)
            if not self.reader.is_alive():
                self.process.stdout.close()

    def read_stdout(self):
        max_line = 16 * 1024 * 1024
        try:
            while not self.stopping.is_set():
                line = self.process.stdout.readline(max_line + 1)
                if not line or len(line) > max_line:
                    break
                message = json.loads(line)
                if not isinstance(message, dict):
                    break
                if 'id' not in message or ('result' not in message and 'error' not in message):
                    continue
                while not self.stopping.is_set():
                    try:
                        self.responses.put(message, timeout=0.25)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass
        finally:
            self.process.stdout.close()
            if not self.stopping.is_set():
                with contextlib.suppress(queue.Full):
                    self.responses.put_nowait(None)

    def send(self, message):
        try:
            self.process.stdin.write((json.dumps(message, ensure_ascii=True) + '\n').encode('ascii'))
            self.process.stdin.flush()
        except OSError as exc:
            raise VerificationError('Codex app-server 已提前退出或拒绝 stdio 连接。') from exc

    def request(self, method, params):
        self.sequence += 1
        self.send({'id': self.sequence, 'method': method, 'params': params})
        try:
            message = self.responses.get(timeout=self.timeout)
        except queue.Empty as exc:
            raise VerificationError(f'Codex app-server {method} 响应超时。') from exc
        if message is None:
            raise VerificationError(f'Codex app-server 在 {method} 期间退出或输出无效。')
        if message['id'] != self.sequence:
            raise VerificationError(f'Codex app-server 返回了非当前 {method} 请求的响应。')
        if 'error' in message:
            raise RpcError(method, message['error'])
        result = message.get('result')
        if not isinstance(result, dict):
            raise VerificationError(f'Codex app-server 返回了无效的 {method} 结果。')
        return result


def list_threads(server, cwd, state_only, expected_ids, **filters):
    params = {
        'cwd': cwd, 'limit': 100, 'archived': False, 'modelProviders': [],
        'sourceKinds': ['cli', 'vscode', 'appServer', 'exec'],
        'useStateDbOnly': state_only, 'currentAccountOnly': True, **filters,
    }
    seen_cursors = set()
    found = {}
    for _ in range(1000):
        result = server.request('thread/list', params)
        if not isinstance(result.get('data'), list):
            raise VerificationError('Codex app-server 返回了无效的 thread/list 分页。')
        for thread in result['data']:
            if not isinstance(thread, dict) or not isinstance(thread.get('id'), str):
                raise VerificationError('Codex app-server 返回了无效的会话元数据。')
            if thread['id'] in expected_ids:
                if thread['id'] in found:
                    raise VerificationError('Codex app-server 分页重复返回同一会话。')
                found[thread['id']] = thread
        cursor = result.get('nextCursor')
        if cursor is None:
            return found
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise VerificationError('Codex app-server 分页游标无效或重复。')
        seen_cursors.add(cursor)
        params['cursor'] = cursor
    raise VerificationError('Codex app-server 分页超过上限。')


def same_thread(thread, session):
    return (
        isinstance(thread, dict)
        and thread.get('id') == session.id
        and thread.get('cwd') == session.cwd
        and isinstance(thread.get('path'), str)
        and Path(thread['path']) == session.path
    )
