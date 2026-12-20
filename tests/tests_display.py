import re
import struct
from datetime import datetime
from unittest.mock import patch

import moderngl
import numpy as np
import pytest
from PIL import Image

from horus.display.colors import NAMED_COLORS
from horus.display.font_atlas import FontAtlas, FontRegistry
from horus.display.renderer import Renderer
from horus.display.screen_buffer import Cell, ScreenBuffer
from horus.display.sprite_atlas import SpriteAtlas
from horus.display.status_bar import LABELS, StatusBar
from horus.display.window import DisplayWindow

FONT = "Px437_IBM_VGA_8x16.ttf"


def make_atlas(char_width=8, char_height=16):
    return FontAtlas(FONT, char_width, char_height)


def make_renderer(cols=10, rows=5, char_width=8, char_height=16, status_bar=None, sprite_atlas=None):
    buffer = ScreenBuffer(cols, rows)
    atlas = make_atlas(char_width, char_height)
    ctx = moderngl.create_context(standalone=True)
    return Renderer(buffer, atlas, ctx, status_bar=status_bar, sprite_atlas=sprite_atlas), buffer, atlas


def make_sprite_png(dir_path, name="icon", width=4, height=2, rgba=(200, 50, 50, 255)) -> None:
    """Writes a small solid-color RGBA PNG into dir_path, for tests that need
    a real sprite file without depending on the project's own art assets."""
    Image.new("RGBA", (width, height), rgba).save(dir_path / f"{name}.png")


def test_display_window_initialization():
    window = DisplayWindow(font_path=FONT, cols=80, rows=25, title="Test Window", char_width=8, char_height=16, width=640, height=400)
    try:
        assert window.buffer.cols == 80
        assert window.buffer.rows == 25
        assert window._char_width == 8
        assert window._char_height == 16
        assert window._window.width == 640
        assert window._window.height == 400
        assert window._window.caption == "Test Window"
    finally:
        window._window.close()


def test_display_window_auto_computes_cols_rows_with_margin():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=16)
    try:
        assert window.buffer.cols == (640 - 32) // 8
        assert window.buffer.rows == (400 - 32) // 16
    finally:
        window._window.close()


def test_on_resize_keeps_the_grid_size_fixed_and_scales_the_glyph_size():
    """Resizing the OS window must not change how many cols/rows fit --
    every layout (sized in grid cells) stays the same relative size; the
    window instead zooms the same grid in/out by scaling char_width/height."""
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        window._on_resize(320, 160)
        assert window.buffer.cols == 80  # unchanged from the initial 640 // 8
        assert window.buffer.rows == 25  # unchanged from the initial 400 // 16
        assert window.char_width == 320 // 80
        assert window.char_height == 160 // 25
        assert window._renderer.font_atlas.char_width == window.char_width
        assert window._renderer.font_atlas.char_height == window.char_height
    finally:
        window._window.close()


def test_display_window_wires_a_sprite_atlas_into_the_renderer():
    window = DisplayWindow(font_path=FONT, cols=80, rows=25, char_width=8, char_height=16, width=640, height=400)
    try:
        assert window._renderer.sprite_atlas is window.sprite_atlas
        assert window.sprite_atlas.exists("disk") is True
    finally:
        window._window.close()


def test_display_window_has_a_status_bar_matching_the_buffer_width():
    window = DisplayWindow(font_path=FONT, cols=80, rows=25, char_width=8, char_height=16, width=640, height=400)
    try:
        assert window.status_bar.buffer.cols == 80
        assert window.status_bar.buffer.rows == 1
        assert window._renderer.status_bar is window.status_bar.buffer
    finally:
        window._window.close()


def test_on_resize_also_resizes_the_status_bar():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        window._on_resize(320, 160)
        assert window.status_bar.buffer.cols == window.buffer.cols == 80
    finally:
        window._window.close()


def test_set_char_size_rebuilds_atlas_and_refits_grid():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    try:
        window.set_char_size(16, 32)
        assert window.char_width == 16
        assert window.char_height == 32
        assert window._renderer.font_atlas.char_width == 16
        assert window._renderer.font_atlas.char_height == 32
        assert window.buffer.cols == 320 // 16
        assert window.buffer.rows == 160 // 32
    finally:
        window._window.close()


def test_set_font_swaps_atlas_without_changing_grid_size():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    try:
        cols_before, rows_before = window.buffer.cols, window.buffer.rows
        window.set_font("Terminus (TTF) 500.ttf")
        assert window.font_path == "Terminus (TTF) 500.ttf"
        assert window._renderer.font_atlas.font_path.name == "Terminus (TTF) 500.ttf"
        assert window.buffer.cols == cols_before
        assert window.buffer.rows == rows_before
    finally:
        window._window.close()


def test_set_window_size_resizes_window_and_scales_the_glyph_size():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    try:
        window.set_window_size(640, 320)
        assert window.window_size == (640, 320)
        assert window.buffer.cols == 320 // 8  # unchanged -- same grid, not more characters
        assert window.buffer.rows == 160 // 16
        assert window.char_width == 640 // (320 // 8)
        assert window.char_height == 320 // (160 // 16)
    finally:
        window._window.close()


def test_on_text_key_press_claims_escape_so_pyglet_does_not_close_the_window():
    """Regression test: pyglet.window.Window's own default on_key_press handler
    closes the window on Escape. Our handler is pushed on top via push_handlers(),
    but returning nothing (falsy) lets the event keep propagating down to that
    default -- so any key we forward to a callback must be reported as handled."""
    import pyglet

    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    try:
        window.set_text_handler(on_key=lambda symbol, modifiers: None)
        result = window._on_text_key_press(pyglet.window.key.ESCAPE, 0)
        assert result == pyglet.event.EVENT_HANDLED
    finally:
        window._window.close()


def test_on_text_key_press_without_a_callback_leaves_the_event_unhandled():
    import pyglet

    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    try:
        result = window._on_text_key_press(pyglet.window.key.ESCAPE, 0)  # no set_text_handler call
        assert result == pyglet.event.EVENT_UNHANDLED
    finally:
        window._window.close()


def test_close_closes_the_underlying_window():
    """Regression test: DisplayWindow.close() didn't exist at all, so any
    caller (e.g. an 'Exit' menu option) crashed with AttributeError."""
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=320, height=160, margin=0)
    window.close()  # should not raise
    assert window._window.context is None  # pyglet clears this on close


# --- ScreenBuffer ---

