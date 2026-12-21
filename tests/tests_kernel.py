from unittest.mock import patch

import pyglet
import pytest

from horus.display.colors import NAMED_COLORS
from horus.display.screen_buffer import ScreenBuffer
from horus.events.bus import EventBus
from horus.events.system_log import SystemLog
from horus.events.types import CommandExecutedEvent, PowerUsageCheckedEvent, ProcessKilledEvent, ProcessStartedEvent
from horus.filesystem.backend.memory import InMemoryVFS
from horus.hardware.cooling_system import COOLING_TEMPERATURE_CEILING_CELSIUS
from horus.hardware.spec import HardwareSpec
from horus.kernel.commands.cmd_err import err as err_command
from horus.kernel.commands.cmd_fs import cat, chattr, decrypt, encrypt, ls, rm
from horus.kernel.commands.cmd_menu import horus_menu, open_settings_menu
from horus.kernel.commands.cmd_misc import color, su
from horus.kernel.commands.cmd_proc import kill, ps, top
from horus.kernel.commands.cmd_sys import sys as sys_command
from horus.kernel.commands.cmd_text import cls, echo, man
from horus.kernel.kernel import Kernel
from horus.kernel.registry import Registry
from horus.processes.process import process as Process
from horus.processes.processTable import ProcessTable
from horus.processes.system_reactions import register_system_log, register_system_reactions
from horus.session.context import Context
from horus.session.history import CommandHistory
from horus.session.seed import seed_users
from horus.session.user import UserRegistry
from horus.shell.input_handler import InputHandler
from horus.ui.screen_manager import ScreenManager
from horus.ui.screens.cpu_screen import CpuScreen
from horus.ui.screens.crash_screen import CrashScreen
from horus.ui.screens.detail_screen import DetailScreen
from horus.ui.screens.hardware_screen import HardwareScreen
from horus.ui.screens.menu_screen import MenuScreen
from horus.ui.screens.ram_screen import RamScreen
from horus.ui.screens.settings_screen import SettingScreen
from horus.ui.screens.top_screen import TopScreen


def make_context(cols=20, rows=5):
    buffer = ScreenBuffer(cols, rows)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer)
    return ctx, buffer


def row_text(buffer, row):
    return "".join(buffer.get_cell(c, row).char for c in range(buffer.cols))


def full_text(buffer):
    """Join every row into one string, so assertions don't break if a message happens to wrap."""
    return "".join(row_text(buffer, r) for r in range(buffer.rows))


# --- Registry ---

def test_registry_register_and_lookup():
    reg = Registry()
    def handler(ctx, argv): pass
    reg.register("foo", handler, help_text="does foo")
    assert reg.lookup("foo") is handler
    assert reg.names() == ["foo"]
    assert reg.help_text("foo") == "does foo"


def test_registry_register_stores_category():
    reg = Registry()
    reg.register("foo", lambda ctx, argv: None, category="filesystem")
    assert reg.category("foo") == "filesystem"


def test_registry_register_without_category_defaults_to_none():
    reg = Registry()
    reg.register("foo", lambda ctx, argv: None)
    assert reg.category("foo") is None


def test_registry_category_unknown_command_returns_none():
    reg = Registry()
    assert reg.category("missing") is None


def test_registry_unregister_clears_category_too():
    reg = Registry()
    reg.register("foo", lambda ctx, argv: None, category="system")
    reg.unregister("foo")
    assert reg.category("foo") is None


def test_registry_lookup_unknown_returns_none():
    reg = Registry()
    assert reg.lookup("missing") is None


def test_registry_lookup_none_name_returns_none():
    reg = Registry()
    assert reg.lookup(None) is None


def test_registry_register_without_name_or_handler_raises():
    reg = Registry()
    with pytest.raises(ValueError):
        reg.register("", lambda ctx, argv: None)
    with pytest.raises(ValueError):
        reg.register("foo", None)


def test_registry_register_duplicate_name_raises():
    reg = Registry()
    reg.register("foo", lambda ctx, argv: None)
    with pytest.raises(ValueError):
        reg.register("foo", lambda ctx, argv: None)


def test_registry_unregister_removes_command():
    reg = Registry()
    def handler(ctx, argv): pass
    reg.register("foo", handler, help_text="does foo")
    assert reg.unregister("foo") is handler
    assert reg.lookup("foo") is None
    assert reg.help_text("foo") == ""  # help text is cleaned up too


def test_registry_unregister_unknown_returns_none():
    reg = Registry()
    assert reg.unregister("missing") is None


def test_registry_unregister_none_name_returns_none():
    reg = Registry()
    assert reg.unregister(None) is None


# --- Kernel ---

def test_kernel_execute_unknown_command_writes_error():
    ctx, buffer = make_context()
    kernel = Kernel(registry=Registry(), bus=EventBus())
    kernel.execute("doesnotexist", ctx)
    assert "not found" in full_text(buffer)


def test_kernel_execute_blank_line_is_a_no_op():
    ctx, buffer = make_context()
    kernel = Kernel(registry=Registry(), bus=EventBus())
    kernel.execute("   ", ctx)
    assert row_text(buffer, 0).strip() == ""


def test_kernel_execute_shlex_parse_error_writes_message():
    ctx, buffer = make_context()
    kernel = Kernel(registry=Registry(), bus=EventBus())
    kernel.execute('echo "unterminated', ctx)
    assert "Parse error" in row_text(buffer, 0)


def test_kernel_execute_dispatches_to_registered_handler():
    ctx, buffer = make_context()
    reg = Registry()
    calls = []
    reg.register("greet", lambda c, argv: calls.append(argv))
    kernel = Kernel(registry=reg, bus=EventBus())
    kernel.execute("greet a b", ctx)
    assert calls == [["a", "b"]]


def test_kernel_execute_publishes_event_on_success():
    ctx, buffer = make_context()
    reg = Registry()
    reg.register("noop", lambda c, argv: None)
    bus = EventBus()
    received = []
    bus.subscribe(CommandExecutedEvent, received.append)
    kernel = Kernel(registry=reg, bus=bus)
    kernel.execute("noop x", ctx)
    assert len(received) == 1
    assert received[0].command == "noop"
    assert received[0].args == ["x"]


def test_kernel_execute_handler_exception_is_caught():
    ctx, buffer = make_context()
    reg = Registry()
    def broken(c, argv):
        raise ValueError("boom")
    reg.register("broken", broken)
    bus = EventBus()
    received = []
    bus.subscribe(CommandExecutedEvent, received.append)
    kernel = Kernel(registry=reg, bus=bus)
    kernel.execute("broken", ctx)  # should not raise
    assert "internal error" in full_text(buffer)
    assert received == []  # no event published on failure


# --- echo command ---

def test_echo_writes_joined_arguments():
    ctx, buffer = make_context()
    echo(ctx, ["hello", "world"])
    assert row_text(buffer, 0).startswith("hello world")


def test_echo_with_no_arguments_writes_blank_line():
    ctx, buffer = make_context()
    echo(ctx, [])
    assert row_text(buffer, 0).strip() == ""


def test_echo_help_flag_reports_parse_error_without_raising():
    ctx, buffer = make_context()
    echo(ctx, ["--help"])  # should not raise, writes usage/help instead
    assert row_text(buffer, 0).strip() != ""


# --- cls command ---

def test_cls_clears_the_screen():
    ctx, buffer = make_context()
    echo(ctx, ["hello", "world"])
    assert row_text(buffer, 0).strip() != ""
    cls(ctx, [])
    assert full_text(buffer).strip() == ""


def test_cls_resets_the_cursor_to_the_top():
    ctx, buffer = make_context(rows=5)
    echo(ctx, ["one"])
    echo(ctx, ["two"])
    echo(ctx, ["three"])
    assert buffer.cursor_row != 0
    cls(ctx, [])
    assert buffer.cursor_row == 0


def test_cls_writes_after_clearing_start_at_the_top():
    ctx, buffer = make_context(rows=5)
    echo(ctx, ["one"])
    echo(ctx, ["two"])
    cls(ctx, [])
    echo(ctx, ["fresh"])
    assert row_text(buffer, 0).startswith("fresh")


def test_cls_help_flag_reports_parse_error_without_raising():
    ctx, buffer = make_context(cols=60, rows=15)  # tall enough that the multi-line help doesn't scroll row 0 out of view
    echo(ctx, ["hello"])
    cls(ctx, ["--help"])  # should not raise, and must not clear the screen
    assert "hello" in row_text(buffer, 0)


def test_cls_with_no_arguments_does_not_raise():
    ctx, buffer = make_context()
    cls(ctx, [])  # should not raise even on an already-blank screen


# --- man command ---

def test_man_with_no_arguments_lists_every_command():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, [])
    full = full_text(buffer)
    assert "ls: List current directory content" in full
    assert "top: Display system processes" in full
    assert "su: Change yourself" in full


def test_man_command_shows_that_commands_full_help():
    """Reuses the command's own --help output (see CommandArgumentParser),
    so it can never drift out of sync with the command's real arguments."""
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["ls"])
    full = full_text(buffer)
    assert "usage: ls" in full
    assert "List current directory content" in full


def test_man_unknown_command_writes_an_error():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["bogus"])
    assert "no manual entry for 'bogus'" in full_text(buffer)


def test_man_dash_f_lists_only_filesystem_commands():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["-f"])
    full = full_text(buffer)
    assert "ls:" in full
    assert "top:" not in full
    assert "su:" not in full


def test_man_dash_s_lists_only_system_commands():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["-s"])
    full = full_text(buffer)
    assert "top:" in full
    assert "ls:" not in full


def test_man_dash_u_lists_only_user_commands():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["-u"])
    full = full_text(buffer)
    assert "su:" in full
    assert "ls:" not in full


def test_man_combining_category_flags_is_a_union():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["-f", "-s"])
    full = full_text(buffer)
    assert "ls:" in full
    assert "top:" in full
    assert "su:" not in full


