"""Render Markdown into native GTK widgets (no HTML engine, raw HTML is never interpreted)."""

from __future__ import annotations

import weakref
from urllib.parse import urlparse

from gi.repository import Adw, GLib, Gtk, GtkSource, Pango
from markdown_it import MarkdownIt

SAFE_SCHEMES = {"http", "https"}

LANGUAGE_ALIASES = {
    "py": "python3", "python": "python3", "js": "js", "javascript": "js", "jsx": "js",
    "ts": "typescript", "tsx": "typescript-jsx", "sh": "sh", "bash": "sh", "zsh": "sh",
    "shell": "sh", "console": "sh", "yml": "yaml", "md": "markdown", "rs": "rust",
    "golang": "go", "c++": "cpp", "hpp": "cpp", "cs": "c-sharp", "csharp": "c-sharp",
    "kt": "kotlin", "rb": "ruby", "dockerfile": "dockerfile", "toml": "toml", "ini": "ini",
    "html": "html", "xml": "xml", "css": "css", "sql": "sql", "json": "json", "diff": "diff",
    "patch": "diff", "php": "php", "java": "java", "lua": "lua", "nginx": "nginx", "ex": "elixir",
}

_parser = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"])


def is_safe_link(uri: str | None) -> bool:
    if not uri:
        return False
    return urlparse(uri).scheme.lower() in SAFE_SCHEMES


def open_link(widget: Gtk.Widget, uri: str) -> bool:
    if is_safe_link(uri):
        Gtk.UriLauncher.new(uri).launch(widget.get_root(), None, None, None)
    return True  # always handled: unsafe schemes are silently ignored


def escape(text: str) -> str:
    return GLib.markup_escape_text(text, -1)


def inline_markup(children) -> str:
    out: list[str] = []
    links: list[str] = []
    simple = {
        "strong_open": "<b>", "strong_close": "</b>",
        "em_open": "<i>", "em_close": "</i>",
        "s_open": "<s>", "s_close": "</s>",
        "softbreak": "\n", "hardbreak": "\n",
    }
    for tok in children or []:
        kind = tok.type
        if kind in simple:
            out.append(simple[kind])
        elif kind == "text":
            out.append(escape(tok.content))
        elif kind == "code_inline":
            out.append(f'<span font_family="monospace" size="90%" background="#7f7f7f" bgalpha="16%">{escape(tok.content)}</span>')
        elif kind == "link_open":
            href = tok.attrGet("href") or ""
            closer = "</a>" if is_safe_link(href) else "</u>"
            out.append(f'<a href="{escape(href)}">' if closer == "</a>" else "<u>")
            links.append(closer)
        elif kind == "link_close":
            out.append(links.pop() if links else "")
        elif kind == "image":
            out.append(escape(f"[image: {tok.content or tok.attrGet('src') or ''}]"))
        else:
            out.append(escape(tok.content or ""))
    out.extend(reversed(links))
    return "".join(out)


def text_label(markup: str, css: tuple[str, ...] = ()) -> Gtk.Label:
    label = Gtk.Label(
        use_markup=True,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
        xalign=0,
        selectable=True,
        hexpand=True,
    )
    label.set_markup(markup)
    label.connect("activate-link", lambda w, uri: open_link(w, uri))
    for name in css:
        label.add_css_class(name)
    return label


_buffers: "weakref.WeakSet[GtkSource.Buffer]" = weakref.WeakSet()


def style_scheme() -> GtkSource.StyleScheme | None:
    manager = GtkSource.StyleSchemeManager.get_default()
    dark = Adw.StyleManager.get_default().get_dark()
    for scheme_id in (("Adwaita-dark", "classic-dark") if dark else ("Adwaita", "classic")):
        scheme = manager.get_scheme(scheme_id)
        if scheme:
            return scheme
    return None


def refresh_schemes() -> None:
    """Re-theme every live code block after a light/dark switch."""
    scheme = style_scheme()
    for buffer in list(_buffers):
        buffer.set_style_scheme(scheme)


def icon_button(icon: str, tooltip: str) -> Gtk.Button:
    button = Gtk.Button(icon_name=icon, tooltip_text=tooltip)
    button.add_css_class("flat")
    button.add_css_class("circular")
    button.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
    return button


