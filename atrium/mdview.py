"""Markdown as one selectable text document.

Every paragraph, heading, list item, quote and code block of a reply lives in a
single read-only Gtk.TextView, so a selection can span the whole reply, Ctrl+A
selects it and Ctrl+C copies it. Tables stay embedded widgets. Raw HTML is never
interpreted; only http(s) links are clickable.
"""

from __future__ import annotations

import weakref

from gi.repository import Gdk, GLib, Gtk, GtkSource, Pango

from . import markdown

CODE_BG = "rgba(128,128,128,0.10)"
INLINE_CODE_BG = "rgba(128,128,128,0.18)"
LINK_COLOR = "#4a8ce0"
LIST_INDENT = 22

_views: "weakref.WeakSet[DocumentView]" = weakref.WeakSet()


def _rgba(spec: str) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.parse(spec)
    return color


def refresh_all() -> None:
    """Re-render after a light/dark switch so code colours follow the theme."""
    for view in list(_views):
        view.set_markdown(view.text)


class DocumentView(Gtk.TextView):
    def __init__(self, text: str = ""):
        super().__init__(
            editable=False,
            cursor_visible=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            hexpand=True,
            pixels_inside_wrap=3,
        )
        self.add_css_class("md-document")
        self.text = ""
        self._links: dict[Gtk.TextTag, str] = {}
        self._color_tags: dict[str, Gtk.TextTag] = {}
        self._list_tags: dict[int, Gtk.TextTag] = {}
        self._make_tags()
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("released", self._on_click)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        self.add_controller(motion)
        _views.add(self)
        self.set_markdown(text)

    # ---- tags -----------------------------------------------------------

    def _make_tags(self) -> None:
        b = self.get_buffer()
        b.create_tag("p", pixels_below_lines=12)
        b.create_tag("h1", weight=700, scale=1.45, pixels_above_lines=10, pixels_below_lines=8)
        b.create_tag("h2", weight=700, scale=1.25, pixels_above_lines=10, pixels_below_lines=6)
        b.create_tag("h3", weight=700, scale=1.1, pixels_above_lines=8, pixels_below_lines=4)
        b.create_tag("b", weight=700)
        b.create_tag("i", style=Pango.Style.ITALIC)
        b.create_tag("s", strikethrough=True)
        b.create_tag("code", family="monospace", scale=0.9, background_rgba=_rgba(INLINE_CODE_BG))
        b.create_tag("quote", left_margin=16, style=Pango.Style.ITALIC, pixels_below_lines=10)
        block = dict(family="monospace", scale=0.92, paragraph_background_rgba=_rgba(CODE_BG), left_margin=14, right_margin=14)
        b.create_tag("codeblock", **block)
        b.create_tag("codehead", scale=0.8, paragraph_background_rgba=_rgba(CODE_BG), left_margin=14,
                     pixels_above_lines=10, pixels_below_lines=4, weight=600)
        b.create_tag("codeend", pixels_below_lines=14)

    def _list_tag(self, depth: int) -> Gtk.TextTag:
        if depth not in self._list_tags:
            self._list_tags[depth] = self.get_buffer().create_tag(
                None, left_margin=LIST_INDENT * depth, indent=-LIST_INDENT + 4, pixels_below_lines=6)
        return self._list_tags[depth]

    def _color_tag(self, source: Gtk.TextTag) -> list[Gtk.TextTag]:
        """Copy a GtkSourceView highlighting tag's look into this buffer."""
        tags = []
        if source.get_property("foreground-set"):
            color = source.get_property("foreground-rgba").to_string()
            key = "fg:" + color
            if key not in self._color_tags:
                self._color_tags[key] = self.get_buffer().create_tag(None, foreground_rgba=_rgba(color))
            tags.append(self._color_tags[key])
        if source.get_property("weight-set") and source.get_property("weight") >= 600:
            tags.append(self.get_buffer().get_tag_table().lookup("b"))
        if source.get_property("style-set") and source.get_property("style") == Pango.Style.ITALIC:
            tags.append(self.get_buffer().get_tag_table().lookup("i"))
        return tags

    # ---- writing --------------------------------------------------------

    def set_markdown(self, text: str) -> None:
        self.text = text or ""
        buffer = self.get_buffer()
        buffer.set_text("")  # also drops embedded widgets (copy buttons, tables)
        for tag in self._links:
            buffer.get_tag_table().remove(tag)
        self._links.clear()
        try:
            _Writer(self).write(markdown._parser.parse(self.text))
        except Exception:  # a renderer bug must never lose the reply text
            buffer.set_text(self.text)
        end = buffer.get_end_iter()
        trimmed = end.copy()
        while trimmed.backward_char() and trimmed.get_char() == "\n":
            pass
        if not trimmed.is_end():
            trimmed.forward_char()
            buffer.delete(trimmed, buffer.get_end_iter())

    def insert(self, text: str, *tags) -> None:
        buffer = self.get_buffer()
        buffer.insert_with_tags(buffer.get_end_iter(), text, *[t for t in tags if t is not None])

    def tag(self, name: str) -> Gtk.TextTag:
        return self.get_buffer().get_tag_table().lookup(name)

    def link_tag(self, href: str) -> Gtk.TextTag | None:
        if not markdown.is_safe_link(href):
            return None
        tag = self.get_buffer().create_tag(None, underline=Pango.Underline.SINGLE, foreground_rgba=_rgba(LINK_COLOR))
        self._links[tag] = href
        return tag

    def embed(self, widget: Gtk.Widget) -> None:
        buffer = self.get_buffer()
        anchor = buffer.create_child_anchor(buffer.get_end_iter())
        self.add_child_at_anchor(widget, anchor)

    # ---- links ----------------------------------------------------------

    def _link_at(self, x: float, y: float) -> str | None:
        bx, by = self.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        found, it = self.get_iter_at_location(bx, by)
        if not found:
            return None
        for tag in it.get_tags():
            if tag in self._links:
                return self._links[tag]
        return None

    def _on_click(self, gesture, _n, x, y) -> None:
        if self.get_buffer().get_has_selection():
            return
        href = self._link_at(x, y)
        if href:
            markdown.open_link(self, href)

    def _on_motion(self, _controller, x, y) -> None:
        self.set_cursor_from_name("pointer" if self._link_at(x, y) else "text")


