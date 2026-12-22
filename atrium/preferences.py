"""Preferences and keyboard shortcut dialogs."""

from __future__ import annotations

import os

from gi.repository import Adw, GLib, Gtk, Pango, Vte

from . import accounts, sounds

SHORTCUTS = (
    ("Sessions", (
        ("New session in current project", "<Control>t"),
        ("New session in folder…", "<Control><Shift>o"),
        ("Close tab", "<Control>w"),
        ("Reopen closed tab", "<Control><Shift>t"),
        ("Back / forward in this tab", "<Alt>Left"),
        ("Next / previous tab", "<Control>Tab"),
        ("Go to tab 1–9", "<Alt>1"),
        ("Search sessions", "<Control>k"),
        ("Toggle sidebar", "F9"),
        ("Switch chat / terminal view", "<Control><Shift>e"),
        ("Shell in the session's folder", "<Control>grave"),
        ("Restart Claude Code (reload MCP, plugins, Chrome)", "<Control><Shift>r"),
    )),
    ("Chat", (
        ("Send", "Return"),
        ("New line", "<Shift>Return"),
        ("Stop Claude", "Escape"),
        ("Cycle permission mode", "<Shift>Tab"),
        ("Paste image", "<Control>v"),
        ("Submit answers to a question", "<Control>Return"),
    )),
    ("Terminal", (
        ("Copy", "<Control><Shift>c"),
        ("Paste", "<Control><Shift>v"),
        ("Open link", "<Control>Button1"),
    )),
    ("View", (
        ("Zoom in / out", "<Control>plus"),
        ("Reset zoom", "<Control>0"),
    )),
    ("Application", (
        ("Preferences", "<Control>comma"),
        ("Keyboard shortcuts", "<Control>question"),
        ("Quit", "<Control><Shift>q"),
    )),
)


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, app):
        super().__init__(title="Preferences")
        self.app = app
        settings = app.settings
        page = Adw.PreferencesPage()
        self.add(page)

        look = Adw.PreferencesGroup(title="Appearance")
        page.add(look)
        font_row = Adw.ActionRow(title="Terminal font", subtitle="Leave on system default to follow your desktop")
        font_button = Gtk.FontDialogButton(valign=Gtk.Align.CENTER, use_size=True)
        font_button.set_dialog(Gtk.FontDialog(title="Terminal Font"))
        font_button.set_font_desc(Pango.FontDescription.from_string(settings["font"] or app.monospace_font()))
        font_button.connect("notify::font-desc", self._on_font)
        reset = Gtk.Button(icon_name="edit-undo-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Use system font")
        reset.add_css_class("flat")
        reset.connect("clicked", lambda *_: self._reset_font(font_button))
        font_row.add_suffix(font_button)
        font_row.add_suffix(reset)
        look.add(font_row)

        sessions = Adw.PreferencesGroup(
            title="Claude Code",
            description="Atrium runs the real claude CLI with your login shell environment, so your settings, "
            "plugins, skills, MCP servers and hooks all apply.",
        )
        page.add(sessions)
        path_row = Adw.EntryRow(title="Claude executable (empty = find on PATH)", text=settings["claude_path"])
        path_row.set_show_apply_button(True)
        path_row.connect("apply", lambda row: self._set("claude_path", row.get_text().strip()))
        sessions.add(path_row)
        chrome_keys = ["auto", "on", "off"]
        chrome = Adw.ComboRow(title="Claude in Chrome", subtitle="Auto follows Claude Code's own default. Applies on the next start or restart.",
                              model=Gtk.StringList.new(["Auto", "On", "Off"]))
        chrome.set_selected(chrome_keys.index(settings["chrome"]) if settings["chrome"] in chrome_keys else 0)
        chrome.connect("notify::selected", lambda row, _p: self._set("chrome", chrome_keys[row.get_selected()]))
        sessions.add(chrome)
        args_row = Adw.EntryRow(title="Extra arguments for every session", text=settings["extra_args"])
        args_row.set_show_apply_button(True)
        args_row.connect("apply", lambda row: self._set("extra_args", row.get_text().strip()))
        sessions.add(args_row)

        self._build_accounts(page)

        behaviour = Adw.PreferencesGroup(title="Behaviour")
        page.add(behaviour)
        views = Gtk.StringList.new(["Chat", "Terminal"])
        view_row = Adw.ComboRow(title="Open sessions in", subtitle="Switch any tab with Ctrl+Shift+E", model=views)
        view_row.set_selected(0 if settings["default_view"] == "chat" else 1)
        view_row.connect("notify::selected", lambda row, _p: self._set("default_view", "chat" if row.get_selected() == 0 else "terminal"))
        behaviour.add(view_row)
        restore = Adw.SwitchRow(title="Reopen tabs on start", subtitle="Sessions resume when their tab is first shown", active=settings["restore_tabs"])
        restore.connect("notify::active", lambda row, _p: self._set("restore_tabs", row.get_active()))
        behaviour.add(restore)
        self._switch(behaviour, "prune_screenshots", "Drop old screenshots when resuming",
                     "Keeps the newest 3 from tools like Claude in Chrome; the rest are resent and billed on every call")
        alerts = Adw.PreferencesGroup(
            title="Notifications",
            description="These are the only sounds Atrium makes. GTK's error beeps are switched off.",
        )
        page.add(alerts)
        self._switch(alerts, "notify_done", "When Claude finishes", "A reply is complete or a turn ended with an error")
        self._sound(alerts, "sound_done", "Sound when Claude finishes")
        self._switch(alerts, "notify_attention", "When Claude needs you", "A permission request, a question or a plan to approve")
        self._sound(alerts, "sound_attention", "Sound when Claude needs you")
        self._switch(alerts, "notify_background_only", "Only for sessions in the background", "Stay quiet for the tab you are looking at")
        self._switch(alerts, "notifications", "Desktop pop-ups", "Show a notification while Atrium is not the focused window")

    # ---- accounts --------------------------------------------------------

    def _build_accounts(self, page) -> None:
        group = Adw.PreferencesGroup(
            title="Accounts",
            description="Continue on another Claude subscription when one reaches its usage limit, or pick "
            "the account per chat in the composer. History, settings and MCP servers are shared. Extra "
            "accounts sign in with a long-lived token, which Claude Code does not allow for Remote Control "
            "or claude.ai connectors, and which cannot tell Atrium whose it is: name them yourself.",
        )
        self.account_group = group
        self._account_rows: list[Gtk.Widget] = []
        page.add(group)
        if not accounts.supported():
            group.add(Adw.ActionRow(title="Unavailable", subtitle="Install libsecret's GObject bindings "
                                    "(gir1.2-secret-1 on Debian, libsecret on Arch) to store account tokens."))
            return
        self._fill_accounts()

    def _fill_accounts(self) -> None:
        """Rows are rebuilt inside the same group, so it keeps its place on the page."""
        group = self.account_group
        for row in self._account_rows:
            group.remove(row)
        self._account_rows = []
        settings = self.app.settings

        def add(row):
            group.add(row)
            self._account_rows.append(row)

        main = Adw.EntryRow(title="Main account · claude auth login", text=accounts.name_of(settings, accounts.MAIN),
                            show_apply_button=True)
        main.connect("apply", lambda row: self._rename(accounts.MAIN, row.get_text()))
        add(main)

        def identity(text):
            if text:
                main.set_title(f"Main account · {text}")

        accounts.main_identity(self.app.environment.claude, self.app.environment.env, identity)
        for account in accounts.listed(settings):
            row = Adw.EntryRow(title="Extra account · token in the keyring", text=account["name"], show_apply_button=True)
            row.connect("apply", lambda r, account_id=account["id"]: self._rename(account_id, r.get_text()))
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text=f"Remove {account['name']}")
            remove.add_css_class("flat")
            remove.update_property([Gtk.AccessibleProperty.LABEL], [f"Remove {account['name']}"])
            remove.connect("clicked", lambda _b, account_id=account["id"]: self._remove_account(account_id))
            row.add_suffix(remove)
            add(row)
        new = Adw.ButtonRow(title="Add Account…", start_icon_name="list-add-symbolic")
        new.connect("activated", lambda *_: AddAccountDialog(self.app, self._accounts_changed).present(self))
        add(new)
        ids = accounts.all_ids(settings)
        active = Adw.ComboRow(title="New chats use", model=Gtk.StringList.new([accounts.name_of(settings, i) for i in ids]),
                              subtitle="Open chats keep theirs; switch one from its composer")
        active.set_selected(ids.index(settings["active_account"]) if settings["active_account"] in ids else 0)
        active.connect("notify::selected", lambda row, _p: self._set("active_account", ids[row.get_selected()]))
        add(active)
        auto = Adw.SwitchRow(title="Switch without asking", subtitle="When a limit is reached, move the chat "
                             "to the next account that has usage left and continue",
                             active=bool(settings["auto_switch_account"]))
        auto.connect("notify::active", lambda r, _p: self._set("auto_switch_account", r.get_active()))
        add(auto)

    def _rename(self, account_id: str, name: str) -> None:
        accounts.rename(self.app.settings, account_id, name)
        self._accounts_changed()

    def _remove_account(self, account_id: str) -> None:
        accounts.remove(self.app.settings, account_id)
        self._accounts_changed()

    def _accounts_changed(self) -> None:
        self.app.apply_settings()
        self.app.accounts_changed()
        self._fill_accounts()

    def _switch(self, group, key: str, title: str, subtitle: str) -> None:
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(self.app.settings[key]))
        row.connect("notify::active", lambda r, _p: self._set(key, r.get_active()))
        group.add(row)

    def _sound(self, group, key: str, title: str) -> None:
        keys = list(sounds.CHOICES)
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new([label for label, _ in sounds.CHOICES.values()]))
        current = self.app.settings[key]
        row.set_selected(keys.index(current) if current in keys else 0)

        def changed(r, _p):
            choice = keys[r.get_selected()]
            self._set(key, choice)
            sounds.play(choice)  # preview

        row.connect("notify::selected", changed)
        group.add(row)

    def _set(self, key, value) -> None:
        self.app.settings[key] = value
        self.app.apply_settings()

    def _on_font(self, button, _pspec) -> None:
        desc = button.get_font_desc()
        if desc:
            self._set("font", desc.to_string())

    def _reset_font(self, button) -> None:
        self._set("font", "")
        button.set_font_desc(Pango.FontDescription.from_string(self.app.monospace_font()))
        self._set("font", "")


