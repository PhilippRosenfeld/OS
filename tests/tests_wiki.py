"""The wiki: its pages, the wiki command and the window that browses them."""

from unittest.mock import patch

import pyglet
import pytest
from PIL import Image

from horus.apps.wiki import pages as wiki_pages
from horus.apps.wiki.pages import START_PAGE, Page, load_pages, ordered, search
from horus.apps.wiki.window import LINK_COLOR, MAX_QUERY, WikiWindow
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.hardware.spec import HardwareSpec
from horus.kernel.commands import cmd_net  # noqa: F401 -- registers the wiki command
from horus.kernel.kernel import Kernel
from horus.kernel.registry import registry
from horus.network.hosts import Firewall, FirewallRule, HostTable, Service
from horus.network.netd import NetDaemon
from horus.network.port_table import PortTable
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.session.context import Context
from horus.session.user import UserRole
from horus.ui.screen_manager import ScreenManager

key = pyglet.window.key

PAGES = {
    "index": "Welcome\n\nStart with [[networking]] and [[firewall]].\nA dead one: [[gone]].\n",
    "networking": "Networking\n\nHosts live in subnets. Back to the [[index]].\n",
    "firewall": ("Firewall\n\nRules decide. See [[networking]].\n\n"
                 + "".join(f"Rule {number}: allow or deny.\n" for number in range(1, 31))
                 + "\nBack to the [[index]].\n"),
    "plain": "Plain\n\nNo links here, only a subnet word.\n",
}


@pytest.fixture(autouse=True)
def no_clock():
    with patch("pyglet.clock.schedule_interval"), patch("pyglet.clock.unschedule"):
        yield


@pytest.fixture
def wiki_dir(tmp_path, monkeypatch):
    """A small wiki for the host "wiki" instead of the shipped one; returns its folder."""
    folder = tmp_path / "wiki"
    folder.mkdir()
    for name, text in PAGES.items():
        (folder / f"{name}.txt").write_text(text, encoding="utf-8")
    monkeypatch.setattr(wiki_pages, "WIKI_DIR", tmp_path)
    return folder


def full_text(buffer):
    return "\n".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))


# --- the pages ---

def test_a_page_is_a_title_line_followed_by_its_text(wiki_dir):
    pages = load_pages("wiki")
    assert set(pages) == set(PAGES)
    assert pages["index"].name == "index" and pages["index"].title == "Welcome"
    assert pages["index"].text == "Start with [[networking]] and [[firewall]].\nA dead one: [[gone]]."


def test_links_are_listed_once_in_order_of_appearance(wiki_dir):
    (wiki_dir / "odd.txt").write_text("Odd\n\n[[b]] [[a]] [[b]] [[Not A Link]] [[UPPER]] [x] [[ok-1_x]]", encoding="utf-8")
    pages = load_pages("wiki")
    assert pages["index"].links == ("networking", "firewall", "gone")  # a name without a page is still a link
    assert pages["odd"].links == ("b", "a", "ok-1_x")
    assert pages["plain"].links == ()


def test_a_file_without_a_title_is_named_after_its_file(wiki_dir):
    (wiki_dir / "empty.txt").write_text("", encoding="utf-8")
    (wiki_dir / "notes.md").write_text("Ignored\n\ntext", encoding="utf-8")
    (wiki_dir / "folder.txt").mkdir()
    pages = load_pages("wiki")
    assert pages["empty"] == Page(name="empty", title="empty", text="")
    assert "notes" not in pages and "folder" not in pages


@pytest.mark.parametrize("host", ["nowhere", "", "..", "../wiki", "wiki/..", "a/b"])
def test_a_host_has_only_the_wiki_in_its_own_folder(wiki_dir, host):
    assert load_pages(host) == {}


def test_search_finds_pages_by_title_or_text_ignoring_case(wiki_dir):
    pages = load_pages("wiki")
    assert [p.name for p in search(pages, "SUBNET")] == ["networking", "plain"]   # by title: Networking, Plain
    assert [p.name for p in search(pages, " firewall ")] == ["firewall", "index"]  # in its title, in a text
    assert search(pages, "nothing like it") == []
    assert search(pages, "") == [] and search(pages, "   ") == []


def test_the_list_starts_with_the_start_page_then_goes_by_title(wiki_dir):
    assert [p.name for p in ordered(load_pages("wiki"))] == ["index", "firewall", "networking", "plain"]
    (wiki_dir / "index.txt").unlink()
    assert [p.name for p in ordered(load_pages("wiki"))] == ["firewall", "networking", "plain"]
    assert START_PAGE == "index"


