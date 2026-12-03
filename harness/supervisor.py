"""Explicit one-shot Harness CLI supervision; never restart or infer model liveness."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from .operations import OPERATION_ID
from .private_state import DARWIN_SYSTEM_ALIASES, ensure_private_state, _path
from .state_files import StateFiles
from .util import _cli_arguments, HarnessError, display_text, uid, write_json


def _linked_run(state, operation_id):
    """An optional relationship, not proof that ledger progress matches exit."""
    # Walk from the filesystem root. Only the Darwin system aliases allowed at
    # private-state initialization may be resolved before the no-follow walk.
    if sys.platform == 'darwin':
        for alias in DARWIN_SYSTEM_ALIASES:
            if alias in state.parents:
                try:
                    state = alias.resolve() / state.relative_to(alias)
                except (OSError, RuntimeError):
                    return None
                break
    outcome = StateFiles.nofollow_directory(state).read(('operations', operation_id + '.json'), limit=1024 * 1024)
    if outcome.state != 'read':
        return None
    try:
        value = json.loads(outcome.data)
        run_id = value.get('run_id') if value.get('operation_id') == operation_id else None
        if isinstance(run_id, str) and run_id.startswith('run_') and run_id[4:].isalnum():
            return run_id
    except (ValueError, AttributeError, RecursionError):
        pass
    return None


def supervise(repo, arguments, *, config_path=None, operation_id=None, popen=None):
    """Launch run/resume exactly once with inherited stdio and record real wait().

    Caller supplies subcommand arguments only; the executable and module are fixed.
    The resulting observation makes no assertion about broker-child exit.
    """
    arguments = list(arguments)
    if not arguments or arguments[0] not in ('run', 'resume') or any(not isinstance(v, str) for v in arguments):
        raise HarnessError('监督入口只接受 Harness run 或 resume 参数',
                           stop=_cli_arguments('arguments'))
    if any(v == '--operation-id' or v.startswith('--operation-id=') for v in arguments):
        raise HarnessError('监督入口独占 operation ID；请使用监督入口的 operation_id 参数',
                           stop=_cli_arguments('arguments'))
    operation_id = uid('op') if operation_id is None else operation_id
    if not isinstance(operation_id, str) or not OPERATION_ID.fullmatch(operation_id):
        raise HarnessError('无效 supervision operation ID', stop=_cli_arguments('--operation-id'))
    state = ensure_private_state(Path(repo))
    # Fail before launch if another invocation already owns the operation ID.
    operation_path = state / 'operations' / (operation_id + '.json')
    if operation_path.exists() or operation_path.is_symlink():
        raise HarnessError('监督 operation ID 已存在', stop=_cli_arguments('--operation-id'))
    supervision_id = uid('supervision')
    directory = _path(state / 'supervision', directory=True)
    directory.mkdir(exist_ok=True)
    path = _path(directory / (supervision_id + '.json'))
    claim = _path(directory / (operation_id + '.claim'))
    try:
        claim_fd = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        raise HarnessError('监督 operation ID 已被监督实例认领',
                           stop=_cli_arguments('--operation-id')) from error
    os.close(claim_fd)
    receipt = dict(schema_version=1, supervision_id=supervision_id, operation_id=operation_id,
                   run_id=None, source='harness_supervisor_wait', process_observation='launching',
                   observer_connection='supervisor_local', broker_processes='unknown',
                   started_at=time.time(), observed_at=None, pid=None, exit_code=None)
    # Exclusive ownership before any process can be launched.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
        json.dump(receipt, output)
        output.write('\n')
    command = [sys.executable, '-m', 'harness', '--repo', str(Path(repo).resolve())]
    if config_path is not None:
        command += ['--config', str(Path(config_path).absolute())]
    command += arguments + ['--operation-id', operation_id]
    child = None
    handlers = {}
    interrupted = None
    propagating = None
    try:
        try:
            child = (popen or subprocess.Popen)(command, start_new_session=True)
            receipt.update(pid=child.pid, process_observation='running')
            write_json(path, receipt)
            if threading.current_thread() is threading.main_thread():
                def forward(signum, frame):
                    nonlocal interrupted
                    interrupted = signum
                    try:
                        os.killpg(child.pid, signum)
                    except ProcessLookupError:
                        pass
                    if signum == signal.SIGINT:
                        raise KeyboardInterrupt
                    raise SystemExit(128 + signum)
                for signum in (signal.SIGINT, signal.SIGTERM):
                    handlers[signum] = signal.signal(signum, forward)
            receipt['exit_code'] = child.wait()
            receipt['process_observation'] = 'exited'
        except BaseException as error:
            if child is None and isinstance(error, OSError):
                receipt.update(process_observation='launch_failed', launch_error=type(error).__name__)
            elif child is not None:
                # On local cancellation, reap the supervised process group. This still
                # does not prove separately grouped broker children have terminated.
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
                except ProcessLookupError:
                    child.wait()
                receipt.update(exit_code=child.returncode, process_observation='exited')
                raise
            else:
                raise
    except BaseException as error:
        # Whatever escapes the supervised wait, including a failure while reaping.
        propagating = error
        raise
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
        receipt.update(run_id=_linked_run(state, operation_id), observed_at=time.time(),
                       forwarded_signal=interrupted)
        _write_receipt(path, receipt, propagating)
    return receipt


def _write_receipt(path, receipt, propagating):
    """Persist the receipt; while another exception propagates, a failure only annotates it.

    Without a propagating exception a write failure is the result and is raised.
    """
    if propagating is None:
        write_json(path, receipt)
        return
    try:
        write_json(path, receipt)
    except Exception as error:
        note = (f'supervision receipt {path} was not updated while {type(propagating).__name__} '
                f'propagated: {type(error).__name__}: {error}')
        propagating.add_note(note)
        # The CLI reports an interrupt in one line without notes; keep the diagnostic
        # visible, but a broken stderr must not replace the propagating exception either.
        try:
            print("harness: " + display_text(note), file=sys.stderr, flush=True)
        except Exception:
            pass