def test_man_command_argument_takes_priority_over_category_flags():
    ctx, buffer = make_context(cols=60, rows=40)
    man(ctx, ["ls", "-f"])
    full = full_text(buffer)
    assert "usage: ls" in full
    assert "mkdir:" not in full  # not the filtered listing


def test_man_help_flag_reports_parse_error_without_raising():
    ctx, buffer = make_context()
    man(ctx, ["--help"])  # should not raise, writes usage/help instead
    assert row_text(buffer, 0).strip() != ""


# --- color command ---

def test_color_sets_default_fg():
    ctx, buffer = make_context()
    color(ctx, ["--fg", "cyan"])
    assert buffer.default_fg == NAMED_COLORS["cyan"]


def test_color_unknown_fg_writes_error():
    ctx, buffer = make_context()
    color(ctx, ["--fg", "not-a-color"])
    assert "unknown color" in row_text(buffer, 0)


def test_color_unknown_bg_writes_error():
    ctx, buffer = make_context()
    color(ctx, ["--bg", "not-a-color"])
    assert "unknown color" in row_text(buffer, 0)


def test_color_without_omnia_does_not_recolor_existing_cells():
    ctx, buffer = make_context()
    buffer.write_string(0, 0, "hi", fg=NAMED_COLORS["green"])
    color(ctx, ["--fg", "cyan"])
    assert buffer.get_cell(0, 0).fg_color == NAMED_COLORS["green"]


def test_color_with_omnia_recolors_existing_cells_including_scrollback():
    ctx, buffer = make_context(rows=3)
    buffer.write_string(0, 0, "hi", fg=NAMED_COLORS["green"])
    buffer.scroll("u", 2)  # push the written row into scrollback
    color(ctx, ["--fg", "cyan", "--omnia"])
    assert buffer._scrollback[0][0].fg_color == NAMED_COLORS["cyan"]


def test_color_with_no_arguments_shows_its_usage_and_the_colors():
    ctx, buffer = make_context(cols=60)
    original = (buffer.default_fg, buffer.default_bg)
    color(ctx, [])
    text = full_text(buffer)
    assert "usage: color" in text
    assert all(name in text for name in NAMED_COLORS)
    assert (buffer.default_fg, buffer.default_bg) == original


def test_color_help_lists_the_available_colors():
    ctx, buffer = make_context(cols=80, rows=15)
    color(ctx, ["--help"])
    text = full_text(buffer)
    assert "usage: color" in text and "Colors: " in text
    assert all(name in text for name in NAMED_COLORS)


# --- su command ---

def make_user_context(cols=60, rows=10):
    buffer = ScreenBuffer(cols, rows)
    history = CommandHistory()
    input_handler = InputHandler(buffer, history)
    users = UserRegistry()
    seed_users(users)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, users=users, input_handler=input_handler)
    return ctx, buffer, input_handler


def test_su_to_unknown_user_writes_error():
    ctx, buffer, _ = make_user_context()
    su(ctx, ["nobody"])
    assert "does not exist" in row_text(buffer, 0)
    assert ctx.effective_user == "root"


def test_su_default_argument_is_root():
    ctx, buffer, _ = make_user_context()
    ctx.user = ctx.effective_user = "user1"
    su(ctx, [])  # no username given -> defaults to "root", and user1 has no rights over root...
    # ...but seed's root has no password, so switching *to* root never asks for one
    assert ctx.effective_user == "root"


def test_root_can_switch_to_anyone_without_a_password():
    ctx, buffer, input_handler = make_user_context()
    su(ctx, ["user1"])  # user1 has a password, but root never needs one
    assert ctx.user == "user1"
    assert ctx.effective_user == "user1"
    assert "switched to user 'user1'" in row_text(buffer, 0)
    assert input_handler._pending_submit is None  # no password prompt happened


def test_switching_to_a_passwordless_user_needs_no_password():
    ctx, buffer, input_handler = make_user_context()
    ctx.user = ctx.effective_user = "user1"  # not root
    su(ctx, ["user2"])  # user2 has no password set
    assert ctx.effective_user == "user2"
    assert input_handler._pending_submit is None


def test_switching_to_a_password_protected_user_prompts_for_one():
    ctx, buffer, input_handler = make_user_context()
    ctx.user = ctx.effective_user = "user2"  # not root, target has a password
    su(ctx, ["user1"])
    assert "Password:" in row_text(buffer, 0)
    assert input_handler._pending_submit is not None
    assert input_handler.masked is True
    assert ctx.effective_user == "user2"  # not switched yet -- still waiting on the password


def test_correct_password_completes_the_switch():
    ctx, buffer, input_handler = make_user_context()
    ctx.user = ctx.effective_user = "user2"
    su(ctx, ["user1"])
    input_handler._pending_submit("password")  # user1's seeded password
    assert ctx.effective_user == "user1"
    assert "switched to user 'user1'" in full_text(buffer)


def test_wrong_password_does_not_switch():
    ctx, buffer, input_handler = make_user_context()
    ctx.user = ctx.effective_user = "user2"
    su(ctx, ["user1"])
    input_handler._pending_submit("wrong-password")
    assert ctx.effective_user == "user2"
    assert "authentication failure" in full_text(buffer)


def test_su_help_flag_reports_parse_error_without_raising():
    ctx, buffer, _ = make_user_context()
    su(ctx, ["--help"])  # argparse's --help exits via CommandParseError; must not propagate
    assert ctx.effective_user == "root"  # no user switch happened


# --- horus / settings menu commands ---

class FakeMenuWindow:
    """Duck-typed stand-in for DisplayWindow, covering exactly what
    open_settings_menu needs, without a real pyglet window/GL context."""

    def __init__(self, width=1920, height=1080, char_width=8, font_path="Px437_IBM_VGA_8x16.ttf"):
        self._window_size = (width, height)
        self.char_width = char_width
        self.font_path = font_path
        self.calls: list[tuple] = []

    @property
    def window_size(self):
        return self._window_size

    @property
    def user_char_size(self):
        return (self.char_width, self.char_width * 2)

    def set_window_size(self, w, h):
        self._window_size = (w, h)
        self.calls.append(("set_window_size", w, h))

    def set_char_size(self, w, h):
        self.char_width = w
        self.calls.append(("set_char_size", w, h))

    def set_font(self, path):
        self.font_path = path
        self.calls.append(("set_font", path))


def make_menu_context(cols=80, rows=24):
    buffer = ScreenBuffer(cols, rows)
    screens = ScreenManager()
    window = FakeMenuWindow()
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens, window=window)
    return ctx, buffer, screens, window


def test_horus_menu_pushes_a_menu_with_the_expected_options():
    ctx, buffer, screens, window = make_menu_context()
    horus_menu(ctx, [])
    assert isinstance(screens.active, MenuScreen)
    assert [o.label for o in screens.active._options] == [
        "Back to Shell", "Settings", "Save", "To Boot Menu", "Shutdown"]


def test_horus_menu_back_to_shell_pops():
    ctx, buffer, screens, window = make_menu_context()
    screens.push(MenuScreen(buffer, "Shell", [], screens))  # something underneath to reveal
    horus_menu(ctx, [])
    screens.active.handle_enter()  # "Back to Shell" is selected by default
    assert screens.active._title == "Shell"


def test_horus_menu_settings_opens_settings_screen():
    ctx, buffer, screens, window = make_menu_context()
    horus_menu(ctx, [])
    screens.active.handle_motion(pyglet.window.key.MOTION_DOWN)  # select "Settings"
    screens.active.handle_enter()
    assert isinstance(screens.active, SettingScreen)


def test_horus_menu_shutdown_exits_the_app():
    from unittest.mock import patch
    ctx, buffer, screens, window = make_menu_context()
    horus_menu(ctx, [])
    menu = screens.active
    with patch("pyglet.app.exit") as mock_exit:
        for _ in range(4):  # move selection down to "Shutdown" (last option)
            menu.handle_motion(pyglet.window.key.MOTION_DOWN)
        menu.handle_enter()
    mock_exit.assert_called_once()


def test_horus_menu_to_boot_menu_replaces_with_main_menu():
    ctx, buffer, screens, window = make_menu_context()
    sentinel = MenuScreen(buffer, "Main Menu", [], screens)
    ctx.main_menu = sentinel
    horus_menu(ctx, [])
    menu = screens.active
    for _ in range(3):  # move selection to "To Boot Menu"
        menu.handle_motion(pyglet.window.key.MOTION_DOWN)
    menu.handle_enter()
    assert screens.active is sentinel


def test_open_settings_menu_shows_current_window_state():
    ctx, buffer, screens, window = make_menu_context()
    window.char_width = 16  # -> font size "2"
    open_settings_menu(ctx)
    labels = [screens.active._label_for(o) for o in screens.active._options]
    assert "Window Size: < 1920x1080 >" in labels
    assert "Font Size: < 2 >" in labels
    assert "Font: < VGA 8x16 >" in labels


def test_open_settings_menu_right_cycles_window_size():
    import pyglet
    ctx, buffer, screens, window = make_menu_context()
    open_settings_menu(ctx)
    screens.active.handle_motion(pyglet.window.key.MOTION_RIGHT)  # "Window Size" selected by default
    assert window.calls[0][0] == "set_window_size"
    assert window.calls[0][1:] != (1920, 1080)  # moved to a different preset


def test_open_settings_menu_font_size_calls_set_char_size():
    import pyglet
    ctx, buffer, screens, window = make_menu_context()
    open_settings_menu(ctx)
    screens.active.handle_motion(pyglet.window.key.MOTION_DOWN)  # select "Font Size"
    screens.active.handle_motion(pyglet.window.key.MOTION_RIGHT)
    assert window.calls[0][0] == "set_char_size"