def test_the_shipped_wiki_has_a_start_page_and_no_dead_links():
    pages = load_pages("wiki")
    assert START_PAGE in pages
    assert [(page.name, link) for page in pages.values() for link in page.links if link not in pages] == []


# --- the wiki command ---

class Setup:
    """The main shell's commands against default hardware and hosts, with netd running."""

    def __init__(self):
        bus = EventBus()
        self.buffer = ScreenBuffer(100, 30)
        self.processes = ProcessTable(events=bus)
        self.processes.add_process(Process(name="netd", pid=0, owner="root"))
        self.ports = PortTable(self.processes, events=bus)
        self.hosts = HostTable()
        self.hardware = HardwareSpec()
        self.screens = ScreenManager()
        self.netd = NetDaemon(self.hardware, self.processes, hosts=self.hosts, port_table=self.ports)
        self.ctx = Context(session_id="s", user="root", cwd="/", screen=self.buffer, screens=self.screens,
                           events=bus, process_table=self.processes, port_table=self.ports,
                           host_table=self.hosts, hardware=self.hardware, netd=self.netd)
        self.kernel = Kernel(registry=registry, bus=bus)

    def run(self, line):
        self.kernel.execute(line, self.ctx)
        return full_text(self.buffer)

    @property
    def wiki_host(self):
        return self.hosts.get_host("wiki")


@pytest.fixture
def setup(wiki_dir):
    return Setup()


class Browser:
    """The wiki window as the player drives it: through its window manager."""

    def __init__(self, setup):
        setup.run("wiki")
        self.setup = setup
        self.manager = setup.screens.active
        self.window = self.manager.focused

    def key(self, symbol, modifiers=0):
        self.manager.handle_key(symbol, modifiers)

    def type(self, text):
        self.manager.handle_text(text)

    def motion(self, motion):
        self.manager.handle_motion(motion)

    def enter(self):
        self.manager.handle_enter()

    def tab(self, shift=False):
        self.key(key.TAB, key.MOD_SHIFT if shift else 0)

    def back(self):
        self.motion(key.MOTION_BACKSPACE)

    @property
    def page(self):
        return self.window.page.name if self.window.page is not None else None

    @property
    def marked(self):
        return self.window.links[self.window.link] if self.window.link is not None else None

    @property
    def text(self):
        return full_text(self.window.surface)

    @property
    def list_text(self):
        """What the page list shows."""
        x, y, _, _ = self.window.content_rect
        surface = self.window.surface
        return "\n".join("".join(surface.get_cell(c, r).char for c in range(x, x + self.window._list_width))
                         for r in range(y, y + self.window._rows))

    def row_of(self, text):
        """The row of the window's surface where `text` is written."""
        surface = self.window.surface
        return next(row for row in range(surface.rows)
                    if text in "".join(surface.get_cell(c, row).char for c in range(surface.cols)))

    def cell_of(self, link):
        """The cell where `[[link]]` starts in the reader."""
        surface = self.window.surface
        for row in range(surface.rows):
            line = "".join(surface.get_cell(c, row).char for c in range(surface.cols))
            column = line.find(f"[[{link}]]")
            if column != -1:
                return surface.get_cell(column, row)
        raise AssertionError(f"[[{link}]] is not on the screen:\n{self.text}")


@pytest.fixture
def browser(setup):
    return Browser(setup)


def test_wiki_opens_the_wiki_of_the_host_in_a_window(setup):
    out = setup.run("wiki")
    window = setup.screens.active.focused
    assert "Opening the wiki (192.168.1.100)..." in out
    assert isinstance(window, WikiWindow) and window.title == "Wiki"
    assert setup.processes.get_process(window.pid).name == "wiki"


def test_the_connection_is_listed_while_the_window_is_open(browser):
    [connection] = browser.setup.ports.connections()
    assert (connection.dest_ip, connection.dest_port, connection.pid) == ("192.168.1.100", 80, browser.window.pid)
    assert connection.source_ip == browser.setup.hardware.motherboard.network_interfaces[0].ip_address


def test_closing_the_window_ends_its_process_and_connection(browser):
    pid = browser.window.pid
    browser.key(key.ESCAPE)
    assert not browser.window.is_open
    assert browser.setup.ports.connections() == []
    assert browser.setup.processes.get_process(pid) is None