def test_screen_buffer_starts_blank_and_dirty():
    buffer = ScreenBuffer(5, 2)
    assert buffer.dirty is True
    assert buffer.get_cell(0, 0) == Cell(fg_color=buffer.default_fg, bg_color=buffer.default_bg)


def test_write_string_fills_cells():
    buffer = ScreenBuffer(5, 2)
    buffer.write_string(0, 0, "abc", fg=(1, 2, 3), bg=(4, 5, 6))
    assert buffer.get_cell(0, 0).char == "a"
    assert buffer.get_cell(1, 0).char == "b"
    assert buffer.get_cell(2, 0).char == "c"
    assert buffer.get_cell(2, 0).fg_color == (1, 2, 3)
    assert buffer.get_cell(2, 0).bg_color == (4, 5, 6)
    assert buffer.get_cell(3, 0).char == " "


def test_write_string_marks_dirty():
    buffer = ScreenBuffer(5, 2)
    buffer.dirty = False
    buffer.write_string(0, 0, "x")
    assert buffer.dirty is True


def test_write_string_wraps_to_next_row_instead_of_truncating():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "ABCDEF")
    assert "".join(buffer.get_cell(c, 0).char for c in range(3)) == "ABC"
    assert "".join(buffer.get_cell(c, 1).char for c in range(3)) == "DEF"


def test_write_string_drops_overflow_beyond_available_rows():
    buffer = ScreenBuffer(3, 1)
    buffer.write_string(0, 0, "ABCDEF")
    assert "".join(buffer.get_cell(c, 0).char for c in range(3)) == "ABC"


def test_resize_rewraps_content_without_losing_it():
    buffer = ScreenBuffer(30, 1)
    buffer.write_string(0, 0, "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234")

    buffer.resize(10, 3)
    assert "".join(buffer.get_cell(c, 0).char for c in range(10)) == "ABCDEFGHIJ"
    assert "".join(buffer.get_cell(c, 2).char for c in range(10)) == "UVWXYZ1234"

    buffer.resize(30, 1)
    assert "".join(buffer.get_cell(c, 0).char for c in range(30)) == "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"


def test_resize_survives_temporarily_too_small_grid():
    buffer = ScreenBuffer(30, 1)
    buffer.write_string(0, 0, "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234")

    buffer.resize(10, 1)  # only "ABCDEFGHIJ" fits, rest has nowhere to wrap to
    buffer.resize(30, 1)
    assert "".join(buffer.get_cell(c, 0).char for c in range(30)) == "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"


def test_resize_marks_dirty():
    buffer = ScreenBuffer(5, 2)
    buffer.dirty = False
    buffer.resize(6, 2)
    assert buffer.dirty is True


def test_scroll_up_shifts_rows():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.write_string(0, 1, "BBB")
    buffer.scroll("u", 1)
    assert "".join(buffer.get_cell(c, 0).char for c in range(3)) == "BBB"
    assert "".join(buffer.get_cell(c, 1).char for c in range(3)) == "   "


def test_scroll_invalid_direction_raises():
    buffer = ScreenBuffer(3, 2)
    with pytest.raises(ValueError):
        buffer.scroll("x", 1)


def test_clear_resets_cells_and_write_history():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.clear()
    assert buffer.get_cell(0, 0).char == " "
    buffer.resize(3, 2)  # replays write history; should stay blank since it was cleared
    assert buffer.get_cell(0, 0).char == " "


# --- ScreenBuffer: scrollback / colors ---

def test_scroll_up_moves_pushed_rows_into_scrollback():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.write_string(0, 1, "BBB")
    buffer.scroll("u", 1)
    assert len(buffer._scrollback) == 1
    assert "".join(c.char for c in buffer._scrollback[0]) == "AAA"


def test_get_cell_reads_from_scrollback_when_view_offset_set():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.write_string(0, 1, "BBB")
    buffer.scroll("u", 1)  # "AAA" -> scrollback, live becomes ["BBB", blank]
    buffer.scroll_view(1)
    assert "".join(buffer.get_cell(c, 0).char for c in range(3)) == "AAA"
    assert "".join(buffer.get_cell(c, 1).char for c in range(3)) == "BBB"


def test_scroll_view_clamps_to_available_history():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.scroll("u", 1)
    buffer.scroll_view(100)
    assert buffer.view_offset == len(buffer._scrollback)
    buffer.scroll_view(-100)
    assert buffer.view_offset == 0


def test_write_string_resets_view_offset_to_live():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.scroll("u", 1)
    buffer.scroll_view(1)
    assert buffer.view_offset != 0
    buffer.write_string(0, 0, "X")
    assert buffer.view_offset == 0


def buffer_rows(buffer):
    return ["".join(buffer.get_cell(c, r).char for c in range(buffer.cols)).rstrip() for r in range(buffer.rows)]