def test_open_settings_menu_font_calls_set_font():
    import pyglet
    ctx, buffer, screens, window = make_menu_context()
    open_settings_menu(ctx)
    screens.active.handle_motion(pyglet.window.key.MOTION_DOWN)
    screens.active.handle_motion(pyglet.window.key.MOTION_DOWN)  # select "Font"
    screens.active.handle_motion(pyglet.window.key.MOTION_RIGHT)
    assert window.calls[0] == ("set_font", "Terminus (TTF) 500.ttf")


def test_open_settings_menu_return_pops():
    import pyglet
    ctx, buffer, screens, window = make_menu_context()
    screens.push(MenuScreen(buffer, "Menu", [], screens))
    open_settings_menu(ctx)
    for _ in range(3):  # move selection to "Return"
        screens.active.handle_motion(pyglet.window.key.MOTION_DOWN)
    screens.active.handle_enter()
    assert isinstance(screens.active, MenuScreen)


# --- ls command ---

def test_ls_with_meta_shows_timestamps_without_fractional_seconds():
    buffer = ScreenBuffer(80, 10)
    fs = InMemoryVFS()
    fs.mkdir("/home", user="root")
    fs.write_file("/home/notes", "hi", user="root")  # no '.' in the name, so any '.' in the output can only be a timestamp
    assert fs.get_meta("/home/notes").created_at.microsecond != 0  # backend still stores full precision
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=buffer)

    ls(ctx, ["-m"])

    assert "." not in full_text(buffer)  # no fractional-second remainder anywhere in the output


def test_ls_with_meta_lines_up_the_timestamp_columns_regardless_of_size_or_type():
    buffer = ScreenBuffer(160, 10)
    fs = InMemoryVFS()
    fs.mkdir("/home", user="root")
    fs.mkdir("/home/dir", user="root")
    fs.write_file("/home/dir/big", "x" * 5 * 1024 * 1024, user="root")
    fs.write_file("/home/tiny", "x", user="root")
    fs.write_file("/home/mid", "x" * 123456, user="root")
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=buffer)

    ls(ctx, ["-m"])

    lines = [row_text(buffer, r) for r in range(buffer.rows) if "C:" in row_text(buffer, r)]
    assert len(lines) == 3
    assert len({line.index("C:") for line in lines}) == 1
    assert len({line.index("M:") for line in lines}) == 1


def test_format_size_switches_to_kb_mb_gb_for_large_values():
    from horus.kernel.commands.cmd_fs import _SIZE_WIDTH, _format_size
    assert _format_size(0) == "0 B"
    assert _format_size(1023) == "1023 B"
    assert _format_size(1024) == "1.0 KB"
    assert _format_size(123456) == "120.6 KB"
    assert _format_size(5 * 1024 * 1024) == "5.0 MB"
    assert _format_size(3 * 1024 ** 3) == "3.0 GB"
    assert all(len(_format_size(n)) <= _SIZE_WIDTH for n in (1023, 1024 ** 2 - 1, 1024 ** 3 - 1, 999 * 1024 ** 3))


def test_ls_recursive_lists_each_directory_with_a_path_header():
    buffer = ScreenBuffer(80, 20)
    fs = InMemoryVFS()
    fs.mkdir("/home", user="root")
    fs.mkdir("/home/a", user="root")
    fs.write_file("/home/a/file.txt", "hi", user="root")
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=buffer)

    ls(ctx, ["-r"])

    assert "/home:" in row_text(buffer, 0)
    assert "/home/a:" in row_text(buffer, 2)
    assert "file.txt" in row_text(buffer, 3)


def test_ls_recursive_has_no_blank_line_between_directories():
    """Regression test: a blank line used to be written before descending
    into each subdirectory -- ls -r now prints directory sections back to
    back with no gap."""
    buffer = ScreenBuffer(80, 20)
    fs = InMemoryVFS()
    fs.mkdir("/home", user="root")
    fs.mkdir("/home/a", user="root")
    fs.mkdir("/home/a/b", user="root")
    fs.write_file("/home/a/file1.txt", "hi", user="root")
    fs.write_file("/home/a/b/file2.txt", "hi", user="root")
    ctx = Context(session_id="s", user="root", cwd="/home", fs=fs, screen=buffer)

    ls(ctx, ["-r"])

    printed_rows = [row_text(buffer, r).rstrip() for r in range(6)]
    assert printed_rows == [
        "/home:",
        "rwxr-xr-x   root   DIRECTORY   a",
        "/home/a:",
        "rwxr-xr-x   root   DIRECTORY   b",
        "rwxr-xr-x   root   FILE   file1.txt",
        "/home/a/b:",
    ]
    assert "" not in printed_rows


# --- chattr command ---

def test_chattr_with_no_arguments_shows_help():
    """Regression test: this used to raise NameError (_CHATTR_HELP was
    referenced but never defined) instead of showing usage."""
    ctx, buffer = make_context(cols=60, rows=15)  # tall enough that the multi-line help doesn't scroll row 0 out of view
    ctx.fs = InMemoryVFS()
    chattr(ctx, [])  # should not raise
    assert "usage: chattr" in full_text(buffer)


def test_chattr_help_flag_shows_help():
    ctx, buffer = make_context(cols=60, rows=15)
    ctx.fs = InMemoryVFS()
    chattr(ctx, ["--help"])  # should not raise
    assert "usage: chattr" in full_text(buffer)


def test_chattr_sets_a_flag():
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/secret.txt", "hi", user="root")
    ctx.cwd = "/home"
    chattr(ctx, ["+p", "secret.txt"])
    assert ctx.fs.get_meta("/home/secret.txt").protected is True


def test_chattr_wrong_argument_count_shows_usage():
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.fs = InMemoryVFS()
    chattr(ctx, ["+p"])  # missing path
    assert "usage: chattr <flags> <path>" in full_text(buffer)


def test_chattr_capital_h_toggles_hidden():
    """Regression test: lowercase '-h' is reserved for --help (see
    test_chattr_lowercase_h_still_shows_help_instead_of_toggling), so hidden
    is toggled with capital H instead."""
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/notes.txt", "hi", user="root")
    ctx.cwd = "/home"
    chattr(ctx, ["+H", "notes.txt"])
    assert ctx.fs.get_meta("/home/notes.txt").hidden is True
    chattr(ctx, ["-H", "notes.txt"])
    assert ctx.fs.get_meta("/home/notes.txt").hidden is False


def test_chattr_lowercase_h_still_shows_help_instead_of_toggling():
    ctx, buffer = make_context(cols=60, rows=15)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/notes.txt", "hi", user="root")
    ctx.cwd = "/home"
    chattr(ctx, ["-h", "notes.txt"])
    assert "usage: chattr" in full_text(buffer)
    assert ctx.fs.get_meta("/home/notes.txt").hidden is False  # untouched, not toggled


# --- cat command ---

def test_cat_prints_file_contents():
    ctx, buffer = make_context()
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/notes.txt", "hello there\n", user="root")
    ctx.cwd = "/home"

    cat(ctx, ["notes.txt"])

    assert "hello there" in full_text(buffer)


def test_cat_missing_file_writes_error():
    ctx, buffer = make_context(cols=60)
    ctx.fs = InMemoryVFS()

    cat(ctx, ["nope.txt"])

    assert "No such file or directory" in row_text(buffer, 0)


def test_cat_on_a_directory_writes_error():
    """cat checks get_file_type() before reading -- a directory's type is
    '.dir', which isn't in cat's supported list, so it's rejected as 'not a
    text file' rather than reaching the read step at all."""
    ctx, buffer = make_context(cols=60)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.cwd = "/"

    cat(ctx, ["home"])

    assert "Not a text file" in row_text(buffer, 0)


def test_cat_help_flag_reports_parse_error_without_raising():
    ctx, buffer = make_context()
    ctx.fs = InMemoryVFS()

    cat(ctx, ["--help"])  # should not raise, writes usage/help instead

    assert row_text(buffer, 0).strip() != ""


def test_cat_without_read_permission_writes_error():
    ctx, buffer = make_context(cols=60)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/secret.txt", "eyes only", user="root")
    ctx.fs.chmod("/home/secret.txt", mode="700", user="root")
    ctx.cwd = "/home"
    ctx.user = "user1"
    ctx.effective_user = "user1"

    cat(ctx, ["secret.txt"])

    assert "Permission denied" in row_text(buffer, 0)


# --- rm command ---

def test_rm_removes_a_file():
    ctx, buffer = make_context()
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/notes.txt", "hello there\n", user="root")
    ctx.cwd = "/home"

    rm(ctx, ["notes.txt"])

    assert "Removed:" in full_text(buffer)
    assert not ctx.fs.exists("/home/notes.txt")


def test_rm_missing_file_writes_error():
    ctx, buffer = make_context(cols=60)
    ctx.fs = InMemoryVFS()

    rm(ctx, ["nope.txt"])

    assert "No such file or directory" in row_text(buffer, 0)


def test_rm_without_write_permission_writes_error_instead_of_raising():
    """Regression test: rm used to only catch FileNotFoundError/
    ProtectedFileError -- a non-owner without write permission hit the
    uncaught AccessDeniedError from VFS.remove(), which the kernel dispatcher
    then reported as a generic 'rm: internal error' instead of a proper
    permission-denied message."""
    ctx, buffer = make_context(cols=60)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/readme.txt", "eyes only", user="root")
    ctx.fs.chmod("/home/readme.txt", mode="700", user="root")
    ctx.cwd = "/home"
    ctx.user = "user1"
    ctx.effective_user = "user1"

    rm(ctx, ["readme.txt"])

    assert "Permission denied" in row_text(buffer, 0)
    assert "internal error" not in row_text(buffer, 0)
    assert ctx.fs.exists("/home/readme.txt")  # not actually removed


# --- encrypt / decrypt commands ---

class FakePlayer:
    def __init__(self) -> None:
        self.playing = True

    def pause(self) -> None:
        self.playing = False


class FakeSoundManager:
    """Records play_looped() calls instead of touching pyglet's audio
    backend, and returns a fake Player so tests can check it was paused
    (stopped) once the progress bar completes."""

    def __init__(self) -> None:
        self.looped: list[str] = []
        self.players: list[FakePlayer] = []

    def play_looped(self, name: str) -> FakePlayer:
        self.looped.append(name)
        player = FakePlayer()
        self.players.append(player)
        return player