def test_killing_the_process_closes_window_and_connection(browser):
    browser.setup.processes.remove_process(browser.window.pid, user="root", role=UserRole.ROOT)
    assert not browser.window.is_open
    assert browser.setup.ports.connections() == []


def test_every_wiki_window_has_its_own_connection(setup):
    first, second = Browser(setup), Browser(setup)
    assert first.window is not second.window and len(setup.ports.connections()) == 2
    second.key(key.ESCAPE)
    assert [c.pid for c in setup.ports.connections()] == [first.window.pid]


def test_wiki_takes_no_arguments(setup):
    assert "unrecognized arguments: wiki" in setup.run("wiki wiki")
    assert setup.screens.active is None
    assert "usage: wiki" in setup.run("wiki --help") and setup.screens.active is None


def go_offline(setup):
    setup.wiki_host.online = False


def cut_the_cable(setup):
    setup.hardware.motherboard.network_interfaces[0].enabled = False


def block_outgoing(setup):
    setup.netd.add_firewall_rule(FirewallRule("tcp", 80, "deny", direction="out"))


def drop_incoming(setup):
    setup.wiki_host.firewall = Firewall(rules=(FirewallRule("tcp", 80, "deny"),))


def reject_incoming(setup):
    setup.wiki_host.firewall = Firewall(rules=(FirewallRule("tcp", 80, "reject"),))


def serve_ftp_instead(setup):
    setup.wiki_host.services = (Service(protocol="tcp", port=80, name="ftp"),)


def stop_the_service(setup):
    setup.wiki_host.services = ()


def stop_netd(setup):
    pid = next(p.pid for p in setup.processes.list_processes() if p.name == "netd")
    setup.processes.remove_process(pid, user="root", role=UserRole.ROOT)


@pytest.mark.parametrize("fault, message", [
    (go_offline, "wiki: host 'wiki' does not respond"),
    (cut_the_cable, "wiki: eth0 is down"),
    (block_outgoing, "wiki: connection to 'wiki' port 80 timed out"),
    (drop_incoming, "wiki: connection to 'wiki' port 80 timed out"),
    (reject_incoming, "wiki: port 80 on 'wiki' is closed"),
    (stop_the_service, "wiki: port 80 on 'wiki' is closed"),
    (serve_ftp_instead, "wiki: port 80 on 'wiki' is ftp, not http"),
    (stop_netd, "Error: netd is not running."),
])
def test_a_wiki_that_cannot_be_reached_opens_no_window(setup, fault, message):
    fault(setup)
    assert message in setup.run("wiki")
    assert setup.screens.active is None and setup.ports.connections() == []


def test_an_open_wiki_shows_no_page_while_the_interface_is_down(setup):
    browser = Browser(setup)
    browser.tab()  # marks the first link of the start page
    eth0 = setup.hardware.motherboard.network_interfaces[0]

    eth0.enabled = False
    browser.window.update(0)
    assert "Not reachable: eth0 is down." in browser.text and "Start with" not in browser.text
    browser.enter()  # the marked link leads nowhere now
    assert browser.page == "index"

    eth0.enabled = True
    browser.window.update(0)
    assert "Start with" in browser.text and "Not reachable" not in browser.text


def test_a_host_without_pages_serves_no_wiki(setup, tmp_path, monkeypatch):
    monkeypatch.setattr(wiki_pages, "WIKI_DIR", tmp_path / "empty")
    assert "wiki: wiki serves no wiki" in setup.run("wiki")
    assert setup.screens.active is None and setup.ports.connections() == []


# --- the window: the list and the reader ---

def test_the_window_opens_on_the_start_page_with_all_pages_listed(browser):
    assert [page.name for page in browser.window.visible] == ["index", "firewall", "networking", "plain"]
    assert browser.page == "index"
    text = browser.text
    assert "wiki [192.168.1.100]" in text and "4 pages" in text
    assert "Welcome" in text and "Firewall" in text and "Networking" in text and "Plain" in text
    assert "Start with [[networking]] and [[firewall]]." in text


def test_the_header_shows_the_host_on_the_left_and_the_page_count_in_the_right_corner(browser):
    header = browser.text.splitlines()[1]
    assert header.startswith("| wiki [192.168.1.100]") and header.endswith("4 pages |")
    browser.window.resize(60, 20)
    assert browser.text.splitlines()[1].endswith("4 pages |")
    browser.window.resize(26, 12)  # no room for the count: it must not run into the host
    assert browser.text.splitlines()[1] == "| wiki [192.168.1.100]   |"


