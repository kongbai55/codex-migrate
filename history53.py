"""Read portable conversation text from a project migration ZIP."""
import datetime as dt
import hashlib
import json
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import PurePosixPath
import uuid
import zipfile

import cli_migration as cli
import gpt_migrate as gm
from ssh_receipt import encode


@dataclass(frozen=True)
class Message:
    role: str
    text: str


@dataclass(frozen=True)
class Turn:
    source_id: str
    messages: tuple


@dataclass(frozen=True)
class SessionHistory:
    source_id: str
    title: str
    source_cwd: str
    status: str
    reasons: tuple
    turns: tuple
    source_timestamp: str
    user_messages: int
    assistant_messages: int
    image_parts: int
    omitted_messages: int
    rollout_available: bool
    history_source: str

    @property
    def signature(self):
        return text_signature(message for turn in self.turns for message in turn.messages)

    def summary(self):
        return {
            'source_id': self.source_id, 'title': self.title, 'source_cwd': self.source_cwd,
            'status': self.status, 'reasons': list(self.reasons),
            'user_messages': self.user_messages, 'assistant_messages': self.assistant_messages,
            'image_parts': self.image_parts, 'omitted_messages': self.omitted_messages,
            'rollout_available': self.rollout_available, 'history_source': self.history_source,
            'signature': self.signature,
        }


@dataclass(frozen=True)
class ProjectHistory:
    project_id: str
    name: str
    roots: tuple
    source_platform: str
    sessions: tuple

    @property
    def root_key(self):
        root, = self.roots
        return root['key']

    @property
    def source_root(self):
        root, = self.roots
        return root['source']


@dataclass(frozen=True)
class Content:
    role: str
    text: str
    image_parts: int = 0
    unsupported_parts: int = 0
    is_message: bool = True


@dataclass
class History:
    turns: list = field(default_factory=list)
    issues: set = field(default_factory=set)
    image_parts: int = 0
    omitted_messages: int = 0

    def add_turn(self, turn_id, records):
        messages = []
        for record in records:
            self.image_parts += record.image_parts
            if record.unsupported_parts:
                self.issues.add('存在无法转换为纯文字的消息内容')
            if record.text:
                messages.append(Message(record.role, record.text))
            elif record.is_message:
                self.omitted_messages += 1
        if messages:
            self.turns.append(Turn(turn_id, tuple(messages)))

    def messages(self):
        return tuple(message for turn in self.turns for message in turn.messages)


def text_signature(messages):
    digest = hashlib.sha256()
    count = 0
    for message in messages:
        if message.role == 'user':
            kind = 'userMessage'
            content = [{'type': 'text', 'text': message.text, 'text_elements': []}]
        else:
            kind = 'agentMessage'
            content = message.text
        digest.update((encode([kind, content]) + '\n').encode('ascii'))
        count += 1
    return [count, digest.hexdigest()]


def supported_text(value):
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def text_content(role, value, images=0):
    if supported_text(value):
        return Content(role, value, images)
    unsupported = not isinstance(value, str) or bool(value.strip())
    return Content(role, '', images, int(unsupported))


def parse_parts(role, content):
    if not isinstance(content, list):
        return Content(role, '', unsupported_parts=1)
    parts, images, unsupported = [], 0, 0
    for part in content:
        kind = part.get('type') if isinstance(part, dict) else None
        if kind in ('text', 'input_text', 'output_text'):
            value = part.get('text')
            if supported_text(value):
                parts.append(value)
            elif not isinstance(value, str) or value.strip():
                unsupported += 1
        elif kind in ('image', 'localImage', 'local_image', 'input_image', 'output_image', 'image_url'):
            images += 1
        else:
            unsupported += 1
    return Content(role, '\n'.join(parts), images, unsupported)


def item_content(item):
    kind = item.get('type')
    if kind in ('userMessage', 'user_message', 'UserMessage'):
        return parse_parts('user', item.get('content'))
    if kind in ('agentMessage', 'agent_message', 'AgentMessage', 'assistantMessage'):
        if 'text' not in item and 'content' in item:
            return parse_parts('assistant', item['content'])
        return text_content('assistant', item.get('text'))
    if kind in ('imageGeneration', 'imageView', 'image_generation', 'image_view'):
        return Content('assistant', '', image_parts=1, is_message=False)
    return None