def make_fs_context(cols=80, rows=10):
    ctx, buffer = make_context(cols=cols, rows=rows)
    ctx.fs = InMemoryVFS()
    ctx.fs.mkdir("/home", user="root")
    ctx.fs.write_file("/home/secret.txt", "top secret", user="root")
    ctx.cwd = "/home"
    ctx.sounds = FakeSoundManager()
    return ctx, buffer


def _run_immediately(fn, *args):
    """encrypt/decrypt show a progress bar via pyglet.clock.schedule_interval
    (see _run_with_progress_bar in cmd_fs.py) that ticks forward by a random
    amount -- occasionally not at all, a stutter -- until it reaches 100%.
    Tests don't want that randomness or a real event loop, so this forces
    the very first tick to jump straight to completion (no stall, full
    100-point step) and fires it immediately."""
    with patch("pyglet.clock.schedule_interval") as mock_schedule, \
         patch("random.random", return_value=1.0), \
         patch("random.uniform", return_value=100.0):
        fn(*args)
        assert mock_schedule.call_count == 1
        callback, interval = mock_schedule.call_args[0]
        callback(0.0)


def test_encrypt_writes_an_immediate_processing_message_and_bar_and_loops_a_sound():
    ctx, buffer = make_fs_context()
    with patch("pyglet.clock.schedule_interval"):  # don't fire it -- check the *immediate* state
        encrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "Encrypting secret.txt..." in full_text(buffer)
    assert "[" in full_text(buffer) and "0%" in full_text(buffer)  # bar drawn at 0%
    # the actual encryption already happened (checked up front, before any
    # loading UI) -- only *revealing* the "Encrypted:" result is deferred
    assert ctx.fs.exists("/home/secret.txt.crypt") is True
    assert "Encrypted:" not in full_text(buffer)
    assert ctx.sounds.looped == ["crypt"]
    assert ctx.sounds.players[-1].playing is True  # still looping while the bar runs


def test_encrypt_stops_the_looped_sound_once_the_bar_completes():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.sounds.players[-1].playing is False


def test_decrypt_writes_an_immediate_processing_message_and_loops_a_sound():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    with patch("pyglet.clock.schedule_interval"):
        decrypt(ctx, ["secret.txt.crypt", "-k", "mykey"])
    assert "Decrypting secret.txt.crypt..." in full_text(buffer)
    # already restored -- only revealing the "Decrypted:" result is deferred
    assert ctx.fs.exists("/home/secret.txt") is True
    assert "Decrypted:" not in full_text(buffer)
    assert ctx.sounds.looped == ["crypt", "crypt"]


def test_progress_bar_stalls_delay_revealing_the_result():
    ctx, buffer = make_fs_context()
    with patch("pyglet.clock.schedule_interval") as mock_schedule, \
         patch("random.random", return_value=0.0), \
         patch("random.uniform", return_value=50.0):  # 0.0 < stall chance -> always stalls
        encrypt(ctx, ["secret.txt", "-k", "mykey"])
        callback, _ = mock_schedule.call_args[0]
        callback(0.0)
        callback(0.0)
    assert "0%" in full_text(buffer)  # never advanced past the initial render
    assert "Encrypted:" not in full_text(buffer)  # result still not revealed


def test_progress_bar_reveals_the_result_only_after_completion():
    ctx, buffer = make_fs_context()
    with patch("pyglet.clock.schedule_interval") as mock_schedule, \
         patch("random.random", return_value=1.0), \
         patch("random.uniform", return_value=30.0):  # never stalls, +30% per tick
        encrypt(ctx, ["secret.txt", "-k", "mykey"])
        callback, _ = mock_schedule.call_args[0]
        callback(0.0)  # 30%
        callback(0.0)  # 60%
        assert "Encrypted:" not in full_text(buffer)
        callback(0.0)  # 90%
        assert "Encrypted:" not in full_text(buffer)
        callback(0.0)  # 120% -> clamped, done
    assert "Encrypted:" in full_text(buffer)


def test_encrypt_checks_before_showing_any_loading_ui():
    """The encryption is attempted up front -- a failure must be reported
    immediately, without ever printing 'Encrypting...' or scheduling a bar."""
    ctx, buffer = make_fs_context()
    with patch("pyglet.clock.schedule_interval") as mock_schedule:
        encrypt(ctx, ["nope.txt", "-k", "mykey"])
    mock_schedule.assert_not_called()
    assert "No such file or directory" in full_text(buffer)
    assert "Encrypting" not in full_text(buffer)


def test_decrypt_checks_before_showing_any_loading_ui():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    with patch("pyglet.clock.schedule_interval") as mock_schedule:
        decrypt(ctx, ["secret.txt.crypt", "-k", "wrongkey"])
    mock_schedule.assert_not_called()
    assert "wrong key" in full_text(buffer)
    assert "Decrypting" not in full_text(buffer)


# --- encrypt/decrypt key logging ---

def test_encrypt_with_explicit_key_logs_it(caplog):
    ctx, buffer = make_fs_context()
    with caplog.at_level("INFO"):
        encrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "key='mykey'" in caplog.text


def test_encrypt_with_generated_key_logs_the_generated_one(caplog):
    ctx, buffer = make_fs_context()
    with caplog.at_level("INFO"), patch("pyglet.clock.schedule_interval") as mock_schedule:
        encrypt(ctx, ["secret.txt"])
        callback, _ = mock_schedule.call_args[0]
        with patch("random.random", return_value=1.0), patch("random.uniform", return_value=100.0):
            callback(0.0)  # let the bar finish so "Generated key:" is revealed
    generated_key = full_text(buffer).split("Generated key: ")[1].split(" ")[0]
    assert f"key='{generated_key}'" in caplog.text


def test_encrypt_failure_does_not_log_a_key(caplog):
    ctx, buffer = make_fs_context()
    with caplog.at_level("INFO"):
        encrypt(ctx, ["nope.txt", "-k", "mykey"])
    assert "key=" not in caplog.text


def test_decrypt_with_correct_key_logs_it(caplog):
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    caplog.clear()
    with caplog.at_level("INFO"):
        decrypt(ctx, ["secret.txt.crypt", "-k", "mykey"])
    assert "key='mykey'" in caplog.text


def test_decrypt_with_wrong_key_does_not_log_it(caplog):
    """A failed attempt never actually decrypts anything -- logging the
    guessed key here would just be noise, not a record of what was used."""
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    caplog.clear()
    with caplog.at_level("INFO"):
        decrypt(ctx, ["secret.txt.crypt", "-k", "wrongkey"])
    assert "key=" not in caplog.text
    ctx, buffer = make_fs_context()
    ctx.sounds = None
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_encrypt_renames_the_file_with_a_crypt_extension():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.fs.exists("/home/secret.txt.crypt") is True
    assert ctx.fs.exists("/home/secret.txt") is False
    assert "Encrypted:" in full_text(buffer)


def test_encrypt_without_a_key_generates_one_and_reports_it():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt"])
    assert "Generated key:" in full_text(buffer)


def test_encrypt_with_a_key_does_not_report_a_generated_key():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert "Generated key:" not in full_text(buffer)


def test_encrypted_file_can_no_longer_be_catted():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    cat(ctx, ["secret.txt.crypt"])
    assert "File is encrypted, decrypt it first" in full_text(buffer)


def test_encrypt_missing_file_writes_error():
    ctx, buffer = make_fs_context()
    encrypt(ctx, ["nope.txt", "-k", "mykey"])  # fails the up-front check -- no bar involved
    assert "No such file or directory" in full_text(buffer)


def test_encrypt_a_directory_writes_error():
    ctx, buffer = make_fs_context()
    encrypt(ctx, ["/home", "-k", "mykey"])
    assert "Is a directory" in full_text(buffer)


def test_encrypt_already_encrypted_file_writes_error():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    encrypt(ctx, ["secret.txt.crypt", "-k", "mykey"])
    assert "already encrypted" in full_text(buffer)


def test_decrypt_restores_the_original_file_and_content():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    _run_immediately(decrypt, ctx, ["secret.txt.crypt", "-k", "mykey"])
    assert ctx.fs.exists("/home/secret.txt") is True
    assert ctx.fs.read_file("/home/secret.txt", user="root") == "top secret"


def test_decrypt_with_wrong_key_writes_error_and_keeps_file_encrypted():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    decrypt(ctx, ["secret.txt.crypt", "-k", "wrongkey"])
    assert "wrong key" in full_text(buffer)
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_decrypt_without_key_argument_reports_parse_error():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    decrypt(ctx, ["secret.txt.crypt"])  # -k is required by argparse -- fails before any scheduling happens
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_decrypt_a_non_encrypted_file_writes_error():
    ctx, buffer = make_fs_context()
    decrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "not encrypted" in full_text(buffer)


def test_decrypt_with_wrong_method_writes_error_even_with_the_right_key():
    """The method must match exactly like the key -- it's not auto-detected
    or hinted at, so guessing it wrong fails the same way a wrong key does."""
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey", "-m", "xor"])
    decrypt(ctx, ["secret.txt.crypt", "-k", "mykey", "-m", "aes"])
    assert "wrong key or method" in full_text(buffer)
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_decrypt_default_method_is_xor_matching_encrypts_default():
    ctx, buffer = make_fs_context()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])  # default method: xor
    _run_immediately(decrypt, ctx, ["secret.txt.crypt", "-k", "mykey"])  # default method: xor
    assert ctx.fs.exists("/home/secret.txt") is True


def test_encrypt_help_flag_reports_parse_error_without_raising():
    ctx, buffer = make_fs_context()
    encrypt(ctx, ["--help"])  # fails during parsing, before any scheduling happens
    assert ctx.fs.exists("/home/secret.txt") is True  # untouched


