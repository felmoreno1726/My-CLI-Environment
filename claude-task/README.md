# Claude Code account routing

`claude-task` starts Claude Code on whichever of your Claude accounts has the most room, shows what every account has left, and keeps a chat going when its account runs out. Use it on macOS, Linux, or inside Windows Subsystem for Linux (WSL). Each machine uses its own Claude logins and saved chats. The repository contains the command and a sample settings file. Your account names and workspace IDs stay in a private settings file outside the repository.

## Set up a new machine

1. Install the [Claude Code CLI](https://code.claude.com/docs/en/setup), Python 3, and [fzf](https://github.com/junegunn/fzf#installation), which displays the searchable list of chats. On macOS you can install the picker with `brew install fzf`. On Ubuntu or Debian use `sudo apt install fzf`.
2. Install [claude-swap](https://github.com/realiti4/claude-swap) with `uv tool install --python 3.12 'claude-swap==1.3.0'`. In WSL, install all the tools inside the same Linux distribution.
3. Run `claude` and sign in to your first account. Exit Claude and run `cswap add` to save that login. Run `cswap login` once for each additional workspace. For two plans on the same email, select the intended workspace at sign-in.
4. From the root of this checkout, run the following commands. Keep the checkout in place because the command links back to it.

   ```sh
   mkdir -p "$HOME/.local/bin" "$HOME/.config/claude-task"
   ln -s "$PWD/claude-task/claude-task" "$HOME/.local/bin/claude-task"
   export PATH="$HOME/.local/bin:$PATH"
   ```

   Add that `export` line to your shell startup file if needed.

5. If you already have this setup on another machine with the same workspaces, copy just `~/.config/claude-task/accounts.json` privately to the same location on this machine. You still sign in on each machine.

   For first-time setup, copy `claude-task/accounts.example.json` to `~/.config/claude-task/accounts.json` and fill it in as described under Settings.

6. Run `claude-task --show-account` to check work routing and `claude-task resume` to browse this machine's saved chats. A fresh machine's picker will be empty until it has a saved chat. If you bring over a single saved chat and its project, you can also run `claude-task resume /path/to/chat.jsonl --cwd /path/to/project`.

Optional: on macOS, install the CodexBar command-line tool to include Codex and Antigravity in `claude-task budget`. Without it those two lines say the tool is missing.

## Settings

`~/.config/claude-task/accounts.json` describes your accounts. Keep it out of any repository.

| Setting | Meaning |
|---|---|
| `accounts` | One entry per Claude account. The key is the name you type on the command line, for example with `--to`. `workspace` is that account's `organizationUuid` from `cswap list --json`. `name` is how the account is shown. Match each row by email and workspace name. Two plans on the same email have different workspace IDs. |
| `personal_account` | The account key that takes personal tasks. Needed for `claude-task personal`. |
| `publishing_account` | The account key that publishes artifacts. Needed for `claude-task artifact`. |
| `publishing_reserve_percent` | How much of the publishing account's weekly and five-hour allowance ordinary work leaves unused. Default 10. |
| `preferred_usage_ceiling_percent` | Work prefers accounts below this usage. |
| `work_quota_model` | Check this model's separate allowance when choosing a work account, for example `"Fable"`. Remove it to use the overall weekly allowance. |
| `antigravity_takes_work` | Whether work may be delegated to Antigravity. When false, Antigravity takes personal tasks only. |
| `remote_host` | The ssh name of your other machine, for `claude-task push` and `claude-task pull`. Set it on the machine you sit at; leave it out on the other one. |
| `shared_paths` | Files and folders, relative to the home folder, that are copied with every move between machines, for example your agent instructions and memory. |

## Start a task

Start new terminal tasks with `claude-task`. With `work_quota_model` set, a work account needs a usable login, a reported allowance for that model with capacity left, and room under its overall weekly and any reported five-hour limits. The launcher prefers accounts below the configured usage ceiling, then picks the one whose allowance refills first, because what is unused at the refill is lost. Accounts without a known refill time come last within that group. A tie goes to the account with more capacity left. This setting selects an account when starting or resuming a work chat. You choose the model in Claude Code.

For a personal task, use `claude-task personal`. Use `claude-task --show-account` to see the current choice without starting a session.

## See what every account has left

Run `claude-task budget`. It reads the Claude accounts through `cswap`, and Codex and Antigravity through the CodexBar command-line tool, and prints one line per account: each limit's percent used, its refill time, and the order to spend the accounts in for work. `claude-task budget --json` prints the same reading for scripts. A reading is reused for one minute; `--fresh` reads again.

Percent used comes from each service. Plan size is shown next to the account name because the same percentage is a different amount of work on a different plan.

The dollar figure, "about $N left", is an estimate in dollars at Anthropic's API list prices. The services report percentages only. The ledger prices the usage saved in this machine's chats and watches how many dollars move a limit's percentage. Once a limit has moved five points while being watched, the ledger knows that limit's size and prices what is left. Until then the line shows no dollar figure. Two accounts on the same plan share what was learned. The estimate does not see usage from another machine or from the Claude apps, so it can run low. A chat saved in the default profile is charged to whichever account held the default login at that time, recorded from the first `claude-task budget` reading onward.

## Run a helper on another account

From any agent session, `claude-task delegate "task for the helper"` runs one helper to completion and prints its answer. The helper works in the current folder and knows only what the prompt says. Without `--to` it uses the first account in the spend order. `--to` takes an account key from your settings, `codex`, or `antigravity`. `--model` sets the helper's model. Options after `--` go to the helper's own command line.

A helper cannot delegate again or move its parent's chat. `--to antigravity` needs `--personal` unless `antigravity_takes_work` is `true`.

## Chats that move themselves

A chat started or resumed through `claude-task` runs under a parent process that keeps the terminal. Three things happen inside such a chat:

- At the start, and again after `/clear` or a compaction, the agent is shown the `claude-task budget` reading and which account it is on.
- When the chat's own account passes 85% and again at 95% of any limit, the agent is told after its next tool call, with the account that has room.
- The agent can run `claude-task handoff --note "what is done and what remains"`. When its turn ends, the parent stops Claude and continues the same conversation on the next work account, with the note as the first message. `--to` names the destination.

If Claude reports a usage limit in the middle of a turn, the parent does the same move without being asked, and the first message tells the agent the last step may not have finished. On a login failure the parent first checks whether the chat's own account still signs in on this machine. If it does, the chat starts again on that account, once; this covers a chat whose copy of the login stopped working after the default login changed. Otherwise it moves like a usage limit. If no other work account has room, the chat stays where it is. Personal chats and publishing chats never move. A chat moves at most four times.

What a move costs: commands the chat had running in the background are stopped. The new account cannot reuse the earlier reasoning, so its first reply rereads the whole conversation at full price. Use `delegate` to spend another account's allowance, and keep `handoff` for a chat that would otherwise stall.

The first time an account opens a folder, Claude asks whether to trust it, and a move into that account waits at that question. Opening the folder once with each account avoids this.

A chat started with plain `claude` has no parent process. It gets none of the above; `claude-task switch` and `claude-task resume` still work for it.

## Move a chat to another machine and back

Use this for long work that must go on while your laptop is closed or offline. `claude-task push` moves a chat to the machine named in `remote_host` and keeps it running there. `claude-task pull` brings it back when you want your local files and hardware again. Only one copy of a chat is live at a time.

Set the other machine up once, as under "Set up a new machine", and install `tmux` there. It needs its own sign-in for each account, the same `accounts.json` without `remote_host`, and `claude-task` in `~/.local/bin`. This machine must reach it with `ssh HOST` without a password prompt. The other machine never connects back, so every move is started from this one.

| Command | What it does |
|---|---|
| `claude-task push` | Inside a chat started through `claude-task`: the chat moves when its turn ends, and its terminal then shows it running on the other machine. `--now` interrupts the turn. |
| `claude-task push SESSION_ID` | In Terminal: moves a chat that is closed, or asks the terminal that is running it to move it. With no ID it opens the chat picker. |
| `claude-task remote` | Opens a chat that runs on the other machine. `--list` shows the chats there. Detach with Ctrl-b d. |
| `claude-task pull` | Stops a chat on the other machine and continues it here. Takes the chat's name from `claude-task remote --list`, or asks. |

What moves with the chat:

- The conversation, with the home folder in its paths rewritten for the destination. A chat keeps the same folder relative to the home folder on both machines.
- Every git work tree the chat ran in or wrote to, exactly as it stands: commits, the checked-out branch, uncommitted changes, and new files that git does not ignore. This goes straight between the two machines over ssh, without a hosting service and without a commit on your branch. A linked work tree is created on the destination from its main repository.
- Files the chat wrote outside any git work tree, under the home folder.
- Everything in `shared_paths`.

What stays behind: files git ignores (environment files with secrets, build output, downloaded data), untracked files over 50 MB, anything outside the home folder, and anything in a hidden folder at the top of the home folder other than `shared_paths`. The chat is told this in its first message after a move.

A move never overwrites work it does not know about. It stops, and names the folder, when a destination work tree holds changes that are neither its last commit nor the state the last move left there, when the branch has commits there that the arriving copy lacks, or when another work tree there has the branch checked out. For loose files and `shared_paths` the newer copy wins, nothing is deleted, and a link on the destination is left as it is.

On the other machine the chat runs inside a `tmux` session, so it survives a lost connection. It runs through `claude-task` there too: that machine's own account choice, budget, `delegate`, `handoff` and automatic account moves apply. A chat that has been pushed cannot be resumed here until it is pulled; if you use the cmux launcher entry below, a restored terminal of a pushed chat reopens it on the other machine.

A pushed chat works for as long as it has something to do: its current turn, a `/loop`, or a background job. It does not start new turns by itself, and it waits like any chat at a permission prompt. Background commands of the chat are stopped by a move, as with a move between accounts, and the destination's first reply rereads the whole conversation.

## Chats restored by cmux

[cmux](https://cmux.com) brings a chat back after an app or computer restart. On its own it records only the inner `claude` process, so it would restore a `claude-task` chat as plain `claude --resume`, without the parent process. Declare the launcher in `~/.config/cmux/cmux.json` and run `cmux reload-config`:

```json
{
  "agents": {
    "launchers": [
      {
        "id": "claude-task",
        "kinds": ["claude"],
        "detect": { "argvExecutables": ["claude-task", "Python"] },
        "resumeArgvPrefix": ["claude-task", "restore", "--"]
      }
    ]
  }
}
```

Use the full path to `claude-task` in `resumeArgvPrefix` if the restored shell cannot find it. `Python` is listed because macOS shows the `claude-task` script as a process named `Python`, and cmux matches on that name. A chat started by some other Python program therefore also goes through `claude-task restore`, which hands it straight to plain `claude`.

`claude-task restore` continues the same session on the account that holds it, under a new parent process. It does not choose a different account, so restoring many chats at once copies no conversations. A restored chat on an exhausted account moves at its first failed turn. If `claude-task restore` cannot place the chat, it starts plain `claude` with the same arguments, which is what cmux would have done.

cmux decides this when a chat starts. Chats that were already open when the entry was added, and chats started with plain `claude`, restore the way they did before.

## Diagnose and recover a Claude login

Run `claude-task doctor` when Claude reports a sign-in problem. It checks each configured workspace against the saved account list and Claude's local login status, without starting a chat or sending a model request. A confirmed login can still have an exhausted allowance. If the environment cannot see the Mac Keychain, run the check in a normal Terminal before concluding a login expired.

When a slot needs sign-in, tell the user the account name and the exact `cswap login N` command from the report. They run it in their own Terminal, open the sign-in link, select that email and workspace, and complete the prompts there. Run `claude-task doctor` again to verify. Keep sign-in codes and tokens out of chat and logs.

Sessions launched through `claude-task` also request a terminal notification with the affected slot and sign-in command when Claude reports an authentication failure. Its visibility depends on your terminal's notification settings.

For new or resumed work, the launcher reports login problems and tries eligible accounts in refill order until Claude confirms a matching workspace. If the Claude service rejects a login during a chat that has no parent process, check which actions already finished. From a separate terminal run `claude-task resume --after-auth-error SESSION_ID` to continue the work on another verified account. Omit the ID for the chat picker. This skips the rejected workspace for that recovery even if the saved account list still looks healthy. Personal tasks and publishing stay on their required account. An open Claude process keeps its login, and running shell commands stay with the original process.

## Find and resume a saved chat

Run `claude-task resume` in Terminal from any folder. Type part of the chat name, project path, or session ID. Use the arrow keys and press Enter to open a chat. Esc cancels. You can start with a search such as `claude-task resume billing`. The shortcuts `claude-task --resume` and `claude-task -r` open the same picker.

The picker searches the default Claude Code history and the saved account profiles on this machine. Claude's built-in `/resume` searches the current profile. Press Ctrl+A in that menu to see its other project folders.

For a work chat, the launcher checks the current allowances again each time you resume. If another account is a better choice, it opens a copy of the conversation there. If the chosen account already holds the file in its current profile and project folder, Claude continues the same session. Let running commands finish in the original terminal before closing it.

Chats started with `claude-task personal` stay on the personal account. Publishing chats stay on the publishing account. If an older chat was saved on the personal account or has no recognized workspace, the launcher asks once whether it is work or personal and remembers the answer. You can also pass `--work` or `--personal` to label a chat. The launcher stores these labels locally by session ID.

The launcher uses the chat's original folder. If the folder has moved, confirm the current folder or pass `--cwd /path/to/project`.

## Continue a chat on another account

In the Claude Code chat you want to move, enter `!claude-task switch ACCOUNT`, with an account key from your settings. Wait for the current turn to finish. Type `/exit`, then paste the printed command into your terminal from the same project folder. For a chat you already closed, run `claude-task switch ACCOUNT` in Terminal to pick the chat and continue it there. You can also run `claude-task switch ACCOUNT SESSION_ID` from its project folder or give the full path to its saved `.jsonl` file.

Claude opens a copy of that conversation on the selected account. Earlier messages and saved tool results become context for that account. New messages are saved under a new session ID. The original remains available on its account. Finish any running commands or background work in the original session first. Both sessions use the files in the project folder you opened.

## Publish an artifact from one account

An artifact stays with the account that published it. Name the account that should hold your shared pages as `publishing_account`, and any session on the machine can hand a draft to it. Ordinary work and delegated helpers stop using that account once its weekly or five-hour allowance is within `publishing_reserve_percent` of full, so publishing keeps working. The publishing session runs on Sonnet, so it does not depend on another model's separate allowance.

Once per machine, run `claude-task artifact` in Terminal. Claude opens a session on the publishing account in `~/.local/share/claude-task/artifacts` and asks whether you trust that folder. Review the path. If you trust it, accept the prompt and exit with `/exit`. Claude requires this choice before it can start a background session there.

To publish, save the intended content as a complete local draft. A self-contained HTML file preserves a specific design. A Markdown draft also works. Run `~/.local/bin/claude-task artifact "/absolute/path/to/draft"`. It copies the draft into a new private local folder under the trusted artifact directory and starts a new Claude Code session on the publishing account with the draft path. That session uses the built-in Artifact tool directly and leaves the new artifact private. If a draft needs additional files, include their intended content in the draft before handing it over.

Use `~/.local/bin/claude-task logs SESSION_ID` to check progress and collect the actual artifact URL. If Claude needs input, use `claude-task attach SESSION_ID` from a terminal. A session ID confirms the handoff was started. A URL from the Artifact tool confirms creation. Check the existing session before retrying so a retry does not create a duplicate.