def test_the_selected_page_is_inverted_in_the_list(browser):
    surface = browser.window.surface
    x, y, _, _ = browser.window.content_rect
    assert surface.get_cell(x + 1, y).bg_color == surface.default_fg and surface.get_cell(x + 1, y + 1).bg_color != surface.default_fg
    browser.motion(key.MOTION_DOWN)
    assert surface.get_cell(x + 1, y + 1).bg_color == surface.default_fg and surface.get_cell(x + 1, y).bg_color != surface.default_fg


def test_up_and_down_pick_a_page_and_stop_at_the_ends(browser):
    browser.motion(key.MOTION_UP)
    assert browser.page == "index"
    browser.motion(key.MOTION_DOWN)
    assert browser.page == "firewall" and "Rules decide." in browser.text
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_DOWN)
    assert browser.page == "plain" and "only a subnet word." in browser.text


def test_page_up_and_down_scroll_a_long_page_and_stop_at_the_ends(browser):
    browser.motion(key.MOTION_DOWN)  # firewall
    assert "Rule 1:" in browser.text and "Rule 30:" not in browser.text
    browser.motion(key.MOTION_NEXT_PAGE)
    assert browser.window.scroll > 0 and "Rule 1:" not in browser.text
    for _ in range(10):
        browser.motion(key.MOTION_NEXT_PAGE)
    last = browser.window.scroll
    assert "Rule 30:" in browser.text and "Back to the [[index]]." in browser.text
    browser.motion(key.MOTION_NEXT_PAGE)
    assert browser.window.scroll == last
    for _ in range(10):
        browser.motion(key.MOTION_PREVIOUS_PAGE)
    assert browser.window.scroll == 0


def test_another_page_starts_at_its_top(browser):
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_NEXT_PAGE)
    browser.motion(key.MOTION_UP)
    browser.motion(key.MOTION_DOWN)
    assert browser.window.scroll == 0 and "Rule 1:" in browser.text


def test_a_window_that_grows_keeps_the_scroll_within_the_page(browser):
    browser.motion(key.MOTION_DOWN)
    for _ in range(10):
        browser.motion(key.MOTION_NEXT_PAGE)
    assert browser.window.scroll == 12
    browser.window.resize(100, 35)  # taller: less to scroll, so the scroll has to follow
    assert browser.window.scroll == len(browser.window._reader_lines()) - browser.window._rows < 12
    assert "Back to the [[index]]." in browser.text
    browser.window.resize(40, 12)  # narrow: the list gets a third, long lines wrap
    assert "Firewall" in browser.text


# --- the window: links ---

def test_tab_marks_the_links_in_turn_and_wraps_around(browser):
    assert browser.marked is None
    browser.tab()
    assert browser.marked == "networking"
    browser.tab()
    browser.tab()
    assert browser.marked == "gone"
    browser.tab()
    assert browser.marked == "networking"


def test_shift_tab_marks_backwards_starting_with_the_last_link(browser):
    browser.tab(shift=True)
    assert browser.marked == "gone"
    browser.tab(shift=True)
    assert browser.marked == "firewall"


def test_the_marked_link_is_inverted_and_the_others_colored(browser):
    browser.tab()
    surface = browser.window.surface
    assert browser.cell_of("networking").fg_color == surface.default_bg
    assert browser.cell_of("networking").bg_color == surface.default_fg
    assert browser.cell_of("firewall").fg_color == LINK_COLOR


def test_tab_scrolls_the_marked_link_into_view(browser):
    browser.motion(key.MOTION_DOWN)  # firewall: [[networking]] at the top, [[index]] at the end
    assert "[[index]]" not in browser.text
    browser.tab(shift=True)
    assert browser.marked == "index" and "[[index]]" in browser.text and browser.window.scroll > 0
    browser.tab()
    assert browser.marked == "networking" and "[[networking]]" in browser.text


def test_enter_follows_the_marked_link_and_backspace_goes_back(browser):
    browser.tab()
    browser.enter()
    assert browser.page == "networking" and "Hosts live in subnets." in browser.text
    assert browser.marked is None and browser.window.scroll == 0  # a new page starts clean
    browser.tab()
    assert browser.marked == "index"
    browser.enter()
    assert browser.page == "index"
    browser.back()
    assert browser.page == "networking"
    browser.back()
    assert browser.page == "index"
    browser.back()  # nowhere to go back to
    assert browser.page == "index"