def code_block(code: str, language: str = "", max_lines: int | None = None, wrap: bool = False) -> Gtk.Widget:
    """Highlighted code. Long blocks show their first lines with a toggle, never a nested scroller."""
    code = code.rstrip("\n")
    lines = code.split("\n")
    collapsed = bool(max_lines and len(lines) > max_lines)
    preview = "\n".join(lines[:max_lines]) if collapsed else code

    buffer = GtkSource.Buffer()
    lang_id = LANGUAGE_ALIASES.get(language.lower(), language.lower()) if language else ""
    lang = GtkSource.LanguageManager.get_default().get_language(lang_id) if lang_id else None
    if lang:
        buffer.set_language(lang)
    buffer.set_highlight_syntax(True)
    buffer.set_style_scheme(style_scheme())
    buffer.set_text(preview)
    _buffers.add(buffer)

    view = GtkSource.View(
        buffer=buffer,
        editable=False,
        cursor_visible=False,
        monospace=True,
        wrap_mode=Gtk.WrapMode.WORD_CHAR if wrap else Gtk.WrapMode.NONE,
        top_margin=8,
        bottom_margin=8,
        left_margin=12,
        right_margin=12,
    )
    view.add_css_class("code-view")
    if wrap:
        body: Gtk.Widget = view
    else:
        body = Gtk.ScrolledWindow(child=view, propagate_natural_height=True)
        body.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        # A real scrollbar below the code, only when it overflows: the default overlay
        # scrollbar appears on hover right on top of the last line.
        body.set_overlay_scrolling(False)

    header = Gtk.Box(spacing=6, margin_start=12, margin_end=4, margin_top=2, margin_bottom=2)
    name = Gtk.Label(label=language, xalign=0, hexpand=True)
    name.add_css_class("caption")
    name.add_css_class("dim-label")
    header.append(name)
    if collapsed:
        toggle = Gtk.Button(label=f"Show all {len(lines)} lines")
        toggle.add_css_class("flat")
        toggle.add_css_class("caption")

        def flip(button):
            expanded = buffer.get_line_count() > max_lines
            buffer.set_text(preview if expanded else code)
            button.set_label(f"Show all {len(lines)} lines" if expanded else "Show less")

        toggle.connect("clicked", flip)
        header.append(toggle)
    copy = Gtk.Button(tooltip_text="Copy code")
    copy.add_css_class("flat")
    copy.add_css_class("code-copy")
    copy_box = Gtk.Box(spacing=6)
    copy_icon = Gtk.Image.new_from_icon_name("edit-copy-symbolic")
    copy_label = Gtk.Label(label="Copy")
    copy_box.append(copy_icon)
    copy_box.append(copy_label)
    copy.set_child(copy_box)
    copy.update_property([Gtk.AccessibleProperty.LABEL], ["Copy code"])

    def do_copy(button):
        button.get_clipboard().set(code)
        copy_icon.set_from_icon_name("object-select-symbolic")
        copy_label.set_label("Copied")
        GLib.timeout_add(1400, lambda: (copy_icon.set_from_icon_name("edit-copy-symbolic"), copy_label.set_label("Copy")) and False)

    copy.connect("clicked", do_copy)
    header.append(copy)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.add_css_class("code-block")
    box.append(header)
    box.append(body)
    return box


WRAP_COLUMNS = 4


def table_widget(rows: list[list[str]], header_rows: int) -> Gtk.Widget:
    columns = max((len(r) for r in rows), default=0)
    grid = Gtk.Grid(column_spacing=0, row_spacing=0)
    grid.add_css_class("md-table")
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            label = Gtk.Label(use_markup=True, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0, selectable=True)
            label.set_markup(f"<b>{cell}</b>" if r < header_rows else cell)
            label.set_width_chars(6)
            label.set_max_width_chars(48 if columns <= WRAP_COLUMNS else 28)
            label.connect("activate-link", lambda w, uri: open_link(w, uri))
            label.set_hexpand(True)
            label.add_css_class("md-cell")
            if r < header_rows:
                label.add_css_class("md-head")
            grid.attach(label, c, r, 1, 1)
    grid.add_css_class("md-table-frame")
    grid.set_overflow(Gtk.Overflow.HIDDEN)
    if columns <= WRAP_COLUMNS:
        return grid
    # Many columns cannot fit the reading column: scroll sideways instead of breaking words.
    grid.set_halign(Gtk.Align.START)
    scroller = Gtk.ScrolledWindow(child=grid, propagate_natural_height=True, propagate_natural_width=True)
    scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
    return scroller