def terminal(cols, rows, lines):
    """A buffer written to like a terminal: scrolling up when it is full,
    the cursor on the fresh row below the last line."""
    buffer = ScreenBuffer(cols, rows)
    for text in lines:
        needed = max(1, -(-len(text) // cols))
        buffer.write_string(0, buffer.cursor_row, text)
        buffer.cursor_row += needed
        if buffer.cursor_row > rows - 1:
            buffer.scroll("u", buffer.cursor_row - (rows - 1))
            buffer.cursor_row = rows - 1
    return buffer


def history(buffer):
    """Scrollback and screen together, without the blank rows at the end."""
    lines = ["".join(c.char for c in row).rstrip() for row in buffer._scrollback] + buffer_rows(buffer)
    while lines and not lines[-1]:
        lines.pop()
    return lines


NUMBERED = [f"line {i}" for i in range(1, 11)]


@pytest.mark.parametrize("cols,rows", [(20, 5), (20, 8), (20, 3), (40, 20), (8, 4)])
def test_resize_after_scrolling_keeps_every_line_in_order(cols, rows):
    """Regression test: the write log ignored scrolling, so a resize put
    everything written after the first scroll into the same row."""
    buffer = terminal(20, 5, NUMBERED)
    buffer.resize(cols, rows)
    assert history(buffer) == NUMBERED
    assert buffer.cursor_row == min(rows - 1, len(NUMBERED))
    assert buffer_rows(buffer)[buffer.cursor_row] == ""           # the cursor is on the fresh row, not on old output
    assert buffer_rows(buffer)[buffer.cursor_row - 1] == "line 10"


def test_resize_to_the_same_size_changes_nothing():
    buffer = terminal(20, 5, NUMBERED)
    before = (history(buffer), buffer_rows(buffer), len(buffer._scrollback), buffer.cursor_row)
    buffer.resize(20, 5)
    assert (history(buffer), buffer_rows(buffer), len(buffer._scrollback), buffer.cursor_row) == before


def test_resize_keeps_the_scrollback_reachable():
    buffer = terminal(20, 5, NUMBERED)
    buffer.resize(20, 4)
    assert len(buffer._scrollback) == 7
    buffer.scroll_view(100)
    assert buffer_rows(buffer) == ["line 1", "line 2", "line 3", "line 4"]


def test_resize_moves_the_following_lines_down_when_a_line_wraps_now():
    buffer = terminal(20, 5, ["a short one", "ABCDEFGHIJKLMNOP", "last"])
    buffer.resize(10, 8)
    assert history(buffer) == ["a short on", "e", "ABCDEFGHIJ", "KLMNOP", "last"]
    buffer.resize(20, 5)
    assert history(buffer) == ["a short one", "ABCDEFGHIJKLMNOP", "last"]


def test_resize_keeps_blank_lines():
    buffer = terminal(20, 5, ["one", "", "two", "", "", "three"])
    buffer.resize(30, 4)
    assert history(buffer) == ["one", "", "two", "", "", "three"]


def test_resize_keeps_the_cursor_behind_the_typed_text():
    buffer = terminal(20, 5, NUMBERED)
    buffer.write_string(0, buffer.cursor_row, "net> ")
    buffer.write_string(5, buffer.cursor_row, "scan server")
    buffer.cursor_col = 16
    buffer.resize(10, 6)
    assert buffer_rows(buffer)[-2:] == ["net> scan", "server"]
    assert (buffer.cursor_col, buffer.cursor_row) == (6, 5)


def test_resize_keeps_the_colors_of_a_recolor():
    buffer = terminal(20, 5, NUMBERED)
    buffer.recolor_all(fg=(1, 1, 1), bg=(2, 2, 2))
    buffer.resize(20, 8)
    cell = buffer.get_cell(0, 0)
    assert (cell.fg_color, cell.bg_color) == ((1, 1, 1), (2, 2, 2))


def test_resize_after_restore_brings_the_scrollback_back():
    buffer = terminal(20, 5, NUMBERED)
    snap = buffer.snapshot()
    buffer.clear()  # an overlay
    buffer.restore(snap)
    buffer.resize(20, 5)
    assert history(buffer) == NUMBERED


def test_clear_resets_scrollback_and_view_offset():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AAA")
    buffer.scroll("u", 1)
    buffer.scroll_view(1)
    buffer.clear()
    assert buffer._scrollback == []
    assert buffer.view_offset == 0


def test_snapshot_restore_round_trip_at_same_size():
    buffer = ScreenBuffer(5, 2)
    buffer.write_string(0, 0, "hi")
    buffer.cursor_col, buffer.cursor_row = 2, 0
    snap = buffer.snapshot()
    buffer.clear()
    buffer.restore(snap)
    assert "".join(buffer.get_cell(c, 0).char for c in range(5)) == "hi   "
    assert (buffer.cursor_col, buffer.cursor_row) == (2, 0)


def test_restore_after_grid_grew_pads_with_blank_cells():
    buffer = ScreenBuffer(3, 2)
    buffer.write_string(0, 0, "AB")
    snap = buffer.snapshot()
    buffer.resize(5, 3)  # grid changed size while the snapshot was held elsewhere
    buffer.restore(snap)
    assert "".join(buffer.get_cell(c, 0).char for c in range(5)) == "AB   "
    assert buffer.get_cell(0, 2).char == " "  # new row beyond the old grid is blank, not an IndexError


def test_restore_after_grid_shrank_clips_and_clamps_cursor():
    buffer = ScreenBuffer(5, 3)
    buffer.write_string(0, 0, "ABCDE")
    buffer.cursor_col, buffer.cursor_row = 4, 2
    snap = buffer.snapshot()
    buffer.resize(3, 1)
    buffer.restore(snap)  # should not raise despite the smaller grid
    assert "".join(buffer.get_cell(c, 0).char for c in range(3)) == "ABC"
    assert buffer.cursor_col <= 2
    assert buffer.cursor_row <= 0


def test_snapshot_restore_round_trips_cursor_enabled():
    buffer = ScreenBuffer(5, 2)
    buffer.cursor_enabled = False
    snap = buffer.snapshot()
    buffer.cursor_enabled = True
    buffer.restore(snap)
    assert buffer.cursor_enabled is False


def test_restore_also_restores_the_write_history_for_future_resizes():
    """Regression test: a menu overlay clear()s the buffer (which wipes _writes)
    before rendering itself, then restore() brings the underlying content back.
    Without restoring _writes too, a resize() after that point would replay the
    overlay's stale writes on top of whatever the restored screen rendered next,
    corrupting the display (this is exactly what happened when dragging the
    window bigger while the settings menu was open)."""
    buffer = ScreenBuffer(20, 5)
    buffer.write_string(0, 0, "Menu")
    buffer.write_string(0, 2, "> Back to Shell")
    snap = buffer.snapshot()

    buffer.clear()  # simulates a submenu's on_push()
    buffer.write_string(0, 0, "Settings")
    buffer.write_string(0, 2, "> Window Size: < 2560x1440 >")

    buffer.restore(snap)  # simulates the submenu's on_pop()
    buffer.write_string(0, 2, "> Back to Shell")  # simulates a re-render after restore (e.g. arrow key)

    buffer.resize(20, 6)  # simulates dragging the window bigger
    assert "".join(buffer.get_cell(c, 0).char for c in range(20)).rstrip() == "Menu"
    assert "".join(buffer.get_cell(c, 2).char for c in range(20)).rstrip() == "> Back to Shell"


def test_set_default_color_changes_future_writes():
    buffer = ScreenBuffer(5, 2)
    buffer.set_default_color(fg=(9, 9, 9))
    buffer.write_string(0, 0, "x")
    assert buffer.get_cell(0, 0).fg_color == (9, 9, 9)


def test_set_default_bg_repaints_from_cursor_onward_only():
    buffer = ScreenBuffer(5, 2)
    buffer.write_string(0, 0, "x")  # cell at (0,0), before the cursor
    buffer.cursor_row, buffer.cursor_col = 0, 1
    buffer.set_default_color(bg=(7, 7, 7))
    assert buffer.get_cell(0, 0).bg_color != (7, 7, 7)
    assert buffer.get_cell(1, 0).bg_color == (7, 7, 7)
    assert buffer.get_cell(0, 1).bg_color == (7, 7, 7)


def test_recolor_all_updates_live_and_scrollback_cells():
    buffer = ScreenBuffer(5, 2)
    buffer.write_string(0, 0, "x")
    buffer.scroll("u", 1)
    buffer.recolor_all(fg=(1, 1, 1), bg=(2, 2, 2))
    assert buffer._scrollback[0][0].fg_color == (1, 1, 1)
    assert buffer._scrollback[0][0].bg_color == (2, 2, 2)
    assert buffer.get_cell(0, 0).fg_color == (1, 1, 1)


# --- ScreenBuffer: sprites ---

def test_place_sprite_stores_it_and_marks_dirty():
    buffer = ScreenBuffer(5, 2)
    buffer.dirty = False
    buffer.place_sprite(1, 0, "disk")
    assert buffer.sprites == {(1, 0): "disk"}
    assert buffer.dirty is True


def test_clear_sprite_removes_it_and_marks_dirty():
    buffer = ScreenBuffer(5, 2)
    buffer.place_sprite(1, 0, "disk")
    buffer.dirty = False
    buffer.clear_sprite(1, 0)
    assert buffer.sprites == {}
    assert buffer.dirty is True


def test_clear_sprite_on_an_empty_anchor_is_a_noop():
    buffer = ScreenBuffer(5, 2)
    buffer.dirty = False
    buffer.clear_sprite(1, 0)
    assert buffer.dirty is False


def test_clear_also_removes_placed_sprites():
    buffer = ScreenBuffer(5, 2)
    buffer.place_sprite(1, 0, "disk")
    buffer.clear()
    assert buffer.sprites == {}


def test_resize_preserves_placed_sprites():
    """Unlike scrollback, sprites aren't reflowable text -- resize() (e.g.
    from a window resize that keeps cols/rows fixed, see DisplayWindow's
    _on_resize) must not silently drop them."""
    buffer = ScreenBuffer(5, 2)
    buffer.place_sprite(1, 0, "disk")
    buffer.resize(5, 2)
    assert buffer.sprites == {(1, 0): "disk"}


def test_snapshot_restore_round_trips_sprites():
    buffer = ScreenBuffer(5, 2)
    buffer.place_sprite(1, 0, "disk")
    snap = buffer.snapshot()
    buffer.clear()
    buffer.restore(snap)
    assert buffer.sprites == {(1, 0): "disk"}


def test_place_sprite_with_a_crop_keeps_it_until_the_sprite_is_cleared_or_placed_again():
    buffer = ScreenBuffer(5, 4)
    buffer.place_sprite(1, 0, "disk", crop=(1, 2))
    assert buffer.sprite_crops == {(1, 0): (1, 2)}
    buffer.place_sprite(1, 0, "disk")  # placed whole again
    assert buffer.sprite_crops == {}
    buffer.place_sprite(1, 0, "disk", crop=(0, 1))
    buffer.clear_sprite(1, 0)
    assert buffer.sprite_crops == {}
    buffer.place_sprite(2, 1, "disk", crop=(0, 1))
    buffer.clear()
    assert buffer.sprite_crops == {}


def test_snapshot_restore_round_trips_sprite_crops():
    buffer = ScreenBuffer(5, 4)
    buffer.place_sprite(1, 0, "disk", crop=(1, 2))
    snap = buffer.snapshot()
    buffer.clear()
    buffer.restore(snap)
    assert buffer.sprite_crops == {(1, 0): (1, 2)}


# --- FontAtlas / FontRegistry ---

def test_font_atlas_rasterizes_printable_ascii_plus_the_extra_glyphs():
    from horus.display.font_atlas import EXTRA_GLYPHS
    atlas = make_atlas()
    assert set(atlas.glyphs.keys()) == {chr(c) for c in range(32, 127)} | set(EXTRA_GLYPHS)
    assert atlas.get_glyph("A").shape == (16, 8)
    assert atlas.get_glyph("■").any()   # the lamp glyph actually has ink, not a blank cell


def test_font_atlas_resolves_bare_filename_against_fonts_dir():
    atlas = make_atlas()
    assert atlas.font_path.name == FONT
    assert atlas.font_path.is_file()


def test_font_atlas_missing_font_raises():
    with pytest.raises(FileNotFoundError):
        FontAtlas("does-not-exist.ttf", 8, 16)


def test_get_glyph_missing_char_raises():
    atlas = make_atlas()
    atlas.glyphs.pop("A")
    with pytest.raises(ValueError):
        atlas.get_glyph("A")


def test_font_registry_first_registered_becomes_active():
    registry = FontRegistry()
    atlas = make_atlas()
    registry.register("vga", atlas)
    assert registry.active() is atlas


def test_font_registry_set_active_switches():
    registry = FontRegistry()
    a, b = make_atlas(), make_atlas()
    registry.register("a", a)
    registry.register("b", b)
    registry.set_active("b")
    assert registry.active() is b
    assert registry.get("a") is a


def test_font_registry_set_active_unknown_raises():
    registry = FontRegistry()
    registry.register("a", make_atlas())
    with pytest.raises(ValueError):
        registry.set_active("missing")


def test_font_registry_get_unknown_raises():
    registry = FontRegistry()
    with pytest.raises(ValueError):
        registry.get("missing")


def test_font_registry_active_without_registration_raises():
    registry = FontRegistry()
    with pytest.raises(ValueError):
        registry.active()


# --- SpriteAtlas ---

def test_sprite_atlas_loads_and_caches_a_sprite(tmp_path):
    make_sprite_png(tmp_path, "disk", width=4, height=2, rgba=(200, 50, 50, 255))
    atlas = SpriteAtlas(tmp_path)
    block = atlas.get("disk")
    assert block.shape == (2, 4, 4)
    assert tuple(block[0, 0]) == (200, 50, 50, 255)
    assert atlas.get("disk") is block  # cached, not reloaded


def test_sprite_atlas_resolves_bare_name_against_sprites_dir(tmp_path):
    make_sprite_png(tmp_path, "disk")
    atlas = SpriteAtlas(tmp_path)
    assert atlas.exists("disk") is True
    assert atlas.exists("missing") is False


def test_sprite_atlas_missing_sprite_raises(tmp_path):
    atlas = SpriteAtlas(tmp_path)
    with pytest.raises(FileNotFoundError):
        atlas.get("does-not-exist")


def test_sprite_atlas_cell_span_rounds_up_to_whole_cells(tmp_path):
    make_sprite_png(tmp_path, "disk", width=20, height=17)
    atlas = SpriteAtlas(tmp_path)
    assert atlas.cell_span("disk", char_width=8, char_height=16) == (3, 2)  # ceil(20/8), ceil(17/16)


def test_project_ships_a_disk_sprite():
    """Regression guard for the actual asset shipped in assets/sprites --
    catches it being renamed/removed without updating any code that
    references it by name."""
    atlas = SpriteAtlas()
    assert atlas.exists("disk") is True


# --- Renderer ---

def test_renderer_pixel_buffer_matches_grid_size():
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)
    assert renderer._pixel_buffer.shape == (5 * atlas.char_height, 10 * atlas.char_width, 3)


def test_renderer_block_cache_reuses_identical_combo():
    renderer, buffer, atlas = make_renderer()
    block1 = renderer._get_block("A", (1, 2, 3), (4, 5, 6))
    block2 = renderer._get_block("A", (1, 2, 3), (4, 5, 6))
    assert block1 is block2
    assert len(renderer._block_cache) == 1


def test_renderer_skips_rebuild_when_not_dirty():
    renderer, buffer, atlas = make_renderer()
    calls = []
    original = renderer._build_pixel_buffer
    def counting():
        calls.append(1)
        original()
    renderer._build_pixel_buffer = counting

    renderer.render(200, 100)
    assert len(calls) == 1

    renderer.render(200, 100)
    assert len(calls) == 1  # nothing changed, should be skipped

    buffer.write_string(0, 0, "x")
    renderer.render(200, 100)
    assert len(calls) == 2


def test_renderer_set_font_atlas_swaps_atlas_and_clears_block_cache():
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)
    renderer._get_block("A", (1, 2, 3), (4, 5, 6))
    assert len(renderer._block_cache) == 1

    new_atlas = make_atlas(char_width=16, char_height=32)
    renderer.set_font_atlas(new_atlas)
    assert renderer.font_atlas is new_atlas
    assert renderer._block_cache == {}
    assert buffer.dirty is True