def test_a_followed_page_is_selected_in_the_list(browser):
    browser.tab(shift=True)
    browser.tab(shift=True)  # firewall
    browser.enter()
    assert browser.page == "firewall" and browser.window.selected == 1


def test_a_link_to_a_missing_page_says_so_and_backspace_returns(browser):
    browser.tab(shift=True)
    assert browser.marked == "gone"
    browser.enter()
    assert browser.window.missing == "gone" and "Not found: gone" in browser.text
    assert "Start with" not in browser.text
    browser.tab()  # the page behind it has links, but none can be marked while it is hidden
    assert browser.marked is None
    browser.back()
    assert browser.window.missing is None and browser.page == "index" and "Start with" in browser.text


def test_picking_a_page_from_the_list_leaves_the_not_found_message(browser):
    browser.tab(shift=True)
    browser.enter()
    browser.motion(key.MOTION_UP)  # already the first page: the message goes anyway
    assert browser.window.missing is None and browser.page == "index" and "Start with" in browser.text
    browser.tab(shift=True)
    browser.enter()
    browser.motion(key.MOTION_DOWN)
    assert browser.window.missing is None and browser.page == "firewall"
    browser.back()  # the list is not a link: there is nothing to go back to
    assert browser.page == "firewall"


def test_the_list_forgets_where_the_links_led_from(browser):
    browser.tab()
    browser.enter()           # index -> networking
    browser.motion(key.MOTION_DOWN)
    browser.back()
    assert browser.page == "plain"


def test_keys_without_a_target_change_nothing(browser):
    browser.enter()            # no link marked
    browser.back()             # no history
    browser.type("x")          # text outside a search
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_DOWN)  # plain has no links
    browser.tab()
    browser.tab(shift=True)
    browser.enter()
    assert browser.page == "plain" and browser.marked is None and browser.window.query is None


# --- the window: search ---

def test_search_narrows_the_list_while_typing(browser):
    browser.type("+")
    assert browser.window.typing and browser.window.query == ""
    assert "Search: " in browser.text and len(browser.window.visible) == 4
    browser.type("sub")
    assert [page.name for page in browser.window.visible] == ["networking", "plain"]
    browser.type("net")
    assert [page.name for page in browser.window.visible] == ["networking", "plain"]  # "sub" and "net" typed one after the other
    assert browser.page == "networking" and "Search: subnet" in browser.text


def test_search_shows_the_pages_it_found_and_selects_the_first(browser):
    browser.type("+")
    browser.type("subnet")
    assert [page.name for page in browser.window.visible] == ["networking", "plain"]
    assert browser.page == "networking" and "Hosts live in subnets." in browser.text
    browser.motion(key.MOTION_DOWN)
    assert browser.page == "plain"
    assert "Firewall" not in browser.list_text and "Plain" in browser.list_text


def test_the_cursor_sits_behind_the_search_text_only_while_typing(browser):
    assert browser.window.cursor() is None
    browser.type("+")
    browser.type("ab")
    x, _, _, _ = browser.window.content_rect
    assert browser.window.cursor() == (x + len("Search: ") + 2, browser.row_of("Search: ab"))
    browser.enter()
    assert browser.window.cursor() is None


def test_enter_ends_the_typing_and_keeps_the_results(browser):
    browser.type("+")
    browser.type("subnet")
    browser.enter()
    assert not browser.window.typing and browser.window.query == "subnet"
    assert "Search: subnet   2 found" in browser.text and " clear " in browser.text
    browser.type("x")  # no longer typing
    assert browser.window.query == "subnet"
    browser.motion(key.MOTION_DOWN)
    assert browser.page == "plain"


def test_backspace_edits_the_search_and_widens_the_results(browser):
    browser.type("+")
    browser.type("subnetx")
    assert browser.window.visible == [] and browser.page is None
    assert "No page matches 'subnetx'." in browser.text
    browser.back()
    assert [page.name for page in browser.window.visible] == ["networking", "plain"]
    for _ in range(6):
        browser.back()
    assert browser.window.query == "" and len(browser.window.visible) == 4 and browser.window.typing