# --- encrypt/decrypt permission checks (protected -> ADMIN+, immutable -> ROOT) ---

def make_fs_context_with_users(cols=80, rows=10):
    ctx, buffer = make_fs_context(cols=cols, rows=rows)
    ctx.users = UserRegistry()
    seed_users(ctx.users)
    return ctx, buffer


def test_encrypt_protected_file_denies_a_plain_user():
    ctx, buffer = make_fs_context_with_users()
    ctx.fs.set_attributes("/home/secret.txt", user="root", protected=True)
    ctx.user = ctx.effective_user = "user1"
    encrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "Permission denied" in full_text(buffer)
    assert ctx.fs.exists("/home/secret.txt.crypt") is False


def test_encrypt_protected_file_allows_admin():
    ctx, buffer = make_fs_context_with_users()
    ctx.fs.set_attributes("/home/secret.txt", user="root", protected=True)
    ctx.user = ctx.effective_user = "admin"
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_encrypt_immutable_file_denies_admin():
    """Immutable is a stricter tier than protected -- ADMIN is enough for a
    protected file, but not for an immutable one."""
    ctx, buffer = make_fs_context_with_users()
    ctx.fs.set_attributes("/home/secret.txt", user="root", immutable=True)
    ctx.user = ctx.effective_user = "admin"
    encrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "Permission denied" in full_text(buffer)
    assert ctx.fs.exists("/home/secret.txt.crypt") is False


def test_encrypt_immutable_file_allows_root_directly():
    ctx, buffer = make_fs_context_with_users()
    ctx.fs.set_attributes("/home/secret.txt", user="root", immutable=True)
    ctx.user = ctx.effective_user = "root"
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


def test_encrypt_without_a_user_registry_falls_back_to_least_privilege():
    """No ctx.users at all (e.g. a minimal test context) must fail closed --
    a protected file stays out of reach rather than silently allowing it."""
    ctx, buffer = make_fs_context()  # no .users set
    ctx.fs.set_attributes("/home/secret.txt", user="root", protected=True)
    ctx.user = ctx.effective_user = "someone"
    encrypt(ctx, ["secret.txt", "-k", "mykey"])
    assert "Permission denied" in full_text(buffer)


# --- encrypt/decrypt spawn a visible process for the duration of the operation ---

def make_fs_context_with_process_table():
    ctx, buffer = make_fs_context()
    ctx.events = EventBus()
    ctx.process_table = ProcessTable(events=ctx.events)
    return ctx, buffer


def test_encrypt_spawns_a_process_while_the_bar_runs():
    ctx, buffer = make_fs_context_with_process_table()
    with patch("pyglet.clock.schedule_interval"):  # don't fire it -- check the *immediate* state
        encrypt(ctx, ["secret.txt", "-k", "mykey"])
    procs = ctx.process_table.list_processes()
    assert len(procs) == 1
    assert procs[0].name == "encrypt"
    assert procs[0].owner == "root"


def test_encrypt_removes_the_process_once_the_bar_completes():
    ctx, buffer = make_fs_context_with_process_table()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    assert ctx.process_table.list_processes() == []


def test_decrypt_spawns_and_removes_its_own_process():
    ctx, buffer = make_fs_context_with_process_table()
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])
    with patch("pyglet.clock.schedule_interval"):
        decrypt(ctx, ["secret.txt.crypt", "-k", "mykey"])
    procs = ctx.process_table.list_processes()
    assert len(procs) == 1
    assert procs[0].name == "decrypt"


def test_encrypt_publishes_process_started_and_killed_events():
    ctx, buffer = make_fs_context_with_process_table()
    received = []
    ctx.events.subscribe(ProcessStartedEvent, received.append)
    ctx.events.subscribe(ProcessKilledEvent, received.append)

    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])

    assert len(received) == 2
    assert isinstance(received[0], ProcessStartedEvent)
    assert received[0].name == "encrypt"
    assert received[0].owner == "root"
    assert isinstance(received[1], ProcessKilledEvent)
    assert received[1].name == "encrypt"
    assert received[1].pid == received[0].pid


def test_encrypt_failure_never_spawns_a_process():
    """The up-front check happens before any process/bar exists -- a failure
    must not leave a phantom process behind."""
    ctx, buffer = make_fs_context_with_process_table()
    encrypt(ctx, ["nope.txt", "-k", "mykey"])
    assert ctx.process_table.list_processes() == []


def test_encrypt_without_a_process_table_does_not_raise():
    ctx, buffer = make_fs_context()  # ctx.process_table stays None
    _run_immediately(encrypt, ctx, ["secret.txt", "-k", "mykey"])  # should not raise
    assert ctx.fs.exists("/home/secret.txt.crypt") is True


# --- top command ---

def make_proc_context(cols=60, rows=10):
    buffer = ScreenBuffer(cols, rows)
    screens = ScreenManager()
    table = ProcessTable()
    table.add_process(Process(name="init", pid=0, owner="root", cpu_mhz=0.1, mem_kb=1024))
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens, process_table=table)
    return ctx, buffer, screens, table


def test_top_pushes_a_live_top_screen():
    ctx, buffer, screens, table = make_proc_context()
    top(ctx, [])
    assert isinstance(screens.active, TopScreen)


def test_top_defaults_to_sorting_by_cpu():
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.process_table = ProcessTable()
    ctx.process_table.add_process(Process(name="quiet", pid=0, owner="root", cpu_mhz=1.0, mem_kb=1024))
    ctx.process_table.add_process(Process(name="busy", pid=0, owner="root", cpu_mhz=90.0, mem_kb=1024))
    top(ctx, [])
    text = full_text(buffer)
    assert text.index("busy") < text.index("quiet")  # higher cpu listed first


def test_top_sort_flag_changes_the_order():
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.process_table = ProcessTable()
    ctx.process_table.add_process(Process(name="zeta", pid=0, owner="root", cpu_mhz=90.0, mem_kb=1024))
    ctx.process_table.add_process(Process(name="alpha", pid=0, owner="root", cpu_mhz=1.0, mem_kb=1024))
    top(ctx, ["--sort", "name"])
    text = full_text(buffer)
    assert text.index("alpha") < text.index("zeta")  # alphabetical, not by cpu anymore


def test_top_shows_an_uptime_column():
    ctx, buffer = make_context(cols=60, rows=10)
    ctx.process_table = ProcessTable()
    ctx.process_table.add_process(Process(name="init", pid=0, owner="root", cpu_mhz=0.1, mem_kb=1024))
    top(ctx, [])
    assert "UPTIME" in full_text(buffer)


def test_top_shows_a_combined_system_usage_summary():
    ctx, buffer = make_context(cols=80, rows=10)
    ctx.process_table = ProcessTable(total_memory_kb=10000, total_cpu_mhz=100)
    ctx.process_table.add_process(Process(name="a", pid=0, owner="root", cpu_mhz=40.0, mem_kb=2000))
    ctx.process_table.add_process(Process(name="b", pid=0, owner="root", cpu_mhz=10.0, mem_kb=3000))
    top(ctx, [])
    text = full_text(buffer)
    assert "System:" in text
    assert "50/100 MHz" in text  # combined cpu / capacity
    assert "5000/10000 KB" in text  # combined mem / capacity


def test_ps_also_shows_the_combined_system_usage_summary():
    ctx, buffer = make_context(cols=80, rows=10)
    ctx.process_table = ProcessTable(total_memory_kb=10000)
    ctx.process_table.add_process(Process(name="a", pid=0, owner="root", cpu_mhz=25.0, mem_kb=1000))
    ps(ctx, [])
    assert "System:" in full_text(buffer)


def test_ps_shows_whether_a_process_is_critical():
    ctx, buffer = make_context(cols=120, rows=10)
    ctx.process_table = ProcessTable()
    ctx.process_table.add_process(Process(name="init", pid=0, owner="root", critical=True))
    ctx.process_table.add_process(Process(name="bash", pid=0, owner="root"))
    ps(ctx, [])
    rows = [row_text(buffer, r) for r in range(buffer.rows)]
    header = next(row for row in rows if "CRIT" in row)
    name_col, crit_col = header.index("NAME"), header.index("CRIT")

    def row_of(name):
        return next(row for row in rows if row[name_col:].startswith(name))

    assert row_of("init")[crit_col] == "Y"
    assert row_of("bash")[crit_col] == "N"


def test_top_pushes_a_top_screen_with_the_requested_sort():
    ctx, buffer, screens, table = make_proc_context()
    top(ctx, ["--sort", "mem"])
    assert screens.active._sort_by == "mem"


def test_top_invalid_sort_choice_reports_parse_error():
    ctx, buffer, screens, table = make_proc_context()
    top(ctx, ["--sort", "not-a-real-column"])
    assert screens.active is None  # never got as far as pushing a screen
    assert full_text(buffer).strip() != ""  # some usage/error message was written


def test_top_without_a_screen_stack_falls_back_to_a_one_shot_snapshot():
    ctx, buffer = make_context(cols=120, rows=10)   # wide enough that the process row doesn't wrap
    ctx.process_table = ProcessTable()
    ctx.process_table.add_process(Process(name="init", pid=0, owner="root", cpu_mhz=0.1, mem_kb=1024))
    top(ctx, [])
    assert "init" in full_text(buffer)
    assert ctx.screens is None  # nothing to push onto -- confirms the fallback path ran


def test_top_help_flag_reports_parse_error_without_pushing_a_screen():
    ctx, buffer, screens, table = make_proc_context()
    top(ctx, ["--help"])
    assert screens.active is None


# --- kill command ---

