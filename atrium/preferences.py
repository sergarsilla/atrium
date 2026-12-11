"""Preferences and keyboard shortcut dialogs."""

from __future__ import annotations

from gi.repository import Adw, Gtk, Pango

SHORTCUTS = (
    ("Sessions", (
        ("New session in current project", "<Control><Shift>t"),
        ("New session in folder…", "<Control><Shift>o"),
        ("Close tab", "<Control><Shift>w"),
        ("Next / previous tab", "<Control>Page_Down"),
        ("Go to tab 1–9", "<Alt>1"),
        ("Search sessions", "<Control><Shift>f"),
        ("Toggle sidebar", "F9"),
        ("Switch chat / terminal view", "<Control><Shift>e"),
        ("Shell in the session's folder", "<Control>grave"),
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
        args_row = Adw.EntryRow(title="Extra arguments for every session", text=settings["extra_args"])
        args_row.set_show_apply_button(True)
        args_row.connect("apply", lambda row: self._set("extra_args", row.get_text().strip()))
        sessions.add(args_row)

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
        notify = Adw.SwitchRow(title="Desktop notifications", subtitle="When a background session needs you", active=settings["notifications"])
        notify.connect("notify::active", lambda row, _p: self._set("notifications", row.get_active()))
        behaviour.add(notify)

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