def test_renderer_rebuilds_pixel_buffer_when_screen_buffer_resizes():
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)
    buffer.resize(20, 8)
    renderer.render(200, 100)
    assert renderer._pixel_buffer.shape == (8 * atlas.char_height, 20 * atlas.char_width, 3)


def test_renderer_quad_geometry_insets_by_margin():
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)  # content = 80x80 px, square
    window_width, window_height, margin = 100, 100, 10
    renderer._update_quad_geometry(window_width, window_height, margin)

    raw = renderer._quad_vbo.read()
    left, bottom, _, _, right, bottom2, _, _, left2, top, _, _, right2, top2, _, _ = struct.unpack("16f", raw)

    expected_inset = margin / (window_width / 2) - 1.0
    assert left == pytest.approx(expected_inset)
    assert top == pytest.approx(-expected_inset)
    assert right < 1.0
    assert bottom > -1.0


def test_renderer_sets_the_char_height_uniform_for_the_crt_shader():
    """Scanlines in crt.frag scale off this uniform (on-screen character
    height, not a fixed pixel width) so they stay proportional to the text
    at any window size -- see the shader's own comment."""
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)
    renderer.render(200, 100)

    expected = renderer._display_size[1] / renderer._total_rows()
    assert renderer._program["char_height"].value == pytest.approx(expected)