def test_escape_clears_the_search_and_keeps_the_page_that_was_shown(browser):
    browser.type("+")
    browser.type("subnet")
    browser.enter()
    browser.motion(key.MOTION_DOWN)  # plain
    browser.key(key.ESCAPE)
    assert browser.window.is_open and browser.window.query is None
    assert len(browser.window.visible) == 4 and browser.page == "plain"
    assert "Search:" not in browser.text


def test_escape_while_typing_also_clears_the_search(browser):
    browser.type("+")
    browser.type("sub")
    browser.key(key.ESCAPE)
    assert browser.window.is_open and not browser.window.typing and browser.window.query is None
    browser.key(key.ESCAPE)  # no search left: this one closes
    assert not browser.window.is_open


def test_escape_after_a_search_without_results_shows_the_start_page_again(browser):
    browser.type("+")
    browser.type("zzz")
    browser.key(key.ESCAPE)
    assert browser.page == "index" and browser.window.scroll == 0


def test_a_link_to_a_page_the_search_hides_ends_the_search(browser):
    browser.type("+")
    browser.type("subnet")
    browser.enter()
    browser.tab()
    assert browser.marked == "index"  # networking links back to the start page
    browser.enter()
    assert browser.page == "index" and browser.window.query is None and len(browser.window.visible) == 4


def test_a_link_to_a_page_among_the_results_keeps_the_search(browser):
    browser.type("+")
    browser.type("[[")  # every page with a link
    browser.enter()
    assert [page.name for page in browser.window.visible] == ["firewall", "networking", "index"]
    browser.tab()
    assert browser.marked == "networking"
    browser.enter()
    assert browser.page == "networking" and browser.window.query == "[["
    assert [page.name for page in browser.window.visible] == ["firewall", "networking", "index"]


def test_the_search_text_has_a_limit(browser):
    browser.type("+")
    browser.type("a" * (MAX_QUERY + 10))
    assert len(browser.window.query) == MAX_QUERY
    browser.type("\t\n")  # not printable
    assert len(browser.window.query) == MAX_QUERY


def test_tab_does_not_mark_links_while_typing(browser):
    browser.type("+")
    browser.tab()
    assert browser.marked is None


def test_a_search_empties_the_history(browser):
    browser.tab()
    browser.enter()  # index -> networking
    browser.type("+")
    browser.type("plain")
    browser.key(key.ESCAPE)
    browser.back()  # the way back from networking is gone with the search
    assert browser.page == "plain"


# --- the window: the buttons ---

def bar_cells(browser):
    """Per button of the bar: (the cells of its key, of its label, the cell in the gap behind it)."""
    window, surface = browser.window, browser.window.surface
    x, y, _, height = window.content_rect
    top = y + height - window._bar_rows + (window._status() is not None)
    found = []
    for row, buttons in enumerate(window._button_rows()):
        for column, shortcut, label in buttons:
            start = x + column
            key_cells = [surface.get_cell(start + i, top + row) for i in range(len(shortcut) + 2)]
            label_cells = [surface.get_cell(start + len(shortcut) + 2 + i, top + row) for i in range(len(label) + 2)]
            found.append((key_cells, label_cells, surface.get_cell(start + len(shortcut) + len(label) + 4, top + row)))
    return found


def test_every_key_is_shown_as_a_button_of_its_own(browser):
    text = browser.text
    for shortcut, label in [("Up/Dn", "page"), ("PgUp/Dn", "scroll"), ("Tab", "link"), ("Enter", "open"),
                            ("Bksp", "back"), ("+", "find"), ("Esc", "close")]:
        assert f" {shortcut} " in text and f" {label} " in text
    surface = browser.window.surface
    buttons = bar_cells(browser)
    assert len(buttons) == 7
    for key_cells, label_cells, gap in buttons:
        assert all(cell.bg_color == surface.default_fg and cell.fg_color == surface.default_bg for cell in key_cells)
        assert all(cell.bg_color not in (surface.default_bg, surface.default_fg) for cell in label_cells)
        assert gap.bg_color == surface.default_bg  # the buttons are told apart by a gap


