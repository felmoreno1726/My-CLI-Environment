"""The steps of moving a chat between machines that run on the machine holding the files.

The machine that starts a move calls these directly for its own side. For the other side it runs
`claude-task move-step STEP` over ssh, with the arguments as JSON on standard input and the
result as JSON on standard output.
"""

import functools
import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from saved_chats import read_chat
from session_supervisor import STOP_GRACE_SECONDS, descendants, still_running


MOVED_CHATS = Path.home() / ".local/share/claude-task/moved-chats"
MOVED_CHAT_VARIABLE = "CLAUDE_TASK_MOVED_CHAT"
CHAT_RECORD = "chat.json"
CURRENT_SESSION = "current-session.json"
TMUX_SESSION_PREFIX = "claude-task-"
LAUNCHER = Path(__file__).resolve().with_name("claude-task")
CARRIED_REFS = "refs/claude-task/carried"
INCOMING_REFS = "refs/claude-task/incoming"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
LARGEST_UNTRACKED_FILE_BYTES = 50 * 1024 * 1024
SNAPSHOT_MESSAGE = "claude-task: work tree as carried to another machine"
SNAPSHOT_IDENTITY = {"GIT_AUTHOR_NAME": "claude-task", "GIT_AUTHOR_EMAIL": "claude-task@localhost",
                     "GIT_COMMITTER_NAME": "claude-task", "GIT_COMMITTER_EMAIL": "claude-task@localhost"}
EXIT_POLL_SECONDS = 0.5


def describe_machine():
    return {"home": str(Path.home())}


def find_touched_files(paths):
    """Sort the paths a chat touched into git work trees and loose files. Only places under the
    home folder count, and nothing under a hidden top-level folder, which holds this machine's
    own configuration. A loose file with any hidden part stays behind too."""
    work_trees, loose_files = set(), set()
    for path in map(Path, paths):
        if not is_carried_place(path):
            continue
        root = work_tree_root(str(nearest_folder(path)))
        if root and is_carried_place(Path(root)):
            work_trees.add(root)
        elif not root and path.is_file() and not has_hidden_part(path):
            loose_files.add(str(path.relative_to(Path.home())))
    return {"work_trees": sorted(work_trees), "loose_files": sorted(loose_files)}


def describe_shared_paths(paths):
    """Which of these home-relative paths exist here, and every link at or under them."""
    present = [path for path in paths if (Path.home() / path).exists()]
    links = [path for path in paths if (Path.home() / path).is_symlink()]
    for path in present:
        links += [str(inner.relative_to(Path.home())) for inner in (Path.home() / path).rglob("*") if inner.is_symlink()]
    return {"present": present, "links": sorted(set(links))}


def is_carried_place(path):
    if not path.is_absolute() or not path.is_relative_to(Path.home()):
        return False
    parts = path.relative_to(Path.home()).parts
    return bool(parts) and not parts[0].startswith(".")


def has_hidden_part(path):
    return any(part.startswith(".") for part in path.relative_to(Path.home()).parts)


def nearest_folder(path):
    return next(folder for folder in (path, *path.parents) if folder.is_dir())


@functools.lru_cache(maxsize=None)
def work_tree_root(folder):
    result = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def snapshot_work_tree(root):
    """Save the work tree as it stands (its commits, uncommitted changes, and the files git does
    not ignore) as one commit under a ref, leaving the work tree and its index untouched."""
    head = resolve(root, "HEAD")
    if head is None:
        raise SystemExit(f"{root} on {socket.gethostname()} has no commit yet, so it cannot be carried.")
    tree, left_out = current_tree(root)
    commit = git(root, "commit-tree", tree, "-p", head, "-m", SNAPSHOT_MESSAGE, environment=SNAPSHOT_IDENTITY)
    git(root, "update-ref", carried_ref(root), commit)
    return {"branch": current_branch(root), "main": main_work_tree(root), "origin": origin_address(root),
            "left_out": [str(Path(root) / name) for name in left_out]}


def prepare_work_tree(root, main, origin):
    """Name the git repository that can receive the snapshot for the work tree at `root`,
    creating one when this machine has neither the work tree nor its main repository."""
    if (Path(root) / ".git").exists():
        return {"repository": root}
    if Path(root).exists() and any(Path(root).iterdir()):
        raise SystemExit(f"{root} on {socket.gethostname()} holds files but is not a git work tree of its own.")
    if not (Path(main) / ".git").exists():
        subprocess.run(["git", "init", "--quiet", main], check=True)
        if origin:
            git(main, "remote", "add", "origin", origin)
    return {"repository": main}


