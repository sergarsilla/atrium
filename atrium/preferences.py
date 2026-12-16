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

        self.account_group = None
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
            description="Continue on another Claude subscription when one reaches its usage limit. History, "
            "settings and MCP servers are shared. Extra accounts sign in with a long-lived token, which "
            "Claude Code does not allow for Remote Control or claude.ai connectors.",
        )
        if self.account_group:
            page.remove(self.account_group)
        self.account_group = group
        self._accounts_page = page
        page.add(group)
        if not accounts.supported():
            group.add(Adw.ActionRow(title="Unavailable", subtitle="Install libsecret's GObject bindings "
                                    "(gir1.2-secret-1 on Debian, libsecret on Arch) to store account tokens."))
            return
        settings = self.app.settings
        ids = accounts.all_ids(settings)
        names = [accounts.name_of(settings, i) for i in ids]
        active = Adw.ComboRow(title="New sessions use", model=Gtk.StringList.new(names),
                              subtitle="Open sessions keep their account until they restart or switch")
        active.set_selected(ids.index(settings["active_account"]) if settings["active_account"] in ids else 0)
        active.connect("notify::selected", lambda row, _p: self._set("active_account", ids[row.get_selected()]))
        group.add(active)
        main = Adw.ActionRow(title="Main account", subtitle="The account Claude Code is logged in with (claude auth login)")
        group.add(main)
        for account in accounts.listed(settings):
            row = Adw.ActionRow(title=account["name"], subtitle="Token in the keyring")
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text=f"Remove {account['name']}")
            remove.add_css_class("flat")
            remove.update_property([Gtk.AccessibleProperty.LABEL], [f"Remove {account['name']}"])
            remove.connect("clicked", lambda _b, account_id=account["id"]: self._remove_account(account_id))
            row.add_suffix(remove)
            group.add(row)
        add = Adw.ButtonRow(title="Add Account…", start_icon_name="list-add-symbolic")
        add.connect("activated", lambda *_: AddAccountDialog(self.app, self._accounts_changed).present(self))
        group.add(add)
        auto = Adw.SwitchRow(title="Switch without asking", subtitle="When a limit is reached, move the session "
                             "to the next account that has usage left and continue",
                             active=bool(settings["auto_switch_account"]))
        auto.connect("notify::active", lambda r, _p: self._set("auto_switch_account", r.get_active()))
        group.add(auto)

    def _remove_account(self, account_id: str) -> None:
        accounts.remove(self.app.settings, account_id)
        self._accounts_changed()

    def _accounts_changed(self) -> None:
        self.app.apply_settings()
        self._build_accounts(self._accounts_page)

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
        intro = Gtk.Label(xalign=0, wrap=True, label="Sign in with the other account in the browser that opens. "
                          "Claude Code then prints a token here, which Atrium keeps in your keyring. "
                          "If the browser is already signed in to your main account, sign out there first.")
        box.append(intro)
        self.terminal = Vte.Terminal(vexpand=True, font_scale=0.85, scrollback_lines=2000)
        self.terminal.connect("contents-changed", self._on_contents)
        self.terminal.connect("child-exited", lambda *_: self._on_contents(self.terminal))
        frame = Gtk.Frame(child=self.terminal)
        box.append(frame)
        fields = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title="Name", text=f"Account {len(accounts.listed(app.settings)) + 2}")
        self.name_row.connect("changed", lambda *_: self._validate())
        self.token_row = Adw.PasswordEntryRow(title="Token (filled in automatically, or paste it)")
        self.token_row.connect("changed", lambda *_: self._validate())
        fields.add(self.name_row)
        fields.add(self.token_row)
        box.append(fields)
        self.error = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.error.add_css_class("error")
        box.append(self.error)
        toolbar.set_content(box)
        self.set_child(toolbar)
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
