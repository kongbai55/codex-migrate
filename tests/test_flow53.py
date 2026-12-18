"""Cover the v5.3 confirmation boundary, SSH receipts, and failure recovery."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import zipfile

import desktop53
import flow53
import gpt_migrate as gm
import remote53
from ssh_receipt import RECEIPT_FORMAT
from test_linux_desktop import create_source
from test_remote53 import THREAD_IDS, make_bundle
import transport53


HOST = 'gpu'
HOST_ID = 'remote-ssh-discovered:gpu'
LINUX_ID = str(uuid.uuid4())
DESKTOP_ID = str(uuid.uuid4())
CONNECTION = {'client': r'C:\Program Files\OpenSSH\ssh.exe', 'version': 'OpenSSH fixture',
              'python': 'Python 3.11.5', 'hostname': 'gpu.local'}


@unittest.skipIf(os.name == 'nt', 'The fake Linux worker uses a native POSIX test directory.')
class FlowTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        work = stack.enter_context(tempfile.TemporaryDirectory())
        self.base = Path(work).resolve()
        self.home = self.base / 'desktop'
        self.home.mkdir()
        self.root = self.base / 'GPTProjects' / '测试项目'
        self.bundle = self.base / '原始 迁移包.zip'
        self.identity = {'hostname': 'gpu.local', 'uid': 1000, 'codex_home': '/home/demo/.codex'}
        make_bundle(self.bundle, source_ids=THREAD_IDS[:1])
        self.choices = {'hosts': [HOST], 'projects': []}
        self.processes = []
        self.mode = 'success'
        self.assignment_warning = ''
        self.calls = []
        stack.enter_context(patch.object(flow53, 'discover_targets', return_value=self.choices))
        stack.enter_context(patch.object(gm, 'local_process_check'))
        self.check_connection = stack.enter_context(
            patch.object(transport53, 'check_connection', return_value=CONNECTION.copy()))
        stack.enter_context(patch.object(transport53, 'call', side_effect=self.worker))
        self.preflight = stack.enter_context(patch.object(desktop53, 'preflight', side_effect=self.desktop_preview))
        stack.enter_context(patch.object(desktop53, 'preview_bind', return_value={}))
        self.bind = stack.enter_context(patch.object(desktop53, 'bind', side_effect=self.desktop_bind))

    def desktop_preview(self, home, **request):
        self.assertEqual(request['remote_path'], self.root.as_posix())
        return {'desktop_project_id': request['new_id'] or DESKTOP_ID,
                'register_project': request['allow_register'], 'assignment_evidence': 'known-registered-schema',
                'assignment_warning': self.assignment_warning, 'assignment_diagnostics': {}}

    def desktop_bind(self, home, receipts, **options):
        return {'target_thread_ids': [receipt['target_thread_id'] for receipt in receipts],
                'undo_record': str(home / 'undo.json')}

    def worker(self, alias, request, bundle=None):
        self.calls.append((alias, request, bundle))
        self.assertEqual(alias, HOST)
        root = self.root.as_posix()
        with patch.object(remote53, 'select_root', return_value=Path(root)):
            plan = remote53.build_plan(request, self.home, self.identity, request['source'])
        if request['dry_run']:
            self.assertIsNone(bundle)
            return {'plan': plan, 'processes': self.processes}
        self.assertEqual(request['approved_plan'], plan)
        with zipfile.ZipFile(bundle) as archive:
            self.assertFalse(any(name.startswith('review-only/') for name in archive.namelist()))
            self.assertEqual(remote53.package_digest(archive), plan['source']['package_digest'])
        if plan['source']['zip_sha256'] is not None:
            self.assertEqual(gm.file_digest(bundle), plan['source']['zip_sha256'])
        if self.mode == 'transport-error':
            raise transport53.TransportError('连接中断')
        sessions = []
        receipts = []
        for item in request['source']['sessions']:
            sid = item['source_thread_id']
            copy = plan['copies'].get(sid)
            if copy is None:
                sessions.append({'source_thread_id': sid, 'source_status': item['status'],
                                 'status': item['status'], 'reason': '未恢复'})
                continue
            cwd_fallback = self.mode == 'cwd-fallback' and sid == THREAD_IDS[1]
            cwd = root if cwd_fallback else copy['cwd']
            sessions.append({'source_thread_id': sid, 'source_status': item['status'], 'status': 'verified',
                             'reason': '改用远端项目根目录' if cwd_fallback else '',
                             'target_thread_id': copy['id'], 'cwd': cwd, 'cwd_fallback': cwd_fallback})
            receipts.append({'format': RECEIPT_FORMAT, 'mode': 'copy', 'host_id': HOST_ID,
                             'remote_path': root, 'cwd': cwd, 'linux_project_id': LINUX_ID,
                             'source_thread_id': sid, 'target_thread_id': copy['id'],
                             'visible_messages': item['signature'][0]})
        if self.mode == 'incorrect-receipt':
            receipts[0]['visible_messages'] += 1
        return {'plan': plan, 'sessions': sessions, 'receipts': receipts, 'project_id': LINUX_ID,
                'errors': [], 'files': {'added': 1, 'unchanged': 0, 'preserved': 0, 'failed': 0, 'issues': []}}

    def run_cli(self, *flags, gui_plan=None, gui=True):
        args = gm.parser().parse_args(['--codex-home', str(self.home), 'ssh-migrate', *map(str, flags)])
        if gui:
            args.gui_result = {}
            args.gui_ssh_migrate_plan = gui_plan
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            status = gm.execute(args)
        return status, getattr(args, 'gui_result', {}), log.getvalue()

    def test_auto_discovery_probe_then_single_confirmation_and_bind(self):
        first, preview, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(first, 0, log)
        self.assertFalse((self.home / flow53.RUN_DIRECTORY).exists())
        self.assertNotIn('directory', self.calls[0][1])
        plan = preview['ssh_migrate_plan']
        self.assertEqual(plan['remote_root'], self.root.as_posix())
        self.assertEqual(plan['counts']['ready'], 1)
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--yes', gui_plan=plan)
        self.assertEqual(status, 0, log)
        result = outcome['ssh_migrate_result']
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['counts']['bound'], 1)
        self.assertEqual(result['counts']['ready'], 1)
        self.assertEqual([call[2] is None for call in self.calls], [True, True, False])
        self.assertEqual(self.calls[-1][1]['directory'], self.root.as_posix())
        self.assertTrue(Path(result['run_path']).is_file())
        self.assertFalse(Path(result['run_path']).with_name(flow53.BUNDLE_NAME).exists())
        self.assertTrue(self.bundle.is_file())
        self.bind.assert_called_once()

    def test_failed_connection_never_packages_selected_desktop_project(self):
        self.check_connection.side_effect = transport53.TransportError('SSH 认证需要交互')
        self.choices['hosts'].append('other')
        with patch.object(flow53, 'source_package') as package:
            status, outcome, log = self.run_cli('--project', 'project-one', '--ssh-host', HOST, '--dry-run')
        self.assertEqual(status, 1, log)
        self.assertIn('SSH 认证需要交互', log)
        self.assertIn('ssh_connection_error', outcome)
        self.assertNotIn('ssh_migrate_plan', outcome)
        self.assertNotIn('ssh_migrate_result', outcome)
        self.check_connection.assert_called_once_with(HOST)
        package.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / flow53.RUN_DIRECTORY).exists())

    def test_host_inferred_from_source_probes_only_selected_alias(self):
        self.choices['hosts'].append('other')
        self.choices['projects'] = [
            {'alias': 'other', 'host_id': 'remote-ssh-discovered:other',
             'remote_root': '/srv/unrelated', 'project_id': 'unrelated'},
            {'alias': HOST, 'host_id': HOST_ID, 'remote_root': self.root.as_posix(), 'project_id': DESKTOP_ID},
        ]
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(status, 0, log)
        self.assertEqual(outcome['ssh_migrate_plan']['ssh_host'], HOST)
        self.check_connection.assert_called_once_with(HOST)

    def test_hostname_changed_after_lightweight_connection_stops_migration(self):
        self.identity['hostname'] = 'wrong-server.local'
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--ssh-host', HOST, '--yes', gui=False)
        self.assertEqual(status, 1, log)
        self.assertIn('gpu.local', log)
        self.assertIn('wrong-server.local', log)
        self.assertNotIn('ssh_migrate_plan', outcome)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0][2])
        self.bind.assert_not_called()

    def test_changed_hostname_after_confirmation_prevents_repackaging(self):
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--ssh-host', HOST, '--dry-run')
        self.assertEqual(status, 0, log)
        self.check_connection.return_value['hostname'] = 'wrong-server.local'
        with patch.object(flow53, 'source_package') as package:
            status, _, log = self.run_cli('--bundle', self.bundle, '--ssh-host', HOST, '--yes',
                                          gui_plan=outcome['ssh_migrate_plan'])
        self.assertEqual(status, 1, log)
        self.assertIn('重新预检', log)
        self.assertEqual(len(self.calls), 1)
        package.assert_not_called()

    def test_source_change_after_gui_preview_never_uploads(self):
        status, preview, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(status, 0, log)
        with zipfile.ZipFile(self.bundle, 'a') as archive:
            archive.writestr('projects/root-001/changed', 'new bytes')
        status, _, log = self.run_cli('--bundle', self.bundle, '--yes', gui_plan=preview['ssh_migrate_plan'])
        self.assertEqual(status, 1, log)
        self.assertIn('重新预检', log)
        self.assertTrue(all(bundle is None for _, _, bundle in self.calls))
        self.bind.assert_not_called()

    def test_desktop_preview_binds_payload_across_distinct_temporary_exports(self):
        make_bundle(self.bundle)
        self.assignment_warning = '已忽略同一主机其他项目中不一致的桌面归属样本。'
        created = iter(['first snapshot', 'second snapshot'])

        def export(args):
            self.assertFalse(args.include_config)
            self.assertTrue(args.ssh_staging)
            self.assertEqual(args.project, ['project-one'])
            with zipfile.ZipFile(self.bundle) as previous, zipfile.ZipFile(args.output, 'x') as output:
                for info in previous.infolist():
                    data = previous.read(info)
                    if info.filename == 'manifest.json':
                        manifest = json.loads(data)
                        manifest['created_at'] = next(created)
                        data = json.dumps(manifest).encode()
                    if info.filename == 'migration/state.json':
                        state = json.loads(data)
                        del state['threads'][1]['cwd']
                        data = json.dumps(state).encode()
                    output.writestr(info, data)

        with patch.object(gm, 'export_bundle', side_effect=export):
            status, preview, log = self.run_cli('--project', 'project-one', '--dry-run')
            self.assertEqual(status, 0, log)
            confirmed = preview['ssh_migrate_plan']
            self.assertIsNone(confirmed['source']['zip_sha256'])
            self.assertEqual(confirmed['counts']['ready'], 1)
            self.assertEqual(confirmed['counts']['partial'], 1)
            self.assertEqual(log.count(self.assignment_warning), 1)
            self.assertIn(self.assignment_warning, confirmed['warnings'])
            status, output, log = self.run_cli('--project', 'project-one', '--yes', gui_plan=confirmed)
            self.assertEqual(status, 0, log)
            self.assertEqual(output['ssh_migrate_result']['counts']['bound'], 2)
        copies = confirmed['remote']['copies']
        self.assertEqual(set(copies), set(THREAD_IDS[:2]))
        self.assertEqual(self.preflight.call_count, 3)
        for check in self.preflight.call_args_list:
            self.assertEqual(check.kwargs['planned_target_ids'], sorted(copy['id'] for copy in copies.values()))
            self.assertEqual(set(check.kwargs['source_ids']), set(THREAD_IDS[:2]))

    def test_desktop_preflight_failure_reports_parsed_source_status_once_without_upload(self):
        make_bundle(self.bundle)
        cause = '已有远程会话归属示例的项目形态或主机值不一致。'
        self.preflight.side_effect = gm.MigrationError(cause)
        status, output, log = self.run_cli('--bundle', self.bundle, '--ssh-host', HOST, '--dry-run')
        self.assertEqual(status, 1, log)
        self.assertIn(cause, output['ssh_desktop_preflight_error']['message'])
        self.assertIn('本机桌面归属预检未通过，本次未上传 ZIP', log)
        self.assertIn('完全退出本机 ChatGPT/Codex 后重新预检', log)
        self.assertEqual(log.count('普通会话 3 条，完整 2 条，部分 0 条，缺失 1 条'), 1)
        self.assertIn(f'测试会话 1  {THREAD_IDS[0]}  可恢复  包内缺少原始 JSONL，可使用桌面分页历史', log)
        self.assertIn(f'测试会话 3  {THREAD_IDS[2]}  缺失', log)
        for title in ('测试会话 1', '测试会话 2', '测试会话 3'):
            self.assertEqual(log.count(title), 1)
        self.assertNotIn('测试会话 4', log)
        self.assertNotIn('用户 0', log)
        self.assertNotIn('ssh_migrate_plan', output)
        self.assertFalse((self.home / flow53.RUN_DIRECTORY).exists())
        self.assertEqual([call[2] for call in self.calls], [None])
        self.bind.assert_not_called()

    def test_desktop_recheck_failure_preserves_record_without_uploading(self):
        status, preview, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(status, 0, log)
        plan = preview['ssh_migrate_plan']
        self.preflight.side_effect = [plan['desktop'], dict(plan['desktop'], assignment_warning='归属已变化')]
        status, output, log = self.run_cli('--bundle', self.bundle, '--yes', gui_plan=plan)
        self.assertEqual(status, 1, log)
        self.assertIn('本机桌面登记自预检后已变化', output['ssh_desktop_preflight_error']['message'])
        self.assertIn('本次未上传 ZIP', log)
        self.assertEqual(log.count('测试会话 1'), 1)
        self.assertEqual(log.count('普通会话 1 条，完整 1 条'), 1)
        report = output['ssh_migrate_result']
        self.assertEqual(report['status'], 'failed')
        self.assertTrue(Path(report['run_path']).with_name(flow53.BUNDLE_NAME).is_file())
        self.assertEqual([call[2] for call in self.calls], [None, None])
        self.bind.assert_not_called()

    def test_active_remote_process_never_uploads(self):
        self.processes = [{'pid': 720, 'type': 'Codex CLI'}]
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--yes', gui=False)
        self.assertEqual(status, 1, log)
        self.assertIn('PID 720', log)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.calls[0][2])
        self.assertFalse((self.home / flow53.RUN_DIRECTORY).exists())

    def test_failed_upload_can_resume_from_original_copy(self):
        self.mode = 'transport-error'
        status, _, log = self.run_cli('--bundle', self.bundle, '--yes', gui=False)
        self.assertEqual(status, 1, log)
        record, = (self.home / flow53.RUN_DIRECTORY).glob('*/run.json')
        self.assertTrue(record.with_name(flow53.BUNDLE_NAME).is_file())
        self.bundle.unlink()
        self.mode = 'success'
        status, outcome, log = self.run_cli('--resume', record, '--dry-run')
        self.assertEqual(status, 0, log)
        status, outcome, log = self.run_cli('--resume', record, '--yes', gui_plan=outcome['ssh_migrate_plan'])
        self.assertEqual(status, 0, log)
        self.assertEqual(outcome['ssh_migrate_result']['status'], 'complete')
        self.bind.assert_called_once()

    def test_failed_desktop_binding_reports_verified_sessions_and_can_resume(self):
        make_bundle(self.bundle, source_ids=THREAD_IDS[:2])
        self.mode = 'cwd-fallback'
        self.bind.side_effect = gm.MigrationError('本机索引暂时无法写入')
        status, preview, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(status, 0, log)
        plan = preview['ssh_migrate_plan']
        status, outcome, log = self.run_cli('--bundle', self.bundle, '--yes', gui_plan=plan)
        self.assertEqual(status, 1, log)
        report = outcome['ssh_migrate_result']
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['counts'], {'source': 2, 'ready': 0, 'partial': 0, 'missing': 2,
                                            'internal': 0, 'verified': 2, 'bound': 0})
        self.assertEqual([entry['source_thread_id'] for entry in report['missing']], THREAD_IDS[:2])
        for entry in report['missing']:
            self.assertEqual(entry['status'], 'desktop-unbound')
            self.assertEqual(entry['target_thread_id'], plan['remote']['copies'][entry['source_thread_id']]['id'])
            self.assertIn('本机索引暂时无法写入', entry['reason'])
        self.assertIn('改用远端项目根目录', report['missing'][1]['reason'])
        self.assertIsNone(report['undo_record'])
        record = Path(report['run_path'])
        self.assertEqual(json.loads(record.read_text(encoding='utf-8'))['result'], report)
        self.assertTrue(record.with_name(flow53.BUNDLE_NAME).is_file())

        self.bind.side_effect = self.desktop_bind
        self.mode = 'success'
        status, preview, log = self.run_cli('--resume', record, '--dry-run')
        self.assertEqual(status, 0, log)
        status, outcome, log = self.run_cli('--resume', record, '--yes', gui_plan=preview['ssh_migrate_plan'])
        self.assertEqual(status, 0, log)
        self.assertEqual(outcome['ssh_migrate_result']['status'], 'complete')
        self.assertEqual(outcome['ssh_migrate_result']['counts']['bound'], 2)
        self.assertFalse(record.with_name(flow53.BUNDLE_NAME).exists())

    def test_wrong_receipt_cannot_change_desktop(self):
        self.mode = 'incorrect-receipt'
        status, _, log = self.run_cli('--bundle', self.bundle, '--yes', gui=False)
        self.assertEqual(status, 1, log)
        self.assertIn('消息数量', log)
        self.bind.assert_not_called()

    def test_zip_with_app_configuration_only_uploads_sanitized_copy(self):
        with zipfile.ZipFile(self.bundle, 'a') as archive:
            archive.writestr('review-only/config.toml', 'secret config fixture')
        original_digest = gm.file_digest(self.bundle)
        status, output, log = self.run_cli('--bundle', self.bundle, '--dry-run')
        self.assertEqual(status, 0, log)
        self.assertTrue(output['ssh_migrate_plan']['origin']['configuration_excluded'])
        status, _, log = self.run_cli('--bundle', self.bundle, '--yes', gui_plan=output['ssh_migrate_plan'])
        self.assertEqual(status, 0, log)
        self.assertNotIn('secret config fixture', log)
        self.assertEqual(gm.file_digest(self.bundle), original_digest)


class TargetTests(unittest.TestCase):
    def test_literal_openssh_hosts_only_and_no_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'ssh-config'
            config.write_text('Host gpu GPU-backup * -flag bad@host\n'
                              'Match exec "echo unsafe"\n'
                              'Host=lab # comment\n'
                              'Include unrelated.conf\n', encoding='utf-8')
            self.assertEqual(flow53.discover_targets(root, config)['hosts'], ['GPU-backup', 'gpu', 'lab'])


class ConnectionCommandTests(unittest.TestCase):
    def test_ssh_test_does_not_read_application_storage_or_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / '缺失 Codex 数据'
            args = gm.parser().parse_args(['--codex-home', str(home), 'ssh-test', '--ssh-host', HOST])
            args.gui_result = {}
            log = io.StringIO()
            with (patch.object(transport53, 'check_connection', return_value=CONNECTION) as check,
                  patch.object(gm, 'check_storage_layout') as storage,
                  patch.object(gm, 'local_process_check') as processes,
                  patch.object(flow53, 'discover_targets') as targets, redirect_stdout(log)):
                self.assertEqual(gm.execute(args), 0)
            check.assert_called_once_with(HOST)
            storage.assert_not_called()
            processes.assert_not_called()
            targets.assert_not_called()
            self.assertFalse(home.exists())
        self.assertEqual(args.gui_result['ssh_connection'], {'ssh_host': HOST, **CONNECTION})
        for info in CONNECTION.values():
            self.assertIn(info, log.getvalue())

    def test_menu_27_runs_standalone_ssh_test(self):
        log = io.StringIO()
        with (patch.object(sys, 'argv', ['gpt_migrate.py']),
              patch('builtins.input', side_effect=['27', ' gpu ', '', '0']),
              patch.object(gm.os, 'umask'),
              patch.object(transport53, 'check_connection', return_value=CONNECTION) as check,
              redirect_stdout(log)):
            self.assertEqual(gm.main(), 0)
        check.assert_called_once_with(HOST)
        self.assertIn('27. 测试 SSH 连接', log.getvalue())


class StagingLogTests(unittest.TestCase):
    def test_missing_rollout_log_distinguishes_ssh_staging_from_normal_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home, _, user, _ = create_source(base)
            next((home / 'sessions').rglob(f'*-{user}.jsonl')).unlink()
            for staging, headline, missing in (
                    (True, '本机临时打包完成，尚未上传', '将核对桌面分页历史'),
                    (False, '导出完成', '只保留现有聊天数据与 Markdown 备份')):
                output = base / f'export-{staging}.zip'
                args = gm.parser().parse_args(['--codex-home', str(home), 'export', '--project', 'p1',
                                               '--output', str(output), '--yes'])
                if staging:
                    args.ssh_staging = True
                log = io.StringIO()
                with patch.object(gm, 'local_process_check'), redirect_stdout(log):
                    self.assertEqual(gm.execute(args), 0)
                self.assertTrue(output.is_file())
                self.assertIn(headline, log.getvalue())
                self.assertIn(missing, log.getvalue())


if __name__ == '__main__':
    unittest.main()
