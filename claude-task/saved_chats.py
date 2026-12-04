"""Find saved Claude Code chats across the local account profiles."""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID


METADATA_WINDOW = 64 * 1024
DEFAULT_PROFILE = Path.home() / ".claude"


@dataclass
class SavedChat:
    path: Path
    modified: float
    directory: str = ""
    organization: str = ""
    name: str = ""

    def menu_row(self):
        date = datetime.fromtimestamp(self.modified).strftime("%Y-%m-%d %H:%M")
        directory = self.directory or self.path.parent.name
        return clean_label(f"{date}   {self.name or '(untitled)'}   {directory}   {self.path.stem}")


def pick_chat(query=""):
    chats = []
    for path in transcript_paths("*.jsonl"):
        if not is_session_id(path.stem):
            continue
        try:
            chat = read_chat(path)
        except FileNotFoundError:
            continue  # Claude can remove old chats while the picker is opening.
        if chat:
            chats.append(chat)
    if not chats:
        raise SystemExit("No saved Claude Code chats found in the local Claude profiles.")
    chats.sort(key=lambda chat: chat.modified, reverse=True)
    index = choose_row([chat.menu_row() for chat in chats], "Resume chat", query)
    return chats[index]


def choose_row(rows, prompt, query=""):
    if not sys.stdin.isatty():
        raise SystemExit("Run 'claude-task resume' in an interactive Terminal to choose a chat or account.")
    choices = "".join(f"{i}\t{row}\n" for i, row in enumerate(rows))
    result = subprocess.run(
        ["fzf", "--sync", "--layout=reverse", "--no-sort", "--delimiter=\t", "--with-nth=2..",
         "--prompt", prompt + "> ", "--query", query],
        input=choices, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "FZF_DEFAULT_OPTS": "", "FZF_DEFAULT_OPTS_FILE": ""},
    )
    if result.returncode in (1, 130):
        raise SystemExit(0)
    result.check_returncode()
    return int(result.stdout.split("\t", 1)[0])


def transcript_paths(pattern):
    profile_roots = {account_profiles_directory(), Path.home() / ".claude-swap-backup/sessions"}
    profiles = {DEFAULT_PROFILE}
    for root in profile_roots:
        profiles.update(root.glob("*"))
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        profiles.add(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser())
    return {file.resolve() for profile in profiles for file in (profile / "projects").glob(f"*/{pattern}")
            if file.is_file()}


def account_profiles_directory():
    """Where claude-swap keeps each account's own Claude profile."""
    if sys.platform.startswith("linux"):
        data_home = Path(os.environ.get("XDG_DATA_HOME", "")).expanduser()
        if not data_home.is_absolute():
            data_home = Path.home() / ".local/share"
        return data_home / "claude-swap/sessions"
    return Path.home() / ".claude-swap-backup/sessions"


def is_session_id(value):
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def read_chat(path):
    stat = path.stat()
    chat = SavedChat(path, stat.st_mtime)
    labels = {}
    has_messages = False
    for row in metadata_rows(path):
        kind = row.get("type")
        if kind in ("user", "assistant"):
            has_messages = True
        if row.get("cwd"):
            chat.directory = row["cwd"]
        if kind == "session-owner":
            chat.organization = row.get("organizationUuid") or ""
        if kind == "custom-title":
            labels["name"] = row.get("customTitle")
        elif kind == "ai-title":
            labels["title"] = row.get("aiTitle")
        elif kind == "summary":
            labels["summary"] = row.get("summary")
        elif kind == "user" and not labels.get("prompt") and not row.get("isMeta"):
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list):
                content = next((part.get("text") for part in content
                                if isinstance(part, dict) and part.get("type") == "text"), None)
            if isinstance(content, str):
                labels["prompt"] = content
        elif kind == "last-prompt" and row.get("lastPrompt"):
            labels["last"] = row["lastPrompt"]
    chat.name = next((clean_label(labels[k])[:120] for k in ("name", "title", "summary", "prompt", "last")
                      if isinstance(labels.get(k), str) and labels[k].strip()), "")
    if has_messages or stat.st_size > 2 * METADATA_WINDOW:
        return chat
    return None


def metadata_rows(path):
    with path.open("rb") as stream:
        start = stream.read(2 * METADATA_WINDOW)
        if len(start) < 2 * METADATA_WINDOW:
            lines = start.splitlines()
        else:
            stream.seek(-METADATA_WINDOW, os.SEEK_END)
            lines = start[:METADATA_WINDOW].split(b"\n")[:-1] + stream.read().split(b"\n")[1:]
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def clean_label(value):
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())