def test_renderer_char_height_uniform_grows_with_the_window():
    """Regression guard: the whole point is that this scales with window
    size -- a bigger window (same grid) must report a bigger on-screen
    character height, not a value pinned to the glyph atlas's own texel
    size."""
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)

    renderer.render(200, 100)
    small = renderer._program["char_height"].value

    renderer.render(400, 200)
    large = renderer._program["char_height"].value

    assert large > small


# --- Renderer + status bar ---

def test_renderer_without_a_status_bar_behaves_as_before():
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, status_bar=None)
    assert renderer._pixel_buffer.shape == (5 * atlas.char_height, 10 * atlas.char_width, 3)


def test_renderer_pixel_buffer_reserves_extra_rows_for_the_status_bar():
    status_bar = ScreenBuffer(10, 1)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, status_bar=status_bar)
    assert renderer._pixel_buffer.shape == ((5 + 1) * atlas.char_height, 10 * atlas.char_width, 3)


def test_renderer_draws_the_status_bar_below_the_main_content():
    status_bar = ScreenBuffer(1, 1)
    status_bar.write_string(0, 0, "X", fg=(9, 9, 9), bg=(8, 8, 8))
    renderer, buffer, atlas = make_renderer(cols=1, rows=1, status_bar=status_bar)
    renderer.render(200, 100)

    status_row_pixel = renderer._pixel_buffer[atlas.char_height, 0]  # first pixel row of the status bar
    x_block = renderer._get_block("X", (9, 9, 9), (8, 8, 8))
    assert (status_row_pixel == x_block[0, 0]).all()


def test_renderer_rebuilds_when_only_the_status_bar_is_dirty():
    status_bar = ScreenBuffer(10, 1)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, status_bar=status_bar)
    renderer.render(200, 100)  # initial build clears both dirty flags
    assert buffer.dirty is False
    assert status_bar.dirty is False

    status_bar.write_string(0, 0, "!")
    calls = []
    original = renderer._build_pixel_buffer
    def counting():
        calls.append(1)
        original()
    renderer._build_pixel_buffer = counting

    renderer.render(200, 100)
    assert calls == [1]
    assert status_bar.dirty is False


def test_renderer_set_font_atlas_also_marks_the_status_bar_dirty():
    status_bar = ScreenBuffer(10, 1)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, status_bar=status_bar)
    status_bar.dirty = False

    renderer.set_font_atlas(make_atlas(char_width=16, char_height=32))
    assert status_bar.dirty is True


# --- Renderer + sprites ---

def test_renderer_without_sprite_atlas_ignores_placed_sprites():
    """No sprite_atlas passed in (the default) -- renderer must behave
    exactly as it did before sprites existed, not raise on a placement it
    has no way to resolve."""
    renderer, buffer, atlas = make_renderer(cols=10, rows=5)
    buffer.place_sprite(0, 0, "disk")
    renderer.render(200, 100)  # should not raise


def test_renderer_composites_an_opaque_sprite_onto_the_pixel_buffer(tmp_path):
    make_sprite_png(tmp_path, "disk", width=2, height=2, rgba=(255, 0, 0, 255))
    sprite_atlas = SpriteAtlas(tmp_path)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, sprite_atlas=sprite_atlas)
    buffer.cursor_enabled = False  # the default cursor sits on (0,0) too -- keep it out of the way
    buffer.place_sprite(0, 0, "disk")
    renderer.render(200, 100)

    assert tuple(renderer._pixel_buffer[0, 0]) == (255, 0, 0)
    assert tuple(renderer._pixel_buffer[1, 1]) == (255, 0, 0)
    # outside the 2x2 sprite but still inside the same char cell -- untouched background
    assert tuple(renderer._pixel_buffer[0, 3]) == buffer.default_bg