class _Writer:
    def __init__(self, view: DocumentView):
        self.v = view
        self.lists: list[list] = []  # [ordered, next_number]
        self.quote = 0

    def _block_tags(self, extra=()):
        tags = list(extra)
        if self.lists:
            tags.append(self.v._list_tag(len(self.lists)))
        if self.quote:
            tags.append(self.v.tag("quote"))
        return tags

    def _newline(self) -> None:
        buffer = self.v.get_buffer()
        if buffer.get_char_count() and not buffer.get_end_iter().starts_line():
            self.v.insert("\n")

    def write(self, tokens) -> None:
        i = 0
        pending_bullet = None
        while i < len(tokens):
            tok = tokens[i]
            kind = tok.type
            if kind in ("bullet_list_open", "ordered_list_open"):
                self.lists.append([kind == "ordered_list_open", int(tok.attrGet("start") or 1)])
            elif kind in ("bullet_list_close", "ordered_list_close"):
                self.lists.pop()
            elif kind == "list_item_open":
                ordered, number = self.lists[-1]
                pending_bullet = f"{number}.\t" if ordered else "•\t"
                self.lists[-1][1] = number + 1
            elif kind == "blockquote_open":
                self.quote += 1
            elif kind == "blockquote_close":
                self.quote -= 1
            elif kind == "heading_open":
                self._newline()
                level = {"h1": "h1", "h2": "h2"}.get(tok.tag, "h3")
                self._inline(tokens[i + 1].children, [self.v.tag(level)])
                self.v.insert("\n", self.v.tag(level))
                i += 2
            elif kind == "paragraph_open":
                self._newline()
                inline = tokens[i + 1]
                tags = self._block_tags([self.v.tag("p")] if not (self.lists and tok.hidden) else [])
                if pending_bullet:
                    self.v.insert(pending_bullet, *tags)
                    pending_bullet = None
                self._inline(inline.children, tags)
                self.v.insert("\n", *tags)
                i += 2
            elif kind in ("fence", "code_block"):
                self._newline()
                self._code((tok.info or "").strip().split(" ")[0], tok.content)
            elif kind == "table_open":
                end = self._table_end(tokens, i)
                self._newline()
                self.v.embed(_table_from(tokens[i:end + 1]))
                self.v.insert("\n", self.v.tag("p"))
                i = end
            elif kind == "hr":
                self._newline()
                self.v.insert("\n", self.v.tag("p"))
            elif kind == "html_block":
                self._newline()
                self.v.insert(tok.content, *self._block_tags([self.v.tag("p")]))
            i += 1

    def _inline(self, children, base) -> None:
        active: list[Gtk.TextTag] = []
        links: list[Gtk.TextTag | None] = []
        for tok in children or []:
            kind = tok.type
            if kind == "text":
                self.v.insert(tok.content, *base, *active)
            elif kind == "code_inline":
                self.v.insert(tok.content, *base, *active, self.v.tag("code"))
            elif kind in ("softbreak", "hardbreak"):
                self.v.insert("\n", *base)
            elif kind in ("strong_open", "em_open", "s_open"):
                active.append(self.v.tag({"strong_open": "b", "em_open": "i", "s_open": "s"}[kind]))
            elif kind in ("strong_close", "em_close", "s_close"):
                name = {"strong_close": "b", "em_close": "i", "s_close": "s"}[kind]
                tag = self.v.tag(name)
                if tag in active:
                    active.remove(tag)
            elif kind == "link_open":
                tag = self.v.link_tag(tok.attrGet("href") or "")
                links.append(tag)
                if tag:
                    active.append(tag)
            elif kind == "link_close":
                tag = links.pop() if links else None
                if tag and tag in active:
                    active.remove(tag)
            elif kind == "image":
                self.v.insert(f"[image: {tok.content or tok.attrGet('src') or ''}]", *base, *active)
            else:
                self.v.insert(tok.content or "", *base, *active)

    def _code(self, language: str, code: str) -> None:
        code = code.rstrip("\n")
        head = self.v.tag("codehead")
        self.v.insert(f"{language or 'code'}  ", head)
        self.v.embed(_copy_button(code))
        self.v.insert("\n", head)
        source = GtkSource.Buffer()
        lang_id = markdown.LANGUAGE_ALIASES.get(language.lower(), language.lower()) if language else ""
        lang = GtkSource.LanguageManager.get_default().get_language(lang_id) if lang_id else None
        block = self.v.tag("codeblock")
        if lang:
            source.set_language(lang)
            source.set_style_scheme(markdown.style_scheme())
            source.set_highlight_syntax(True)
            source.set_text(code)
            source.ensure_highlight(source.get_start_iter(), source.get_end_iter())
            it = source.get_start_iter()
            while not it.is_end():
                nxt = it.copy()
                if not nxt.forward_to_tag_toggle(None):
                    nxt = source.get_end_iter()
                extra = [t for tag in it.get_tags() for t in self.v._color_tag(tag)]
                self.v.insert(source.get_text(it, nxt, True), block, *extra)
                it = nxt
        else:
            self.v.insert(code, block)
        self.v.insert("\n", block, self.v.tag("codeend"))

    @staticmethod
    def _table_end(tokens, start: int) -> int:
        for j in range(start, len(tokens)):
            if tokens[j].type == "table_close":
                return j
        return len(tokens) - 1