class ShortcutsDialog(Adw.Dialog):
    def __init__(self):
        super().__init__(title="Keyboard Shortcuts", content_width=460, content_height=620)
        page = Adw.PreferencesPage()
        for title, items in SHORTCUTS:
            group = Adw.PreferencesGroup(title=title)
            for label, accel in items:
                row = Adw.ActionRow(title=label)
                row.add_suffix(Gtk.ShortcutLabel(accelerator=accel, valign=Gtk.Align.CENTER))
                group.add(row)
            page.add(group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)


class AddAccountDialog(Adw.Dialog):
    """Runs `claude setup-token` in a terminal and stores the token it prints."""

    def __init__(self, app, on_added):
        super().__init__(title="Add Account", content_width=1040, content_height=640)
        self.app = app
        self.on_added = on_added
        header = Adw.HeaderBar()
        self.add_button = Gtk.Button(label="Add", sensitive=False)
        self.add_button.add_css_class("suggested-action")
        self.add_button.connect("clicked", self._on_add)
        header.pack_end(self.add_button)
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)
        fields = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title="Name for this account, e.g. its email or “Work”")
        self.name_row.connect("changed", lambda *_: self._validate())
        self.name_row.connect("entry-activated", lambda *_: self.add_button.get_sensitive() and self._on_add(None))
        self.token_row = Adw.PasswordEntryRow(title="Token (filled in automatically, or paste it)")
        self.token_row.connect("changed", lambda *_: self._validate())
        fields.add(self.name_row)
        fields.add(self.token_row)
        box.append(fields)
        self.status = Gtk.Label(xalign=0, wrap=True, label="Sign in with the other account in the browser that "
                                "opens. If that browser is signed in to your main account, sign out there first. "
                                "Claude Code then prints a token below and Atrium keeps it in your keyring.")
        box.append(self.status)
        self.error = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.error.add_css_class("error")
        box.append(self.error)
        self.terminal = Vte.Terminal(vexpand=True, font_scale=0.85, scrollback_lines=2000)
        self.terminal.connect("contents-changed", self._on_contents)
        self.terminal.connect("child-exited", lambda *_: self._on_contents(self.terminal))
        box.append(Gtk.Frame(child=self.terminal))
        toolbar.set_content(box)
        self.set_child(toolbar)
        self.set_focus(self.name_row)
        self._spawn()

    def _spawn(self) -> None:
        claude = self.app.environment.claude
        if not claude:
            self.terminal.feed(b"Claude Code was not found on PATH.\r\n")
            return
        env = dict(self.app.environment.env)
        env.pop(accounts.TOKEN_VAR, None)
        self.terminal.spawn_async(
            Vte.PtyFlags.DEFAULT, os.path.expanduser("~"), [claude, "setup-token"],
            [f"{k}={v}" for k, v in env.items()], GLib.SpawnFlags.DEFAULT,
            None, None, -1, None, self._on_spawned, None,
        )

    def _on_spawned(self, _terminal, _pid, error, *_):
        if error:
            self.terminal.feed(f"Could not start Claude Code: {error.message}\r\n".encode())

    def _on_contents(self, terminal) -> None:
        if self.token_row.get_text():
            return
        token = accounts.find_token(terminal.get_text_format(Vte.Format.TEXT) or "")
        if token:
            self.token_row.set_text(token)
            self.status.set_label("Token received. Give the account a name and press Add."
                                  if not self.name_row.get_text().strip() else "Token received. Press Add.")

    def _validate(self) -> None:
        token = self.token_row.get_text().strip()
        ok = bool(self.name_row.get_text().strip()) and accounts.TOKEN.fullmatch(token) is not None
        self.add_button.set_sensitive(ok)
        if token and not ok and not accounts.TOKEN.fullmatch(token):
            self._show_error("That does not look like a token from claude setup-token (sk-ant-oat…).")
        else:
            self.error.set_visible(False)

    def _show_error(self, text: str) -> None:
        self.error.set_label(text)
        self.error.set_visible(True)

    def _on_add(self, _button) -> None:
        try:
            accounts.add(self.app.settings, self.name_row.get_text().strip(), self.token_row.get_text().strip())
        except GLib.Error as error:
            self._show_error(f"Could not save the token in the keyring: {error.message}")
            return
        self.on_added()
        self.close()
