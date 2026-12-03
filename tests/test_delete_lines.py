"""Exercise delete_lines through MCP calls and inspect the filesystem and receipts."""
import errno
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness import command_server as cs
from harness import git, stops
from harness.util import HarnessError, ProcessTimeout, read_json, write_json
from test_delete_path import BrokerFixture, ECHO, call, commit_all, receipt_of, sha
from test_harness import ROOT, RepoCase
from test_runtime_changes import ScriptedBackend, finding, set_review

TARGET = 'legacy/old.txt'


def arguments(data=b'old\n', start=1, end=1, path=TARGET):
    return {'path': path, 'start_line': start, 'end_line': end, 'sha256': sha(data)}


class DeleteLinesTests(BrokerFixture):
    def setUp(self):
        super().setUp()
        self.target = self.repo / TARGET

    def invoke(self, broker, args, outcome='deleted', refusal=None):
        failed, result = call(broker, 'delete_lines', args)
        self.assertEqual(failed, outcome != 'deleted', result)
        self.assertEqual((result['outcome'], result['refusal']), (outcome, refusal), result)
        self.assertEqual(receipt_of(self.job, result), result)
        self.assertTrue(result['evidence_complete'] and result['exit_confirmed'])
        self.assertEqual(result['command_id'], 'delete_lines')
        self.assertEqual(result['operation'], 'delete_lines')
        return result

    def assert_unchanged(self, path, content, inode):
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(path.stat().st_ino, inode)

    def test_lines_keep_remaining_bytes_and_modes_and_record_exact_range(self):
        bom = b'\xef\xbb\xbf'
        cases = [
            (b'a\nb\nc\n', 2, 2, b'b\n', b'a\nc\n'),
            (b'a\r\nb\r\nc\r\n', 2, 2, b'b\r\n', b'a\r\nc\r\n'),
            (b'a\r\nb\nc\r\n', 2, 2, b'b\n', b'a\r\nc\r\n'),
            (b'a\nb\nc', 2, 2, b'b\n', b'a\nc'),
            (b'a\nb', 2, 2, b'b', b'a\n'),
            (b'a\nb\n', 1, 2, b'a\nb\n', b''),
            (bom + b'a\n b\n', 1, 1, b'a\n', bom + b' b\n'),
            (bom + b'a', 1, 1, b'a', bom),
            (b'a\r\n\nb\r\n', 2, 2, b'\n', b'a\r\nb\r\n'),
            ('a\u2028b\nlast\n'.encode(), 1, 1, 'a\u2028b\n'.encode(), b'last\n'),
        ]
        broker = self.broker()
        self.target.chmod(0o755)
        for raw, start, end, removed, expected in cases:
            with self.subTest(raw=raw, start=start, end=end):
                self.target.write_bytes(raw)
                inode = self.target.stat().st_ino
                link = self.base / 'old-inode'
                os.link(self.target, link)
                try:
                    result = self.invoke(broker, arguments(raw, start, end))
                    self.assertTrue(result['deleted'])
                    self.assertEqual(result['head_mode'], '100644')
                    self.assertEqual(result['file_mode'], '0755')
                    self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o755)
                    self.assertEqual(self.target.read_bytes(), expected)
                    self.assertNotEqual(self.target.stat().st_ino, inode)
                    self.assert_unchanged(link, raw, inode)
                finally:
                    link.unlink()
                for prefix, data in (('', raw), ('removed_', removed), ('result_', expected)):
                    self.assertEqual((result[prefix + 'sha256'], result[prefix + 'bytes']), (sha(data), len(data)))
                intent = Path(result['intent_path'])
                self.assertEqual(intent.name, 'delete-lines-intent.json')
                self.assertEqual(sha(intent.read_bytes()), result['intent_sha256'])
                self.assertFalse((intent.parent / cs.DELETE_LINES_RESULT).exists())
                for key, value in read_json(intent).items():
                    if key != 'time':
                        self.assertEqual(value, result[key], key)

    def test_repeated_ranges_use_previous_result_and_diff_shows_only_deletions(self):
        raw = ('first\nremove two\nthree\n' + 'λ' * 201 + '\nfive\nremove six\nseven\n').encode()
        self.target.write_bytes(raw)
        commit_all(self.repo)
        broker = self.broker()
        digest = sha(raw)
        for line, excerpt in ((6, 'remove six'), (4, 'λ' * 200), (2, 'remove two')):
            args = {**arguments(start=line, end=line), 'sha256': digest}
            result = self.invoke(broker, args)
            self.assertEqual((result['removed_first_line'], result['removed_last_line']), (excerpt, excerpt))
            digest = result['result_sha256']
        self.assertEqual(self.target.read_bytes(), b'first\nthree\nfive\nseven\n')
        lines = git.git(self.repo, 'diff', '--', TARGET).splitlines()
        self.assertEqual([line for line in lines[4:] if line.startswith(('+', '-'))],
                         ['-remove two', '-' + 'λ' * 201, '-remove six'])

    def test_refusals_preserve_file_and_only_publish_journal_and_receipt(self):
        broker = self.broker()
        cases = [
            (b'changed\n', arguments(), 'stale_sha256'),
            (b'a\n', arguments(b'a\n', 1, 2), 'out_of_range'),
            (b'', arguments(b''), 'out_of_range'),
            (b'\xef\xbb\xbf', arguments(b'\xef\xbb\xbf'), 'out_of_range'),
            (b'a\0\n', arguments(b'a\0\n'), 'not_text'),
            (b'\xff', arguments(b'\xff'), 'not_text'),
            (b'a\rb', arguments(b'a\rb'), 'not_text'),
        ]
        large = b'x' * (cs.MAX_TEXT_BYTES + 1)
        cases.append((large, arguments(large), 'too_large'))
        for raw, args, reason in cases:
            with self.subTest(reason=reason, size=len(raw)):
                self.target.write_bytes(raw)
                inode = self.target.stat().st_ino
                result = self.invoke(broker, args, 'refused', reason)
                self.assertFalse(result['deleted'])
                self.assertIsNone(result['intent_path'])
                self.assert_unchanged(self.target, raw, inode)
                record = self.job / 'commands' / result['call_id'].rsplit(':', 1)[1]
                self.assertEqual({p.name for p in record.iterdir()}, {'process.json', 'receipt.json'})
                if reason == 'stale_sha256':
                    self.assertEqual([result[k] for k in ('sha256', 'bytes', 'line_count')], [None] * 3)

    def test_scope_path_links_nonfiles_and_head_types(self):
        git.git(self.repo, 'update-index', '--add', '--cacheinfo', '160000', git.head(self.repo), 'legacy/module')
        git.git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@localhost',
                '-c', 'commit.gpgsign=false', 'commit', '-qm', 'submodule')
        broker = self.broker()
        cases = {
            'keep/other.txt': 'outside_scope', '.HARNESS/x': 'path', '.Git/config': 'path',
            '.CODex/config': 'path', '.Claude/notes.md': 'path', 'legacy/.GIT/config': 'path',
            'legacy/../legacy/old.txt': 'path', './legacy/old.txt': 'path', 'legacy//old.txt': 'path',
            '/legacy/old.txt': 'path', '': 'path', 'legacy/old.txt\0': 'path',
            'legacy/link': 'not_regular_file', 'legacy/module': 'not_regular_file',
            'legacy/missing.txt': 'not_candidate_file', 'legacy/nested': 'not_candidate_file',
        }
        for path, reason in cases.items():
            with self.subTest(path=path):
                result = self.invoke(broker, arguments(path=path), 'refused', reason)
                self.assertFalse(result['deleted'])
                self.assertIsNone(result['intent_path'])

        inode = self.target.stat().st_ino
        self.target.rename(self.target.with_suffix('.saved'))
        self.target.symlink_to(self.outside / TARGET)
        link_inode = self.target.lstat().st_ino
        result = self.invoke(broker, arguments(), 'refused', 'not_regular_file')
        self.assertFalse(result['deleted'])
        self.assertEqual(self.target.lstat().st_ino, link_inode)
        self.assert_unchanged(self.target.with_suffix('.saved'), b'old\n', inode)
        parent = self.repo / 'legacy' / 'nested'
        parent.rename(parent.with_suffix('.saved'))
        parent.symlink_to(self.outside / 'legacy/nested', target_is_directory=True)
        self.invoke(broker, arguments(path='legacy/nested/deep.txt'), 'refused', 'changed')
        self.assert_outside_intact()

    def test_candidate_additions_and_tracked_files_matching_ignore_rules(self):
        path = 'legacy/[literal].txt'
        target = self.repo / path
        broker = self.broker()
        target.write_bytes(b'keep\nremove\n')
        result = self.invoke(broker, arguments(target.read_bytes(), 2, 2, path))
        self.assertIsNone(result['head_mode'])
        self.assertEqual(target.read_bytes(), b'keep\n')
        (self.repo / '.gitignore').write_text('legacy/*.txt\n')
        inode = target.stat().st_ino
        self.invoke(broker, arguments(b'keep\n', path=path), 'refused', 'not_candidate_file')
        self.assert_unchanged(target, b'keep\n', inode)
        result = self.invoke(broker, arguments())
        self.assertEqual(result['head_mode'], '100644')

    def test_shape_and_availability_do_not_publish(self):
        args = arguments()
        unscoped = self.broker(scoped=False)
        listed = cs.handle({'method': 'tools/list'}, unscoped)['tools']
        self.assertEqual([tool['name'] for tool in listed], ['list_commands', 'run_command'])
        self.assertTrue(call(unscoped, 'delete_lines', args)[0])
        self.assertEqual(list((self.job / 'commands').iterdir()), [])
        scoped = self.broker()
        invalid = [None, [], {}, {k: v for k, v in args.items() if k != 'sha256'},
                   {**args, 'extra': 0}, {**args, 'start_line': 0}, {**args, 'start_line': 2},
                   {**args, 'sha256': args['sha256'].upper()}, {**args, 'sha256': '0' * 63},
                   {**args, 'path': 'a' * 4097}, {**args, 'path': 1}]
        for name in ('start_line', 'end_line'):
            invalid.extend({**args, name: value} for value in (True, 1.0, '1'))
        for value in invalid:
            with self.subTest(arguments=repr(value)[:150]):
                failed, result = call(scoped, 'delete_lines', value)
                self.assertTrue(failed)
                self.assertEqual((result['status'], result['started']), ('blocked', False))
        self.assertEqual(list((self.job / 'commands').iterdir()), [])

    def test_unconfirmed_prior_command_blocks_before_publishing_line_deletion(self):
        broker = self.broker()
        commands = self.job / 'commands'
        folder = commands / ('a' * 32)
        folder.mkdir()
        write_json(folder / 'process.json', {
            'id': self.job.name + ':command:' + folder.name,
            'command_id': cs.command_id(ECHO),
            'pgid': None, 'process_state': 'starting', 'exit_confirmed': False,
        })
        inode = self.target.stat().st_ino
        failed, result = call(broker, 'delete_lines', arguments())
        self.assertTrue(failed)
        self.assertEqual((result['status'], result['started']), ('blocked', False))
        self.assertEqual(list(commands.iterdir()), [folder])
        self.assert_unchanged(self.target, b'old\n', inode)

    def test_interruption_before_journal_publication_leaves_only_staged_records(self):
        broker = self.broker()
        inode = self.target.stat().st_ino
        with patch.object(cs, '_rename', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            call(broker, 'delete_lines', arguments())
        self.assertEqual(list((self.job / 'commands').iterdir()), [])
        self.assert_unchanged(self.target, b'old\n', inode)
        self.invoke(broker, arguments())

    def test_prior_line_deletion_evidence_admits_or_blocks_all_three_mutating_tools(self):
        for damage in (None, 'receipt', 'intent'):
            with self.subTest(damage=damage):
                self.target.write_bytes(b'old\nkeep\n')
                (self.repo / 'legacy/tool.sh').write_bytes(b'check\n')
                broker = self.broker()
                first = self.invoke(broker, arguments(b'old\nkeep\n'))
                intent = Path(first['intent_path'])
                if damage == 'receipt':
                    write_json(intent.parent / 'receipt.json', {**first, 'evidence_complete': False})
                elif damage == 'intent':
                    intent.write_text('{}')
                commands = self.job / 'commands'
                previous = set(commands.iterdir())
                for name, args in [('run_command', {'command_id': cs.command_id(ECHO)}),
                                   ('delete_path', {'path': 'legacy/tool.sh'}),
                                   ('delete_lines', arguments(b'keep\n'))]:
                    blocked, result = call(broker, name, args)
                    self.assertEqual(blocked, damage is not None, result)
                    if damage is not None:
                        self.assertEqual((result['status'], result['started']), ('blocked', False))
                        self.assertEqual(set(commands.iterdir()), previous)
                if damage is None:
                    self.assertEqual(len(set(commands.iterdir()) - previous), 3)

    def test_intent_directory_sync_precedes_final_check_and_rename(self):
        for fail_sync in (False, True):
            with self.subTest(fail_sync=fail_sync):
                self.target.write_bytes(b'old\n')
                inode = self.target.stat().st_ino
                broker = self.broker()
                steps = []
                intent = None
                fsync = os.fsync

                def publish(path, value):
                    nonlocal intent
                    write_json(path, value)
                    if path.name == 'delete-lines-intent.json':
                        intent = path
                        steps.append('intent')

                def sync(fd):
                    if intent is not None and os.path.samestat(os.fstat(fd), intent.parent.stat()):
                        self.assertEqual(read_json(intent)['sha256'], sha(b'old\n'))
                        self.assertTrue((intent.parent / cs.DELETE_LINES_RESULT).is_file())
                        self.assert_unchanged(self.target, b'old\n', inode)
                        steps.append('sync')
                        if fail_sync:
                            raise OSError(errno.EIO, 'fixture directory sync failure')
                    fsync(fd)

                def check(original, *args, **kwargs):
                    if kwargs.get('check_version'):
                        steps.append('final check')
                    return original(*args, **kwargs)

                def rename(original, *args):
                    steps.append('rename')
                    return original(*args)

                with (patch.object(cs, 'write_json', side_effect=publish),
                      patch.object(cs.os, 'fsync', side_effect=sync),
                      self.interpose('_chain_change', check), self.interpose('_renameat', rename)):
                    result = self.invoke(broker, arguments(), 'failed' if fail_sync else 'deleted')
                self.assertEqual(Path(result['intent_path']), intent)
                self.assertFalse((intent.parent / cs.DELETE_LINES_RESULT).exists())
                self.assertEqual(result['deleted'], not fail_sync)
                if fail_sync:
                    self.assertEqual(steps, ['intent', 'sync'])
                    self.assert_unchanged(self.target, b'old\n', inode)
                    self.invoke(broker, arguments())
                else:
                    self.assertEqual(steps, ['intent', 'sync', 'final check', 'rename'])
                self.assertEqual(self.target.read_bytes(), b'')

    def test_last_check_after_intent_refuses_a_write_or_replacement(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                self.target.write_bytes(b'old\n')
                inode = self.target.stat().st_ino
                broker = self.broker()

                def change_after_intent(path, data):
                    write_json(path, data)
                    if path.name == 'delete-lines-intent.json':
                        if replace:
                            self.target.rename(self.target.with_suffix('.saved'))
                        self.target.write_bytes(b'new\n')
                        # A restored mtime still leaves a changed ctime, or a replaced inode.
                        os.utime(self.target, ns=(100, 100))

                with patch.object(cs, 'write_json', side_effect=change_after_intent):
                    result = self.invoke(broker, arguments(), 'refused', 'changed')
                self.assertFalse(result['deleted'])
                intent = Path(result['intent_path'])
                self.assertEqual(read_json(intent)['sha256'], sha(b'old\n'))
                self.assertFalse((intent.parent / cs.DELETE_LINES_RESULT).exists())
                self.assertEqual(self.target.read_bytes(), b'new\n')
                self.assertEqual(self.target.stat().st_ino != inode, replace)

    def test_concurrent_rename_is_reported_after_replacement(self):
        broker = self.broker()
        saved = self.target.with_suffix('.saved')

        def move_then_rename(original, *args):
            self.target.rename(saved)
            self.target.write_bytes(b'new\n')
            original(*args)

        with self.interpose('_renameat', move_then_rename):
            result = self.invoke(broker, arguments(), 'concurrent_change')
        self.assertTrue(result['deleted'])
        self.assertTrue(result['concurrent_change'])
        self.assertEqual(saved.read_bytes(), b'old\n')
        self.assertEqual(self.target.read_bytes(), b'')

    def test_interruption_and_rename_failure_keep_an_auditable_version(self):
        raw = b'a\nb\nc\n'
        expected = b'a\nc\n'
        for committed in (False, True):
            for error in (KeyboardInterrupt, OSError(errno.EIO, 'fixture')):
                with self.subTest(committed=committed, error=error):
                    self.target.write_bytes(raw)
                    inode = self.target.stat().st_ino
                    broker = self.broker()

                    def fail(original, *args):
                        if committed:
                            original(*args)
                        raise error

                    with self.interpose('_renameat', fail):
                        result = self.invoke(broker, arguments(raw, 2, 2), 'failed')
                    self.assertEqual(result['deleted'], committed)
                    intent = Path(result['intent_path'])
                    self.assertFalse((intent.parent / cs.DELETE_LINES_RESULT).exists())
                    retained = expected if committed else raw
                    self.assertEqual(self.target.read_bytes(), retained)
                    self.assertEqual(self.target.stat().st_ino != inode, committed)
                    self.assertEqual(sha(retained), read_json(intent)['result_sha256' if committed else 'sha256'])
                    self.invoke(broker, arguments(retained))

    def test_cross_device_error_keeps_inode_and_bytes(self):
        inode = self.target.stat().st_ino
        broker = self.broker()
        with patch.object(cs, '_renameat', side_effect=OSError(errno.EXDEV, os.strerror(errno.EXDEV))):
            result = self.invoke(broker, arguments(), 'failed')
        self.assertFalse(result['deleted'])
        self.assert_unchanged(self.target, b'old\n', inode)
        self.assertFalse((Path(result['intent_path']).parent / cs.DELETE_LINES_RESULT).exists())

    @unittest.skipUnless(sys.platform == 'linux' and Path('/dev/shm').is_dir(), 'requires Linux /dev/shm')
    def test_real_cross_device_rename(self):
        with tempfile.TemporaryDirectory(dir='/dev/shm') as private:
            private = Path(private)
            if self.repo.stat().st_dev == private.stat().st_dev:
                self.skipTest('fixture repository and /dev/shm share a filesystem')
            self.run_dir = private
            inode = self.target.stat().st_ino
            result = self.invoke(self.broker(), arguments(), 'failed')
            self.assertIn(os.strerror(errno.EXDEV), result['error'])
            self.assertFalse(result['deleted'])
            self.assert_unchanged(self.target, b'old\n', inode)
            self.assertFalse((Path(result['intent_path']).parent / cs.DELETE_LINES_RESULT).exists())

    def test_sigint_is_delivered_after_receipt(self):
        broker = self.broker()

        def interrupt(original, *args):
            os.kill(os.getpid(), signal.SIGINT)
            original(*args)

        with self.interpose('_renameat', interrupt), self.assertRaises(KeyboardInterrupt):
            call(broker, 'delete_lines', arguments())
        receipt, = (self.job / 'commands').glob('*/receipt.json')
        self.assertEqual(read_json(receipt)['outcome'], 'deleted')
        self.assertEqual(self.target.read_bytes(), b'')

    def test_process_exit_leaves_complete_old_or_new_file_and_no_worktree_temporary(self):
        raw, expected = b'first\nsecond\nthird\n', b'first\nthird\n'
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.target.write_bytes(raw)
                broker = self.broker()
                script = """
import os
import sys
from harness import command_server as cs
broker = cs.Broker(sys.argv[1], sys.argv[2])
rename = cs._renameat
def exit_at_rename(*args):
    if sys.argv[3] == 'True':
        rename(*args)
    os._exit(9)
cs._renameat = exit_at_rename
cs.handle({'method': 'tools/call', 'params': {'name': 'delete_lines', 'arguments':
    {'path': 'legacy/old.txt', 'start_line': 2, 'end_line': 2, 'sha256': sys.argv[4]}}}, broker)
"""
                completed = subprocess.run([sys.executable, '-c', script, str(broker.path), broker.digest,
                                            str(committed), sha(raw)], capture_output=True, timeout=15)
                self.assertEqual(completed.returncode, 9, completed.stderr)
                self.assertEqual(self.target.read_bytes(), expected if committed else raw)
                self.assertEqual(git.git(self.repo, 'status', '--porcelain', '--untracked-files=all').splitlines(),
                                 [' M ' + TARGET])
                record, = (self.job / 'commands').iterdir()
                self.assertEqual((record / cs.DELETE_LINES_RESULT).exists(), not committed)
                self.assertFalse((record / 'receipt.json').exists())
                processes = cs.ensure_command_processes_exited(self.job, state=self.run_dir)
                self.assertEqual(len(processes), 1)
                failed, blocked = call(broker, 'delete_lines', arguments(expected if committed else raw))
                self.assertTrue(failed)
                self.assertEqual(blocked['status'], 'blocked')
                self.assertEqual(list((self.job / 'commands').iterdir()), [record])
                self.invoke(self.broker(), arguments(expected if committed else raw))


class DeleteLinesLifecycleTests(RepoCase):
    RAW = b'first\nobsolete\nlast\n'
    KEPT = b'first\nlast\n'

    def plan(self):
        (self.repo / TARGET).parent.mkdir()
        (self.repo / TARGET).write_bytes(self.RAW)
        commit_all(self.repo, 'Seed legacy notes')
        plan = read_json(ROOT / 'examples' / 'plan.json')
        plan['tasks'][0]['allowed_paths'] += ['legacy/**', 'notes/**']
        return plan

    def broker(self, engine, kwargs):
        manifest = cs.create_manifest(self.config, kwargs['cwd'], kwargs['job'], engine.directory / 'state.json')
        return cs.Broker(manifest['artifact'], manifest['artifact_digest'])

    def test_rework_deletes_lines_from_tracked_and_candidate_files(self):
        added = 'notes/new.md'
        worker_count = 0

        def change(backend, kwargs, packet, result):
            nonlocal worker_count
            if kwargs['role'] != 'worker':
                self.assertNotIn('command_execution', packet.get('tool_constraints', {}))
                if kwargs['kind'] == 'review' and worker_count == 1:
                    set_review(result, [finding(location=TARGET + ':2',
                                               message='Remove obsolete lines from both files',
                                               basis={'kind': 'candidate', 'ref': TARGET, 'quote': ''})])
                return
            worker_count += 1
            route = packet['tool_constraints']['command_execution']['delete_lines_tool']
            self.assertEqual(route, 'mcp__harness_commands__delete_lines')
            if worker_count == 1:
                (kwargs['cwd'] / added).parent.mkdir()
                (kwargs['cwd'] / added).write_bytes(self.RAW)
                (kwargs['cwd'] / TARGET).write_bytes(self.RAW.replace(b'obsolete', b'obsolete tracked'))
                return
            broker = self.broker(engine, kwargs)
            tool = route.removeprefix('mcp__harness_commands__')
            self.assertIn(tool, [row['name'] for row in cs.handle({'method': 'tools/list'}, broker)['tools']])
            for path in (TARGET, added):
                raw = (kwargs['cwd'] / path).read_bytes()
                failed, receipt = call(broker, tool, arguments(raw, 2, 2, path))
                self.assertFalse(failed, receipt)
                self.assertTrue(receipt['evidence_complete'])

        backend = ScriptedBackend(change)
        engine = self.engine(backend)
        result = engine.start('Implement greet and remove obsolete lines from legacy notes and new notes', self.plan())
        self.assertEqual((result['status'], worker_count), ('completed', 2))
        reviews = [row['packet'] for row in backend.calls if row['kind'] == 'review']
        self.assertEqual(len(reviews), 2)
        diff = Path(reviews[-1]['diff_artifact']).read_text()
        self.assertIn('\n-obsolete\n', diff)
        self.assertIn(f'diff --git a/{added} b/{added}', diff)
        self.assertNotIn('\n+obsolete', diff)
        commit = result['accepted']['greet']['commit']
        for path in (TARGET, added):
            self.assertEqual(git.git_bytes(self.repo, 'show', f'{commit}:{path}'), self.KEPT)

    def test_live_task_scope_change_blocks_call_without_a_record(self):
        def change(backend, kwargs, packet, result):
            if kwargs['role'] != 'worker':
                return
            broker = self.broker(engine, kwargs)
            state_path = engine.directory / 'state.json'
            raw = state_path.read_bytes()
            ledger = json.loads(raw)
            ledger['tasks'][0]['allowed_paths'] = ['hello.py']
            write_json(state_path, ledger)
            try:
                failed, payload = call(broker, 'delete_lines', arguments(self.RAW, 2, 2))
                self.assertTrue(failed)
                self.assertEqual(payload['status'], 'blocked')
            finally:
                state_path.write_bytes(raw)
            self.assertEqual(cs.command_processes(kwargs['job'], state=self.repo / '.harness'), [])
            self.assertEqual((kwargs['cwd'] / TARGET).read_bytes(), self.RAW)

        engine = self.engine(ScriptedBackend(change))
        self.assertEqual(engine.start('Implement greet', self.plan())['status'], 'completed')

    def interrupted_then_resumed(self, after_rename):
        records = []

        def crash(backend, kwargs, packet):
            if kwargs['role'] != 'worker' or records:
                return
            broker = self.broker(engine, kwargs)
            rename = cs._renameat

            def interrupt(*args):
                if after_rename:
                    rename(*args)
                raise KeyboardInterrupt('injected at rename')

            with patch.object(cs, '_renameat', side_effect=interrupt):
                failed, receipt = call(broker, 'delete_lines', arguments(self.RAW, 2, 2))
            self.assertTrue(failed)
            self.assertEqual((receipt['outcome'], receipt['deleted']), ('failed', after_rename))
            records.append(kwargs['job'])
            raise ProcessTimeout(1, kwargs['job'] / 'cli')

        backend = ScriptedBackend()
        backend.before_result = crash
        engine = self.engine(backend)
        with self.assertRaises(ProcessTimeout):
            engine.start('Implement greet and preserve the candidate after interruption', self.plan())
        result = self.engine(backend).resume(engine.run['id'])
        self.assertEqual(result['status'], 'completed')
        jobs = [engine.directory / 'dispatches' / row['id'] for row in result['dispatches'] if row['role'] == 'worker']
        self.assertEqual(len(jobs), 2)
        self.assertEqual(jobs[:1], records)
        self.assertEqual([len(cs.command_processes(job, state=self.repo / '.harness')) for job in jobs], [1, 0])
        commit = result['accepted']['greet']['commit']
        expected = self.KEPT if after_rename else self.RAW
        self.assertEqual(git.git_bytes(self.repo, 'show', f'{commit}:{TARGET}'), expected)

    def test_resume_after_interruption_before_rename(self):
        self.interrupted_then_resumed(after_rename=False)

    def test_resume_after_interruption_after_rename(self):
        self.interrupted_then_resumed(after_rename=True)

    def test_tampering_with_sealed_intent_stops_handoff(self):
        intents = []

        def change(backend, kwargs, packet, result):
            if kwargs['role'] == 'worker':
                failed, receipt = call(self.broker(engine, kwargs), 'delete_lines', arguments(self.RAW, 2, 2))
                self.assertFalse(failed, receipt)
                intents.append(Path(receipt['intent_path']))

        engine = self.engine(ScriptedBackend(change))
        service = engine.services.worker_receipts
        seal = service.seal

        def tamper(entry, result):
            seal(entry, result)
            intent, = intents
            write_json(intent, {**read_json(intent), 'start_line': 1})

        with patch.object(service, 'seal', side_effect=tamper), self.assertRaises(HarnessError) as caught:
            engine.start('Implement greet and remove the obsolete line', self.plan())
        stop = stops.of(caught.exception)
        self.assertEqual((stop['kind'], stop['reason']), ('evidence', 'runtime_integrity'))
        ledger = read_json(engine.directory / 'state.json')
        self.assertEqual(ledger['accepted'], {})
