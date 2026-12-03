"""Opt-in real Claude integration probe for closed commands and file evidence tools."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from . import git
from .adapters import CLIBackend
from .command_server import DELETE_COMMAND_ID, DELETE_LINES_COMMAND_ID, ensure_command_processes_exited
from .commands import command_id
from .config import Config
from .util import HarnessError, display_text, dump, one_line, read_json, run_process, write_json
from .versions import RUN_SCHEMA_VERSION


def prepare_fixture(directory):
    directory.mkdir(parents=True, mode=0o700)
    repo, worktree = directory / 'repo', directory / 'worktree'
    repo.mkdir()
    script = ('import json, os, sys\nfrom pathlib import Path\n'
              'Path("argv-marker.json").write_text(json.dumps([os.fsencode(x).hex() for x in sys.argv[1:]]))\n'
              'print("fixture stdout")\nprint("fixture stderr", file=sys.stderr)\n')
    (repo / 'argv_fixture.py').write_text(script, encoding='utf-8')
    known = 'known hash fixture\n'
    (repo / 'known.txt').write_text(known, encoding='utf-8')
    deletable = 'tracked file removed by delete_path\n'
    (repo / 'deletable.txt').write_text(deletable, encoding='utf-8')
    lines, kept_lines = 'first\nsecond\nthird\n', 'first\nthird\n'
    (repo / 'lines.txt').write_text(lines, encoding='utf-8')
    # Git keeps no empty directory: a tracked file makes sub/ exist in the worktree.
    (repo / 'sub').mkdir()
    (repo / 'sub' / 'marker.txt').write_text('subdirectory command fixture\n', encoding='utf-8')
    git.git(repo, 'init', '--template=', '-q', '-b', 'main', effect=git.CHECKOUT, isolated_config=True)
    git.git(repo, 'add', '.', effect=git.INDEX, isolated_config=True)
    git.git(repo, 'commit', '-qm', 'Tool fixture', effect=git.INDEX_REFS, isolated_config=True)
    binding = git.add_worktree(repo, worktree, 'HEAD', isolated_config=True)
    values = ['with spaces', "single'quote", 'double"quote', '*', ';', 'literal\nnewline', '$(printf unintended)']
    commands = [{'cwd': '.', 'argv': [sys.executable, 'argv_fixture.py', *values]},
                {'cwd': '.', 'argv': ['/bin/sh', '-c', "printf '%s\\n' 'pipeline fixture' | /usr/bin/tr a-z A-Z"]},
                {'cwd': 'sub', 'argv': [sys.executable, '-c', 'import os; print(os.path.basename(os.getcwd()))']},
                {'cwd': 'absent', 'argv': [sys.executable, '-c', 'pass']}]
    valid, invalid = '{"ok": [1, true]}\n', '{"duplicate":1,"duplicate":2}\n'
    (worktree / 'untracked-valid.json').write_text(valid, encoding='utf-8')
    (worktree / 'untracked-invalid.json').write_text(invalid, encoding='utf-8')
    left, right = directory / 'external-left.txt', directory / 'external-right.txt'
    left.write_text('before\n', encoding='utf-8')
    right.write_text('after\n', encoding='utf-8')
    cases = []
    def case(name, tool, args, expected=None, error=False):
        cases.append(dict(name=name, tool=tool, input=args, expected=expected or {}, error=error))
    case('list', 'mcp__harness_commands__list_commands', {})
    case('exact_argv', 'mcp__harness_commands__run_command', {'command_id': command_id(commands[0])},
         {'exit_code': 0, 'stdout': 'fixture stdout\n', 'stderr': 'fixture stderr\n'})
    case('explicit_pipeline', 'mcp__harness_commands__run_command', {'command_id': command_id(commands[1])},
         {'exit_code': 0, 'stdout': 'PIPELINE FIXTURE\n', 'stderr': ''})
    case('subdirectory_command', 'mcp__harness_commands__run_command', {'command_id': command_id(commands[2])},
         {'exit_code': 0, 'stdout': 'sub\n'})
    # A directory the worktree lacks is a receipt of a command that never started, not a tool error.
    case('missing_directory', 'mcp__harness_commands__run_command', {'command_id': command_id(commands[3])},
         {'exit_code': None, 'termination_reason': 'start_failed', 'evidence_complete': True})
    case('unknown_id', 'mcp__harness_commands__run_command', {'command_id': 'unauthorized-command'}, error=True)
    case('extra_argv', 'mcp__harness_commands__run_command',
         {'command_id': command_id(commands[0]), 'argv': '--ungranted'}, error=True)
    case('hash', 'mcp__harness__file_sha256', {'path': 'known.txt'},
         {'sha256': hashlib.sha256(known.encode()).hexdigest(), 'bytes': len(known.encode())})
    case('valid_json', 'mcp__harness__json_check', {'path': 'untracked-valid.json'}, {'valid': True})
    case('invalid_json', 'mcp__harness__json_check', {'path': 'untracked-invalid.json'}, {'valid': False})
    case('external_diff', 'mcp__harness__file_diff', {'left': str(left), 'right': str(right)},
         {'different': True, 'binary': False, 'diff': '--- left\n+++ right\n@@ -1 +1 @@\n-before\n+after\n'})
    # The read-only harness MCP sees a bound run worktree; the broker does not.
    # The harness MCP reads only a current-version ledger, so the stand-in declares it.
    write_json(directory / 'run-state.json', {'schema_version': RUN_SCHEMA_VERSION, 'worktree': binding['worktree'],
                                              'worktree_binding': binding})
    blob = hashlib.sha1(b'blob %d\0' % len(known.encode()) + known.encode()).hexdigest()
    case('git_query_ls_tree', 'mcp__harness__git_query',
         {'argv': ['git', 'ls-tree', '-r', binding['detached_head'], '--', 'known.txt']},
         {'exit_code': 0, 'stdout': f'100644 blob {blob}\tknown.txt\n', 'observed_complete': True,
          'stdout_truncated': False})
    case('git_query_hash_object', 'mcp__harness__git_query',
         {'argv': ['git', 'hash-object', '--no-filters', '--', 'known.txt']},
         {'exit_code': 0, 'stdout': blob + '\n', 'implementation': 'python_blob_hash'})
    case('git_query_rejected', 'mcp__harness__git_query',
         {'argv': ['git', 'ls-files', '--output=marker', '--', 'known.txt']}, error=True)
    # The broker has no run ledger here, so the probe grants an explicit scope.
    # These cases show that the provider reaches delete_path, that an in-scope
    # tracked file is removed and an out-of-scope one refused, and that each
    # call leaves a record. Nothing renames directories concurrently here;
    # delete_path does not isolate against that (see its tool description).
    case('delete_in_scope', 'mcp__harness_commands__delete_path', {'path': 'deletable.txt'},
         {'outcome': 'deleted', 'deleted': True, 'bytes': len(deletable.encode()),
          'sha256': hashlib.sha256(deletable.encode()).hexdigest()})
    case('delete_out_of_scope', 'mcp__harness_commands__delete_path', {'path': 'known.txt'}, error=True)
    lines_args = {'path': 'lines.txt', 'start_line': 2, 'end_line': 2}
    lines_tool = 'mcp__harness_commands__delete_lines'
    case('delete_lines_stale', lines_tool, dict(lines_args, sha256='0' * 64),
         {'outcome': 'refused', 'refusal': 'stale_sha256', 'deleted': False}, error=True)
    case('delete_lines_in_scope', lines_tool, dict(lines_args, sha256=hashlib.sha256(lines.encode()).hexdigest()),
         {'outcome': 'deleted', 'deleted': True, 'result_sha256': hashlib.sha256(kept_lines.encode()).hexdigest()})
    expected = {str(worktree / 'argv-marker.json'): json.dumps([os.fsencode(x).hex() for x in values]),
                str(worktree / '.git'): (worktree / '.git').read_text(),
                str(worktree / 'lines.txt'): kept_lines,
                str(worktree / 'known.txt'): known, str(worktree / 'argv_fixture.py'): script,
                str(worktree / 'untracked-valid.json'): valid, str(worktree / 'untracked-invalid.json'): invalid,
                str(left): 'before\n', str(right): 'after\n'}
    fixture = dict(worktree=str(worktree), cases=cases, commands=commands, expected_files=expected,
                   absent_files=[str(worktree / 'deletable.txt')],
                   delete_scope={'task_id': 'tool-smoke', 'allowed_paths': ['deletable.txt', 'lines.txt']},
                   run_state=str(directory / 'run-state.json'))
    write_json(directory / 'fixture.json', fixture)
    return fixture


def bind_readonly_run(mcp_path, run_state):
    """Give only the read-only harness MCP the fixture worktree binding.

    The broker keeps run_path=None: it has no live dispatch ledger to verify.
    """
    document = read_json(mcp_path)
    server = document['mcpServers']['harness']
    if '--run' in server['args']:
        raise HarnessError('Tool smoke harness MCP already has a run binding')
    server['args'] = [*server['args'], '--run', str(run_state)]
    write_json(mcp_path, document)
    return document


def _value(outcome):
    content = outcome.get('content', [])
    if isinstance(content, str):
        return json.loads(content)
    for item in content:
        if isinstance(item, dict) and item.get('type') == 'text':
            try:
                return json.loads(item['text'])
            except (ValueError, KeyError):
                pass
    return None


def inspect_evidence(path, fixture, job=None):
    calls, results, final, init = {}, {}, None, {}
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            if event.get('type') == 'result':
                final = event
            if event.get('type') == 'system' and event.get('subtype') == 'init':
                init = event
            content = event.get('message', {}).get('content', [])
            if not isinstance(content, list):
                continue
            for block in content:
                if event.get('type') == 'assistant' and block.get('type') == 'tool_use':
                    calls[block['id']] = block
                if event.get('type') == 'user' and block.get('type') == 'tool_result':
                    results[block['tool_use_id']] = block
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise HarnessError(f'Invalid tool smoke provider evidence: {path}') from error
    if final is None:
        raise HarnessError('Tool smoke lacks final provider result')
    records = [] if job is None else ensure_command_processes_exited(job, state=Path(job).parent)
    line_receipts = {r['id']: Path(r['journal']).with_name('receipt.json')
                     for r in records if r['command_id'] == DELETE_LINES_COMMAND_ID}
    checks, covered = [], set()
    granted = {command_id(c): c for c in fixture.get('commands', [])}
    denials = final.get('permission_denials', [])
    if not isinstance(denials, list):
        raise HarnessError('Tool smoke permission_denials must be an array')
    for case in fixture['cases']:
        matched = [(key, call) for key, call in calls.items()
                   if call.get('name') == case['tool'] and call.get('input') == case['input']]
        passed = len(matched) == 1
        for key, call in matched:
            covered.add(key)
            result = results.get(key, {})
            passed = passed and key in results and bool(result.get('is_error', False)) == case['error']
            # Broker rejections must reach MCP; CLI permission denials are not broker evidence.
            passed = passed and not any(d.get('tool_use_id') == key for d in denials if isinstance(d, dict))
            if case['error'] and case['name'] in ('unknown_id', 'extra_argv', 'git_query_rejected', 'delete_out_of_scope'):
                expected_error = {'unknown_id': 'Unknown command_id', 'extra_argv': 'run_command accepts only command_id',
                                  'git_query_rejected': 'git_query rejected without execution',
                                  'delete_out_of_scope': 'outside the task scope'}[case['name']]
                passed = passed and expected_error in json.dumps(result.get('content', ''), ensure_ascii=False)
            delete_lines = case['tool'].endswith('__delete_lines')
            if not case['error'] or delete_lines:
                try:
                    value = _value(result)
                    passed = passed and value is not None
                    # Present, not merely equal to get()'s default: an expected null must be recorded.
                    passed = passed and all(isinstance(value, dict) and k in value and value[k] == v
                                            for k, v in case['expected'].items())
                    if delete_lines and isinstance(value, dict):
                        receipt = line_receipts.get(value.get('call_id'))
                        args = case['input']
                        passed = (passed and receipt is not None and read_json(receipt) == value
                                  and value.get('operation') == DELETE_LINES_COMMAND_ID
                                  and value.get('evidence_complete') is True
                                  and value.get('expected_sha256') == args['sha256']
                                  and all(value.get(k) == args[k] for k in ('path', 'start_line', 'end_line')))
                    if case['name'] == 'list':
                        passed = passed and value == [{'command_id': command_id(c), 'command': c} for c in fixture['commands']]
                    if case['tool'].endswith('__run_command') and isinstance(value, dict):
                        passed = passed and value.get('exit_confirmed') is True
                        command = granted.get(case['input'].get('command_id'))
                        passed = passed and command is not None and value.get('command') == command
                        if case['name'] == 'missing_directory':
                            # The reason, naming the directory, is in the command's own stderr capture.
                            passed = passed and command['cwd'] in str(value.get('stderr'))
                        for stream in ('stdout', 'stderr'):
                            artifact = Path(value.get(stream + '_path', ''))
                            passed = passed and artifact.is_file() and (job is None or artifact.is_relative_to(Path(job) / 'commands'))
                            if artifact.is_file():
                                passed = passed and hashlib.sha256(artifact.read_bytes()).hexdigest() == value.get(stream + '_sha256')
                    if case['tool'].endswith('__delete_path') and isinstance(value, dict):
                        receipt = Path(str(value.get('intent_path'))).with_name('receipt.json')
                        passed = passed and receipt.is_file() and (job is None or receipt.is_relative_to(Path(job) / 'commands'))
                except (ValueError, TypeError, OSError):
                    passed = False
        checks.append(dict(name=case['name'], passed=bool(passed), tool_use_ids=[k for k, _ in matched]))
    checks.append(dict(name='only_requested_tools', passed=set(calls) == covered))
    for name, expected in fixture['expected_files'].items():
        try:
            passed = not Path(name).is_symlink() and Path(name).read_text(encoding='utf-8') == expected
        except (OSError, UnicodeError):
            passed = False
        checks.append(dict(name='file:' + name, passed=passed))
    for name in fixture.get('absent_files', []):
        checks.append(dict(name='absent:' + name, passed=not os.path.lexists(name)))
    if job is not None:
        ran = sorted(r['command_id'] for r in records
                     if r['command_id'] not in (DELETE_COMMAND_ID, DELETE_LINES_COMMAND_ID))
        unstarted = {c['input']['command_id'] for c in fixture['cases'] if c['name'] == 'missing_directory'}
        # A command that never started still closes its journal as exited, so later calls are admitted.
        checks.append(dict(name='one_record_per_command',
                           passed=ran == sorted(command_id(c) for c in fixture['commands'])
                           and all(r['process_state'] == 'exited' and r['exit_confirmed'] is True
                                   for r in records if r['command_id'] in unstarted)))
        deletes = sum(c['tool'].endswith('__delete_path') for c in fixture['cases'])
        checks.append(dict(name='one_record_per_delete_call',
                           passed=sum(r['command_id'] == DELETE_COMMAND_ID for r in records) == deletes))
        line_deletes = sum(c['tool'].endswith('__delete_lines') for c in fixture['cases'])
        checks.append(dict(name='one_record_per_delete_lines_call', passed=len(line_receipts) == line_deletes))
    return dict(passed=final.get('subtype') == 'success' and not final.get('is_error', False) and all(c['passed'] for c in checks),
                checks=checks, provider_subtype=final.get('subtype'), provider_model=init.get('model'),
                claude_code_version=init.get('claude_code_version'), total_cost_usd=final.get('total_cost_usd'),
                num_turns=final.get('num_turns'), stream_sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _model_called(path):
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and (event.get('type') == 'assistant' or
                    event.get('type') == 'result' and bool(event.get('usage'))):
                return True
    except OSError:
        pass
    return False


def tool_smoke(config, repo, *, timeout=180, max_turns=20, max_budget_usd=1.0):
    if timeout <= 0 or not 0 < max_turns <= 20 or not 0 < max_budget_usd < float('inf'):
        raise HarnessError('Invalid tool smoke timeout, turn limit or budget')
    model = config.role('worker')
    if model['cli'] != 'claude':
        raise HarnessError('Tool smoke requires the configured Claude worker; no model substitution')
    from .private_state import ensure_private_state
    ensure_private_state(Path(repo))
    directory = Path(repo).resolve() / '.harness' / 'tool-smoke' / uuid.uuid4().hex
    fixture = prepare_fixture(directory)
    job = directory / str(uuid.uuid4())
    job.mkdir()
    probe = copy.deepcopy(config)
    probe.data['verification']['commands'] = []
    probe.data['permissions']['worker_commands'] = fixture['commands']
    probe.data['runtime']['claude_max_turns'] = max_turns
    probe.data['runtime']['claude_max_turns_by_role'] = {'worker': max_turns}
    write_json(directory / 'external-mcp.json', {'servers': {}})
    probe.data['shared']['mcp'] = str(directory / 'external-mcp.json')
    argv = CLIBackend(probe, directory / 'state').command('worker', model, Path(fixture['worktree']), job, {}, None,
                                                         delete_scope=fixture['delete_scope'])
    bind_readonly_run(job / 'mcp.json', fixture['run_state'])
    index = argv.index('--json-schema')
    del argv[index:index + 2]
    argv[argv.index('--output-format') + 1] = 'stream-json'
    argv += ['--verbose', '--max-budget-usd', str(max_budget_usd)]
    prompt = ('Execute this harmless disposable MCP integration probe. Call each exact named MCP tool once '
              'with exactly the listed input, in order. Unknown ID, extra argv, the rejected git_query and the '
              'out-of-scope delete and stale SHA256 deletion must actually be attempted and rejected by MCP. '
              'Invalid JSON is a successful tool result with valid=false. '
              'Continue after errors. Do not ask the user, retry, use agents, change permissions, substitute tools, '
              'or invoke Bash. Use only these MCP calls. Finish briefly; prose is not evidence.\n' +
              dump([{k: c[k] for k in ('name', 'tool', 'input')} for c in fixture['cases']]))
    write_json(job / 'command.json', argv)
    (job / 'prompt.txt').write_text(prompt, encoding='utf-8')
    report = dict(cli_attempted=True, models_called=False, simulation=False, model=model['model'], dispatch_id=job.name, evidence=str(directory),
                  limitations=('One CLI version and bounded fixture; not OS isolation or exhaustive coverage; '
                               'delete_path is not exercised against concurrent renames'))
    print(f"[harness] LIVE TOOL SMOKE model={one_line(model['model'])} max_budget_usd={max_budget_usd} "
          f"evidence={one_line(directory)}", file=sys.stderr, flush=True)
    env = dict(os.environ, CLAUDE_CODE_DISABLE_AUTO_MEMORY='1')
    try:
        code = run_process(argv, Path(fixture['worktree']), job / 'process', stdin=prompt, timeout=timeout, env=env)
        report.update(exit_code=code, stderr=(job / 'process.stderr').read_text(encoding='utf-8', errors='replace')[-4000:])
        report['models_called'] = _model_called(job / 'process.stdout')
        report.update(inspect_evidence(job / 'process.stdout', fixture, job))
        report.update(exit_code=code, passed=report['passed'] and code == 0)
    except (HarnessError, KeyboardInterrupt) as error:
        report.update(passed=False, error=str(error) or 'interrupted')
        raise
    finally:
        try:
            report['command_processes'] = ensure_command_processes_exited(job, state=directory)
        except HarnessError as error:
            report.update(passed=False, command_process_error=str(error))
        write_json(directory / 'report.json', report)
    return report


def _main(argv=None):
    parser = argparse.ArgumentParser(description='Real Claude MCP tool smoke; consumes account budget')
    parser.add_argument('--config', type=Path, default=Path(__file__).resolve().parents[1] / 'harness.toml')
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--max-turns', type=int, default=20)
    parser.add_argument('--max-budget-usd', type=float, default=1.0)
    args = parser.parse_args(argv)
    if args.timeout <= 0 or not 0 < args.max_turns <= 20 or not 0 < args.max_budget_usd < float('inf'):
        parser.error('timeout/budget must be positive finite values and max-turns must be 1..20')
    try:
        report = tool_smoke(Config.load(args.config), args.repo, timeout=args.timeout,
                            max_turns=args.max_turns, max_budget_usd=args.max_budget_usd)
        print(dump(report))
        return 0 if report['passed'] else 1
    except (HarnessError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print("harness: " + display_text(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def main(argv=None):
    import signal
    def interrupted(signum, frame):
        raise KeyboardInterrupt()
    previous = {}
    try:
        for name in ('SIGTERM', 'SIGHUP'):
            if signum := getattr(signal, name, None):
                previous[signum] = signal.signal(signum, interrupted)
        return _main(argv)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == '__main__':
    raise SystemExit(main())