def apply_snapshot(root, main, branch):
    """Make the work tree at `root` match the snapshot received for it. Refuses when the work
    tree holds changes of its own: anything other than its last commit or the state last carried."""
    if not (Path(root) / ".git").exists():
        git(main, "worktree", "add", "--quiet", "--detach", root, f"{incoming_ref(root)}^")
    incoming = git(root, "rev-parse", "--verify", incoming_ref(root))
    present, _ = current_tree(root)
    refuse_own_changes(root, present)
    if branch:
        refuse_unusable_branch(root, branch, incoming)
    write_changed_files(root, present, incoming)
    move_head(root, branch, f"{incoming}^")
    git(root, "update-ref", carried_ref(root), incoming)
    git(root, "update-ref", "-d", incoming_ref(root))
    return {}


def refuse_own_changes(root, present):
    expected = (resolve(root, "HEAD^{tree}") or EMPTY_TREE, resolve(root, carried_ref(root) + "^{tree}"))
    if present not in expected:
        raise SystemExit(f"{root} on {socket.gethostname()} has changes of its own. Commit or stash them there, "
                         "then repeat the move.")


def refuse_unusable_branch(root, branch, incoming):
    here = resolve(root, f"refs/heads/{branch}")
    if here and subprocess.run(["git", "-C", root, "merge-base", "--is-ancestor", here, f"{incoming}^"]).returncode:
        raise SystemExit(f"Branch {branch} in {root} on {socket.gethostname()} has commits the arriving copy "
                         "lacks. Bring the two in line, then repeat the move.")
    holder = other_work_tree_on(root, branch)
    if holder:
        raise SystemExit(f"Branch {branch} is checked out in {holder} on {socket.gethostname()}, so {root} "
                         "cannot take it. Switch that work tree to another branch, then repeat the move.")