def _copy_button(code: str) -> Gtk.Button:
    button = Gtk.Button(tooltip_text="Copy code")
    button.add_css_class("flat")
    button.add_css_class("code-copy")
    box = Gtk.Box(spacing=6)
    icon = Gtk.Image.new_from_icon_name("edit-copy-symbolic")
    label = Gtk.Label(label="Copy")
    box.append(icon)
    box.append(label)
    button.set_child(box)
    button.update_property([Gtk.AccessibleProperty.LABEL], ["Copy code"])

    def copy(b):
        b.get_clipboard().set(code)
        icon.set_from_icon_name("object-select-symbolic")
        label.set_label("Copied")
        GLib.timeout_add(1400, lambda: (icon.set_from_icon_name("edit-copy-symbolic"), label.set_label("Copy")) and False)

    button.connect("clicked", copy)
    return button


def _table_from(tokens) -> Gtk.Widget:
    rows: list[list[str]] = []
    header_rows = 0
    in_head = False
    current: list[str] | None = None
    for tok in tokens:
        if tok.type == "thead_open":
            in_head = True
        elif tok.type == "thead_close":
            in_head = False
        elif tok.type == "tr_open":
            current = []
        elif tok.type == "tr_close" and current is not None:
            rows.append(current)
            header_rows += 1 if in_head else 0
        elif tok.type == "inline" and current is not None:
            current.append(markdown.inline_markup(tok.children))
    width = max((len(r) for r in rows), default=0)
    return markdown.table_widget([r + [""] * (width - len(r)) for r in rows], header_rows)