def test_renderer_draws_only_the_cropped_cell_rows_of_a_sprite(tmp_path):
    stripes = Image.new("RGBA", (8, 48), (255, 0, 0, 255))  # three cell rows: red, green, blue
    stripes.paste((0, 255, 0, 255), (0, 16, 8, 32))
    stripes.paste((0, 0, 255, 255), (0, 32, 8, 48))
    stripes.save(tmp_path / "stripes.png")
    renderer, buffer, _ = make_renderer(cols=10, rows=5, sprite_atlas=SpriteAtlas(tmp_path))
    buffer.cursor_enabled = False
    buffer.place_sprite(2, 1, "stripes", crop=(1, 1))  # the green one, at the anchor
    renderer.render(200, 100)

    assert tuple(renderer._pixel_buffer[16, 16]) == (0, 255, 0)
    assert tuple(renderer._pixel_buffer[31, 23]) == (0, 255, 0)
    assert tuple(renderer._pixel_buffer[32, 16]) == buffer.default_bg  # not the blue one below it
    assert tuple(renderer._pixel_buffer[15, 16]) == buffer.default_bg


def test_renderer_alpha_blends_a_semi_transparent_sprite(tmp_path):
    make_sprite_png(tmp_path, "disk", width=1, height=1, rgba=(255, 0, 0, 128))
    sprite_atlas = SpriteAtlas(tmp_path)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, sprite_atlas=sprite_atlas)
    buffer.cursor_enabled = False  # the default cursor sits on (0,0) too -- keep it out of the way
    buffer.place_sprite(0, 0, "disk")
    renderer.render(200, 100)

    bg = np.array(buffer.default_bg, dtype=np.float32)
    fg = np.array((255, 0, 0), dtype=np.float32)
    alpha = 128 / 255.0
    expected = (alpha * fg + (1.0 - alpha) * bg).astype(np.uint8)
    assert tuple(renderer._pixel_buffer[0, 0]) == tuple(expected)


def test_renderer_skips_an_unknown_sprite_name_without_raising(tmp_path):
    sprite_atlas = SpriteAtlas(tmp_path)  # no sprites written -- "disk" isn't resolvable
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, sprite_atlas=sprite_atlas)
    buffer.cursor_enabled = False  # the default cursor sits on (0,0) too -- keep it out of the way
    buffer.place_sprite(0, 0, "disk")
    renderer.render(200, 100)  # should not raise
    assert tuple(renderer._pixel_buffer[0, 0]) == buffer.default_bg


def test_renderer_clips_a_sprite_that_overflows_the_buffer(tmp_path):
    make_sprite_png(tmp_path, "disk", width=6, height=6, rgba=(255, 0, 0, 255))
    sprite_atlas = SpriteAtlas(tmp_path)
    renderer, buffer, atlas = make_renderer(cols=1, rows=1, char_width=4, char_height=4, sprite_atlas=sprite_atlas)
    buffer.place_sprite(0, 0, "disk")
    renderer.render(20, 20)  # should not raise despite the 6x6 sprite exceeding the 4x4 buffer
    assert renderer._pixel_buffer.shape == (4, 4, 3)
    assert tuple(renderer._pixel_buffer[0, 0]) == (255, 0, 0)


def test_renderer_skips_a_sprite_anchored_entirely_outside_the_buffer(tmp_path):
    make_sprite_png(tmp_path, "disk")
    sprite_atlas = SpriteAtlas(tmp_path)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, sprite_atlas=sprite_atlas)
    buffer.place_sprite(100, 100, "disk")
    renderer.render(200, 100)  # should not raise


# --- StatusBar ---

def make_status_bar(cols=40):
    return StatusBar(cols)


def bar_text(bar):
    return "".join(bar.buffer.get_cell(c, 0).char for c in range(bar.buffer.cols))


def test_status_bar_starts_with_every_light_off():
    bar = make_status_bar()
    assert all(not bar.is_lit(label) for label in LABELS)


def test_status_bar_starts_hidden():
    """Only visible while the shell is the active screen -- see
    horus.__init__'s ScreenManager(on_active_changed=...) wiring."""
    bar = make_status_bar()
    assert bar.is_visible() is False
    assert bar_text(bar).strip() == ""


def test_status_bar_set_visible_shows_all_four_labels():
    bar = make_status_bar()
    bar.set_visible(True)
    assert bar.is_visible() is True
    text = bar_text(bar)
    for label in LABELS:
        assert label in text


def test_status_bar_set_visible_false_blanks_it_again():
    bar = make_status_bar()
    bar.set_visible(True)
    bar.set_visible(False)
    assert bar_text(bar).strip() == ""


def test_status_bar_becoming_visible_again_reflects_current_lit_state():
    """Lit state is tracked independently of visibility -- toggling the bar
    hidden and back doesn't lose or reset which lights are on."""
    bar = make_status_bar()
    bar.set_lit("PWR", True)  # lit while still hidden
    bar.set_visible(True)
    col = bar_text(bar).index("PWR")
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]


def test_status_bar_set_lit_turns_a_light_on():
    bar = make_status_bar()
    bar.set_lit("PWR", True)
    assert bar.is_lit("PWR") is True
    assert bar.is_lit("TEMP") is False  # others unaffected


def test_status_bar_lit_label_uses_amber_background():
    bar = make_status_bar()
    bar.set_visible(True)
    bar.set_lit("PWR", True)
    col = bar_text(bar).index("PWR")
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]


def test_status_bar_unlit_label_uses_the_default_background():
    bar = make_status_bar()
    bar.set_visible(True)
    col = bar_text(bar).index("SYS")
    assert bar.buffer.get_cell(col, 0).bg_color == bar.buffer.default_bg


def test_status_bar_set_lit_off_turns_a_light_back_off():
    bar = make_status_bar()
    bar.set_visible(True)
    bar.set_lit("SYS", True)
    bar.set_lit("SYS", False)
    assert bar.is_lit("SYS") is False
    col = bar_text(bar).index("SYS")
    assert bar.buffer.get_cell(col, 0).bg_color == bar.buffer.default_bg


