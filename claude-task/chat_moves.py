"""Move a chat between this machine and another one reached over ssh, with the files it touched.

Every move starts from this machine: it can reach the other one over ssh, and the other one is
not assumed to reach back.
"""

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from move_steps import (MOVED_CHATS, TMUX_SESSION_PREFIX, apply_snapshot, carried_ref, describe_shared_paths,
                        find_touched_files, git, incoming_ref, prepare_work_tree, snapshot_work_tree)
from saved_chats import choose_row
from session_supervisor import UNFINISHED_STEP_ADVICE


AWAY_CHATS = Path.home() / ".local/share/claude-task/away-chats"
WRITING_TOOLS = {"Edit": "file_path", "Write": "file_path", "NotebookEdit": "notebook_path"}
OTHER_MACHINE_LAUNCHER = 'PATH="$HOME/.local/bin:$PATH" claude-task'
ATTACH_TERMINAL_TYPE = "xterm-256color"
# Keeps macOS tar from adding "._name" companion files that Linux would unpack as real files.
ARCHIVE_ENVIRONMENT = {"COPYFILE_DISABLE": "1"}


class OtherMachine:
    """The machine on the far side of a move, known by its ssh name."""

    def __init__(self, host):
        self.host = host
        try:
            self.home = self.run_step("describe_machine")["home"]
        except SystemExit as problem:
            raise SystemExit(f"claude-task cannot be used on {host}: {problem}\nSet that machine up first; see "
                             "'Set up a new machine' in the claude-task README.") from None

    def run_step(self, step, **arguments):
        result = subprocess.run(["ssh", self.host, f"{OTHER_MACHINE_LAUNCHER} move-step {step}"],
                                input=json.dumps(arguments), capture_output=True, text=True)
        if result.returncode:
            raise SystemExit(result.stderr.strip() or f"The step {step} failed on {self.host}.")
        return json.loads(result.stdout)

    def path_there(self, path):
        return str(Path(self.home) / Path(path).relative_to(Path.home()))

    def path_here(self, path):
        return str(Path.home() / Path(path).relative_to(self.home))

    def repository_address(self, path):
        return f"ssh://{self.host}{path}"


def push_chat(other, chat, task, shared_paths):
    """Carry a stopped chat to the other machine and continue it there. Returns the name it runs under."""
    if not chat.directory or not Path(chat.directory).is_relative_to(Path.home()):
        raise SystemExit("This chat's folder is outside the home folder, so it has no place on the other machine.")
    name = chat.path.stem[:8]
    other.run_step("make_room_for_chat", name=name)
    touched = find_touched_files(touched_paths(chat.path))
    left_out = [file for root in touched["work_trees"] for file in send_work_tree(other, root)]
    send_loose_files(other, touched["loose_files"])
    send_shared_paths(other, shared_paths)
    send_conversation(other, chat.path, name)
    message = arrival_message(socket.gethostname(), other.host, other.home, left_out)
    other.run_step("start_chat", name=name, directory=other.path_there(chat.directory), task=task, message=message)
    remember_away_chat(chat.path.stem, name)
    return name


def pull_chat(other, name, shared_paths):
    """Stop a chat on the other machine and carry it here. Returns the conversation to resume,
    whether it is work or personal, and the first message for it."""
    released = other.run_step("release_chat", name=name)
    with tempfile.TemporaryDirectory() as folder:
        arrived = fetch_conversation(other, Path(released["transcript"]), Path(folder))
        touched = other.run_step("find_touched_files", paths=touched_paths(arrived))
        replacements = path_replacements(Path(released["transcript"]), other.home, str(Path.home()), name)
        conversation = copy_conversation(arrived, emptied_folder(MOVED_CHATS / name), replacements)
    left_out = [file for root in touched["work_trees"] for file in fetch_work_tree(other, root)]
    fetch_loose_files(other, touched["loose_files"])
    fetch_shared_paths(other, shared_paths)
    other.run_step("discard_chat", name=name)
    forget_away_chat(name)
    return conversation, released["task"], arrival_message(other.host, socket.gethostname(), str(Path.home()), left_out)