def make_kill_context(cols=60, rows=10):
    """Builds its own EventBus (rather than reusing make_proc_context's
    table) and registers the real system-reaction subscriber on it, so
    killing the critical 'init' process here exercises the same event-driven
    path production code does -- not a direct CrashScreen push from kill()
    itself (see processes.system_reactions)."""
    buffer = ScreenBuffer(cols, rows)
    screens = ScreenManager()
    bus = EventBus()
    table = ProcessTable(events=bus)
    proc = table.add_process(Process(name="init", pid=0, owner="root", cpu_mhz=0.1, mem_kb=1024, critical=True))
    other = table.add_process(Process(name="bash", pid=0, owner="user1", cpu_mhz=0.5, mem_kb=2048))
    users = UserRegistry()
    seed_users(users)
    input_handler = InputHandler(buffer, CommandHistory())  # kill's confirmation prompt needs this
    register_system_reactions(bus, screens, window=None, sounds=None, buffer=buffer)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens, process_table=table,
                  users=users, input_handler=input_handler, events=bus)
    return ctx, buffer, table, proc, other


def test_kill_by_owner_succeeds():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "user1"
    kill(ctx, [str(other.pid)])
    assert table.get_process(other.pid) is None
    assert "Killed process" in full_text(buffer)


def test_kill_someone_elses_process_as_plain_user_is_denied():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "user2"
    kill(ctx, [str(other.pid)])
    assert table.get_process(other.pid) is not None
    assert "Operation not permitted" in full_text(buffer)


def test_kill_someone_elses_process_as_admin_succeeds():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "admin"
    kill(ctx, [str(other.pid)])
    assert table.get_process(other.pid) is None
    assert "Killed process" in full_text(buffer)


def test_kill_someone_elses_process_as_root_succeeds():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "root"
    kill(ctx, [str(other.pid)])
    assert table.get_process(other.pid) is None


def test_kill_unknown_pid_reports_no_such_process():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "root"
    kill(ctx, ["999"])
    assert "No such process" in full_text(buffer)


def test_kill_without_a_user_registry_fails_closed_for_someone_elses_process():
    """No ctx.users at all must resolve to the least-privileged role, not
    silently allow killing someone else's process."""
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.users = None
    ctx.user = ctx.effective_user = "user2"
    kill(ctx, [str(other.pid)])
    assert table.get_process(other.pid) is not None
    assert "Operation not permitted" in full_text(buffer)


def test_kill_help_flag_reports_parse_error_without_raising():
    ctx, buffer, table, proc, other = make_kill_context()
    kill(ctx, ["--help"])  # should not raise
    assert table.get_process(other.pid) is not None  # untouched


# --- kill on a critical process: warning + y/n confirmation, then a crash ---

def test_kill_critical_process_shows_a_warning_and_asks_for_confirmation():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "root"
    kill(ctx, [str(proc.pid)])
    assert "critical system process" in full_text(buffer)
    assert "(y/n)" in full_text(buffer)
    assert ctx.input_handler._pending_submit is not None
    assert table.get_process(proc.pid) is not None  # not killed yet -- still waiting on the answer


def test_kill_critical_process_confirmed_kills_it_and_crashes():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "root"
    kill(ctx, [str(proc.pid)])
    with patch("pyglet.clock.schedule_once"):  # don't actually schedule the real window-close timer
        ctx.input_handler._pending_submit("y")
    assert table.get_process(proc.pid) is None
    assert isinstance(ctx.screens.active, CrashScreen)


def test_kill_critical_process_declined_leaves_it_running():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "root"
    kill(ctx, [str(proc.pid)])
    ctx.input_handler._pending_submit("n")
    assert table.get_process(proc.pid) is not None
    assert "aborted" in full_text(buffer)
    assert not isinstance(ctx.screens.active, CrashScreen)


def test_kill_critical_process_without_permission_never_shows_the_warning():
    """A plain user isn't authorized at all -- they shouldn't even get the
    dramatic warning/confirmation for a process they could never touch."""
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "user2"
    kill(ctx, [str(proc.pid)])
    assert "critical system process" not in full_text(buffer)
    assert "Operation not permitted" in full_text(buffer)
    assert ctx.input_handler._pending_submit is None
    assert table.get_process(proc.pid) is not None


def test_kill_critical_process_confirmed_by_admin_also_crashes():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "admin"
    kill(ctx, [str(proc.pid)])
    with patch("pyglet.clock.schedule_once"):
        ctx.input_handler._pending_submit("yes")
    assert table.get_process(proc.pid) is None
    assert isinstance(ctx.screens.active, CrashScreen)


def test_kill_non_critical_process_never_asks_for_confirmation():
    ctx, buffer, table, proc, other = make_kill_context()
    ctx.user = ctx.effective_user = "user1"
    kill(ctx, [str(other.pid)])  # "bash", not critical
    assert table.get_process(other.pid) is None
    assert ctx.input_handler._pending_submit is None
    assert not isinstance(ctx.screens.active, CrashScreen)


# --- sys command ---

def make_sys_context(cols=80, rows=24):
    buffer = ScreenBuffer(cols, rows)
    screens = ScreenManager()
    hardware = HardwareSpec()
    table = ProcessTable(total_memory_kb=hardware.total_memory_kb(), total_cpu_mhz=hardware.total_cpu_mhz())
    for daemon in ("thermald", "powerd"):  # as on a booted system -- without them their controls are locked
        table.add_process(Process(name=daemon, pid=0, owner="root", cpu_mhz=0, mem_kb=0))
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens,
                  process_table=table, hardware=hardware)
    return ctx, buffer, screens, table, hardware


def test_sys_pushes_a_hardware_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    assert isinstance(screens.active, HardwareScreen)


def test_sys_dash_capital_c_jumps_straight_to_cpu():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, ["-C"])
    assert isinstance(screens.active, CpuScreen)
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.cpu_name in full


def test_sys_dash_lowercase_c_jumps_straight_to_cooling():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, ["-c"])
    assert isinstance(screens.active, DetailScreen)
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.motherboard.cooling_system.name in full


def test_sys_jump_flag_still_pushes_the_overview_underneath():
    """Escape from the detail screen must land back on the overview, not
    close the shell entirely -- so the overview screen still needs to be on
    the stack below it, exactly like navigating there by hand would leave."""
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, ["-C"])
    screens.active.handle_key(pyglet.window.key.ESCAPE, 0)
    assert isinstance(screens.active, HardwareScreen)


def test_sys_long_flags_jump_too():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, ["--ram"])
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.memory_kb in full


def test_sys_combining_two_jump_flags_is_a_parse_error():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, ["-C", "-c"])
    assert screens.active is None  # never got as far as pushing anything
    assert "not allowed" in full_text(buffer) or "usage" in full_text(buffer).lower()


def test_sys_overview_tile_reports_the_combined_system_summary():
    ctx, buffer, screens, table, hardware = make_sys_context()
    table.add_process(Process(name="a", pid=0, owner="root", cpu_mhz=100.0, mem_kb=2048))
    sys_command(ctx, [])
    full = "".join(
        "".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows)
    )
    assert "System:" in full
    assert hardware.cpu_name in full


def test_sys_power_overview_tile_shows_headroom():
    """Unlike the detail screen (which shows it in the pinned status bar via
    OVER BUDGET/OK), the overview tile shows headroom as a plain number so
    it's visible without drilling into the Power detail screen."""
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    psu_unit = hardware.power_supply_unit
    expected_headroom = psu_unit.power_output_watts - hardware.calculate_total_power_usage()
    assert f"Headroom: {expected_headroom:.0f} W" in full


def test_sys_overview_tile_updates_live_like_top():
    """The Overview line -- and the CPU/RAM/Power tiles derived from the
    same live data -- must reflect the ProcessTable's current state on every
    refresh tick, not just a snapshot frozen at the moment 'sys' ran."""
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    screen = screens.active
    assert screen._refresh is not None  # HardwareScreen keeps ticking, not a one-shot render

    table.add_process(Process(name="hog", pid=0, owner="root",
                               cpu_mhz=hardware.total_cpu_mhz() * 0.9, mem_kb=1024))
    screen._tick(dt=0.0)

    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    used_cpu = table.used_cpu_mhz()
    assert f"{used_cpu:.0f}/{table.total_cpu_mhz} MHz" in full


def test_sys_without_a_hardware_spec_falls_back_to_defaults():
    """ctx.hardware is None outside the real app (e.g. a minimal test
    context) -- the screen must still render using HardwareSpec's own
    defaults instead of raising."""
    buffer = ScreenBuffer(80, 24)
    screens = ScreenManager()
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens,
                  process_table=ProcessTable())
    sys_command(ctx, [])  # should not raise
    assert isinstance(screens.active, HardwareScreen)


# --- sys command: tile detail screens (Enter drills in) ---

def _select(screen, col_moves, row_moves):
    for _ in range(col_moves):
        screen.handle_motion(pyglet.window.key.MOTION_RIGHT)
    for _ in range(row_moves):
        screen.handle_motion(pyglet.window.key.MOTION_DOWN)


def test_sys_enter_on_cpu_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    screens.active.handle_enter()  # CPU is selected by default
    assert isinstance(screens.active, CpuScreen)
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.cpu_name in full
    assert "Cores:" in full


def test_sys_enter_on_ram_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=0, row_moves=1)
    screens.active.handle_enter()
    assert isinstance(screens.active, RamScreen)
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.memory_kb in full
    assert "Used:" in full
    assert "Memory Map" in full


def test_sys_enter_on_storage_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=0, row_moves=2)
    screens.active.handle_enter()
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    drive = hardware.installed_storage()[0]
    assert drive.name in full
    assert f"{drive.size} KB" in full


def test_sys_storage_shows_a_placeholder_when_no_drives_are_installed():
    ctx, buffer, screens, table, hardware = make_sys_context()
    hardware.motherboard.storage_slots = []

    sys_command(ctx, [])
    _select(screens.active, col_moves=0, row_moves=2)
    screens.active.handle_enter()

    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "No drives detected." in full


def test_sys_storage_shows_drive_usage_with_a_disk_sprite():
    ctx, buffer, screens, table, hardware = make_sys_context()
    ctx.fs = InMemoryVFS()
    ctx.fs.write_file("/big.txt", "x" * 2048, user="root")

    sys_command(ctx, ["-s"])

    drive = hardware.installed_storage()[0]
    full = full_text(buffer)
    assert f"{drive.name} ({drive.mount_point})  2/{drive.size} KB" in full
    assert "[#" in full or "[." in full
    assert "disk" in buffer.sprites.values()