def other_work_tree_on(root, branch):
    for block in git(root, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        holder = lines[0].removeprefix("worktree ") if lines else ""
        if f"branch refs/heads/{branch}" in lines and os.path.realpath(holder) != os.path.realpath(root):
            return holder
    return None


def write_changed_files(root, present, incoming):
    changes = git(root, "diff", "--name-status", "--no-renames", "-z", present, incoming).split("\0")
    removed = [name for status, name in zip(changes[0::2], changes[1::2]) if status == "D"]
    written = [name for status, name in zip(changes[0::2], changes[1::2]) if status != "D"]
    for name in removed:
        remove_file_and_empty_folders(Path(root), Path(root) / name)
    if not written:
        return
    with tempfile.TemporaryDirectory() as folder:
        index = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        git(root, "read-tree", incoming, environment=index)
        git(root, "checkout-index", "--force", "-z", "--stdin", environment=index, standard_input="\0".join(written))


def remove_file_and_empty_folders(root, file):
    file.unlink(missing_ok=True)
    for folder in file.parents:
        if folder == root or any(folder.iterdir()):
            return
        folder.rmdir()


def move_head(root, branch, commit):
    """Point HEAD (and the branch, when there is one) at `commit` without touching the files."""
    if branch:
        git(root, "update-ref", f"refs/heads/{branch}", commit)
        git(root, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    else:
        git(root, "update-ref", "--no-deref", "HEAD", commit)
    git(root, "reset", "--quiet")


def current_tree(root):
    """The git tree for the files now in the work tree, and the untracked files left out of it
    because they are too large to carry inside the repository."""
    left_out = oversized_untracked_files(root)
    with tempfile.TemporaryDirectory() as folder:
        index = Path(folder) / "index"
        own_index = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        if own_index.exists():
            # The copy keeps the index's own time: git uses it to spot files changed in the same
            # second as the index, and would trust stale entries if the copy looked newer.
            shutil.copy2(own_index, index)
        environment = {"GIT_INDEX_FILE": str(index)}
        exclusions = [f":(exclude,literal){name}" for name in left_out]
        git(root, "add", "--all", "--", ".", *exclusions, environment=environment)
        return git(root, "write-tree", environment=environment), left_out


def oversized_untracked_files(root):
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return [name for name in untracked if name and is_oversized(Path(root) / name)]


def is_oversized(file):
    return file.is_file() and not file.is_symlink() and file.stat().st_size > LARGEST_UNTRACKED_FILE_BYTES


def current_branch(root):
    result = subprocess.run(["git", "-C", root, "symbolic-ref", "--quiet", "--short", "HEAD"],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def main_work_tree(root):
    """The work tree that owns the repository: `root` itself unless `root` is a linked work tree."""
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return str(common.parent) if common.name == ".git" else root


def origin_address(root):
    result = subprocess.run(["git", "-C", root, "remote", "get-url", "origin"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def carried_ref(root):
    return f"{CARRIED_REFS}/{work_tree_key(root)}"


def incoming_ref(root):
    return f"{INCOMING_REFS}/{work_tree_key(root)}"


def work_tree_key(root):
    """The same on both machines, because a work tree keeps its path relative to the home folder."""
    relative = Path(root).relative_to(Path.home()).as_posix()
    return hashlib.sha1(relative.encode()).hexdigest()[:16]


def resolve(root, revision):
    result = subprocess.run(["git", "-C", root, "rev-parse", "--verify", "--quiet", revision],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def git(root, *arguments, environment=None, standard_input=None):
    result = subprocess.run(["git", "-C", root, *arguments], capture_output=True, text=True, input=standard_input,
                            env={**os.environ, **(environment or {})})
    if result.returncode:
        raise SystemExit(f"git {arguments[0]} failed in {root} on {socket.gethostname()}: {result.stderr.strip()}")
    return result.stdout.strip()


def make_room_for_chat(name):
    """Clear what an earlier move left under this name, unless that chat is still running here."""
    if tmux_session_exists(name):
        raise SystemExit(f"Chat {name} is already running on {socket.gethostname()}.")
    shutil.rmtree(chat_folder(name), ignore_errors=True)
    chat_folder(name).mkdir(mode=0o700, parents=True)
    return {"folder": str(chat_folder(name))}


def start_chat(name, directory, task, message):
    """Continue the chat that arrived under `name`, in a tmux session that outlives the connection."""
    folder = chat_folder(name)
    Path(directory).mkdir(parents=True, exist_ok=True)
    (folder / CHAT_RECORD).write_text(json.dumps({"task": task}))
    resume = [str(LAUNCHER), "resume", str(arrived_transcript(folder)), "--cwd", directory, f"--{task}",
              "--message", message]
    # A chat that cannot start leaves a shell behind, so the reason stays on screen.
    command = f'{shlex.join(resume)} || exec "${{SHELL:-sh}}"'
    subprocess.run(["tmux", "new-session", "-d", "-s", tmux_session(name), "-c", directory,
                    "-e", f"{MOVED_CHAT_VARIABLE}={name}", "-e", f"PATH={os.environ['PATH']}", "sh", "-c", command], check=True)
    return {}


def list_chats():
    folders = sorted(MOVED_CHATS.glob("*")) if MOVED_CHATS.is_dir() else []
    return {"chats": [describe_chat(folder) for folder in folders if (folder / CHAT_RECORD).exists()]}


def describe_chat(folder):
    chat = read_chat(current_transcript(folder))
    return {"name": folder.name, "is_running": tmux_session_exists(folder.name),
            "title": chat.name if chat else "", "directory": chat.directory if chat else ""}


def release_chat(name):
    """Stop the chat here, wait until Claude has finished writing, and say where its conversation is."""
    pane = subprocess.run(["tmux", "display-message", "-p", "-t", f"={tmux_session(name)}:", "#{pane_pid}"],
                          capture_output=True, text=True)
    if pane.returncode == 0:
        processes = [int(pane.stdout), *descendants(int(pane.stdout))]
        subprocess.run(["tmux", "kill-session", "-t", f"={tmux_session(name)}"], check=True)
        wait_for_exit(processes)
    folder = chat_folder(name)
    record = json.loads((folder / CHAT_RECORD).read_text())
    return {"transcript": str(current_transcript(folder)), "task": record["task"]}


def wait_for_exit(processes):
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while still_running(processes) and time.monotonic() < deadline:
        time.sleep(EXIT_POLL_SECONDS)
    for process in still_running(processes):
        try:
            os.kill(process, signal.SIGKILL)
        except ProcessLookupError:
            continue


def discard_chat(name):
    shutil.rmtree(chat_folder(name))
    return {}


def remember_moved_chat_session(session):
    """Called when Claude starts or changes session inside a moved chat: says which conversation
    to take when the chat is pulled back."""
    name = os.environ.get(MOVED_CHAT_VARIABLE)
    if name and chat_folder(name).is_dir():
        (chat_folder(name) / CURRENT_SESSION).write_text(json.dumps(session))


def current_transcript(folder):
    try:
        transcript = Path(json.loads((folder / CURRENT_SESSION).read_text())["transcript_path"])
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return arrived_transcript(folder)
    return transcript if transcript.is_file() else arrived_transcript(folder)


def arrived_transcript(folder):
    transcripts = sorted(folder.glob("*.jsonl"))
    if len(transcripts) != 1:
        raise SystemExit(f"{folder} on {socket.gethostname()} does not hold exactly one arrived conversation.")
    return transcripts[0]


def chat_folder(name):
    if Path(name).name != name or name in ("", ".", ".."):
        raise SystemExit(f"Not a chat name: {name!r}")
    return MOVED_CHATS / name


def tmux_session(name):
    return TMUX_SESSION_PREFIX + name


def tmux_session_exists(name):
    return subprocess.run(["tmux", "has-session", "-t", f"={tmux_session(name)}"], capture_output=True).returncode == 0


MOVE_STEPS = {step.__name__: step for step in (
    describe_machine, describe_shared_paths, find_touched_files, snapshot_work_tree, prepare_work_tree, apply_snapshot,
    make_room_for_chat, start_chat, list_chats, release_chat, discard_chat)}
