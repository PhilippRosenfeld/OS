from bisect import bisect_right
from dataclasses import dataclass

from horus.display.colors import NAMED_COLORS


@dataclass
class Cell: 
    """A Single character cell: What's shown and how """
    char: str = " "
    fg_color: tuple[int, int, int] = NAMED_COLORS.get("green")  # Placeholder foreground color: will be overwritten
    bg_color: tuple[int, int, int] = NAMED_COLORS.get("magenta")  # Placeholder background color: will be overwritten

@dataclass(frozen=True)
class Inset:
    """A second buffer drawn over the area `cols` x `rows` at (col, row) of
    the one it's set on, its glyphs sized so it fills exactly that area --
    e.g. smaller text in one box, with an inset buffer that has more
    cols/rows than the area. Its own cursor fields say where its cursor is;
    it blinks with the outer buffer's. See Renderer._render_inset."""
    buffer: "ScreenBuffer"
    col: int
    row: int
    cols: int
    rows: int


class ScreenBuffer:
    """Class representing a screen buffer with a grid of cells. Renderer will read from this buffer to display content on the screen."""
    
    def __init__(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        self._writes: list[tuple[int, int, str, tuple[int, int, int] | None, tuple[int, int, int] | None]] = []
        self.dirty = True
        self.cursor_col = 0
        self.cursor_row = 0
        self.cursor_visible = True
        self.cursor_enabled = True  # False: cursor never renders, regardless of the blink state above
        self.cursor_block = True  # True: solid block cursor. False: thin bar cursor.
        self._scrollback: list[list[Cell]] = []
        self._scrolled = 0  # rows scrolled off the top since clear() -- the write log counts rows from there
        self._sprites: dict[tuple[int, int], str] = {}  # (col, row) anchor (top-left) -> sprite name --
                                                          # see display.sprite_atlas.SpriteAtlas and
                                                          # Renderer._composite_sprites() for how these
                                                          # get drawn
        self._sprite_crops: dict[tuple[int, int], tuple[int, int]] = {}  # anchor -> (first row, rows) of the
                                                                         # part of its sprite that shows
        self.view_offset = 0  # rows of scrollback shown at the top of the view instead of live content
        self.inset: Inset | None = None  # see set_inset
        self.default_fg: tuple[int, int, int] = NAMED_COLORS.get("green")
        self.default_bg: tuple[int, int, int] = NAMED_COLORS.get("black")
        self._cells: list[list[Cell]] = [[self._blank_cell() for _ in range(cols)] for _ in range(rows)] #has to be set after colors!

    def write_char(self, col: int, row: int, char: str, fg: tuple[int, int, int] = None, bg: tuple[int, int, int] = None) -> None:
        """Write a character to the screen buffer at the specified column and row."""
        self.write_string(col, row, char, fg, bg) #TODO: Useless?

    def write_string(self, col: int, row: int, string: str, fg: tuple[int, int, int] = None, bg: tuple[int, int, int] = None) -> int:
        """Write a string to the screen buffer starting at the specified column and row,
        wrapping to subsequent rows instead of being cut off. Returns the number of
        rows the string spanned (>= 1), so callers can advance a cursor correctly."""
        resolved_fg = fg if fg is not None else self.default_fg
        resolved_bg = bg if bg is not None else self.default_bg
        if col >= 0 and 0 <= row < self.rows:
            self._writes.append((col, self._scrolled + row, string, resolved_fg, resolved_bg))
        rows_used = self._place(col, row, string, resolved_fg, resolved_bg)
        self.view_offset = 0  # any new content snaps the view back to live, like a real terminal
        self.dirty = True
        return rows_used

    def _place(self, col: int, row: int, string: str, fg: tuple[int, int, int] = None, bg: tuple[int, int, int] = None) -> int:
        """Write a string into the current grid, wrapping to the next row when a line
        is full. Returns the number of rows touched, clamped to the buffer's bounds."""
        if col < 0 or row < 0:
            return 0
        start_row = row
        for char in string:
            if col >= self.cols:
                col = 0
                row += 1
            if row >= self.rows:
                break
            cell = self._cells[row][col]
            cell.char = char
            cell.fg_color = fg if fg is not None else self.default_fg
            cell.bg_color = bg if bg is not None else self.default_bg
            col += 1
        end_row = min(row, self.rows - 1)
        return end_row - start_row + 1

    def place_sprite(self, col: int, row: int, name: str, crop: tuple[int, int] | None = None) -> None:
        """Anchors a named sprite (see display.sprite_atlas.SpriteAtlas) with
        its top-left corner at (col, row) in character-cell units. The
        sprite typically spans several cells -- how many depends on its
        native pixel size and the current char size (see
        SpriteAtlas.cell_span) -- but only the anchor is tracked here; the
        Renderer looks up the actual footprint at draw time.

        `crop` = (first, count) shows only `count` cell rows of the sprite,
        from its row `first` on, at the anchor -- for a sprite that is
        scrolled partly out of a view."""
        self._sprites[(col, row)] = name
        if crop is None:
            self._sprite_crops.pop((col, row), None)
        else:
            self._sprite_crops[(col, row)] = crop
        self.dirty = True

    def clear_sprite(self, col: int, row: int) -> None:
        """Removes a sprite anchored at (col, row). No-op if there wasn't one."""
        self._sprite_crops.pop((col, row), None)
        if self._sprites.pop((col, row), None) is not None:
            self.dirty = True

    @property
    def sprites(self) -> dict[tuple[int, int], str]:
        return self._sprites

    @property
    def sprite_crops(self) -> dict[tuple[int, int], tuple[int, int]]:
        """The (first row, rows) that show of the sprites placed with a crop, by anchor."""
        return self._sprite_crops

    def scroll(self, direction: str, lines: int) -> None:
        """Scroll the screen buffer in the specified direction ('u', 'd', 'l', 'r') for a given number of lines.
        Rows pushed off the top ('u') are kept in a scrollback history instead of being discarded --
        see scroll_view() to navigate back into them (e.g. Page Up/Down) without touching live content."""
        match direction:
            case 'u':
                for _ in range(lines):
                    self._scrollback.append(self._cells.pop(0))
                    self._cells.append([self._blank_cell() for _ in range(self.cols)])
                    self._scrolled += 1
            case 'd':
                for _ in range(lines):
                    self._cells.pop()
                    self._cells.insert(0, [self._blank_cell() for _ in range(self.cols)])
            case 'l':
                for _ in range(lines):
                    for row in self._cells:
                        row.pop(0)
                        row.append(self._blank_cell())
            case 'r':
                for _ in range(lines):
                    for row in self._cells:
                        row.pop()
                        row.insert(0, self._blank_cell())
            case _:
                raise ValueError("Invalid scroll direction. Use 'u', 'd', 'l', or 'r'.")
        self.dirty = True

    def resize(self, cols: int, rows: int) -> None:
        """Resize the grid like a terminal does: everything written since
        clear() -- including what scrolled off -- is re-wrapped to the new
        width, what no longer fits above goes into the scrollback, and the
        cursor stays with its line."""
        writes, self._writes = self._writes, []
        old_cols, cursor_line = self.cols, self._scrolled + self.cursor_row
        # _sprites is deliberately left alone -- unlike text it doesn't need
        # reflowing, and the Renderer already clips a sprite's footprint to
        # whatever now fits, so an anchor briefly outside the new bounds is
        # harmless rather than something that needs discarding
        self.cols, self.rows = cols, rows
        moved, height = self._reflow(writes, old_cols)

        cursor_line, self.cursor_col = moved(cursor_line, self.cursor_col)
        self._scrolled = max(0, max(height, cursor_line + 1) - rows)
        self.cursor_row = cursor_line - self._scrolled
        lines = [[self._blank_cell() for _ in range(cols)] for _ in range(self._scrolled + rows)]
        self._scrollback, self._cells = lines[:self._scrolled], lines[self._scrolled:]
        for col, line, string, fg, bg in writes:
            line, col = moved(line, col)
            for offset, char in enumerate(string, start=line * cols + col):
                cell = lines[offset // cols][offset % cols]
                cell.char, cell.fg_color, cell.bg_color = char, fg, bg
            self._writes.append((col, line, string, fg, bg))
        self.view_offset = 0
        self.dirty = True

    def _reflow(self, writes, old_cols: int):
        """Where the rows of a `old_cols` wide layout end up at self.cols:
        returns (moved, height) -- moved(row, col) gives the new position,
        height is how many rows the written content needs now. Rows that one
        write wrapped over stay together (a block) and are wrapped anew;
        blank rows between blocks are kept."""
        blocks = []  # [first row, row after the last one]
        for start, end in sorted((line, line + (col + max(len(string), 1) - 1) // old_cols + 1)
                                 for col, line, string, _, _ in writes):
            if blocks and start < blocks[-1][1]:
                blocks[-1][1] = max(blocks[-1][1], end)
            else:
                blocks.append([start, end])
        starts = [start for start, _ in blocks]

        lengths = [0] * len(blocks)  # cells from the block's start to the end of its text
        for col, line, string, _, _ in writes:
            i = bisect_right(starts, line) - 1
            lengths[i] = max(lengths[i], (line - starts[i]) * old_cols + col + len(string))

        new_starts, heights = [], []
        old_end = new_end = 0
        for (start, end), length in zip(blocks, lengths):
            new_starts.append(new_end + start - old_end)
            heights.append(max(1, -(-length // self.cols)))
            old_end, new_end = end, new_starts[-1] + heights[-1]

        def moved(line: int, col: int) -> tuple[int, int]:
            i = bisect_right(starts, line) - 1
            if i >= 0 and line < blocks[i][1]:
                offset = (line - starts[i]) * old_cols + col
                return new_starts[i] + offset // self.cols, offset % self.cols
            if i >= 0:  # a blank row below a block
                line = new_starts[i] + heights[i] + line - blocks[i][1]
            return line, min(col, self.cols - 1)

        return moved, new_end

    def set_inset(self, inset: Inset | None) -> None:
        """Draws `inset` over part of this buffer (see Inset), or with None
        nothing anymore. Like a sprite it's dropped by clear() -- so a screen
        sets it again on every render, and one that clears the buffer on its
        way in never shows someone else's -- and kept by snapshot()/restore()."""
        self.inset = inset
        self.dirty = True

    def clear(self) -> None:
        """Clear the screen buffer by resetting all cells to default."""
        self._cells = [[self._blank_cell() for _ in range(self.cols)] for _ in range(self.rows)]
        self._writes = []
        self._scrollback = []
        self._scrolled = 0
        self._sprites = {}
        self._sprite_crops = {}
        self.inset = None
        self.view_offset = 0
        self.dirty = True

    def scroll_view(self, delta: int) -> None:
        """Move the view into scrollback history by `delta` rows (positive = further into
        the past, negative = back toward the live edge). Clamped to available history and
        the live view. Does not touch the underlying live content -- only what's displayed."""
        self.view_offset = max(0, min(len(self._scrollback), self.view_offset + delta))
        self.dirty = True

    def get_cell(self, col: int, row: int) -> Cell:
        """Get the cell at the specified column and row, accounting for view_offset:
        when scrolled back into history, earlier rows come from scrollback and later
        rows from the live grid, blended at the point where the two meet."""
        if self.view_offset == 0:
            return self._cells[row][col]
        combined_index = len(self._scrollback) - self.view_offset + row
        if 0 <= combined_index < len(self._scrollback):
            return self._scrollback[combined_index][col]
        return self._cells[combined_index - len(self._scrollback)][col]
        
    def set_default_color(self, fg=None, bg=None):
        """Sets the colors used for future writes. Foreground applies only to
        subsequent writes. Background is applied immediately to every cell from
        the current cursor position onward (the current row from cursor_col on,
        and every row below) -- cells before the cursor are left untouched."""
        if fg is not None:
            self.default_fg = fg
        if bg is not None:
            self.default_bg = bg
            for row_idx in range(self.cursor_row, self.rows):
                start_col = self.cursor_col if row_idx == self.cursor_row else 0
                for col_idx in range(start_col, self.cols):
                    self._cells[row_idx][col_idx].bg_color = bg
            self.dirty = True

    def recolor_all(self, fg=None, bg=None):
        """Recolors the entire terminal, including scrollback history (e.g. lines only reachable via Page Up)."""
        for row in (*self._cells, *self._scrollback):
            for cell in row:
                if fg is not None:
                    cell.fg_color= fg
                if bg is not None:
                    cell.bg_color= bg
        # the write log too, or a resize() would bring the old colors back
        self._writes = [(col, line, string, fg if fg is not None else old_fg, bg if bg is not None else old_bg)
                        for col, line, string, old_fg, old_bg in self._writes]
        self.dirty=True
    
    def snapshot(self) -> dict:
        """Capture the visible grid + cursor position so it can be restored later
        (e.g. a menu overlay that temporarily takes over the screen). Includes
        _writes -- the replay log resize() uses -- so that a later resize() while
        the restored content is showing re-wraps *this* content, not whatever the
        overlay itself wrote in the meantime (overlays clear() on their way in,
        which wipes _writes, and keep appending to it as they re-render)."""
        return {
            "cols": self.cols,
            "rows": self.rows,
            "cells": [[Cell(c.char, c.fg_color, c.bg_color) for c in row] for row in self._cells],
            "writes": list(self._writes),
            "scrolled": self._scrolled,
            "sprites": dict(self._sprites),
            "sprite_crops": dict(self._sprite_crops),
            "inset": self.inset,
            "cursor_col": self.cursor_col,
            "cursor_row": self.cursor_row,
            "cursor_enabled": self.cursor_enabled,
            "view_offset": self.view_offset,
        }

    def restore(self, snapshot: dict) -> None:
        """Restore a grid + cursor position previously captured with snapshot(). If
        cols/rows changed since the snapshot was taken (e.g. a settings menu resized
        the window or font while active), the saved cells are fitted -- padded or
        clipped -- to the current grid instead of being swapped in as-is, since a raw
        swap would leave _cells out of sync with cols/rows."""
        cells = snapshot["cells"]
        if snapshot["cols"] != self.cols or snapshot["rows"] != self.rows:
            cells = [
                [
                    cells[r][c] if r < len(cells) and c < len(cells[r]) else self._blank_cell()
                    for c in range(self.cols)
                ]
                for r in range(self.rows)
            ]
        self._cells = cells
        self._writes = list(snapshot["writes"])
        self._scrolled = snapshot.get("scrolled", 0)
        self._sprites = dict(snapshot.get("sprites", {}))
        self._sprite_crops = dict(snapshot.get("sprite_crops", {}))
        self.inset = snapshot.get("inset")
        self.cursor_col = min(snapshot["cursor_col"], self.cols - 1)
        self.cursor_row = min(snapshot["cursor_row"], self.rows - 1)
        self.cursor_enabled = snapshot["cursor_enabled"]
        self.view_offset = snapshot["view_offset"]
        self.dirty = True

    def _blank_cell(self) -> Cell:
        """A fresh empty cell using the buffer's current default colors,
        so newly created cells (init, scroll, resize, clear) always match
        whatever set_default_colors() last configured."""
        return Cell(char=" ", fg_color=self.default_fg, bg_color=self.default_bg)