def test_status_bar_resize_matches_the_new_width():
    bar = make_status_bar(cols=40)
    bar.set_visible(True)
    bar.set_lit("PWR", True)
    bar.resize(20)
    assert bar.buffer.cols == 20
    assert "PWR" in bar_text(bar)  # survives the resize, not blanked out


# --- StatusBar: blinking ---

def test_start_blinking_schedules_via_pyglet_clock():
    bar = make_status_bar()
    with patch("pyglet.clock.schedule_interval") as mock_schedule:
        bar.start_blinking(interval=0.25)
    mock_schedule.assert_called_once()
    callback, interval = mock_schedule.call_args[0]
    assert interval == 0.25
    assert callback == bar._toggle_blink


def test_stop_blinking_unschedules_the_tick():
    bar = make_status_bar()
    with patch("pyglet.clock.unschedule") as mock_unschedule:
        bar.stop_blinking()
    mock_unschedule.assert_called_once_with(bar._toggle_blink)


def test_blinking_toggles_a_lit_indicator_on_and_off():
    """The label text itself always stays put -- only its amber highlight
    blinks, the same way a car dashboard icon stays visible but its
    backlight flashes."""
    bar = make_status_bar()
    bar.set_visible(True)
    bar.set_lit("PWR", True)
    col = bar_text(bar).index("PWR")
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]

    bar._toggle_blink(dt=0.0)
    assert "PWR" in bar_text(bar)  # still there
    assert bar.buffer.get_cell(col, 0).bg_color == bar.buffer.default_bg  # but blinked off

    bar._toggle_blink(dt=0.0)
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]  # back on


# --- StatusBar: unlit text color tracks a source buffer (e.g. the shell's own) ---

def test_status_bar_without_a_source_buffer_uses_its_own_default_text_color():
    """Same as every plain make_status_bar() test above -- locked in
    explicitly here as the fallback this feature must not break."""
    bar = StatusBar(40)
    bar.set_visible(True)
    col = bar_text(bar).index("SYS")  # unlit
    assert bar.buffer.get_cell(col, 0).fg_color == bar.buffer.default_fg


def test_status_bar_lit_background_always_stays_amber_regardless_of_source_color():
    """The lit/blinking highlight is the warning-light color, not a themeable
    one -- only the unlit text follows the shell's color (see the test
    below), never the amber highlight itself."""
    source = ScreenBuffer(40, 24)
    source.set_default_color(fg=NAMED_COLORS["cyan"])
    bar = StatusBar(40, source_buffer=source)
    bar.set_visible(True)
    bar.set_lit("PWR", True)
    col = bar_text(bar).index("PWR")
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]


def test_status_bar_unlit_text_tracks_the_source_buffers_color():
    source = ScreenBuffer(40, 24)
    source.set_default_color(fg=NAMED_COLORS["cyan"])
    bar = StatusBar(40, source_buffer=source)
    bar.set_visible(True)
    col = bar_text(bar).index("SYS")  # never lit in this test
    assert bar.buffer.get_cell(col, 0).fg_color == NAMED_COLORS["cyan"]


def test_status_bar_picks_up_a_color_change_on_the_next_render():
    """No explicit notification wiring exists between cmd_misc.color and
    StatusBar -- the text color is simply read live every time _render()
    runs (e.g. every blink tick), so a change shows up the next time
    anything triggers a render, same as it would in the real game loop."""
    source = ScreenBuffer(40, 24)
    bar = StatusBar(40, source_buffer=source)
    bar.set_visible(True)
    col = bar_text(bar).index("SYS")  # unlit
    assert bar.buffer.get_cell(col, 0).fg_color == source.default_fg  # starts as the source's original color

    source.set_default_color(fg=NAMED_COLORS["cyan"])
    bar._toggle_blink(dt=0.0)  # forces a re-render, same as the running blink timer would
    assert bar.buffer.get_cell(col, 0).fg_color == NAMED_COLORS["cyan"]


def test_blinking_does_not_affect_unlit_indicators():
    bar = make_status_bar()
    bar.set_visible(True)
    bar._toggle_blink(dt=0.0)
    text = bar_text(bar)
    for label in LABELS:  # nothing lit -- every label stays put regardless of blink phase
        assert label in text


def test_blinking_does_not_render_anything_while_hidden():
    bar = make_status_bar()
    bar.set_lit("PWR", True)  # hidden by default
    bar._toggle_blink(dt=0.0)
    assert bar_text(bar).strip() == ""


def test_newly_lit_indicator_respects_the_current_blink_phase():
    bar = make_status_bar()
    bar.set_visible(True)
    bar._toggle_blink(dt=0.0)  # blink phase now off
    bar.set_lit("SYS", True)
    col = bar_text(bar).index("SYS")
    assert bar.buffer.get_cell(col, 0).bg_color == bar.buffer.default_bg  # lit, but blinked off right now


# --- StatusBar: the date and time ---

NOON = datetime(2026, 12, 20, 17, 52, 8)
STAMP = "2026-12-20 17:52:08"


def make_clock_bar(cols=60, now=NOON, **options):
    bar = StatusBar(cols, clock=lambda: now, **options)
    bar.set_visible(True)
    return bar


def test_status_bar_shows_the_date_and_time_at_its_right_end():
    text = bar_text(make_clock_bar(60))
    assert text.endswith(STAMP) and text.index(STAMP) == 60 - len(STAMP)
    for label in LABELS:  # the lights stay where they are
        assert label in text


def test_status_bar_clock_defaults_to_the_system_time():
    bar = StatusBar(60)
    bar.set_visible(True)
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", bar_text(bar))


def test_status_bar_clock_is_blank_while_the_bar_is_hidden():
    bar = make_clock_bar(60)
    bar.set_visible(False)
    assert bar_text(bar).strip() == ""


def test_status_bar_clock_follows_the_time_on_every_blink():
    now = {"value": NOON}
    bar = StatusBar(60, clock=lambda: now["value"])
    bar.set_visible(True)
    now["value"] = datetime(2027, 1, 2, 3, 4, 5)
    bar._toggle_blink(dt=0.0)  # the running blink timer re-renders like this
    assert bar_text(bar).endswith("2027-01-02 03:04:05")


def test_status_bar_clock_needs_room_beside_the_lights():
    lights = len(" PWR ") + len(" TEMP ") + len(" SYS ") + len(" MSC ") + 4  # each followed by a 1-cell gap
    fits = lights + len(STAMP)
    assert STAMP in bar_text(make_clock_bar(fits))
    too_narrow = bar_text(make_clock_bar(fits - 1))
    assert "2026" not in too_narrow and all(label in too_narrow for label in LABELS)