def history_rows(data, name):
    rows = data.get(name, [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        gm.fail(f'迁移包 {name} 结构无效。')
    return rows


def grouped(rows, key):
    result = defaultdict(list)
    for row in rows:
        value = row.get(key)
        if isinstance(value, str):
            result[value.lower()].append(row)
    return result


def ordinal(row, keys):
    for key in keys:
        value = row.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def sort_records(rows, keys, history):
    positions = [ordinal(row, keys) for row in rows]
    known = [position for position in positions if position is not None]
    if len(rows) > 1 and (len(known) < len(rows) or len(set(known)) != len(known)):
        history.issues.add('部分历史记录缺少唯一顺序')
    order = sorted(zip(positions, rows), key=lambda pair: (pair[0] is None, pair[0]))
    return [row for _, row in order]


def projection(tables, tid, rollout_size):
    history = History()
    turns = tables['thread_turns'].get(tid, [])
    rows = tables['thread_items'].get(tid, [])
    items_by_turn = defaultdict(list)
    unassigned = []
    for row in rows:
        turn_id = row.get('turn_id')
        if not isinstance(turn_id, str) or not turn_id:
            history.issues.add('分页历史条目缺少轮次标识')
            unassigned.append(row)
            continue
        items_by_turn[turn_id].append(row)
    position_keys = ('rollout_ordinal', 'rollout_byte_offset')
    item_keys = ('rollout_ordinal', 'ordinal')
    starts = {}
    seen = set()
    for turn in sort_records(turns, position_keys, history):
        turn_id = turn.get('turn_id')
        if not isinstance(turn_id, str) or not turn_id or turn_id in seen:
            history.issues.add('分页历史轮次标识缺失或重复')
            continue
        seen.add(turn_id)
        starts[turn_id] = ordinal(turn, position_keys)
        if turn.get('status') not in (None, 'completed', 'failed', 'interrupted'):
            history.issues.add('分页历史含尚未完成的轮次')
        add_projected_turn(history, turn_id, items_by_turn.pop(turn_id, []), turn, tid)
    if items_by_turn:
        # Older exports may have item ordinals without a turn table.
        history.issues.add('分页历史缺少对应的轮次记录')
        for turn_id, items in items_by_turn.items():
            positions = [ordinal(item, item_keys) for item in items]
            starts[turn_id] = min((pos for pos in positions if pos is not None), default=None)
            add_projected_turn(history, turn_id, items, {}, tid)
    if unassigned:
        # Preserve each confirmed message at its known position. The original
        # grouping is unavailable, so these are kept in separate legacy turns.
        for index, row in enumerate(unassigned):
            turn_id = f'item-without-turn-{index}'
            starts[turn_id] = ordinal(row, item_keys)
            add_projected_turn(history, turn_id, [row], {}, tid)
    if items_by_turn or unassigned:
        history.turns.sort(key=lambda turn: (starts[turn.source_id] is None, starts[turn.source_id]))
    checkpoints = tables['thread_history_projection_state'].get(tid, [])
    if len(checkpoints) > 1:
        history.issues.add('分页历史含多个进度记录')
    if checkpoints:
        projected_end = ordinal(checkpoints[0], ('next_rollout_byte_offset',))
        turn_ends = (ordinal(turn, ('rollout_end_byte_offset',)) for turn in turns)
        known_end = max((end for end in turn_ends if end is not None), default=0)
        if projected_end is not None and projected_end < known_end:
            history.issues.add('分页历史的进度早于已记录的轮次')
        if rollout_size is not None and projected_end is not None and projected_end < rollout_size:
            history.issues.add('分页历史尚未覆盖原始日志的全部字节')
    return history


def add_projected_turn(history, turn_id, rows, turn, tid):
    records = []
    identifiers = {}
    for row in sort_records(rows, ('rollout_ordinal', 'ordinal'), history):
        try:
            item = json.loads(row.get('item_json'))
            if not isinstance(item, dict) or not isinstance(item.get('type'), str):
                raise ValueError
        except (ValueError, TypeError):
            history.issues.add('分页历史存在无法解析的条目')
            continue
        claimed_id = item.get('threadId', item.get('thread_id'))
        if claimed_id is not None and (not isinstance(claimed_id, str) or claimed_id.lower() != tid):
            history.issues.add('分页历史含其他会话的条目')
            continue
        item_id = row.get('item_id') or item.get('id')
        if item.get('id') is not None and row.get('item_id') not in (None, item.get('id')):
            history.issues.add('分页历史的条目标识不一致')
            continue
        content = item_content(item)
        if isinstance(item_id, str):
            if item_id in identifiers:
                history.issues.add('分页历史的条目标识重复')
                continue
            identifiers[item_id] = content
        if content is not None:
            records.append(content)
    for field_name, role in (('first_user_item_id', 'user'), ('final_agent_item_id', 'assistant')):
        expected = turn.get(field_name)
        if isinstance(expected, str) and expected:
            record = identifiers.get(expected)
            if record is None or record.role != role:
                history.issues.add('分页历史缺少轮次所引用的消息')
    history.add_turn(turn_id, records)


def ordinary(row):
    kinds = (str(row.get(key, '')).strip().lower().replace('_', '').replace('-', '')
             for key in ('source', 'thread_source', 'session_source'))
    return gm.visible_user_thread(row) and cli.ordinary(row) and not any(
        kind in ('system', 'internal', 'agent') or 'subagent' in kind or 'guardian' in kind
        for kind in kinds)


def response_content(payload):
    role = payload.get('role')
    if payload.get('type') != 'message' or role not in ('user', 'assistant'):
        return None
    parts = payload.get('content')
    if role == 'user' and isinstance(parts, list):
        filtered = [part for part in parts if not injected_context(part)]
        if parts and not filtered:
            return None
        parts = filtered
    return parse_parts(role, parts)


def injected_context(part):
    text = part.get('text') if isinstance(part, dict) else None
    return isinstance(text, str) and text.lstrip().lower().startswith((
        '<environment_context>', '<permissions instructions>', '<user_instructions>',
        '<collaboration_mode>', '# agents.md instructions', '<developer_instructions>',
    ))


def legacy_event_content(payload):
    kind = payload.get('type')
    text = payload.get('message')
    if kind == 'user_message':
        images = sum(len(payload[key]) for key in ('images', 'local_images') if isinstance(payload.get(key), list))
        return text_content('user', text, images)
    if kind == 'agent_message':
        return text_content('assistant', text)
    return None


@dataclass
class LogTurn:
    source_id: str
    records: list = field(default_factory=list)
    fallback: list = field(default_factory=list)
    projected: list = field(default_factory=list)
    item_ids: set = field(default_factory=set)

    def contents(self):
        records = reconcile(self.records, self.fallback)
        records = reconcile(self.projected, records)
        return [content for _, content in sorted(records, key=lambda pair: pair[0])]


def reconcile(primary, fallback):
    roles = {content.role for _, content in primary if content.is_message}
    matching = defaultdict(deque)
    for _, content in fallback:
        matching[(content.role, content.text)].append(content)
    merged = []
    for position, content in primary:
        candidates = matching[(content.role, content.text)]
        if candidates and content.is_message:
            same = candidates.popleft()
            content = Content(content.role, content.text, max(content.image_parts, same.image_parts),
                              max(content.unsupported_parts, same.unsupported_parts))
        merged.append((position, content))
    merged.extend(pair for pair in fallback if pair[1].role not in roles)
    return merged


def legacy_history(stream, source_id):
    history = History()
    meta = cli.session_meta(stream)
    if not isinstance(meta.get('id'), str) or meta['id'].lower() != source_id:
        gm.fail('日志首行与会话 UUID 不一致')
    if not ordinary(meta):
        return history, meta
    if any(meta.get(key) for key in ('history_base', 'history_base_id', 'forked_from_id', 'parent_thread_id')):
        history.issues.add('原始日志引用其他会话历史')
    pending = []
    current = None
    seen = set()
    for ordinal_number, raw in enumerate(stream, 1):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
            if not isinstance(event, dict) or not isinstance(event.get('payload'), dict):
                raise ValueError
        except (ValueError, UnicodeError):
            history.issues.add('原始日志存在无法解析的记录')
            continue
        payload = event['payload']
        if event.get('type') == 'response_item':
            content = response_content(payload)
            if content is not None:
                if current is None:
                    if content.role == 'assistant' and pending and pending[-1].source_id.startswith('line-'):
                        current = pending.pop()
                    else:
                        current = LogTurn(f'line-{ordinal_number}')
                elif (current.source_id.startswith('line-') and content.role == 'user'
                      and any(message.role == 'user' for _, message in current.fallback)):
                    pending.append(current)
                    current = LogTurn(f'line-{ordinal_number}')
                current.fallback.append((ordinal_number, content))
            continue
        if event.get('type') != 'event_msg':
            if event.get('type') == 'session_meta':
                history.issues.add('原始日志含重复的会话首行')
            continue
        kind = payload.get('type')
        if kind in ('task_started', 'turn_started'):
            turn_id = payload.get('turn_id', payload.get('turnId'))
            if current and turn_id == current.source_id:
                continue
            if current:
                pending.append(current)
            if not isinstance(turn_id, str) or not turn_id:
                turn_id = f'line-{ordinal_number}'
            if turn_id in seen:
                history.issues.add('原始日志含重复轮次')
            seen.add(turn_id)
            current = LogTurn(turn_id)
            continue
        if kind in ('task_complete', 'turn_completed', 'turn_aborted'):
            if current:
                pending.append(current)
                current = None
            continue
        if kind == 'thread_rolled_back':
            if current:
                pending.append(current)
                current = None
            count = payload.get('num_turns')
            if type(count) is int and 0 < count <= len(pending):
                del pending[-count:]
            else:
                history.issues.add('原始日志含无法核对的回退记录')
            continue
        content = legacy_event_content(payload)
        if content is not None:
            if current is None:
                current = LogTurn(f'line-{ordinal_number}')
            elif (current.source_id.startswith('line-') and content.role == 'user'
                  and any(record.role == 'user' for _, record in current.records)):
                pending.append(current)
                current = LogTurn(f'line-{ordinal_number}')
            current.records.append((ordinal_number, content))
        if kind == 'item_completed' and isinstance(payload.get('item'), dict):
            item = payload['item']
            content = item_content(item)
            if content is None:
                continue
            claimed_id = payload.get('thread_id')
            if claimed_id is not None and (not isinstance(claimed_id, str) or claimed_id.lower() != source_id):
                history.issues.add('原始日志含其他会话的条目')
                continue
            turn_id = payload.get('turn_id', payload.get('turnId'))
            if (current and current.source_id.startswith('line-') and isinstance(turn_id, str) and turn_id
                    and any(previous.role == content.role and previous.text == content.text
                            for _, previous in current.records + current.fallback)):
                current.source_id = turn_id
            if current is None or isinstance(turn_id, str) and turn_id != current.source_id:
                if current:
                    pending.append(current)
                current = LogTurn(turn_id if isinstance(turn_id, str) and turn_id else f'line-{ordinal_number}')
            item_id = item.get('id')
            if isinstance(item_id, str):
                if item_id in current.item_ids:
                    history.issues.add('原始日志含重复的完成条目')
                    continue
                current.item_ids.add(item_id)
            current.projected.append((ordinal_number, content))
    if current:
        pending.append(current)
        if current.source_id in seen:
            history.issues.add('原始日志的最后一轮没有结束记录')
    for turn in pending:
        history.add_turn(turn.source_id, turn.contents())
    return history, meta


def subsequence(needle, values):
    remaining = iter(values)
    return all(any(value == expected for value in remaining) for expected in needle)


def choose_history(projected, legacy, mode):
    if mode == 'cli':
        return legacy, 'rollout'
    stored = projected.messages()
    raw = legacy.messages()
    if not stored:
        return (legacy, 'rollout') if raw or not projected.issues else (projected, 'projection')
    if not raw or subsequence(raw, stored):
        return projected, 'projection'
    if subsequence(stored, raw) and not legacy.issues:
        return legacy, 'rollout'
    projected.issues.add('分页历史与原始日志的文字顺序无法完全核对')
    return projected, 'projection'


def mapping(value, description):
    if not isinstance(value, dict):
        gm.fail(f'迁移包的{description}结构无效。')
    return value


def uuid_map(value, description):
    result = {}
    for key, item in mapping(value, description).items():
        if not cli.valid_id(key) or key.lower() in result:
            gm.fail(f'迁移包的{description}含无效或重复的会话 UUID。')
        result[key.lower()] = item
    return result


def source_timestamp(row, meta):
    for value, scale in ((meta.get('timestamp'), None), (row.get('created_at_ms'), 1000),
                         (row.get('created_at'), 1)):
        try:
            if isinstance(value, str):
                stamp = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=dt.timezone.utc)
                stamp = stamp.astimezone(dt.timezone.utc)
            elif type(value) in (int, float) and scale:
                stamp = dt.datetime.fromtimestamp(value / scale, dt.timezone.utc)
            else:
                continue
            if stamp.year >= 1970:
                return stamp.isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        except (OSError, ValueError, OverflowError):
            continue
    return '1970-01-01T00:00:00.000Z'


def read_session(z, tid, row, rel, mode, tables, spawned):
    meta, legacy = {}, History()
    rollout_available = False
    rollout_size = None
    notes = []
    title = row.get('title') or row.get('name')
    title = title if supported_text(title) else tid
    cwd = row.get('cwd')
    cwd = cwd if supported_text(cwd) else ''
    status, history_source = 'internal', 'none'
    selected = History()
    if tid in spawned or not ordinary(row):
        notes.append('内部、子代理或附属会话')
    else:
        if rel:
            path = gm.safe_member(rel)
            name = cli.NAME.fullmatch(path.name)
            if path.parts[0] not in ('sessions', 'archived_sessions'):
                gm.fail('迁移包的日志目录不合法。')
            if not name or name.group(2).lower() != tid:
                notes.append('原始 JSONL 格式不受支持或文件名 UUID 不一致')
            else:
                try:
                    with z.open('rollouts/' + path.as_posix()) as stream:
                        rollout_available = True
                        legacy, meta = legacy_history(stream, tid)
                    if meta.get('history_mode') == 'paginated':
                        rollout_size = z.getinfo('rollouts/' + path.as_posix()).file_size
                except KeyError:
                    notes.append('包内缺少原始 JSONL')
                except gm.MigrationError:
                    notes.append('原始 JSONL 首行无效或 UUID 不一致')
        else:
            notes.append('包内缺少原始 JSONL')
        if meta and not ordinary(meta):
            notes.append('日志标记为内部、子代理或附属会话')
        else:
            if not cwd and supported_text(meta.get('cwd')):
                cwd = meta['cwd']
            if meta.get('cwd') and cwd != meta['cwd']:
                notes.append('源状态与日志的工作目录不一致')
            projected = projection(tables, tid, rollout_size) if mode != 'cli' else History()
            selected, history_source = choose_history(projected, legacy, mode)
            if selected is legacy and not projected.messages():
                selected.issues.update(projected.issues.difference({
                    '分页历史缺少对应的轮次记录',
                }))
            notes.extend(sorted(selected.issues))
            if selected is projected:
                notes.extend(sorted(legacy.issues.difference(selected.issues)))
            if selected.image_parts:
                notes.append('图片内容未进入文字续聊')
            if selected.omitted_messages:
                notes.append('包含无法转换为文字的消息或图片条目')
            if not cwd:
                notes.append('源会话缺少工作目录')
            status = 'partial' if (selected.issues or selected.image_parts or selected.omitted_messages
                                   or not cwd or (meta.get('cwd') and cwd != meta['cwd'])) else 'ready'
            if not any(message.role == 'user' for message in selected.messages()):
                status = 'missing'
                notes.append('缺少可核对的用户文字消息')
    messages = selected.messages()
    return SessionHistory(tid, title, cwd, status, tuple(notes), tuple(selected.turns),
                          source_timestamp(row, meta),
                          sum(message.role == 'user' for message in messages),
                          sum(message.role == 'assistant' for message in messages),
                          selected.image_parts, selected.omitted_messages, rollout_available,
                          history_source if messages else 'none')


def load_bundle(bundle, project_id=None):
    if not isinstance(bundle, zipfile.ZipFile):
        with zipfile.ZipFile(bundle) as archive:
            return load_bundle(archive, project_id)
    gm.validate_zip(bundle, windows_target=False)
    try:
        manifest = mapping(gm.read_json(bundle.read('manifest.json')), '清单')
        state = mapping(gm.read_json(bundle.read('migration/state.json')), '状态文件')
        history = mapping(gm.read_json(bundle.read('migration/history.json')), '历史文件')
    except (ValueError, TypeError, UnicodeError):
        gm.fail('迁移包的清单、状态或历史 JSON 无法读取。')
    mode = manifest.get('mode', 'desktop')
    platform = manifest.get('source_platform')
    if type(manifest.get('format')) is not int or manifest['format'] != 1 or mode not in ('desktop', 'cli'):
        gm.fail('迁移包格式或模式不受支持。')
    if not isinstance(platform, str) or gm.platform_label(platform) not in ('Mac', 'Windows', 'Linux'):
        gm.fail('无法识别迁移包源平台。')
    projects = {}
    for project in history_rows(state, 'projects'):
        identifier = project.get('id')
        if not isinstance(identifier, str) or not identifier or identifier in projects:
            gm.fail('迁移包存在无效或重复的项目 ID。')
        projects[identifier] = project
    if project_id is None:
        if len(projects) != 1:
            gm.fail('请选择迁移包中的一个明确的项目 ID。')
        project_id, = projects
    if project_id not in projects:
        gm.fail('迁移包中没有选定的项目 ID。')
    project = projects[project_id]
    roots = tuple(root for root in history_rows(manifest, 'roots') if root.get('project_id') == project_id)
    root_keys = set()
    for root in roots:
        key, path = root.get('key'), root.get('source')
        if (not isinstance(key, str) or not key or len(gm.safe_member(key).parts) != 1 or key in root_keys
                or not isinstance(path, str) or not gm.source_path(path, platform).is_absolute()
                or '..' in gm.source_path(path, platform).parts):
            gm.fail('迁移包的选定项目根目录信息无效。')
        root_keys.add(key)
    if not roots:
        gm.fail('迁移包的选定项目没有根目录。')
    name = project.get('name')
    if not supported_text(name):
        name = project_id
    assignments = uuid_map(manifest.get('assignment', {}), '会话归属')
    rollouts = uuid_map(manifest.get('rollouts', {}), '会话日志映射')
    rows = {}
    for row in history_rows(state, 'threads'):
        tid = row.get('id')
        if not cli.valid_id(tid) or tid.lower() in rows:
            gm.fail('迁移包存在无效或重复的普通或内部会话 UUID。')
        rows[tid.lower()] = row
    if set(assignments).difference(rows) or set(rollouts).difference(rows):
        gm.fail('迁移包含无法匹配的会话 UUID。')
    tables = {key: grouped(history_rows(history, key), 'thread_id')
              for key in ('thread_turns', 'thread_items', 'thread_history_projection_state')}
    spawned = {r['child_thread_id'].lower() for r in history_rows(state, 'thread_spawn_edges')
               if cli.valid_id(r.get('child_thread_id'))}
    sessions = tuple(read_session(bundle, tid, row, rollouts.get(tid), mode, tables, spawned)
                     for tid, row in rows.items() if assignments.get(tid, row.get('project_id')) == project_id)
    return ProjectHistory(project_id, name, roots, platform, sessions)


def render_rollout(session, target_id, cwd):
    if session.status not in ('ready', 'partial') or not session.user_messages:
        gm.fail('该会话缺少可续聊的文字历史。')
    if not cli.valid_id(target_id) or target_id != target_id.lower() or target_id == session.source_id:
        gm.fail('续聊会话必须使用独立的新 UUID。')
    if not isinstance(cwd, str) or not PurePosixPath(cwd).is_absolute() or '..' in PurePosixPath(cwd).parts:
        gm.fail('续聊工作目录必须是远端绝对路径。')
    timestamp = session.source_timestamp
    date, time = timestamp.split('T')
    name = f'rollout-{date}T{time[:8].replace(":", "-")}-{target_id}.jsonl'
    target_uuid = uuid.UUID(target_id)
    events = []

    def add(kind, payload):
        events.append(json.dumps({'timestamp': timestamp, 'type': kind, 'payload': payload},
                                 ensure_ascii=False, separators=(',', ':')) + '\n')

    add('session_meta', {
        'id': target_id, 'timestamp': timestamp, 'cwd': cwd,
        'originator': 'codex_cli_rs', 'cli_version': '0.172.0',
        'source': 'cli', 'model_provider': 'openai', 'history_mode': 'legacy',
    })
    for index, turn in enumerate(session.turns):
        turn_id = str(uuid.uuid5(target_uuid, str(index)))
        add('event_msg', {'type': 'task_started', 'turn_id': turn_id})
        last_agent = None
        for message in turn.messages:
            user = message.role == 'user'
            add('response_item', {
                'type': 'message', 'role': message.role,
                'content': [{'type': 'input_text' if user else 'output_text', 'text': message.text}],
            })
            if user:
                add('event_msg', {'type': 'user_message', 'message': message.text,
                                  'images': [], 'local_images': [], 'text_elements': []})
            else:
                add('event_msg', {'type': 'agent_message', 'message': message.text})
                last_agent = message.text
        add('event_msg', {'type': 'task_complete', 'turn_id': turn_id, 'last_agent_message': last_agent})
    return '/'.join(('sessions', *date.split('-'), name)), ''.join(events).encode('utf-8')
