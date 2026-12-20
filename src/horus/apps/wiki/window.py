"""The wiki window: the pages of a host in a list, the selected one next to it."""

import textwrap

import pyglet

from horus.apps.wiki.pages import LINK, Page, load_pages, ordered, search
from horus.apps.window import Window
from horus.network.connection import Connection
from horus.network.hosts import HostEntry
from horus.session.context import Context

key = pyglet.window.key

LIST_WIDTH = 24
MAX_QUERY = 32
LINK_COLOR = (90, 170, 255)
HINT = "Up/Down page  Tab link  Enter follow  Bksp back  / search  Esc close"
SEARCH_PROMPT = "Search: "


class WikiWindow(Window):
    """Browses the wiki of `host`. It runs as a "wiki" process and holds a
    connection from `source_ip` to the host's `port` as long as it is open.

    Up/Down pick a page from the list, PgUp/PgDn scroll it. Tab / Shift+Tab
    mark the links of the page, Enter follows the marked one and Backspace
    goes back to where the links led from. "/" searches: the list narrows
    to the pages that contain what is typed, Enter ends the typing, Esc
    clears the search -- and, without one, closes the window."""

    def __init__(self, ctx: Context, host: HostEntry, port: int, source_ip: str) -> None:
        super().__init__(ctx, f"Wiki - {host.name}", header_rows=1, close_keys=(), process_name="wiki")
        self.host = host
        self.port = port
        self._source_ip = source_ip
        self._connection: Connection | None = None
        self.pages = load_pages(host.name)
        self.order = ordered(self.pages)    # all pages, as the list shows them
        self.visible = self.order           # what the list shows now: all of them, or what a search found
        self.selected = 0                   # index into `visible`
        self.scroll = 0                     # first visible line of the selected page
        self.link: int | None = None        # the marked one of the page's links
        self.missing: str | None = None     # a followed link whose page does not exist
        self.history: list[str] = []        # the pages links were followed from
        self.query: str | None = None       # None: no search
        self.typing = False                 # the search is still being typed

    @property
    def page(self) -> Page | None:
        return self.visible[self.selected] if self.visible else None

    @property
    def links(self) -> tuple[str, ...]:
        return self.page.links if self.page is not None and self.missing is None else ()

    def on_open(self) -> None:
        ports = self.parent_ctx.port_table
        if ports is not None and self.pid is not None:
            self._connection = ports.open_connection(self._source_ip, self.host.ip, self.port, "tcp", self.pid)

    def on_close(self) -> None:
        if self._connection is not None:
            self.parent_ctx.port_table.close_connection(self._connection)
            self._connection = None

    # --- geometry ---

    @property
    def _list_width(self) -> int:
        return min(LIST_WIDTH, self.content_rect[2] // 3)

    @property
    def _reader_width(self) -> int:
        return max(1, self.content_rect[2] - self._list_width - 2)

    @property
    def _rows(self) -> int:
        """Rows for the list and the reader -- the last row of the content area is the status."""
        return max(1, self.content_rect[3] - 1)

    def _reader_lines(self) -> list[str]:
        """What the reader shows, wrapped to it: the selected page -- its title, a rule, a blank
        line, then its text; every line of the file wraps on its own, so its line breaks stay."""
        if self.missing is not None:
            return [f"Not found: {self.missing}", "", "This wiki has no such page.", "Backspace goes back."]
        page = self.page
        if page is None:
            return [f"No page matches '{self.query}'."] if self.query else ["No pages."]
        lines = [page.title, "-" * min(len(page.title), self._reader_width), ""]
        for line in page.text.splitlines():
            lines += textwrap.wrap(line, self._reader_width, break_on_hyphens=False) or [""]
        return lines

    def _status(self) -> str:
        if self.typing:
            return f"{SEARCH_PROMPT}{self.query}"
        if self.query is not None:
            return f"{SEARCH_PROMPT}{self.query}   {len(self.visible)} found   Esc: clear"
        return HINT

    def cursor(self) -> tuple[int, int] | None:
        if not self.typing:
            return None
        x, y, _, height = self.content_rect
        return x + len(SEARCH_PROMPT) + len(self.query), y + height - 1

    # --- drawing ---

    def render_header(self) -> None:
        self.header_write(0, 0, f"{self.host.name} [{self.host.ip}]   http, port {self.port}   {len(self.pages)} pages")

    def render_content(self, x: int, y: int, width: int, height: int) -> None:
        rows, list_width = self._rows, self._list_width
        first = max(0, self.selected - rows + 1)
        for row, page in enumerate(self.visible[first:first + rows]):
            text = f" {page.title}"[:list_width].ljust(list_width)
            if first + row == self.selected:
                self.write(x, y + row, text, fg=self.surface.default_bg, bg=self.surface.default_fg)
            else:
                self.write(x, y + row, text)
        for row in range(rows):
            self.write(x + list_width, y + row, "|")

        self._scroll_by(0)  # the window may have got taller since
        marked = self.links[self.link] if self.link is not None else None
        for row, line in enumerate(self._reader_lines()[self.scroll:self.scroll + rows]):
            self._write_linked(x + list_width + 2, y + row, line, marked)
        self.write(x, y + height - 1, self._status())

    def _write_linked(self, col: int, row: int, line: str, marked: str | None) -> None:
        """Writes `line`, its links colored and the marked one inverted."""
        end = 0
        for match in LINK.finditer(line):
            self.write(col + end, row, line[end:match.start()])
            if match.group(1) == marked:
                self.write(col + match.start(), row, match.group(0), fg=self.surface.default_bg, bg=self.surface.default_fg)
            else:
                self.write(col + match.start(), row, match.group(0), fg=LINK_COLOR)
            end = match.end()
        self.write(col + end, row, line[end:])

    # --- what changes the view ---

    def _changed(self) -> None:
        """A different page is shown: from its top, with no link marked."""
        self.scroll, self.link, self.missing = 0, None, None

    def _scroll_by(self, lines: int) -> None:
        last = max(0, len(self._reader_lines()) - self._rows)
        self.scroll = min(max(0, self.scroll + lines), last)

    def _step_link(self, step: int) -> None:
        links = self.links
        if not links:
            return
        self.link = (0 if step > 0 else len(links) - 1) if self.link is None else (self.link + step) % len(links)
        for index, line in enumerate(self._reader_lines()):  # bring the marked one into view
            if f"[[{links[self.link]}]]" in line:
                self.scroll = min(max(self.scroll, index - self._rows + 1), index)
                break

    def _show(self, name: str) -> None:
        """Shows the page `name`, or says there is none."""
        self._changed()
        page = self.pages.get(name)
        if page is None:
            self.missing = name
            return
        if page not in self.visible:  # a search narrows the list: show all of it again
            self.query, self.typing, self.visible = None, False, self.order
        self.selected = self.visible.index(page)

    def _follow(self) -> None:
        self.history.append(self.page.name)
        self._show(self.links[self.link])

    def _refilter(self) -> None:
        self.visible = search(self.pages, self.query) if self.query else self.order
        self.selected = 0
        self.history.clear()
        self._changed()

    def _clear_search(self) -> None:
        name = self.page.name if self.page is not None else None
        self.query, self.typing, self.visible = None, False, self.order
        self.selected = next((index for index, page in enumerate(self.visible) if page.name == name), 0)

    # --- input ---

    def handle_text(self, text: str) -> None:
        if self.typing:
            for char in text:
                if char.isprintable() and len(self.query) < MAX_QUERY:
                    self.query += char
            self._refilter()
        elif text == "/":
            self.query, self.typing = "", True
            self._refilter()
        self.render()

    def handle_motion(self, motion: int) -> None:
        if motion in (key.MOTION_UP, key.MOTION_DOWN) and self.visible:
            step = -1 if motion == key.MOTION_UP else 1
            selected = min(max(0, self.selected + step), len(self.visible) - 1)
            if selected != self.selected or self.missing is not None:
                self.selected = selected
                self.history.clear()
                self._changed()
        elif motion == key.MOTION_PREVIOUS_PAGE:
            self._scroll_by(-(self._rows - 1))
        elif motion == key.MOTION_NEXT_PAGE:
            self._scroll_by(self._rows - 1)
        elif motion == key.MOTION_BACKSPACE:
            if self.typing:
                self.query = self.query[:-1]
                self._refilter()
            elif self.history:
                self._show(self.history.pop())
        self.render()

    def handle_enter(self) -> None:
        if self.typing:
            self.typing = False  # what was found stays in the list
        elif self.link is not None:
            self._follow()
        self.render()

    def handle_key(self, symbol: int, modifiers: int) -> None:
        if symbol == key.ESCAPE:
            if self.query is not None:
                self._clear_search()
            else:
                self.close()
        elif symbol == key.TAB and not self.typing:
            self._step_link(-1 if modifiers & key.MOD_SHIFT else 1)
        self.render()