def test_sys_storage_fills_each_drive_by_the_files_under_its_own_mount_point():
    from horus.filesystem.disk_usage import ensure_mount_points
    ctx, buffer, screens, table, hardware = make_sys_context(cols=160, rows=40)
    ctx.fs = InMemoryVFS()
    drives = hardware.installed_storage()
    ensure_mount_points(ctx.fs, drives)
    ctx.fs.write_file(f"{drives[1].mount_point}/data.bin", "x" * 3072, user="root")

    sys_command(ctx, ["-s"])

    full = full_text(buffer)
    assert f"{drives[0].name} ({drives[0].mount_point})  0/{drives[0].size} KB" in full
    assert f"{drives[1].name} ({drives[1].mount_point})  3/{drives[1].size} KB" in full


def test_sys_storage_shows_read_write_throughput_and_draw_under_each_bar():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=160, rows=40)
    drive = hardware.installed_storage()[0]
    drive.read_load, drive.write_load = 0.5, 0.25

    sys_command(ctx, ["-s"])

    bar_row = next(r for r in range(buffer.rows) if "[" in row_text(buffer, r) and "]" in row_text(buffer, r))
    details = row_text(buffer, bar_row + 1)
    assert f"Read:  {drive.read_speed_kbps // 2}/{drive.read_speed_kbps} KB/s" in details
    assert f"Write:  {drive.write_speed_kbps // 4}/{drive.write_speed_kbps} KB/s" in details
    assert "%" not in details
    assert f"Draw: {drive.calc_current_power_usage()}/{drive.power_usage_watts} W" in details


def test_sys_storage_shows_every_drive_where_the_roomy_layout_would_cut_one_off():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=60, rows=16)
    sys_command(ctx, ["-s"])
    full = "".join(screen_rows(buffer))
    assert all(drive.name in full for drive in hardware.installed_storage())  # incl. the last one, M.2
    assert sum("[" in row for row in screen_rows(buffer)) == len(hardware.installed_storage())
    assert not buffer.sprites and "Read:" not in full  # no icons and no details -- there is no room for them


def test_sys_storage_keeps_the_icons_and_details_while_every_drive_fits_with_them():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=80, rows=24)
    sys_command(ctx, ["-s"])
    rows = screen_rows(buffer)
    assert sum("Read:" in row for row in rows) == len(hardware.installed_storage())
    assert len(buffer.sprites) == len(hardware.installed_storage())  # one icon per drive


def test_sys_storage_overview_takes_a_third_of_the_width():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=90, rows=40)
    sys_command(ctx, ["-s"])
    assert row_text(buffer, 0)[30:].startswith("+ Drives ")


def test_sys_storage_overview_shows_current_and_max_draw_summed_over_all_drives():
    from horus.hardware.motherboard import StorageSlots
    from horus.hardware.storage import Storage
    ctx, buffer, screens, table, hardware = make_sys_context(cols=120, rows=40)
    first = Storage("Disk A", 1024, "Test Inc.", power_usage_watts=6, power_usage_watts_idle=2)
    second = Storage("Disk B", 1024, "Test Inc.", power_usage_watts=4, power_usage_watts_idle=1)
    first.read_load, second.write_load = 0.5, 1.0   # 4 W + 4 W
    hardware.motherboard.storage_slots = [StorageSlots("Slot", [first, second])]   # exactly these two, nothing from the defaults

    sys_command(ctx, ["-s"])

    full = full_text(buffer)
    assert "Draw: 8/10 W" in full
    assert "Power range" not in full


def test_sys_storage_lists_boot_devices_with_their_status():
    from horus.story.progress import BootProgress
    ctx, buffer, screens, table, hardware = make_sys_context(cols=120, rows=40)
    ctx.boot_progress = BootProgress(disks={"disk1_1": True, "disk1_2": True, "disk1_3": True})

    sys_command(ctx, ["-s"])

    full = full_text(buffer)
    assert "External:" in full
    # the three disks sit side by side in one row, each with its partitions below
    header_row = next(r for r in range(buffer.rows) if "Primary Disk (boot)" in row_text(buffer, r))
    assert "Secondary Disk" in row_text(buffer, header_row)
    assert "Tertiary Disk" in row_text(buffer, header_row)
    first_partitions = row_text(buffer, header_row + 1)
    assert "Zero" in first_partitions and "SUCCESSFUL" in first_partitions
    assert "Zil" in first_partitions and "Danae" in first_partitions and "FAILED" in first_partitions


def test_sys_enter_on_power_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=0)
    screens.active.handle_enter()
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.power_supply_unit.name in full
    assert "Rated output:" in full


def test_sys_cooling_tile_shows_the_current_temperature_without_entering_the_detail_screen():
    """Only a few content rows fit in this tile -- name, cooling power and the
    live current/critical temperature are what's worth that limited space."""
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert f"Temp: {hardware.temperature_celsius:.1f}/{hardware.critical_temperature:.1f} C" in full


def test_sys_cooling_tile_shows_the_cooling_power_instead_of_the_coolant():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=80, rows=24)
    sys_command(ctx, [])
    cooling_system = hardware.motherboard.cooling_system
    hardware.temperature_celsius = hardware.critical_temperature
    cooling_system.update_temperature(hardware.critical_temperature)  # as the tick does
    screens.active._tick(dt=0.0)
    power = cooling_system.calculate_cooling_power()
    full = "".join(screen_rows(buffer))
    assert power > 0 and f"Cooling power: {power:.0f} W" in full
    assert f"{cooling_system.coolant_type.value}: " not in full


def test_sys_cooling_tile_leaves_out_the_draw():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=80, rows=24)
    sys_command(ctx, [])
    assert "Draw" not in "".join(screen_rows(buffer))


def test_sys_overview_tiles_start_their_text_right_below_the_title():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=80, rows=24)
    sys_command(ctx, [])
    rows = screen_rows(buffer)
    top = next(r for r, row in enumerate(rows) if row.startswith("+ CPU "))
    assert hardware.cpu_name in rows[top + 1]


def test_sys_enter_on_cooling_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert hardware.motherboard.cooling_system.name in full
    assert "System temp.:" in full


def test_sys_enter_on_network_opens_its_detail_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=2)
    screens.active.handle_enter()
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    iface = hardware.motherboard.network_interfaces[0]
    assert iface.ip_address in full
    assert "MAC:" in full


def test_sys_detail_screen_escape_returns_to_the_hardware_screen():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    hardware_screen = screens.active
    _select(hardware_screen, col_moves=0, row_moves=2)  # Storage -- a DetailScreen
    hardware_screen.handle_enter()
    assert isinstance(screens.active, DetailScreen)
    screens.active.handle_key(pyglet.window.key.ESCAPE, 0)
    assert screens.active is hardware_screen


def test_sys_cooling_detail_screen_updates_live_with_temperature():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active
    assert detail_screen._refresh is not None

    hardware.temperature_celsius = 88.5
    detail_screen._tick(dt=0.0)
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "88.5" in full


def test_sys_power_detail_screen_shows_a_history_graph_and_breakdown():
    ctx, buffer, screens, table, hardware = make_sys_context()
    hardware.power_history.record(80.0)
    hardware.power_history.record(95.0)
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=0)
    screens.active.handle_enter()
    detail_screen = screens.active

    assert detail_screen._history_fn is not None
    assert detail_screen._history_fn() == [80.0, 95.0]
    assert detail_screen._breakdown_fn is not None
    assert detail_screen._history_markers_fn is not None
    assert detail_screen._history_markers == [0.0, hardware.power_supply_unit.power_output_watts]
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "Power Draw History" in full
    assert "Power Draw Breakdown" in full
    assert "CPU:" in full
    assert "Total:" in full
    assert str(int(hardware.power_supply_unit.power_output_watts)) in full  # the PSU max-output marker line

    assert detail_screen._status_fn is not None
    assert detail_screen._status.text == "Status: OK"
    assert detail_screen._status.blink is False
    assert "Status: OK" in full

    assert detail_screen._breakdown_chart_fn is not None
    labels = [label for label, _ in detail_screen._breakdown_chart]
    assert labels == ["CPU", "RAM", "Sto", "Net", "Coo", "Boa"]
    assert "#" in full  # the bar chart actually drew something


def test_sys_power_status_blinks_when_over_budget():
    ctx, buffer, screens, table, hardware = make_sys_context()
    hardware.power_supply_unit.power_output_watts = 1  # trivially over budget
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=0)
    screens.active.handle_enter()
    detail_screen = screens.active

    assert detail_screen._status.text == "Status: OVER BUDGET"
    assert detail_screen._status.blink is True


def test_sys_cooling_detail_screen_shows_a_history_graph():
    ctx, buffer, screens, table, hardware = make_sys_context()
    hardware.temperature_history.record(30.0)
    hardware.temperature_history.record(45.0)
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active

    assert detail_screen._history_fn is not None
    assert detail_screen._history_fn() == [30.0, 45.0]
    env_temp = hardware.motherboard.cooling_system.env_temperature_celsius
    assert detail_screen._history_markers == [env_temp, hardware.warning_temperature, hardware.critical_temperature]
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "Temperature History" in full
    assert "Time" in full
    assert "80" in full  # warning_temperature marker line
    assert "90" in full  # critical_temperature marker line


def test_sys_cooling_detail_screen_has_the_four_tunable_options():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active

    labels = [option.label for option in detail_screen._options]
    assert labels == ["Maximum cooling factor at", "Maximum power draw", "Warning temperature", "Status"]


def test_sys_cooling_detail_screen_pins_status_to_its_own_bottom_bar():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active

    assert detail_screen._status_fn is not None
    assert detail_screen._status.text == "Status: OK"
    assert detail_screen._status.lit is True
    assert detail_screen._status.blink is False
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "Status: OK" in full