def arrival_message(source, destination, home, left_out):
    too_large = (f" These untracked files were too large to carry and are only on {source}: {', '.join(left_out)}."
                 if left_out else "")
    return (f"This chat was moved from {source} to {destination}. The home folder here is {home}, and the paths in "
            "this conversation were rewritten to match. The git work trees it worked in came along as they stood, "
            "without the files git ignores, and so did the other files it wrote under the home folder. Everything "
            f"else stayed on {source}.{too_large} {UNFINISHED_STEP_ADVICE}")


def send_work_tree(other, root):
    print(f"Carrying {root} to {other.host}.", file=sys.stderr)
    snapshot = snapshot_work_tree(root)
    there = {"root": other.path_there(root), "main": other.path_there(snapshot["main"])}
    target = other.run_step("prepare_work_tree", origin=snapshot["origin"], **there)
    git(root, "push", "--quiet", other.repository_address(target["repository"]),
        f"+{carried_ref(root)}:{incoming_ref(root)}")
    other.run_step("apply_snapshot", branch=snapshot["branch"], **there)
    return snapshot["left_out"]


def fetch_work_tree(other, root_there):
    print(f"Carrying {root_there} from {other.host}.", file=sys.stderr)
    snapshot = other.run_step("snapshot_work_tree", root=root_there)
    root, main = other.path_here(root_there), other.path_here(snapshot["main"])
    target = prepare_work_tree(root, main, snapshot["origin"])
    git(target["repository"], "fetch", "--quiet", "--no-tags", other.repository_address(root_there),
        f"+{carried_ref(root)}:{incoming_ref(root)}")
    apply_snapshot(root, main, snapshot["branch"])
    return snapshot["left_out"]


def send_loose_files(other, files):
    """Copy files that sit outside any git work tree. A newer copy on the other machine is kept."""
    if files:
        pipe(["tar", "-C", str(Path.home()), "--no-xattrs", "-cf", "-", *files],
             ["ssh", other.host, f"tar -C {shlex.quote(other.home)} --keep-newer-files -xf -"])


def fetch_loose_files(other, files):
    if files:
        pipe(["ssh", other.host, f"tar -C {shlex.quote(other.home)} -cf - {shlex.join(files)}"],
             ["tar", "-C", str(Path.home()), "--keep-newer-files", "-xf", "-"])


def send_shared_paths(other, paths):
    """Copy the files that go with every move, such as agent instructions and memory. Links are
    followed, so the other machine gets what they point at. A newer copy there is kept, nothing
    is deleted, and whatever is a link there is left alone."""
    here, there = describe_shared_paths(paths), other.run_step("describe_shared_paths", paths=paths)
    if here["present"]:
        pack = ["tar", "-C", str(Path.home()), "--no-xattrs", *exclusions(there["links"]), "-chf", "-", *here["present"]]
        pipe(pack, ["ssh", other.host, f"tar -C {shlex.quote(other.home)} --keep-newer-files -xf -"])


def fetch_shared_paths(other, paths):
    here, there = describe_shared_paths(paths), other.run_step("describe_shared_paths", paths=paths)
    if there["present"]:
        pack = shlex.join(["tar", "-C", other.home, *exclusions(here["links"]), "-chf", "-", *there["present"]])
        pipe(["ssh", other.host, pack], ["tar", "-C", str(Path.home()), "--keep-newer-files", "-xf", "-"])


def exclusions(paths):
    return [f"--exclude={path}" for path in paths]


def send_conversation(other, transcript, name):
    replacements = path_replacements(transcript, str(Path.home()), other.home, name)
    there = other.path_there(str(MOVED_CHATS / name))
    with tempfile.TemporaryDirectory() as folder:
        copy_conversation(transcript, Path(folder), replacements)
        pipe(["tar", "-C", folder, "--no-xattrs", "-cf", "-", "."], ["ssh", other.host, f"tar -C {shlex.quote(there)} -xf -"])


def fetch_conversation(other, transcript_there, folder):
    beside = f"$(test -d {shlex.quote(transcript_there.stem)} && echo {shlex.quote(transcript_there.stem)})"
    pack = f"cd {shlex.quote(str(transcript_there.parent))} && tar -cf - {shlex.quote(transcript_there.name)} {beside}"
    pipe(["ssh", other.host, pack], ["tar", "-C", str(folder), "-xf", "-"])
    return folder / transcript_there.name


