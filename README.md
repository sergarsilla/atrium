# Atrium

A native desktop workspace for [Claude Code](https://docs.claude.com/en/docs/claude-code) on Linux,
built with GTK 4 and libadwaita.

Atrium never reimplements the agent. Every session is the real `claude` CLI, shown in one of two views:

- **Chat**: `claude` runs over its stream-json protocol, the same one the official IDE extension
  uses. Replies render natively: Markdown with tables and highlighted code, tool calls as
  expandable cards with diffs, and inline prompts for permissions, questions and plan approval.
  Other features: a task panel, images by paste, drag and drop or file picker (photos are
  rotated upright and scaled in the background), `/` command and `@file` completion, Up/Down
  prompt history shared with the CLI, and permission-mode and model pickers.
- **Terminal**: the full interactive CLI in a GTK terminal, for screens that only exist there
  (`/config`, `/mcp`, `/plugin`, `/login`…).

`Ctrl+Shift+E` switches a tab between the two views. The same conversation resumes in the other view.

Your settings, CLAUDE.md, skills, plugins, MCP servers and hooks apply as usual. `claude` runs
with your login shell environment, so tools installed through mise, asdf or nvm are found even
when Atrium starts from the app menu.

Around the sessions:

- A sidebar groups sessions by project, shows Claude's own session titles and has a search box.
- Open, fork or start sessions in any folder. A session that is already open gets focused
  instead of resumed a second time.
- Each tab shows whether it is busy or waiting for you. A desktop notification appears when a
  background session needs you.
- Tabs reopen on the next start. Only the visible one is resumed.
- Background shells and subagents are listed above the composer. Open one to follow a
  subagent's own conversation (its prompt, tool calls and report) or a shell's live output,
  stop it, or send a running agent a message. Subagent cards in the chat open the same view,
  also in saved sessions.

## Install

Requirements: Python 3.11+, PyGObject, GTK 4.16+, libadwaita 1.6+, VTE for GTK 4, GtkSourceView 5,
markdown-it-py, and Claude Code itself.

```sh
./install.sh             # installs to ~/.local
./install.sh --uninstall
```

The installer checks the dependencies and prints the package names for Arch, Debian/Ubuntu,
Fedora and openSUSE if any are missing. It installs for your user only and needs no root.

| System | Status |
|---|---|
| Debian 13 (trixie) | Works, test suite passes |
| Ubuntu 25.04 or newer | GTK 4.18 and libadwaita 1.7, supported |
| Arch Linux | Works, development platform |
| Debian 12, Ubuntu 24.04 | Not supported: GTK and libadwaita are too old |

### Debian 13 / Ubuntu 25.04+

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91 \
  gir1.2-gtksource-5 gir1.2-secret-1 python3-markdown-it sound-theme-freedesktop git
git clone https://github.com/sergarsilla/atrium.git
cd atrium && ./install.sh
```

Claude Code must be installed and logged in for the same user (`claude` on your PATH in a
login shell). `sound-theme-freedesktop` only provides the notification sounds; without it
Atrium stays silent, and `gir1.2-secret-1` is only needed for extra accounts. Update later with `git pull && ./install.sh`.

## Security notes

- Model output is treated as untrusted. Markdown is rendered without an HTML engine, all text
  is escaped, and only `http(s)` links can be opened, both in chat and in the terminal.
- Permission prompts show exactly what will run. The prompt takes focus but its buttons are
  inactive for a moment, so typing can never approve an action you have not seen. "Always allow"
  grants only the rule its label names.
- In stream-json mode the CLI does not show its folder-trust dialog. Before the first chat in a
  folder that Claude Code does not already trust (directly or through a parent), Atrium asks
  you itself.
- Settings and state are written atomically with mode 0600. Atrium writes to `~/.claude` in two
  places: it appends the prompts you send to `history.jsonl`, in the CLI's own format, so Up in
  the composer and in the terminal recalls them; and the screenshot pruning below rewrites a
  transcript atomically, keeps its mode, and gives up if the file changes meanwhile (turn it off
  under Preferences → Behaviour).

## Usage limits

### More than one account

Under Preferences → Accounts you can add other Claude subscriptions. When a session reaches a
usage limit, Atrium offers to restart it on the next account that still has usage and tells
Claude to continue; with "Switch without asking" it does so by itself. History, settings, MCP
servers and plugins stay shared, so the conversation carries on unchanged.

Extra accounts sign in through `claude setup-token`, run inside Atrium. The token is kept in
your desktop keyring (libsecret) and passed to Claude Code as `CLAUDE_CODE_OAUTH_TOKEN`; it
never touches disk in Atrium's files. Claude Code does not allow these tokens for Remote
Control or claude.ai connectors, so those only work on the main account.

### Screenshots in long sessions

Resuming a session resends the whole conversation, and every screenshot a tool took (Claude in
Chrome, computer use) is billed again on that resume and on every later call. Before each
resume Atrium removes tool screenshots older than the newest three from the transcript,
leaving a one-line note in their place. A resume rebuilds the prompt cache anyway, so this
costs nothing extra; images you attach yourself are never touched.

## Development

```sh
ATRIUM_DEV=1 ATRIUM_DEBUG=1 python3 -P -m atrium   # separate instance, verbose logs
```

Tests (no extra dependencies):

```sh
python3 -P -m unittest discover -s tests
```

Settings live in `$XDG_CONFIG_HOME/atrium/settings.json` and window state in
`$XDG_STATE_HOME/atrium/state.json`.

## License

MIT