def test_status_bar_clock_follows_a_resize():
    bar = make_clock_bar(60)
    bar.resize(80)
    text = bar_text(bar)
    assert text.endswith(STAMP) and text.count(STAMP) == 1 and len(text) == 80


def test_status_bar_clock_uses_the_text_color_of_the_source_buffer():
    source = ScreenBuffer(60, 24)
    source.set_default_color(fg=NAMED_COLORS["cyan"])
    bar = make_clock_bar(60, source_buffer=source)
    col = bar_text(bar).index(STAMP)
    assert bar.buffer.get_cell(col, 0).fg_color == NAMED_COLORS["cyan"]


def test_status_bar_clock_does_not_disturb_a_lit_light():
    bar = make_clock_bar(60)
    bar.set_lit("PWR", True)
    col = bar_text(bar).index("PWR")
    assert bar.buffer.get_cell(col, 0).bg_color == NAMED_COLORS["amber"]
    assert bar_text(bar).endswith(STAMP)


# --- fixed char size (boot/menus/sys ignore the user's font size) ---

def test_fixed_char_size_overrides_the_users_size_and_lifting_it_restores_it():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        window.set_fixed_char_size((16, 32))
        assert (window.char_width, window.char_height) == (16, 32)
        assert (window.buffer.cols, window.buffer.rows) == (640 // 16, 400 // 32)
        assert window.user_char_size == (8, 16)

        window.set_fixed_char_size(None)
        assert (window.char_width, window.char_height) == (8, 16)
        assert (window.buffer.cols, window.buffer.rows) == (640 // 8, 400 // 16)
    finally:
        window._window.close()


def test_changing_the_users_size_while_fixed_only_applies_once_the_fixed_size_is_lifted():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        window.set_fixed_char_size((16, 32))
        window.set_char_size(24, 48)   # e.g. Font Size changed in the (fixed-size) settings menu
        assert (window.char_width, window.char_height) == (16, 32)
        assert window.user_char_size == (24, 48)

        window.set_fixed_char_size(None)
        assert (window.char_width, window.char_height) == (24, 48)
    finally:
        window._window.close()


def test_lifting_the_fixed_size_brings_back_the_screen_exactly_as_it_was():
    """The shell's content must survive a trip into sys/menus unchanged,
    rather than being re-wrapped by the two resizes in between."""
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        long_line = "x" * 70 + "END"
        window.buffer.write_string(0, 3, long_line)
        before = [[window.buffer.get_cell(c, r).char for c in range(window.buffer.cols)] for r in range(window.buffer.rows)]

        window.set_fixed_char_size((16, 32))
        window.buffer.clear()
        window.buffer.write_string(0, 0, "SYS SCREEN")
        window.set_fixed_char_size(None)

        after = [[window.buffer.get_cell(c, r).char for c in range(window.buffer.cols)] for r in range(window.buffer.rows)]
        assert after == before
    finally:
        window._window.close()


def test_switching_between_fixed_screens_keeps_the_original_snapshot():
    window = DisplayWindow(font_path=FONT, char_width=8, char_height=16, width=640, height=400, margin=0)
    try:
        window.buffer.write_string(0, 0, "shell")
        window.set_fixed_char_size((16, 32))
        window.buffer.write_string(0, 0, "menu ")
        window.set_fixed_char_size((16, 32))   # e.g. menu -> settings: already fixed, no new snapshot
        window.set_fixed_char_size(None)
        assert "".join(window.buffer.get_cell(c, 0).char for c in range(5)) == "shell"
    finally:
        window._window.close()


def test_renderer_enlarges_sprites_along_with_the_glyph_size(tmp_path):
    """At twice the base 8x16 glyph size a sprite is drawn twice as big, so
    it keeps covering the same grid cells regardless of the font size."""
    make_sprite_png(tmp_path, "disk", width=2, height=2, rgba=(255, 0, 0, 255))
    sprite_atlas = SpriteAtlas(tmp_path)
    renderer, buffer, atlas = make_renderer(cols=10, rows=5, char_width=16, char_height=32, sprite_atlas=sprite_atlas)
    buffer.cursor_enabled = False
    buffer.place_sprite(0, 0, "disk")
    renderer.render(400, 200)

    assert tuple(renderer._pixel_buffer[3, 3]) == (255, 0, 0)          # inside the 4x4 (2x scaled) sprite
    assert tuple(renderer._pixel_buffer[0, 5]) == buffer.default_bg     # just past it


# --- inset: a second buffer drawn smaller over part of the screen ---

def test_an_inset_is_dropped_by_clear_and_kept_by_snapshot_and_restore():
    from horus.display.screen_buffer import Inset
    buffer = ScreenBuffer(10, 5)
    inset = Inset(ScreenBuffer(8, 4), 1, 1, 4, 2)
    buffer.set_inset(inset)
    saved = buffer.snapshot()
    buffer.clear()
    assert buffer.inset is None
    buffer.restore(saved)
    assert buffer.inset is inset


def test_the_renderer_draws_an_inset_with_glyphs_sized_to_fit_its_area():
    from horus.display.screen_buffer import Inset
    renderer, buffer, atlas = make_renderer(cols=4, rows=2, char_width=16, char_height=32)
    inner = ScreenBuffer(8, 4)                       # twice the cells of its 4x2 area: half-size glyphs
    inner.cursor_enabled = False
    red = (255, 0, 0)
    inner.write_string(1, 0, " ", bg=red)
    buffer.set_inset(Inset(inner, 0, 0, 4, 2))
    renderer._build_pixel_buffer()
    assert tuple(renderer._pixel_buffer[0, 8]) == red and tuple(renderer._pixel_buffer[15, 15]) == red
    assert tuple(renderer._pixel_buffer[0, 7]) == inner.default_bg    # the cell before it
    assert tuple(renderer._pixel_buffer[16, 8]) == inner.default_bg   # the row below it


def test_a_changed_inset_buffer_alone_triggers_a_redraw():
    from horus.display.screen_buffer import Inset
    renderer, buffer, _ = make_renderer(cols=4, rows=2)
    inner = ScreenBuffer(8, 4)
    buffer.set_inset(Inset(inner, 0, 0, 4, 2))
    renderer.render(64, 64)
    assert not buffer.dirty and not inner.dirty
    inner.write_string(0, 0, "x")
    with patch.object(renderer, "_build_pixel_buffer") as build:
        renderer.render(64, 64)
    build.assert_called_once()
