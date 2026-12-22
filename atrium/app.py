"""Application entry: settings, shared services, actions and shortcuts."""

from __future__ import annotations

import logging
import os
import sys
from importlib import resources

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import APP_ID, VERSION, accounts, config
from .environment import Environment
from .preferences import PreferencesDialog, ShortcutsDialog
from .sessions import SessionIndex, projects_dir
from .window import Window

ACCELS = {
    "win.reopen-closed": ["<Control><Shift>t"],
    "win.new-in-folder": ["<Control><Shift>o"],
    "win.close-tab": ["<Control><Shift>w"],
    "win.back": ["Back"],
    "win.forward": ["Forward"],
    "win.copy": ["<Control><Shift>c"],
    "win.paste": ["<Control><Shift>v"],
    "win.search": ["<Control><Shift>f"],
    "win.toggle-sidebar": ["F9"],
    "win.toggle-view": ["<Control><Shift>e"],
    "win.toggle-shell": ["<Control>grave"],
    "win.restart-claude": ["<Control><Shift>r"],
    "win.zoom-in": ["<Control>plus", "<Control>equal", "<Control>KP_Add"],
    "win.zoom-out": ["<Control>minus", "<Control>KP_Subtract"],
    "win.zoom-reset": ["<Control>0", "<Control>KP_0"],
    "app.preferences": ["<Control>comma"],
    "app.shortcuts": ["<Control>question"],
    "app.quit": ["<Control><Shift>q"],
}


class Application(Adw.Application):
    def __init__(self):
        # A development profile runs beside an installed instance instead of handing off to it.
        app_id = APP_ID + ".Devel" if os.environ.get("ATRIUM_DEV") else APP_ID
        super().__init__(application_id=app_id, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.settings = config.settings()
        self.state = config.state()
        self.environment: Environment | None = None
        self.limits = accounts.Limits()
        self.index: SessionIndex | None = None
        self.projects_root = None
        self.window: Window | None = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name("Atrium")
        # GTK beeps on harmless things (arrow at the end of a text, Backspace in an empty box).
        Gtk.Settings.get_default().set_property("gtk-error-bell", False)
        self.environment = Environment(self.settings["claude_path"])
        self.projects_root = projects_dir()
        self.index = SessionIndex(self.projects_root)
        self._load_css()

        for name, callback, param in (
            ("quit", lambda *_: self.window.close() if self.window else self.quit(), None),
            ("preferences", lambda *_: PreferencesDialog(self).present(self.window), None),
            ("shortcuts", lambda *_: ShortcutsDialog().present(self.window), None),
            ("about", lambda *_: self._about(), None),
            ("focus-session", lambda _a, v: self.window and self.window.focus_session(v.get_string()), GLib.VariantType.new("s")),
        ):
            action = Gio.SimpleAction.new(name, param)
            action.connect("activate", callback)
            self.add_action(action)
        for action, accels in ACCELS.items():
            self.set_accels_for_action(action, accels)

    def do_activate(self):
        if not self.window:
            self.window = Window(self)
        self.window.present()

    def _load_css(self) -> None:
        # Bundled icons: the toggle and app icons must not depend on the user's icon theme.
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            str(resources.files(__package__).joinpath("icons"))
        )
        self._zoom = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self._zoom, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        self.apply_zoom()
        self._dark = Gtk.CssProvider()
        self._dark.load_from_string(resources.files(__package__).joinpath("dark.css").read_text())
        manager = Adw.StyleManager.get_default()
        manager.connect("notify::dark", lambda *_: self._apply_scheme())
        self._apply_scheme()
        provider = Gtk.CssProvider()
        provider.load_from_string(resources.files(__package__).joinpath("style.css").read_text())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def accounts_changed(self) -> None:
        """Names or the list changed in Preferences: refresh every chat's account picker."""
        if not self.window:
            return
        for tab in self.window.pages.values():
            view = tab.get_child().view
            if hasattr(view, "refresh_accounts"):
                view.refresh_accounts()

    def update_usage(self, data: dict, account: str = "") -> None:
        if self.window:
            self.window.sidebar.set_usage(data, account)

    def index_snapshot(self) -> list:
        """Sessions as last shown in the sidebar (no disk access)."""
        return list(self.window.sidebar.sessions) if self.window else []

    def monospace_font(self) -> str:
        schema = Gio.SettingsSchemaSource.get_default()
        if schema and schema.lookup("org.gnome.desktop.interface", True):
            font = Gio.Settings.new("org.gnome.desktop.interface").get_string("monospace-font-name")
            if font:
                return font
        return "Monospace 11"

    def _apply_scheme(self) -> None:
        display = Gdk.Display.get_default()
        Gtk.StyleContext.remove_provider_for_display(display, self._dark)
        if Adw.StyleManager.get_default().get_dark():
            Gtk.StyleContext.add_provider_for_display(display, self._dark, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)

    def apply_zoom(self) -> None:
        scale = float(self.settings["font_scale"])
        self._zoom.load_from_string(f".chat-view {{ font-size: {round(scale * 100)}%; }}")


    def apply_settings(self) -> None:
        self.settings.save()
        self.environment.set_override(self.settings["claude_path"])
        if self.window:
            self.window.apply_appearance()

    def _about(self) -> None:
        about = Adw.AboutDialog(
            application_name="Atrium",
            application_icon=APP_ID,
            version=VERSION,
            comments="A native desktop workspace for Claude Code.\nEvery tab runs the real claude CLI.",
            license_type=Gtk.License.MIT_X11,
        )
        about.present(self.window)


def main() -> int:
    if os.environ.get("ATRIUM_DEBUG"):
        logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(name)s %(message)s")
    return Application().run(sys.argv)
