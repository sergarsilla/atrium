"""Markdown as selectable text documents.

Prose (paragraphs, headings, lists, quotes) between two block widgets is one
read-only Gtk.TextView, so a selection spans it across line breaks and list items,
Ctrl+A selects it and Ctrl+C copies it. Code blocks and tables stay the dedicated
widgets (highlighting, Copy button, grid), placed between those documents and
indented when they belong to a list item. Raw HTML is never interpreted; only
http(s) links are clickable.
"""

from __future__ import annotations

from gi.repository import Gdk, Gtk, Pango

from . import markdown

INLINE_CODE_BG = "rgba(128,128,128,0.18)"
LINK_COLOR = "#4a8ce0"
LIST_STEP = 20  # px of indentation per nesting level
BULLETS = ("•", "◦", "▪")


def _rgba(spec: str) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.parse(spec)
    return color


class DocumentView(Gtk.TextView):
    """One stretch of prose as a single text buffer."""

    def __init__(self):
        super().__init__(
            editable=False,
            cursor_visible=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            hexpand=True,
            pixels_inside_wrap=3,
        )
        self.add_css_class("md-document")
        self._links: dict[Gtk.TextTag, str] = {}
        self._hangs: dict[tuple[int, str], Gtk.TextTag] = {}
        buffer = self.get_buffer()
        buffer.create_tag("p", pixels_below_lines=12)
        buffer.create_tag("h1", weight=700, scale=1.45, pixels_above_lines=10, pixels_below_lines=8)
        buffer.create_tag("h2", weight=700, scale=1.25, pixels_above_lines=10, pixels_below_lines=6)
        buffer.create_tag("h3", weight=700, scale=1.1, pixels_above_lines=8, pixels_below_lines=4)
        buffer.create_tag("b", weight=700)
        buffer.create_tag("i", style=Pango.Style.ITALIC)
        buffer.create_tag("s", strikethrough=True)
        buffer.create_tag("code", family="monospace", scale=0.9, background_rgba=_rgba(INLINE_CODE_BG))
        buffer.create_tag("quote", left_margin=16, style=Pango.Style.ITALIC, pixels_below_lines=10)
        buffer.create_tag("item", pixels_below_lines=6)
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        click.connect("released", self._on_click)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        self.add_controller(motion)
        # Bullet widths depend on the final font, known once the view is styled.
        self.connect("map", lambda *_: self._apply_hangs())

    def reset(self) -> "DocumentView":
        """Empty the buffer for reuse. A reused view keeps its laid-out size, while a new one
        starts from a much smaller estimate (that made streaming replies jump)."""
        buffer = self.get_buffer()
        buffer.set_text("")
        table = buffer.get_tag_table()
        for tag in self._links:
            table.remove(tag)
        self._links.clear()
        return self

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

    def hang_tag(self, depth: int, prefix: str, continuation: bool = False) -> Gtk.TextTag:
        """Hanging indent: wrapped lines start where the text after the bullet starts."""
        key = (depth, prefix, continuation)
        if key not in self._hangs:
            self._hangs[key] = self.get_buffer().create_tag(None)
            self._apply_hang(key)
        return self._hangs[key]

    def _apply_hang(self, key: tuple[int, str, bool]) -> None:
        depth, prefix, continuation = key
        width = self.create_pango_layout(prefix).get_pixel_size()[0] if prefix else 0
        tag = self._hangs[key]
        tag.set_property("left-margin", LIST_STEP * (depth - 1) + width + 4)
        tag.set_property("indent", 0 if continuation else -width)

    def _apply_hangs(self) -> None:
        for key in self._hangs:
            self._apply_hang(key)

    def trim(self) -> None:
        buffer = self.get_buffer()
        end = buffer.get_end_iter()
        start = end.copy()
        while start.backward_char() and start.get_char() == "\n":
            pass
        if not start.is_end() and start.get_char() != "\n":
            start.forward_char()
        if start.compare(end) < 0:
            buffer.delete(start, end)

    def _link_at(self, x: float, y: float) -> str | None:
        bx, by = self.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        found, it = self.get_iter_at_location(bx, by)
        if not found:
            return None
        return next((self._links[t] for t in it.get_tags() if t in self._links), None)

    def _on_click(self, _gesture, _n, x, y) -> None:
        if not self.get_buffer().get_has_selection():
            href = self._link_at(x, y)
            if href:
                markdown.open_link(self, href)

    def _on_motion(self, _controller, x, y) -> None:
        self.set_cursor_from_name("pointer" if self._link_at(x, y) else "text")


def split_blocks(text: str) -> list[str]:
    """Top-level Markdown blocks (paragraph, list, code block, table...) as source slices."""
    lines = text.splitlines(keepends=True)
    starts = sorted({t.map[0] for t in markdown._parser.parse(text) if t.level == 0 and t.map and t.nesting >= 0})
    if not starts:
        return [text]
    starts[0] = 0
    return ["".join(lines[a:b]) for a, b in zip(starts, starts[1:] + [len(lines)])]