def pipe(producer, consumer):
    environment = {**os.environ, **ARCHIVE_ENVIRONMENT}
    source = subprocess.Popen(producer, stdout=subprocess.PIPE, env=environment)
    sink = subprocess.Popen(consumer, stdin=source.stdout, env=environment)
    source.stdout.close()
    if any([sink.wait(), source.wait()]):
        raise SystemExit(f"Copying files failed: {shlex.join(producer)} | {shlex.join(consumer)}")


def path_replacements(transcript, old_home, new_home, name):
    """What to rewrite in a conversation so its paths hold on the machine it moves to. `transcript`
    is where the conversation sits on the machine it leaves."""
    arrived = Path(new_home) / MOVED_CHATS.relative_to(Path.home()) / name / transcript.stem
    return {str(transcript.with_suffix("")): str(arrived), old_home: new_home,
            conversations_folder_name(old_home): conversations_folder_name(new_home)}


def conversations_folder_name(working_folder):
    """How Claude Code names the folder that keeps a working folder's conversations."""
    return re.sub(r"[^A-Za-z0-9]", "-", working_folder)


def copy_conversation(transcript, folder, replacements):
    longest_first = sorted(replacements, key=len, reverse=True)
    pattern = re.compile(b"|".join(re.escape(old.encode()) for old in longest_first))
    for file in conversation_files(transcript):
        copy = folder / file.relative_to(transcript.parent)
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(pattern.sub(lambda found: replacements[found.group().decode()].encode(), file.read_bytes()))
    return folder / transcript.name


def conversation_files(transcript):
    """The conversation and what Claude keeps beside it: helper conversations and large tool results."""
    return [transcript, *sorted(file for file in transcript.with_suffix("").rglob("*") if file.is_file())]


def touched_paths(transcript):
    """Every working folder the conversation ran in and every file it wrote, helpers included."""
    paths = set()
    for file in conversation_files(transcript):
        if file.suffix == ".jsonl":
            for row in conversation_rows(file):
                paths.update(row_paths(row))
    return sorted(paths)


def conversation_rows(file):
    with file.open(errors="replace") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def row_paths(row):
    paths = [row["cwd"]] if isinstance(row.get("cwd"), str) else []
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for part in content if isinstance(content, list) else []:
        if isinstance(part, dict) and part.get("type") == "tool_use" and isinstance(part.get("input"), dict):
            written = part["input"].get(WRITING_TOOLS.get(str(part.get("name")), ""))
            if isinstance(written, str):
                paths.append(written)
    return paths


def emptied_folder(folder):
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(mode=0o700, parents=True)
    return folder


def choose_chat(chats, name, prompt):
    """The name of one of `chats`: the given one when it is there, the only one, or the user's pick."""
    if name:
        if name not in [chat["name"] for chat in chats]:
            raise SystemExit(f"The other machine holds no chat named {name}.")
        return name
    if not chats:
        raise SystemExit("The other machine holds no chat for this.")
    if len(chats) == 1:
        return chats[0]["name"]
    rows = [f"{chat['name']}   {'running' if chat['is_running'] else 'stopped'}   "
            f"{chat['title'] or '(untitled)'}   {chat['directory']}" for chat in chats]
    return chats[choose_row(rows, prompt)]["name"]


def open_chat_on(host, name):
    """Show the chat that runs on the other machine in this terminal. It keeps running there when
    this connection ends."""
    # Quoted even though no character needs it: zsh reads a bare leading "=" as a command lookup.
    attach = f"tmux attach-session -t '={TMUX_SESSION_PREFIX}{name}'"
    os.execvpe("ssh", ["ssh", "-t", host, attach], {**os.environ, "TERM": ATTACH_TERMINAL_TYPE})


def remember_away_chat(session_id, name):
    AWAY_CHATS.mkdir(mode=0o700, parents=True, exist_ok=True)
    (AWAY_CHATS / session_id).write_text(name)


def away_chat_name(session_id):
    try:
        return (AWAY_CHATS / session_id).read_text().strip()
    except FileNotFoundError:
        return None


def forget_away_chat(name):
    for record in AWAY_CHATS.glob("*"):
        if record.read_text().strip() == name:
            record.unlink()
