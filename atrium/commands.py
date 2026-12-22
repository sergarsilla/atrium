"""Claude Code's built-in slash commands and where Atrium runs each one.

The CLI only reports the commands that work over its stream-json protocol (plus
skills). Everything else needs the interactive TUI, so the chat hands it to the
terminal view. Source: https://code.claude.com/docs/en/commands
"""

from __future__ import annotations

# name: (aliases, short description). Skills and removed or hidden commands are left out:
# skills arrive from the CLI itself, with their own descriptions.
BUILTINS: dict[str, tuple[tuple[str, ...], str]] = {
    "access": ((), "List the verification programs your account is in"),
    "add-dir": ((), "Add a working directory for file access"),
    "advisor": ((), "Enable or disable the advisor model"),
    "agents": ((), "Create or manage subagents"),
    "artifacts": ((), "List, attach or open your artifacts"),
    "autocompact": ((), "Set how full the context gets before auto-compacting"),
    "autofix-pr": ((), "Cloud session that fixes CI failures and review comments on this PR"),
    "background": (("bg",), "Detach this session to run as a background agent"),
    "branch": ((), "Branch the conversation here and switch into the branch"),
    "btw": ((), "Ask a side question without adding to the conversation"),
    "bug": (("share",), "Report a bug or share your conversation"),
    "cd": ((), "Move this session to another working directory"),
    "changelog": (("release-notes",), "Browse the release notes"),
    "chrome": ((), "Configure Claude in Chrome"),
    "clear": (("reset", "new"), "Start a new conversation"),
    "color": ((), "Set the prompt bar colour for this session"),
    "compact": ((), "Summarise the conversation to free up context"),
    "config": (("settings",), "Open settings, or set key=value"),
    "context": ((), "Show context usage and suggestions"),
    "copy": ((), "Copy the last response to the clipboard"),
    "desktop": (("app",), "Continue this session in the Claude desktop app"),
    "diff": ((), "Review the changes in your working tree"),
    "effort": ((), "Set the effort level"),
    "exit": (("quit",), "Close this session"),
    "export": ((), "Export the conversation as plain text"),
    "fast": ((), "Toggle fast mode"),
    "feedback": ((), "Send product feedback"),
    "focus": ((), "Toggle the focus view"),
    "fork": ((), "Copy the conversation into a new background session"),
    "goal": ((), "Keep working across turns until a condition is met"),
    "help": ((), "Show help and available commands"),
    "hooks": ((), "View hook configurations"),
    "ide": ((), "Manage IDE integrations"),
    "import": ((), "Import configuration from Codex, Gemini CLI or Cursor"),
    "init": ((), "Create a CLAUDE.md guide for this project"),
    "insights": ((), "Report on how you use Claude Code"),
    "install-github-app": ((), "Install the Claude GitHub App for a repository"),
    "install-slack-app": ((), "Install the Claude Slack app"),
    "keybindings": ((), "Open your keyboard shortcuts file"),
    "list-agents": (("peers",), "List subagents and sessions Claude can message"),
    "login": ((), "Sign in to your Anthropic account"),
    "logout": ((), "Sign out from your Anthropic account"),
    "mcp": ((), "Manage MCP servers and their sign-in"),
    "memory": ((), "Edit CLAUDE.md files and auto memory"),
    "mobile": (("ios", "android"), "QR code for the Claude mobile app"),
    "model": ((), "Switch the model"),
    "output-style": ((), "List or switch output styles"),
    "permissions": (("allowed-tools",), "Manage allow, ask and deny rules"),
    "plan": ((), "Enter plan mode"),
    "plugin": ((), "Manage plugins"),
    "powerup": ((), "Interactive lessons about Claude Code features"),
    "privacy-settings": ((), "View and update privacy settings"),
    "rate-limit-options": ((), "Ways to keep working when a usage limit blocks you"),
    "recap": ((), "One-line summary of this session"),
    "reload-plugins": ((), "Reload active plugins"),
    "reload-skills": ((), "Re-scan skill and command directories"),
    "remote-control": (("rc",), "Make this session available from claude.ai"),
    "remote-env": ((), "Choose the default cloud environment"),
    "rename": ((), "Rename this session"),
    "restart": (("update",), "Restart Claude Code for this session (reloads MCP, plugins, settings)"),
    "resume": (("continue",), "Resume another conversation"),
    "rewind": (("checkpoint", "undo"), "Rewind the conversation and/or code"),
    "sandbox": ((), "Toggle sandbox mode"),
    "schedule": (("routines",), "Create or manage cloud scheduled tasks"),
    "security-review": ((), "Security review of the changes on this branch"),
    "skill-doctor": ((), "Context cost and usage of your skills"),
    "skills": ((), "List available skills"),
    "stats": ((), "Usage stats"),
    "status": ((), "Version, model, account and connectivity"),
    "statusline": ((), "Configure the status line"),
    "stop": ((), "Stop the attached background session"),
    "subtask": ((), "Spawn a forked subagent for a side task"),
    "tasks": (("bashes",), "View and manage background work"),
    "team-onboarding": ((), "Onboarding guide from your usage history"),
    "teleport": (("tp",), "Pull a cloud session into this terminal"),
    "terminal-setup": ((), "Install a Shift+Enter keybinding"),
    "theme": ((), "Change the colour theme"),
    "tui": ((), "Set the terminal UI renderer"),
    "ultrareview": ((), "Deep multi-agent code review in the cloud"),
    "upgrade": ((), "Open the plan upgrade page"),
    "usage": (("cost",), "Session cost, plan limits and activity"),
    "usage-credits": ((), "Configure usage credits"),
    "voice": ((), "Toggle voice dictation"),
    "web-setup": ((), "Connect GitHub for cloud sessions"),
    "workflows": ((), "Watch and manage workflows"),
}

# Atrium-only commands.
ATRIUM = {
    "terminal": "Switch this session to the terminal view",
}

# Commands the chat handles itself instead of sending them to the CLI.
NATIVE = {"clear", "remote-control", "terminal", "exit", "restart", "effort", "btw", "reload-plugins", "context", "rewind"}

_ALIASES = {alias: name for name, (aliases, _d) in BUILTINS.items() for alias in aliases}


def canonical(name: str) -> str:
    return _ALIASES.get(name, name)


def route(name: str, cli_names: set[str]) -> str:
    """'native', 'send' (the CLI handles it in the chat) or 'terminal' (needs the TUI)."""
    name = canonical(name)
    if name in NATIVE:
        return "native"
    if name in cli_names or name not in BUILTINS:
        return "send"  # listed by the CLI, or a skill/custom command we don't know
    return "terminal"


def suggestions(cli_commands: list[dict]) -> list[dict]:
    """Everything the user can type: the CLI's own list plus built-ins it does not report."""
    cli_names = {c.get("name", "") for c in cli_commands}
    merged = [dict(c) for c in cli_commands if isinstance(c, dict)]
    for name, (aliases, description) in BUILTINS.items():
        if name in cli_names:
            continue
        where = route(name, cli_names)
        merged.append({"name": name, "description": description, "tag": "" if where != "terminal" else "CLI view",
                       "aliases": list(aliases)})
    for name, description in ATRIUM.items():
        merged.append({"name": name, "description": description, "tag": "", "aliases": []})
    return merged
