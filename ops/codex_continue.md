# Continue a Codex task after a Plus usage reset

Keep the interactive Codex chat open in one tmux window. In a second window,
`tools/codex_continue.py` watches the current turn of exactly one chat. You can
disconnect SSH while it runs. The watcher works with Codex CLI on Linux and
uses the existing ChatGPT login. It does not automate the ChatGPT website.

## 1. Push from the work repo

Review and commit the helper, tests and instructions. The last command pushes
to the existing **private** remote and can trigger its usual deployment hooks.
Skip the commit if you have already committed the files.

```bash
git add tools/codex_continue.py tests/test_codex_continue.py ops/codex_continue.md
git diff --cached --stat
git commit -m "Continue a Codex chat when included usage returns"
git push your-remote master
```

## 2. Prepare a private work area on the development host

Log in to the development host as usual. Use a fresh directory for the release work. The
following Bash commands extract the tracked revision without Git history,
untracked credentials or live runtime files. **Treat this snapshot as private.**
Tracked files can still contain secrets. Keep the live deployment untouched.

```bash
umask 077
set -o pipefail
work=$(mktemp -d "$HOME/dax-release.XXXXXXXX") &&
  git --git-dir="$HOME/repos/daxsnack.git" archive master | tar -xf - -C "$work" &&
  cd "$work" && git init -q && pwd
```

Check that the printed directory is the new private folder. The watcher needs
Python 3.11+ and `websocket-client`, already pinned in `requirements.txt`.
Use a small separate environment so the application environment stays unchanged.

```bash
python3.11 -m venv "$HOME/.venvs/codex-watch"
"$HOME/.venvs/codex-watch/bin/python" -m pip install websocket-client==1.9.0
codex --version
codex login status
codex sandbox -- /usr/bin/true
```

Use a ChatGPT login. The watcher was tested with Codex CLI 0.180.0.
If login is missing, use `codex login --device-auth` on the host. Keep
credentials out of Git and prompts.

If Codex is already running on its shared server, keep the current chat open.
You can skip the new server and chat steps and run the watcher from the same
working directory in a second tmux window.

**Sandbox on the development host.** The sandbox check failed on this host because it blocks
the Linux namespaces required by bubblewrap. Reading limits works independently.
Codex commands may fail or require individual approval. The watcher never grants
approvals. For unattended shell work, use the same tmux steps on a Linux host
where the sandbox check succeeds. On the local machine, start from the work repo,
use the snapshot commands above with `git archive HEAD` in place of
`git --git-dir="$HOME/repos/daxsnack.git" archive master`, and use a Python 3.11+
interpreter available there. Keep sandboxing enabled on the live account.

## 3. Start the chat and watcher

From the private work area, start tmux.

```bash
tmux new-session -s dax-release -n chat
```

Inside tmux, make a second window in the same folder and check the shared
Codex server. If no server is running, the command starts one in its own
tmux window. It listens on the user's local Unix socket.

```bash
tmux new-window -d -n watcher -c "$PWD"
codex app-server daemon version >/dev/null 2>&1 ||
  tmux new-window -d -n server -c "$PWD" 'exec codex app-server --listen unix://'
```

After startup, verify the limits and launch the chat.

```bash
"$HOME/.venvs/codex-watch/bin/python" tools/codex_continue.py --check
codex --remote unix:// --cd "$PWD" --sandbox workspace-write --ask-for-approval on-request
```

Submit your prompt. Type `/status`, select **Session** with the right arrow
and copy the session UUID. Close the status panel with Esc. Leave this chat
open. Press **Ctrl-b**, then **w** and choose **watcher**.

In that window, paste the UUID when asked. Run this while the prompt is running
or when its latest turn has already failed because of a usage limit.

```bash
read -r -p 'Codex session UUID: ' thread
"$HOME/.venvs/codex-watch/bin/python" tools/codex_continue.py --thread "$thread"
```

- **Detach** with Ctrl-b then d. Reconnect with `tmux attach -t dax-release`.
- **Stop watching** with Ctrl-C in the watcher window. This leaves Codex running.
- **Check only** by adding `--check` to the watcher command. It never sends a prompt.
- **Change the cap** with `--max-continues 3`. The default is ten sends per run.
- **Restart after a reboot** by reopening the same directory and saved chat
  with `codex resume UUID` on the shared server, checking its state and starting
  the watcher again. tmux survives SSH disconnects only while the host keeps it alive.

## Example prompt for the private snapshot

```text
Prepare a complete open-source version of Daxsnack in this private working
directory. Include the strategies, parameters, backtests, optimizers, data
and results, tests, tooling, deployment examples, documentation and assets.
The existing public release policy and allowlist exclude much of that work.
Update them, the export tools and their tests to implement this broader scope.

Preserve all non-sensitive content. Remove credentials, tokens, private keys,
session material and other security-sensitive values wherever they occur,
including in logs, examples, patches and data. Replace sensitive fields with
safe placeholders and document configuration. Flag unresolved privacy or
redistribution questions for review. Never print secret values. Keep live
trading off by default. Work only in this snapshot. Do not access live services,
trade, deploy, publish, push, or copy private Git history.

Keep a short progress checklist in the workspace. On continuation, review the
checklist and current files before resuming unfinished work. Run the tests and
secret checks, then report what changed, what remains excluded and why, and
any checks still needed before publication.
```

## What triggers a continuation

The watcher checks the latest turn locally every 30 seconds. Only a failed
turn with Codex's structured `usageLimitExceeded` error qualifies. It waits
until one minute after the latest exhausted window resets, including a weekly
limit if applicable. When blocked without a future reset time it checks again
in five minutes. It requires a fresh positive `ordinaryUsageAllowed` response,
rechecks the same failed turn, then sends the single word `continue`.

It stops on success, cancellation, other errors, a different turn, or uncertain
delivery. A normal answer or a question from Codex can end a turn. Check the
chat before starting another watch. The watcher cannot extend the plan, resume
a paused `/goal`, answer questions or bypass approvals. It buys no credits and
redeems no resets. Codex itself can [use available credits automatically](https://learn.chatgpt.com/docs/pricing#what-happens-when-you-hit-usage-limits)
during a running turn.

The watcher stores only an empty per-chat lock in `~/.cache/codex-continue/`.
Codex manages its own chat history. See the [Codex app-server protocol](https://learn.chatgpt.com/docs/app-server)
for thread, turn and limit events. After CLI upgrades, run `--check` again.
