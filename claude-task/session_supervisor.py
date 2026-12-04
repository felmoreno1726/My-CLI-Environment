"""Run Claude Code under a parent process that can move the chat to another account.

The parent keeps the terminal. Hooks inside the chat leave a move request in the parent's
directory; the parent stops Claude and starts it again on the account its caller picks.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


SUPERVISORS = Path.home() / ".local/share/claude-task/supervisors"
SUPERVISOR_VARIABLE = "CLAUDE_TASK_SUPERVISOR"
ACCOUNT_VARIABLE = "CLAUDE_TASK_ACCOUNT"
MOVE_REQUEST = "move.json"
SESSION_RECORD = "session.json"
PARENT_PROCESS = "parent-process"
TURN_RUNNING = "turn-running"
PUSH = "push"
ALLOWANCE_WARNING = "allowance-warning.txt"
AWAITING_TURN_END = "awaiting turn end"
READY = "ready"
POLL_SECONDS = 1
WATCH_INTERVAL_SECONDS = 180
STOP_GRACE_SECONDS = 15
MAXIMUM_MOVES = 4
# Leave the alternate screen, show the cursor, and stop mouse and bracketed-paste reporting,
# in case Claude was stopped before it could restore the terminal itself.
RESTORE_TERMINAL = "\x1b[?1049l\x1b[?25h\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[0m"
STOPPED_COMMANDS_NOTICE = "Background commands started before this were stopped."
UNFINISHED_STEP_ADVICE = ("The last step may not have finished: check what completed, and answer the last user "
                          f"message if it got no reply. {STOPPED_COMMANDS_NOTICE} Then continue the task.")


@dataclass(frozen=True)
class Launch:
    command: list
    account: str
    account_name: str
    task: str


def run_supervised(launch, plan_move, watch_allowance):
    """Run Claude until it exits. `plan_move(request, launch)` returns the Launch that continues
    a chat elsewhere, or None to leave it where it is. `watch_allowance(launch)` returns a
    warning for the agent, or None."""
    directory = SUPERVISORS / str(uuid4())
    directory.mkdir(mode=0o700, parents=True)
    (directory / PARENT_PROCESS).write_text(str(os.getpid()))
    signal.signal(signal.SIGINT, lambda *_: None)  # Ctrl-C belongs to Claude, which shares this terminal.
    # The terminal app closes or hibernates a chat by signalling the whole process group: Claude
    # gets the same signal, so this parent only has to leave and remove its directory.
    for closing_signal in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(closing_signal, _leave)
    try:
        for _ in range(MAXIMUM_MOVES):
            exit_code, next_launch = _run_until_exit_or_move(launch, directory, plan_move, watch_allowance)
            if next_launch is None:
                return exit_code
            launch = next_launch
        print(f"This chat already moved {MAXIMUM_MOVES} times; it stays on {launch.account_name}.", file=sys.stderr)
        return _run_until_exit_or_move(launch, directory, _never_move, watch_allowance)[0]
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _never_move(request, launch):
    return None


def _leave(signal_number, frame):
    raise SystemExit(128 + signal_number)


def request_move(reason, note="", destination=None, turn_has_ended=False, session=None):
    """Ask the parent of this chat to move it. Returns False when no parent is supervising."""
    directory = supervisor_directory()
    if directory is None:
        return False
    request = {"state": READY if turn_has_ended else AWAITING_TURN_END, "reason": reason, "note": note,
               "destination": destination, **(session or {})}
    _write_json(directory / MOVE_REQUEST, request)
    return True


def request_push(directory, state):
    """Ask the parent that keeps `directory` to move its chat to the other machine."""
    _write_json(directory / MOVE_REQUEST, {"state": state, "reason": PUSH, **_read_json(directory / SESSION_RECORD)})


def remember_session(session):
    """Called when Claude starts or changes session: says which chat this parent is running."""
    directory = supervisor_directory()
    if directory is not None:
        _write_json(directory / SESSION_RECORD, session)


def running_chat_directory(session_id):
    """The directory of the live parent that runs this chat on this machine, or None."""
    for record in SUPERVISORS.glob(f"*/{SESSION_RECORD}"):
        session = _read_json(record) or {}
        if session.get("session_id") == session_id and _parent_is_alive(record.parent):
            return record.parent
    return None


def turn_is_running(directory):
    return (directory / TURN_RUNNING).exists()


def forget_running_turn():
    directory = supervisor_directory()
    if directory is not None:
        (directory / TURN_RUNNING).unlink(missing_ok=True)


def mark_turn_ended(session):
    """Called when a turn ends: a move the agent asked for can now go ahead."""
    forget_running_turn()
    directory = supervisor_directory()
    if directory is None:
        return
    request = _read_json(directory / MOVE_REQUEST)
    if request and request["state"] == AWAITING_TURN_END:
        _write_json(directory / MOVE_REQUEST, {**request, **session, "state": READY})


def take_allowance_warning():
    directory = supervisor_directory()
    if directory is None:
        return None
    try:
        warning = (directory / ALLOWANCE_WARNING).read_text()
    except FileNotFoundError:
        return None
    (directory / ALLOWANCE_WARNING).unlink(missing_ok=True)
    return warning


def supervisor_directory():
    value = os.environ.get(SUPERVISOR_VARIABLE)
    return Path(value) if value and Path(value).is_dir() else None


def current_account():
    return os.environ.get(ACCOUNT_VARIABLE)


def _run_until_exit_or_move(launch, directory, plan_move, watch_allowance):
    environment = {**os.environ, SUPERVISOR_VARIABLE: str(directory), ACCOUNT_VARIABLE: launch.account}
    claude = subprocess.Popen(launch.command, env=environment)
    next_watch = time.monotonic() + WATCH_INTERVAL_SECONDS
    while True:
        try:
            return claude.wait(timeout=POLL_SECONDS), None
        except subprocess.TimeoutExpired:
            pass
        request = _read_json(directory / MOVE_REQUEST)
        if request and request["state"] == READY:
            (directory / MOVE_REQUEST).unlink(missing_ok=True)
            next_launch = plan_move(request, launch)
            if next_launch is not None:
                _stop(claude)
                print(_announcement(launch, next_launch), file=sys.stderr)
                return 0, next_launch
            _notify(f"claude-task could not move the chat off {launch.account_name}: no other account can take it.")
        if time.monotonic() >= next_watch:
            next_watch = time.monotonic() + WATCH_INTERVAL_SECONDS
            warning = watch_allowance(launch)
            if warning:
                (directory / ALLOWANCE_WARNING).write_text(warning)


def _parent_is_alive(directory):
    try:
        os.kill(int((directory / PARENT_PROCESS).read_text()), 0)
    except (FileNotFoundError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        pass
    return True


def _announcement(launch, next_launch):
    if next_launch.account == launch.account:
        return f"Starting this chat again on {launch.account_name}."
    return f"Moving this chat from {launch.account_name} to {next_launch.account_name}."


def _stop(claude):
    processes = [*descendants(claude.pid), claude.pid]
    _signal_each(processes, signal.SIGTERM)
    try:
        claude.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        _signal_each(processes, signal.SIGKILL)
        claude.wait()
    _signal_each(still_running(processes), signal.SIGKILL)
    _restore_terminal()


def descendants(root):
    listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout
    children = {}
    for line in listing.splitlines():
        process, parent = map(int, line.split())
        children.setdefault(parent, []).append(process)
    found = []
    pending = [root]
    while pending:
        for child in children.get(pending.pop(), []):
            found.append(child)
            pending.append(child)
    return found


def still_running(processes):
    running = set(map(int, subprocess.run(["ps", "-A", "-o", "pid="], capture_output=True, text=True).stdout.split()))
    return [process for process in processes if process in running and process != os.getpid()]


def _signal_each(processes, signal_number):
    for process in processes:
        try:
            os.kill(process, signal_number)
        except ProcessLookupError:
            continue


def _notify(message):
    """A desktop notification through the terminal, which leaves Claude's screen untouched."""
    if sys.stderr.isatty():
        sys.stderr.write(f"\x1b]9;{message}\x07")
        sys.stderr.flush()


def _restore_terminal():
    if not sys.stdout.isatty():
        return
    sys.stdout.write(RESTORE_TERMINAL)
    sys.stdout.flush()
    subprocess.run(["stty", "sane"], check=False)


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None


def _write_json(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(content, stream)
    os.replace(stream.name, path)