class Document(Gtk.Box):
    """A whole reply: prose documents with code blocks and tables between them."""

    def __init__(self, text: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("md-flow")
        self.text = ""
        self.set_markdown(text)

    def set_markdown(self, text: str) -> None:
        self.text = text or ""
        # Build the new content before dropping the old one: removing first collapses the
        # height for a frame and the chat scroll jumps back.
        old = []
        child = self.get_first_child()
        while child:
            old.append(child)
            child = child.get_next_sibling()
        reusable = [w for w in old if isinstance(w, DocumentView)]
        try:
            _Writer(self, reusable).write(markdown._parser.parse(self.text))
        except Exception:  # a renderer bug must never lose the reply text
            child = old[-1].get_next_sibling() if old else self.get_first_child()
            while child:
                nxt = child.get_next_sibling()
                self.remove(child)
                child = nxt
            view = DocumentView()
            view.insert(self.text)
            self.append(view)
        for widget in old:
            if widget not in reused_views(self):
                self.remove(widget)

    def documents(self) -> list[DocumentView]:
        out = []
        child = self.get_first_child()
        while child:
            if isinstance(child, DocumentView):
                out.append(child)
            child = child.get_next_sibling()
        return out


def reused_views(box: Document) -> set:
    return getattr(box, "_reused", set())


class _Writer:
    def __init__(self, box: Document, reusable: list | None = None):
        self.box = box
        self.reusable = list(reusable or [])
        box._reused = set()
        self.current: DocumentView | None = None
        self.lists: list[list] = []  # [ordered, next number]
        self.quote = 0
        self.prefixes: dict[int, str] = {}  # current bullet per depth, for continuation paragraphs

    # ---- target ---------------------------------------------------------

    def view(self) -> DocumentView:
        if self.current is None:
            if self.reusable:
                self.current = self.reusable.pop(0).reset()
                self.box._reused.add(self.current)
                last = self.box.get_last_child()
                if last is not self.current:
                    self.box.reorder_child_after(self.current, last)
            else:
                self.current = DocumentView()
                self.box.append(self.current)
        return self.current

    def flush(self) -> None:
        if self.current is not None:
            self.current.trim()
            self.current = None

    def block(self, widget: Gtk.Widget) -> None:
        self.flush()
        widget.set_margin_start(LIST_STEP * len(self.lists))
        self.box.append(widget)

    def newline(self) -> None:
        buffer = self.view().get_buffer()
        if buffer.get_char_count() and not buffer.get_end_iter().starts_line():
            self.view().insert("\n")

    # ---- tokens ---------------------------------------------------------

    def write(self, tokens) -> None:
        bullet = None
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            kind = tok.type
            if kind in ("bullet_list_open", "ordered_list_open"):
                self.lists.append([kind == "ordered_list_open", int(tok.attrGet("start") or 1)])
            elif kind in ("bullet_list_close", "ordered_list_close"):
                self.lists.pop()
            elif kind == "list_item_open":
                ordered, number = self.lists[-1]
                bullet = f"{number}." if ordered else BULLETS[(len(self.lists) - 1) % len(BULLETS)]
                self.prefixes[len(self.lists)] = bullet + " "
                self.lists[-1][1] = number + 1
            elif kind == "blockquote_open":
                self.quote += 1
            elif kind == "blockquote_close":
                self.quote -= 1
            elif kind == "heading_open":
                self.newline()
                level = {"h1": "h1", "h2": "h2"}.get(tok.tag, "h3")
                view = self.view()
                self._inline(tokens[i + 1].children, [view.tag(level)])
                view.insert("\n", view.tag(level))
                i += 2
            elif kind == "paragraph_open":
                self.newline()
                view = self.view()
                tags = []
                if self.lists:
                    tags.append(view.hang_tag(len(self.lists), self.prefixes.get(len(self.lists), "")))
                    tags.append(view.tag("item"))
                else:
                    tags.append(view.tag("p"))
                if self.quote:
                    tags.append(view.tag("quote"))
                if bullet:
                    view.insert(bullet + " ", *tags)
                    bullet = None
                elif self.lists:
                    # A continuation paragraph: no bullet, but a zero-width hang keeps the text aligned.
                    tags[0] = view.hang_tag(len(self.lists), self.prefixes.get(len(self.lists), ""), continuation=True)
                self._inline(tokens[i + 1].children, tags)
                view.insert("\n", *tags)
                i += 2
            elif kind in ("fence", "code_block"):
                language = (tok.info or "").strip().split(" ")[0]
                self.block(markdown.code_block(tok.content, language, runnable=True))
            elif kind == "table_open":
                end = next((j for j in range(i, len(tokens)) if tokens[j].type == "table_close"), len(tokens) - 1)
                self.block(_table_from(tokens[i:end + 1]))
                i = end
            elif kind == "hr":
                self.block(Gtk.Separator(margin_top=4, margin_bottom=4))
            elif kind == "html_block":
                self.newline()
                self.view().insert(tok.content, self.view().tag("p"))
            i += 1
        self.flush()

    def _inline(self, children, base) -> None:
        view = self.view()
        active: list[Gtk.TextTag] = []
        links: list[Gtk.TextTag | None] = []
        styles = {"strong": "b", "em": "i", "s": "s"}
        for tok in children or []:
            kind = tok.type
            if kind == "text":
                view.insert(tok.content, *base, *active)
            elif kind == "code_inline":
                view.insert(tok.content, *base, *active, view.tag("code"))
            elif kind in ("softbreak", "hardbreak"):
                view.insert("\n", *base)
            elif kind.endswith("_open") and kind[:-5] in styles:
                active.append(view.tag(styles[kind[:-5]]))
            elif kind.endswith("_close") and kind[:-6] in styles:
                tag = view.tag(styles[kind[:-6]])
                if tag in active:
                    active.remove(tag)
            elif kind == "link_open":
                tag = view.link_tag(tok.attrGet("href") or "")
                links.append(tag)
                if tag:
                    active.append(tag)
            elif kind == "link_close":
                tag = links.pop() if links else None
                if tag in active:
                    active.remove(tag)
            elif kind == "image":
                view.insert(f"[image: {tok.content or tok.attrGet('src') or ''}]", *base, *active)
            else:
                view.insert(tok.content or "", *base, *active)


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