def test_the_buttons_wrap_into_rows_in_a_narrow_window(browser):
    browser.window.resize(40, 14)
    rows = browser.window._button_rows()
    assert len(rows) > 1 and sum(len(row) for row in rows) == 7
    width = browser.window.content_rect[2]
    assert all(row[-1][0] + len(row[-1][1]) + len(row[-1][2]) + 4 <= width for row in rows)
    assert browser.window._rows >= 1
    for label in ("page", "scroll", "link", "open", "back", "find", "close"):
        assert f" {label} " in browser.text
    browser.motion(key.MOTION_NEXT_PAGE)  # scrolling keeps working
    browser.motion(key.MOTION_DOWN)
    assert browser.page == "firewall"


def test_the_buttons_name_what_the_keys_do_right_now(browser):
    assert " close " in browser.text and " clear " not in browser.text
    browser.type("+")
    assert all(f" {label} " in browser.text for label in ("done", "cancel", "erase"))
    assert " scroll " not in browser.text
    browser.type("sub")
    browser.enter()
    assert " clear " in browser.text and " close " not in browser.text and " scroll " in browser.text


def test_the_page_scrolls_with_the_keys_the_buttons_name(browser):
    assert " PgUp/Dn " in browser.text and " scroll " in browser.text
    browser.motion(key.MOTION_DOWN)
    browser.motion(key.MOTION_NEXT_PAGE)
    assert browser.window.scroll > 0


def test_the_window_fills_the_whole_screen_like_the_sys_screens(browser):
    buffer = browser.setup.buffer
    assert browser.window.size == (buffer.cols, buffer.rows)
    assert browser.manager.position_of(browser.window) == (0, 0)
    buffer.resize(120, 40)
    browser.manager._tick(0)  # the manager notices the new grid and re-fits its windows
    assert browser.window.size == (120, 40)


# --- the window: pictures ---

def make_picture(folder, name, width, height):
    Image.new("RGBA", (width, height), (255, 0, 0, 255)).save(folder / f"{name}.png")


@pytest.fixture
def pictures(wiki_dir):
    """Pages with pictures: logo is 4 x 3 cells, banner is wider than the reader, huge taller than the window."""
    make_picture(wiki_dir, "logo", 32, 48)
    make_picture(wiki_dir, "banner", 8 * 90, 16)
    make_picture(wiki_dir, "huge", 8, 16 * 40)
    (wiki_dir / "pictures.txt").write_text(
        "Pictures\n\nBefore\n{{logo}}\nAfter\n" + "".join(f"Line {n}\n" for n in range(40)) + "{{logo}}\nEnd\n",
        encoding="utf-8")
    (wiki_dir / "broken.txt").write_text(
        "Broken\n\n{{gone}}\n{{banner}}\n{{huge}}\n{{..}}\nEnd\n", encoding="utf-8")
    (wiki_dir / "damaged.png").write_bytes(b"not a picture")
    (wiki_dir / "damage.txt").write_text("Damage\n\n{{damaged}}\nEnd\n", encoding="utf-8")


def open_page(browser, name):
    for _ in range(10):
        if browser.page == name:
            return
        browser.motion(key.MOTION_DOWN)
    raise AssertionError(f"no page {name}")


def test_image_path_finds_the_picture_of_a_wiki(pictures, wiki_dir):
    assert wiki_pages.image_path("wiki", "logo") == wiki_dir / "logo.png"
    assert wiki_pages.image_path("wiki", "gone") is None
    assert wiki_pages.image_path("nowhere", "logo") is None
    assert wiki_pages.image_path("wiki", "../wiki/logo") is None  # nothing outside the folder of the page


def test_pictures_may_be_jpegs_and_a_png_comes_first(pictures, setup, wiki_dir):
    Image.new("RGB", (32, 48), (0, 0, 255)).save(wiki_dir / "photo.jpg")
    Image.new("RGB", (16, 16), (0, 0, 255)).save(wiki_dir / "scan.jpeg")
    Image.new("RGB", (16, 16), (0, 0, 255)).save(wiki_dir / "logo.jpg")  # next to logo.png
    assert wiki_pages.image_path("wiki", "photo") == wiki_dir / "photo.jpg"
    assert wiki_pages.image_path("wiki", "scan") == wiki_dir / "scan.jpeg"
    assert wiki_pages.image_path("wiki", "logo") == wiki_dir / "logo.png"
    assert wiki_pages.image_path("wiki", "photo.gif") is None
    (wiki_dir / "gallery.txt").write_text("Gallery\n\nBefore\n{{photo}}\nAfter\n", encoding="utf-8")
    browser = Browser(setup)
    open_page(browser, "gallery")
    assert browser.window.surface.sprites == {(browser.window.content_rect[0] + browser.window._list_width + 2,
                                               browser.row_of("Before") + 1): str(wiki_dir / "photo.jpg")}
    assert browser.row_of("After") == browser.row_of("Before") + 1 + 3