class _Renderer:
    def __init__(self, tokens):
        self.tokens = tokens
        self.i = 0

    def render(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.add_css_class("markdown")
        self._blocks(box, close=None)
        return box

    def _blocks(self, parent: Gtk.Box, close: str | None, list_marker=None) -> None:
        while self.i < len(self.tokens):
            tok = self.tokens[self.i]
            if close and tok.type == close:
                self.i += 1
                return
            self.i += 1
            kind = tok.type
            if kind == "paragraph_open":
                inline = self.tokens[self.i]
                self.i += 2  # inline + paragraph_close
                parent.append(text_label(inline_markup(inline.children), ("md-p",)))
            elif kind == "heading_open":
                inline = self.tokens[self.i]
                self.i += 2
                level = int(tok.tag[1]) if tok.tag[1:].isdigit() else 3
                css = ("title-2",) if level == 1 else ("title-3",) if level == 2 else ("heading",)
                parent.append(text_label(inline_markup(inline.children), css + ("md-heading",)))
            elif kind in ("fence", "code_block"):
                language = (tok.info or "").strip().split(" ")[0]
                parent.append(code_block(tok.content, language))
            elif kind in ("bullet_list_open", "ordered_list_open"):
                ordered = kind == "ordered_list_open"
                start = int(tok.attrGet("start") or 1) if ordered else 1
                lst = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                self._list(lst, "ordered_list_close" if ordered else "bullet_list_close", ordered, start)
                parent.append(lst)
            elif kind == "blockquote_open":
                quote = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
                quote.add_css_class("md-quote")
                self._blocks(quote, "blockquote_close")
                parent.append(quote)
            elif kind == "table_open":
                parent.append(self._table())
            elif kind == "hr":
                parent.append(Gtk.Separator(margin_top=4, margin_bottom=4))
            elif kind == "html_block":
                parent.append(text_label(escape(tok.content.rstrip())))
            elif kind == "inline":
                parent.append(text_label(inline_markup(tok.children)))

    def _list(self, parent: Gtk.Box, close: str, ordered: bool, start: int) -> None:
        number = start
        while self.i < len(self.tokens):
            tok = self.tokens[self.i]
            self.i += 1
            if tok.type == close:
                return
            if tok.type == "list_item_open":
                row = Gtk.Box(spacing=8)
                marker = Gtk.Label(label=f"{number}." if ordered else "•", yalign=0, valign=Gtk.Align.START)
                marker.add_css_class("md-marker")
                body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
                self._list_item(body)
                row.append(marker)
                row.append(body)
                parent.append(row)
                number += 1

    def _list_item(self, body: Gtk.Box) -> None:
        self._blocks(body, close="list_item_close")

    def _table(self) -> Gtk.Widget:
        rows: list[list[str]] = []
        header_rows = 0
        in_head = False
        current: list[str] | None = None
        while self.i < len(self.tokens):
            tok = self.tokens[self.i]
            self.i += 1
            if tok.type == "table_close":
                break
            if tok.type == "thead_open":
                in_head = True
            elif tok.type == "thead_close":
                in_head = False
            elif tok.type == "tr_open":
                current = []
            elif tok.type == "tr_close" and current is not None:
                rows.append(current)
                if in_head:
                    header_rows += 1
            elif tok.type == "inline" and current is not None:
                current.append(inline_markup(tok.children))
        width = max((len(r) for r in rows), default=0)
        rows = [r + [""] * (width - len(r)) for r in rows]
        return table_widget(rows, header_rows)


def render(text: str) -> Gtk.Widget:
    try:
        tokens = _parser.parse(text or "")
        return _Renderer(tokens).render()
    except Exception:  # a renderer bug must never lose the message text
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(text_label(escape(text or "")))
        return box