def test_sys_cooling_status_blinks_on_warning_and_stays_dark_when_inactive():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active

    hardware.temperature_celsius = hardware.warning_temperature + 1
    detail_screen._tick(dt=0.0)
    assert detail_screen._status.text == "Status: WARNING"
    assert detail_screen._status.blink is True

    hardware.motherboard.cooling_system.active = False
    detail_screen._tick(dt=0.0)
    assert detail_screen._status.text == "Status: INACTIVE"
    assert detail_screen._status.lit is False


def test_sys_cooling_options_panel_edits_the_live_hardware_state():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active
    cooling_system = hardware.motherboard.cooling_system
    before = cooling_system.max_cooling_temperature_celsius

    detail_screen.handle_motion(pyglet.window.key.MOTION_RIGHT)  # "Maximum cooling factor at" is selected first

    assert cooling_system.max_cooling_temperature_celsius == before + 5.0


def test_sys_cooling_options_panel_toggles_the_active_status():
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=1, row_moves=1)
    screens.active.handle_enter()
    detail_screen = screens.active
    cooling_system = hardware.motherboard.cooling_system
    assert cooling_system.active is True

    for _ in range(3):  # Down to "Status" (index 3)
        detail_screen.handle_motion(pyglet.window.key.MOTION_DOWN)
    detail_screen.handle_motion(pyglet.window.key.MOTION_LEFT)

    assert cooling_system.active is False


def open_cooling(cols=80, rows=24):
    ctx, buffer, screens, table, hardware = make_sys_context(cols, rows)
    sys_command(ctx, ["-c"])
    return buffer, screens.active, hardware


def screen_rows(buffer):
    return ["".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows)]


def test_sys_cooling_maximum_cooling_factor_can_go_down_to_zero_and_no_further():
    buffer, detail_screen, hardware = open_cooling()
    cooling_system = hardware.motherboard.cooling_system
    cooling_system.max_cooling_temperature_celsius = 5.0
    assert cooling_system.max_cooling_temperature_celsius < cooling_system.env_temperature_celsius
    detail_screen.handle_motion(pyglet.window.key.MOTION_LEFT)
    assert cooling_system.max_cooling_temperature_celsius == 0.0
    detail_screen.handle_motion(pyglet.window.key.MOTION_LEFT)
    assert cooling_system.max_cooling_temperature_celsius == 0.0
    assert "< 0 C" in "".join(screen_rows(buffer))
    assert cooling_system._temperature_factor() == 1.0  # below the environment: runs flat out


def test_sys_cooling_maximum_cooling_factor_stops_at_its_ceiling():
    buffer, detail_screen, hardware = open_cooling()
    cooling_system = hardware.motherboard.cooling_system
    cooling_system.max_cooling_temperature_celsius = COOLING_TEMPERATURE_CEILING_CELSIUS - 5.0
    detail_screen.handle_motion(pyglet.window.key.MOTION_RIGHT)  # the first option is selected
    assert cooling_system.max_cooling_temperature_celsius == COOLING_TEMPERATURE_CEILING_CELSIUS == 150.0
    detail_screen.handle_motion(pyglet.window.key.MOTION_RIGHT)
    assert cooling_system.max_cooling_temperature_celsius == 150.0
    assert "150 C" in "".join(screen_rows(buffer))
    detail_screen.handle_motion(pyglet.window.key.MOTION_LEFT)  # and it can still go down
    assert cooling_system.max_cooling_temperature_celsius == 145.0


def test_sys_cooling_detail_lines_fit_the_left_box_at_the_sys_screens_size():
    """60 x 16 cells, what the sys screens get on a 1080p display: the left box leaves 26 columns
    for text, and every line that is longer is cut off."""
    buffer, detail_screen, hardware = open_cooling(cols=60, rows=16)
    assert all(len(line) <= 26 for line in detail_screen._lines)
    text = "\n".join(screen_rows(buffer))
    maximum = f"Maximum temp.: {hardware.critical_temperature:.1f} C"
    assert maximum in text and "System temp.:" in text


def test_sys_cooling_power_has_a_box_of_its_own_above_the_status():
    buffer, detail_screen, hardware = open_cooling()
    rows = screen_rows(buffer)
    title = next(r for r, row in enumerate(rows) if "Cooling power" in row)
    status = next(r for r, row in enumerate(rows) if "Status: OK" in row)
    assert " W" in rows[title + 1][:40] and rows[title + 2].startswith("+---") and status == title + 3
    assert not any("Cooling power:" in row for row in rows)  # no longer a line of the text

    hardware.temperature_celsius = hardware.critical_temperature
    hardware.motherboard.cooling_system.update_temperature(hardware.critical_temperature)  # as the tick does
    detail_screen._tick(dt=0.0)
    power = hardware.motherboard.cooling_system.calculate_cooling_power()
    assert power > 0 and f"{power:.1f} W" in "\n".join(screen_rows(buffer))


def overview_badge(buffer, label):
    """(text, background color) of the badge in the compartment of the overview tile `label`."""
    rows = screen_rows(buffer)
    top = next(r for r, text in enumerate(rows) if f"+ {label} " in text)
    row = next(r for r in range(top + 1, buffer.rows) if rows[r][-5:-2].strip())  # the compartment's one filled row
    return rows[row][-5:-2].strip(), buffer.get_cell(buffer.cols - 4, row).bg_color


def test_sys_overview_tiles_carry_a_green_a_while_they_are_active():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=60, rows=24)
    sys_command(ctx, [])
    green = NAMED_COLORS["green"]
    assert [overview_badge(buffer, label) for label in ("Power", "Cooling", "Network")] == [("A", green)] * 3


def test_sys_overview_cooling_carries_an_amber_i_while_it_is_switched_off():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=60, rows=24)
    sys_command(ctx, [])
    hardware.motherboard.cooling_system.active = False
    screens.active._tick(dt=0.0)
    assert overview_badge(buffer, "Cooling") == ("I", NAMED_COLORS["amber"])
    assert overview_badge(buffer, "Power")[0] == "A" and overview_badge(buffer, "Network")[0] == "A"


def test_sys_overview_power_carries_an_amber_ob_while_it_is_over_budget():
    ctx, buffer, screens, table, hardware = make_sys_context(cols=60, rows=24)
    sys_command(ctx, [])
    hardware.power_supply_unit.power_output_watts = 1
    screens.active._tick(dt=0.0)
    assert overview_badge(buffer, "Power") == ("OB", NAMED_COLORS["amber"])
    hardware.power_supply_unit.power_output_watts = 500
    screens.active._tick(dt=0.0)
    assert overview_badge(buffer, "Power") == ("A", NAMED_COLORS["green"])


def test_sys_cooling_detail_lines_keep_a_rule_between_the_coolant_and_the_draw():
    buffer, detail_screen, hardware = open_cooling()
    lines = detail_screen._lines
    coolant = next(i for i, line in enumerate(lines) if line.startswith("Coolant:"))
    assert lines[coolant + 1] == "---" and lines[coolant + 2].startswith("Current draw")


def test_sys_enter_on_other_tiles_does_not_open_a_history_graph():
    """Only Cooling gets a graph for now -- every other detail screen keeps
    the plain single-box layout."""
    ctx, buffer, screens, table, hardware = make_sys_context()
    sys_command(ctx, [])
    _select(screens.active, col_moves=0, row_moves=2)  # Storage tile
    screens.active.handle_enter()
    detail_screen = screens.active

    assert detail_screen._history_fn is None


# --- err command ---

def make_err_context(cols=80, rows=24):
    buffer = ScreenBuffer(cols, rows)
    screens = ScreenManager()
    bus = EventBus()
    log = SystemLog()
    register_system_log(bus, log)
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens,
                  events=bus, system_log=log)
    return ctx, buffer, screens, bus, log


def test_err_pushes_a_detail_screen():
    ctx, buffer, screens, bus, log = make_err_context()
    err_command(ctx, [])
    assert isinstance(screens.active, DetailScreen)


def test_err_with_no_entries_shows_a_placeholder():
    ctx, buffer, screens, bus, log = make_err_context()
    err_command(ctx, [])
    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "No warnings or errors." in full


def test_err_shows_logged_warnings_and_errors():
    ctx, buffer, screens, bus, log = make_err_context()
    bus.publish(PowerUsageCheckedEvent(total_power_usage=150.0, psu_output_watts=100.0, over_budget=True))
    bus.publish(ProcessKilledEvent(pid=1, name="init", killed_by="root", critical=True))

    err_command(ctx, [])

    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "WARNING" in full
    assert "150" in full
    assert "ERROR" in full
    assert "init" in full


def test_err_shows_newest_entries_first():
    ctx, buffer, screens, bus, log = make_err_context()
    log.warning("first warning")
    log.error("second, more recent error")

    err_command(ctx, [])

    full = "".join(row_text(buffer, r) for r in range(buffer.rows))
    assert full.index("second, more recent error") < full.index("first warning")


def test_err_updates_live_when_a_new_entry_is_logged():
    ctx, buffer, screens, bus, log = make_err_context()
    err_command(ctx, [])
    screen = screens.active
    assert screen._refresh is not None

    bus.publish(PowerUsageCheckedEvent(total_power_usage=150.0, psu_output_watts=100.0, over_budget=True))
    screen._tick(dt=0.0)

    full = "".join("".join(buffer.get_cell(c, r).char for c in range(buffer.cols)) for r in range(buffer.rows))
    assert "WARNING" in full


def test_err_without_a_system_log_falls_back_to_an_empty_one():
    """ctx.system_log is None outside the real app (e.g. a minimal test
    context) -- the screen must still render instead of raising."""
    buffer = ScreenBuffer(80, 24)
    screens = ScreenManager()
    ctx = Context(session_id="s", user="root", cwd="/", screen=buffer, screens=screens)
    err_command(ctx, [])  # should not raise
    assert isinstance(screens.active, DetailScreen)
