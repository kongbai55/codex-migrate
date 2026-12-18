"""Synthetic archive and isolated Codex interoperability tests."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

import gpt_migrate as gm
from history53 import load_bundle, render_rollout
from ssh_app_server import AppServer, list_threads
from ssh_migration import Session
from ssh_server_prepare import history_signature, turn_pages


SOURCE = 'C:\\备份\\合成项目'
STAMP = '2026-11-20T21:18:45.000Z'
CODEX = Path(os.environ.get('CODEX_TEST_BINARY', '/opt/codex/bin/codex'))


def new_id():
    return str(uuid.uuid4())


def event(kind, **payload):
    return {'type': kind, 'timestamp': STAMP, 'payload': payload}


def write_log(events):
    return '\n'.join(json.dumps(record, ensure_ascii=False) for record in events) + '\n'


def rollout_location(tid):
    return f'sessions/2026/11/20/rollout-2026-11-20T21-18-45-{tid}.jsonl'


def make_archive(path, rows, histories, logs, *, mode='desktop', project_ids=('project-1',), assignment=None):
    roots = [{'key': f'root-{i:03d}', 'project_id': project_id, 'name': '合成项目',
              'source': SOURCE, 'position': 0, 'managed': None}
             for i, project_id in enumerate(project_ids, 1)]
    manifest = {'format': 1, 'source_platform': 'win32', 'mode': mode,
                'rollouts': {tid: rollout_location(tid) for tid in logs}, 'roots': roots}
    if assignment is not None:
        manifest['assignment'] = assignment
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('manifest.json', json.dumps(manifest))
        archive.writestr('migration/state.json', json.dumps({
            'projects': [{'id': project_id, 'name': '合成项目'} for project_id in project_ids],
            'threads': rows,
        }))
        archive.writestr('migration/history.json', json.dumps(histories))
        for tid, records in logs.items():
            archive.writestr('rollouts/' + rollout_location(tid), write_log(records))


def state_row(tid, **fields):
    return {'id': tid, 'project_id': 'project-1', 'cwd': SOURCE, 'title': f'合成会话-{tid[:6]}',
            'created_at': 1795209525, **fields}


def session_meta(tid, **fields):
    return event('session_meta', id=tid, timestamp=STAMP, cwd=SOURCE, source='cli', **fields)


def item_row(tid, turn_id, position, item_id, **payload):
    return {'thread_id': tid, 'turn_id': turn_id, 'rollout_ordinal': position,
            'item_id': item_id, 'item_type': payload['type'],
            'item_json': json.dumps({'id': item_id, **payload})}


def projected_turn(tid, i):
    turn_id = new_id()
    user = {'type': 'text', 'text': f'合成问题 {i}\n第二行', 'text_elements': []}
    items = [item_row(tid, turn_id, i * 10 + 1, 'u', type='userMessage', content=[user]),
             item_row(tid, turn_id, i * 10 + 2, 'a', type='agentMessage', text=f'合成回答 {i}')]
    if i == 0:
        user_item = json.loads(items[0]['item_json'])
        user_item['content'].append({'type': 'localImage', 'path': 'C:\\图.png'})
        items[0]['item_json'] = json.dumps(user_item)
        items.extend([item_row(tid, turn_id, i * 10 + 3, 'b', type='agentMessage', text='中途说明'),
                      item_row(tid, turn_id, i * 10 + 4, 'cmd', type='commandExecution',
                               command='printf this-must-never-be-executed')])
    return ({'thread_id': tid, 'turn_id': turn_id, 'rollout_ordinal': i * 10,
             'first_user_item_id': 'u', 'final_agent_item_id': 'b' if i == 0 else 'a',
             'status': 'completed'}, items)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='history53 test # ')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.archive = self.root / 'fixture.zip'

    def desktop(self):
        first, second, guardian, system, child, missing = [new_id() for _ in range(6)]
        cases = [(first, 55), (second, 1), (guardian, 1), (system, 1), (child, 1)]
        turns, items = [], []
        for tid, count in cases:
            for i in range(count):
                turn, turn_items = projected_turn(tid, i if tid == first else i + 1)
                turns.append(turn)
                items.extend(turn_items)
        make_archive(self.archive,
                     [state_row(first), state_row(second), state_row(guardian, thread_source='guardian_review'),
                      state_row(system, thread_source='system'), state_row(child, attached_thread_parent_id=second),
                      state_row(missing)],
                     {'thread_turns': turns[::-1], 'thread_items': items[::-1]},
                     {first: [session_meta(first, history_mode='paginated'),
                              event('response_item', type='message', role='user',
                                    content=[{'type': 'input_text', 'text': '<environment_context>private'}])]})
        project = load_bundle(self.archive)
        sessions = {s.source_id: s for s in project.sessions}
        return project, sessions[first], sessions[second], [sessions[x] for x in (guardian, system, child)], sessions[missing]

    def test_projection_order_and_per_thread_outcomes(self):
        project, first, second, internal, missing = self.desktop()
        self.assertEqual(project.name, '合成项目')
        self.assertEqual(project.source_root, SOURCE)
        self.assertEqual(project.root_key, 'root-001')
        self.assertEqual(first.status, 'partial')
        self.assertEqual((first.user_messages, first.assistant_messages, first.image_parts), (55, 56, 1))
        self.assertEqual(first.history_source, 'projection')
        self.assertEqual(len(first.turns), 55)
        self.assertEqual(first.turns[0].messages[0].text, '合成问题 0\n第二行')
        self.assertEqual(first.turns[0].messages[-1].text, '中途说明')
        self.assertEqual(first.turns[-1].messages[-1].text, '合成回答 54')
        self.assertEqual(second.history_source, 'projection')
        self.assertEqual(second.status, 'ready')
        self.assertFalse(second.rollout_available)
        self.assertEqual(second.signature[0], 2)
        self.assertEqual([s.status for s in internal], ['internal'] * 3)
        self.assertEqual([s.signature[0] for s in internal], [0] * 3)
        self.assertEqual(missing.status, 'missing')
        self.assertEqual(missing.signature[0], 0)
        self.assertNotIn('第二行', json.dumps(first.summary(), ensure_ascii=False))

    def test_legacy_cli_without_double_messages_and_with_rollback(self):
        tid = new_id()
        events = [session_meta(tid)]
        for i in range(3):
            turn = new_id()
            events += [
                event('event_msg', type='task_started', turn_id=turn),
                event('response_item', type='message', role='user',
                      content=[{'type': 'input_text', 'text': f'user-{i}'}, {'type': 'input_image', 'image_url': 'data:'}]),
                event('event_msg', type='user_message', message=f'user-{i}', images=[]),
                event('response_item', type='message', role='assistant',
                      content=[{'type': 'output_text', 'text': f'assistant-{i}'}]),
                event('event_msg', type='agent_message', message=f'assistant-{i}'),
                event('event_msg', type='task_complete', turn_id=turn),
            ]
        events.append(event('event_msg', type='thread_rolled_back', num_turns=1))
        make_archive(self.archive, [state_row(tid)], {'thread_items': [
            {'thread_id': tid, 'item_json': '{"type":"agentMessage","text":"asset hint"}'}]},
                     {tid: events}, mode='cli')
        session, = load_bundle(self.archive).sessions
        self.assertEqual(session.history_source, 'rollout')
        self.assertEqual((session.user_messages, session.assistant_messages, session.image_parts), (2, 2, 2))
        self.assertEqual([message.text for turn in session.turns for message in turn.messages],
                         ['user-0', 'assistant-0', 'user-1', 'assistant-1'])
        path, payload = render_rollout(session, new_id(), '/tmp/合成项目')
        self.assertIn('sessions/2026/11/20/', path)
        self.assertNotIn(b'data:', payload)

    def test_incomplete_projection_preserves_only_known_text(self):
        tid = new_id()
        turn, items = projected_turn(tid, 0)
        make_archive(self.archive, [state_row(tid)], {'thread_turns': [turn], 'thread_items': items[:1]}, {})
        session, = load_bundle(self.archive).sessions
        self.assertEqual(session.status, 'partial')
        self.assertEqual(session.signature[0], 1)
        self.assertIn('分页历史缺少轮次所引用的消息', session.reasons)
        with self.assertRaises(gm.MigrationError):
            render_rollout(session, tid, '/tmp/合成项目')

    def test_old_archive_project_selection_uses_assignment(self):
        tid, other = new_id(), new_id()
        make_archive(self.archive, [state_row(tid, project_id='project-2'), state_row(other, project_id='project-2')],
                     {}, {tid: [session_meta(tid), event('response_item', type='message', role='user', content=[
                         {'type': 'input_text', 'text': '我的旧对话'},
                     ])]}, project_ids=('project-1', 'project-2'),
                     assignment={tid: 'project-1', other: 'project-2'})
        with self.assertRaises(gm.MigrationError):
            load_bundle(self.archive)
        session, = load_bundle(self.archive, 'project-1').sessions
        self.assertEqual(session.source_id, tid)
        self.assertEqual(session.status, 'ready')
        self.assertEqual(session.signature[0], 1)

    def test_orphan_item_order_and_cross_thread_item_rejection(self):
        tid, other = new_id(), new_id()
        projected_rows = [
            item_row(tid, None, 2, 'a', type='agentMessage', text='第二条'),
            item_row(tid, None, 3, 'b', type='agentMessage', text='不属于这个会话', threadId=other),
            item_row(tid, None, 1, 'u', type='userMessage', content=[{'type': 'text', 'text': '第一条'}]),
        ]
        make_archive(self.archive, [state_row(tid), state_row(other)], {'thread_items': projected_rows}, {})
        first, second = load_bundle(self.archive).sessions
        self.assertEqual(first.status, 'partial')
        self.assertEqual([message.text for turn in first.turns for message in turn.messages], ['第一条', '第二条'])
        self.assertIn('分页历史含其他会话的条目', first.reasons)
        self.assertEqual(second.status, 'missing')

    def test_pagination_lag_is_reported(self):
        tid = new_id()
        turn, items = projected_turn(tid, 1)
        make_archive(self.archive, [state_row(tid)], {
            'thread_turns': [turn], 'thread_items': items,
            'thread_history_projection_state': [{'thread_id': tid, 'next_rollout_byte_offset': 1}],
        }, {tid: [session_meta(tid, history_mode='paginated')]})
        session, = load_bundle(self.archive).sessions
        self.assertEqual(session.status, 'partial')
        self.assertIn('分页历史尚未覆盖原始日志的全部字节', session.reasons)
        self.assertEqual(session.signature[0], 2)

    def test_image_only_user_message_never_creates_placeholder_text(self):
        tid = new_id()
        turn, items = projected_turn(tid, 1)
        items[0]['item_json'] = json.dumps({
            'type': 'userMessage', 'id': 'u',
            'content': [{'type': 'image', 'url': 'data:image/png;base64,AA=='}],
        })
        make_archive(self.archive, [state_row(tid)], {'thread_turns': [turn], 'thread_items': items}, {})
        session, = load_bundle(self.archive).sessions
        self.assertEqual(session.status, 'missing')
        self.assertEqual((session.user_messages, session.assistant_messages), (0, 1))
        self.assertEqual((session.image_parts, session.omitted_messages), (1, 1))
        self.assertEqual(session.turns[0].messages[0].text, '合成回答 1')
        with self.assertRaises(gm.MigrationError):
            render_rollout(session, new_id(), '/tmp/合成项目')

    @unittest.skipUnless(os.environ.get('GPT_TEST_REAL_CODEX53') == '1' and CODEX.is_file(), 'Opt-in Codex integration test')
    def test_real_codex_pagination_and_project(self):
        project, first, second, _, _ = self.desktop()
        original = self.archive.read_bytes()
        isolated_home = self.root / 'home'
        codex_home = isolated_home / '.codex'
        xdg_home = self.root / 'xdg'
        cwd = self.root / '实际项目'
        for directory in (codex_home, xdg_home, cwd):
            directory.mkdir(parents=True)
        # The container disallows the sandbox helper's network namespace.
        # Resume these synthetic threads without looking for project instructions.
        (codex_home / 'config.toml').write_text('project_doc_max_bytes = 0\n', encoding='utf-8')
        staged = {}
        for source in (first, second):
            tid = new_id()
            rel, raw = render_rollout(source, tid, str(cwd))
            path = codex_home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            staged[tid] = (Session(tid, str(cwd), path), source, raw)
            self.assertNotIn(b'this-must-never-be-executed', raw)
            self.assertEqual(sum(line['type'] == 'response_item' for line in map(json.loads, raw.splitlines())),
                             source.signature[0])
        environment = {'HOME': str(isolated_home), 'CODEX_HOME': str(codex_home),
                       'XDG_CONFIG_HOME': str(xdg_home), 'XDG_DATA_HOME': str(xdg_home),
                       'XDG_STATE_HOME': str(xdg_home), 'XDG_CACHE_HOME': str(xdg_home),
                       'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'TMPDIR': str(self.root)}
        with patch.dict(os.environ, environment, clear=True):
            with AppServer(CODEX, codex_home, cwd, timeout=15) as server:
                self.assertEqual(set(list_threads(server, str(cwd), False, staged)), set(staged))
                result = server.request('project/import', {
                    'name': project.name, 'roots': [{'path': str(cwd)}], 'threads': list(staged),
                    'idempotencyKey': 'history53-test-' + new_id(),
                })
                pid = result['project']['id']
            with AppServer(CODEX, codex_home, cwd, timeout=15) as server:
                actual = server.request('project/read', {'projectId': pid})['project']
                self.assertEqual(actual['name'], project.name)
                self.assertEqual([root['path'] for root in actual['roots']], [str(cwd)])
                self.assertEqual(set(list_threads(server, str(cwd), True, staged, projectId=pid)), set(staged))
                for tid, (target, source, raw) in staged.items():
                    response = server.request('thread/read', {'threadId': tid, 'includeTurns': False})['thread']
                    self.assertEqual(response['projectId'], pid)
                    self.assertEqual(response['historyMode'], 'legacy')
                    self.assertEqual(history_signature(server, target, pid), source.signature)
                    self.assertEqual(len(list(turn_pages(server, target, pid))), len(source.turns))
                    self.assertEqual(target.path.read_bytes(), raw)
                    resumed = server.request('thread/resume', {
                        'threadId': tid, 'excludeTurns': False,
                    })['thread']
                    self.assertEqual(resumed['id'], tid)
                    self.assertEqual(resumed['projectId'], pid)
                    self.assertEqual(len(resumed['turns']), len(source.turns))
                    self.assertEqual(history_signature(server, target, pid), source.signature)
        with closing(sqlite3.connect((codex_home / gm.STATE).as_uri() + '?mode=ro', uri=True)) as db:
            self.assertEqual(set(db.execute('SELECT id,project_id FROM threads')), {(tid, pid) for tid in staged})
        self.assertEqual(self.archive.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