def test_a_picture_line_keeps_as_many_lines_free_as_the_picture_covers(pictures, setup):
    browser = Browser(setup)
    open_page(browser, "pictures")
    window = browser.window
    x, y, _, _ = window.content_rect
    column = x + window._list_width + 2
    sprites = window.surface.sprites
    assert sprites == {(column, browser.row_of("Before") + 1): str(wiki_pages.image_path("wiki", "logo"))}
    assert browser.row_of("After") == browser.row_of("Before") + 1 + 3  # the three lines of the picture in between
    assert "{{logo}}" not in browser.text


def test_a_picture_scrolled_partly_out_of_view_shows_the_rest(pictures, setup):
    browser = Browser(setup)
    open_page(browser, "pictures")
    window = browser.window
    (first, (_, covered)), (last, _) = list(window._reader_layout()[1].items())
    top = window.content_rect[1]

    def drawn(scroll):
        window.scroll = scroll
        window.render()
        return next(iter(window.surface.sprites), None), dict(window.surface.sprite_crops)

    column = window.content_rect[0] + window._list_width + 2
    assert drawn(first) == ((column, top), {})                                # all of it, at the top
    assert drawn(first + 1) == ((column, top), {(column, top): (1, covered - 1)})  # its first line is cut off
    assert drawn(first + covered) == (None, {})                              # all of it is above
    bottom = last + covered - window._rows                                     # its last line is the bottom one
    assert drawn(bottom) == ((column, top + window._rows - covered), {})
    assert drawn(bottom - 1) == ((column, top + window._rows - covered + 1), {(column, top + window._rows - covered + 1): (0, covered - 1)})
    assert drawn(0)[0] == (column, top + first)                              # the other one is still below


def test_the_buttons_stay_at_the_bottom_whatever_a_page_shows(pictures, setup):
    browser = Browser(setup)
    bottom = browser.row_of("close")
    open_page(browser, "pictures")
    assert browser.row_of("close") == bottom


def test_a_picture_that_cannot_be_shown_leaves_a_note(pictures, setup):
    browser = Browser(setup)
    open_page(browser, "broken")
    text = browser.text
    assert "(no picture: gone)" in text
    assert "(picture too big: banner)" in text
    assert "(picture too big: huge)" in text
    assert "{{..}}" in text  # not a name: just text
    assert "End" in text and browser.window.surface.sprites == {}


def test_a_damaged_picture_file_leaves_a_note(pictures, setup):
    browser = Browser(setup)
    open_page(browser, "damage")
    assert "(no picture: damaged)" in browser.text and browser.window.surface.sprites == {}


def test_the_window_manager_shows_the_picture_where_the_window_draws_it(pictures, setup):
    browser = Browser(setup)
    open_page(browser, "pictures")
    left, top = browser.manager.position_of(browser.window)
    assert browser.manager.display.sprites == {(left + col, top + row): name
                                               for (col, row), name in browser.window.surface.sprites.items()}
    assert browser.manager.display.sprites
    browser.motion(key.MOTION_UP)  # a page without pictures
    assert browser.manager.display.sprites == {}


# --- the window: grouped titles ---

@pytest.fixture
def groups(wiki_dir):
    (wiki_dir / "hardware.txt").write_text("Hardware\n\nThe parts.\n", encoding="utf-8")
    (wiki_dir / "cpu.txt").write_text("Hardware: CPU\n\nThe processor.\n", encoding="utf-8")


def list_lines(browser):
    return [line.rstrip() for line in browser.list_text.splitlines()]


def test_the_list_indents_the_pages_of_a_group_instead_of_repeating_its_name(groups, setup):
    browser = Browser(setup)
    lines = list_lines(browser)
    assert " Hardware" in lines and "   CPU" in lines
    assert lines.index("   CPU") == lines.index(" Hardware") + 1
    assert "Hardware: CPU" not in browser.list_text
    open_page(browser, "cpu")
    assert "Hardware: CPU" in browser.text  # the page itself keeps its whole title


def test_a_search_lists_the_whole_titles(groups, setup):
    browser = Browser(setup)
    browser.type("+")
    browser.type("processor")
    assert list_lines(browser)[0] == " Hardware: CPU"
