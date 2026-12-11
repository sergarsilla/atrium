# Atrium

A native desktop workspace for [Claude Code](https://docs.claude.com/en/docs/claude-code) on Linux.

Every tab runs the real `claude` CLI inside a GTK terminal (VTE), so nothing is lost:
slash commands, permission prompts, plugins, skills, MCP servers, hooks, image paste
and your own settings behave exactly as in your terminal. Atrium adds the organisation
around it:

- Sessions grouped by project, titled with Claude's own session titles, searchable.
- Open, fork or start sessions in any folder; an open session is focused, never resumed twice.
- Busy / waiting indicators per tab and desktop notifications when a background session needs you.
- Tabs reopen on the next start and resume lazily.
- Drag files onto a tab to paste their paths; Ctrl+click opens links.

Claude Code runs with your login shell environment, so tools installed through
mise, asdf, nvm and similar are found even when Atrium is started from the app menu.

## Install

Requirements: Python 3.11+, PyGObject, GTK 4, libadwaita 1.5+, VTE for GTK 4 and Claude Code.

```sh
./install.sh            # installs to ~/.local
./install.sh --uninstall
```

The installer prints the package names for your distribution if something is missing.

## Development

```sh
ATRIUM_DEBUG=1 python -m atrium
```

Settings live in `$XDG_CONFIG_HOME/atrium/settings.json`, window state in `$XDG_STATE_HOME/atrium/state.json`.
Session data is only ever read from `~/.claude/projects` (or `$CLAUDE_CONFIG_DIR/projects`).
