import moderngl
import pyglet

from horus.paths import ICONS_DIR
from horus.shell.clipboard import SystemClipboard

from .font_atlas import FontAtlas
from .renderer import Renderer
from .screen_buffer import ScreenBuffer
from .sprite_atlas import SpriteAtlas
from .status_bar import StatusBar


class DisplayWindow:
    """Owns the pyglet window, moderngl context, and Renderer. Handles window events and rendering loop."""

    def __init__(self, font_path: str, cols: int | None = None, rows: int | None = None, title: str = "Horus", char_width: int = 8, char_height: int = 16, width: int = 1920, height: int = 1080, margin: int = 16, fullscreen: bool = False) -> None:
        self._char_width = char_width
        self._char_height = char_height
        self._margin = margin
        self._font_path = font_path
        self._fixed_char_size: tuple[int, int] | None = None  # see set_fixed_char_size
        self._user_char_size = (char_width, char_height)      # only meaningful while fixed
        self._saved_user_screen: dict | None = None           # buffer as it was when the fixed size kicked in
        if fullscreen:
            # let pyglet size the window to the actual screen instead of a guessed
            # width/height, so it correctly covers whatever monitor it opens on
            self._window: pyglet.window.Window = pyglet.window.Window(caption=title, resizable=True, fullscreen=True)
            width, height = self._window.width, self._window.height
        else:
            self._window: pyglet.window.Window = pyglet.window.Window(width=width, height=height, caption=title, resizable=True)
        self._window.set_icon(pyglet.image.load(ICONS_DIR / "horus.png"))
        if cols is None:
            cols = max(1, (width - 2 * margin) // char_width)
        if rows is None:
            rows = max(1, (height - 2 * margin) // char_height)
        self.buffer = ScreenBuffer(cols, rows)
        self.status_bar = StatusBar(cols, source_buffer=self.buffer)
        self._ctx: moderngl.Context = moderngl.create_context()
        font_atlas = FontAtlas(font_path, char_width, char_height)
        self.sprite_atlas = SpriteAtlas()
        self._renderer: Renderer = Renderer(self.buffer, font_atlas, self._ctx, status_bar=self.status_bar.buffer, sprite_atlas=self.sprite_atlas)
        self._on_key_callback = None
        self._on_text_callback = None
        self._on_motion_callback = None
        self._on_motion_select_callback = None
        self._on_enter_callback = None
        self._on_special_key_callback = None
        self._clipboard = SystemClipboard(self._window)
        self._window.push_handlers(on_draw=self._on_draw, on_resize=self._on_resize)

    @property
    def char_width(self) -> int:
        return self._char_width

    @property
    def char_height(self) -> int:
        return self._char_height

    @property
    def font_path(self) -> str:
        return self._font_path

    @property
    def window_size(self) -> tuple[int, int]:
        return (self._window.width, self._window.height)

    @property
    def user_char_size(self) -> tuple[int, int]:
        """The user's own (char_width, char_height) -- what set_char_size()
        last set, even while a fixed size (see set_fixed_char_size) is what's
        actually shown right now."""
        if self._fixed_char_size is not None:
            return self._user_char_size
        return (self._char_width, self._char_height)

    def set_char_size(self, char_width: int, char_height: int) -> None:
        """Rebuild the font atlas at a new glyph size and re-fit the grid
        (more or fewer cols/rows) to the current window size -- an explicit
        zoom, as opposed to _on_resize() below, which holds cols/rows fixed
        and scales the glyph size instead. This is the *user's* size: while a
        fixed size is active (see set_fixed_char_size) it's only remembered,
        and applied once the fixed size is lifted again."""
        if self._fixed_char_size is not None:
            self._user_char_size = (char_width, char_height)
            return
        self._apply_char_size(char_width, char_height)

    def set_fixed_char_size(self, size: tuple[int, int] | None) -> None:
        """Overrides the user's char size with `size` (char_width,
        char_height) regardless of what they picked -- e.g. for boot/menus/
        sys, which are laid out for one known size -- or, with None, goes
        back to the user's size. Entering the override snapshots the buffer
        as-is and leaving it restores that snapshot at the user's size again,
        so whatever was on screen before (e.g. the shell) comes back exactly
        as it was, instead of being re-wrapped twice by the two resizes."""
        if size == self._fixed_char_size:
            return
        if size is not None:
            if self._fixed_char_size is None:
                self._user_char_size = (self._char_width, self._char_height)
                self._saved_user_screen = self.buffer.snapshot()
            self._fixed_char_size = size
            self._apply_char_size(*size)
            return
        self._fixed_char_size = None
        self._apply_char_size(*self._user_char_size)
        if self._saved_user_screen is not None:
            self.buffer.restore(self._saved_user_screen)
            self._saved_user_screen = None

    def _apply_char_size(self, char_width: int, char_height: int) -> None:
        cols = max(1, (self._window.width - 2 * self._margin) // char_width)
        rows = max(1, (self._window.height - 2 * self._margin) // char_height)
        self._apply_grid(cols, rows, char_width, char_height)

    def set_font(self, font_path: str) -> None:
        """Rebuild the font atlas with a different typeface at the current glyph size."""
        self._font_path = font_path
        self._renderer.set_font_atlas(FontAtlas(font_path, self._char_width, self._char_height))

    def set_window_size(self, width: int, height: int) -> None:
        """Resize the OS window and immediately re-fit the grid to it (pyglet's own
        on_resize event depends on the OS message pump, so it isn't relied on here)."""
        self._window.set_size(width, height)
        self._on_resize(width, height)

    def show_buffer(self, buffer: ScreenBuffer | None) -> None:
        """Renders `buffer` instead of the main one -- e.g. a WindowManager's
        composite of the shell and its windows -- or, with None, the main
        buffer again. It must have the main buffer's cols/rows."""
        target = buffer if buffer is not None else self.buffer
        if self._renderer.screen_buffer is not target:
            self._renderer.screen_buffer = target
            target.dirty = True

    def close(self) -> None:
        """Closes the OS window. pyglet.app.run() returns once no windows remain open."""
        self._window.close()

    def set_input_handler(self, callback) -> None:
        """Set the callback function to handle key press events."""
        self._on_key_callback = callback
        self._window.push_handlers(on_key_press=self._on_key_press)

    def set_text_handler(self, on_text=None, on_motion=None, on_enter=None, on_key=None,
                         on_motion_select=None) -> None:
        """Register callbacks for text input: on_text(str) for typed characters,
        on_motion(motion) for cursor/backspace motions (see pyglet.window.key.MOTION_*),
        on_motion_select(motion) for the same motions with Shift held (selecting
        text), on_enter() when Enter/Return is pressed, on_key(symbol, modifiers)
        for other key presses pyglet doesn't model as a text motion (e.g. key.INSERT)."""
        self._on_text_callback = on_text
        self._on_motion_callback = on_motion
        self._on_motion_select_callback = on_motion_select
        self._on_enter_callback = on_enter
        self._on_special_key_callback = on_key
        self._window.push_handlers(
            on_text=self._on_text,
            on_text_motion=self._on_text_motion,
            on_text_motion_select=self._on_text_motion_select,
            on_key_press=self._on_text_key_press,
        )

    @property
    def clipboard(self) -> SystemClipboard:
        """The OS clipboard, for copy/paste in the shell (see InputHandler)."""
        return self._clipboard

    def start_cursor_blink(self, interval: float = 0.5) -> None:
        """Toggle the ScreenBuffer's cursor visibility on a timer, making it blink.
        While the cursor position is actively changing, it's kept solidly visible instead --
        it only resumes blinking once its position has stayed the same for a full interval."""
        last_pos = (self.buffer.cursor_col, self.buffer.cursor_row)

        def toggle(dt: float) -> None:
            nonlocal last_pos
            pos = (self.buffer.cursor_col, self.buffer.cursor_row)
            if pos != last_pos:
                last_pos = pos
                self.buffer.cursor_visible = True
            else:
                self.buffer.cursor_visible = not self.buffer.cursor_visible
            self.buffer.dirty = True

        pyglet.clock.schedule_interval(toggle, interval)

    def _on_draw(self) -> None:
        """pyglet event handler: called every frame, triggers a render."""
        self._ctx.viewport = (0, 0, self._window.width, self._window.height)
        self._ctx.clear()
        self._renderer.render(self._window.width, self._window.height, self._margin)

    def _on_resize(self, width: int, height: int) -> None:
        """pyglet event handler: keeps the current cols/rows fixed and scales
        the glyph size to fill the new window (minus the margin) instead --
        every layout (which is sized in grid cells, e.g. HardwareScreen's
        column widths) ends up the same relative size no matter the window
        size; the window just zooms the same layout in or out, rather than
        showing more or fewer characters at a fixed glyph size."""
        cols, rows = self.buffer.cols, self.buffer.rows
        char_width = max(1, (width - 2 * self._margin) // cols)
        char_height = max(1, (height - 2 * self._margin) // rows)
        self._apply_grid(cols, rows, char_width, char_height)

    def _apply_grid(self, cols: int, rows: int, char_width: int, char_height: int) -> None:
        """Shared by set_char_size() and _on_resize() -- the two differ only
        in which of (cols, rows) vs (char_width, char_height) they hold
        fixed and which they derive; applying the final combination (font
        atlas, buffer, status bar) is identical either way."""
        self._char_width = char_width
        self._char_height = char_height
        self._renderer.set_font_atlas(FontAtlas(self._font_path, char_width, char_height))
        self.buffer.resize(cols, rows)
        self.status_bar.resize(cols)

    def _on_key_press(self, symbol, modifiers) -> None:
        """pyglet event handler: forwards to self._on_key_callback."""
        if self._on_key_callback is not None:
            self._on_key_callback(symbol, modifiers)

    def _on_text(self, text: str) -> None:
        """pyglet event handler: forwards typed text to self._on_text_callback."""
        if self._on_text_callback is not None:
            self._on_text_callback(text)

    def _on_text_motion(self, motion: int) -> None:
        """pyglet event handler: forwards cursor/backspace motions to self._on_motion_callback."""
        if self._on_motion_callback is not None:
            self._on_motion_callback(motion)

    def _on_text_motion_select(self, motion: int) -> None:
        """pyglet event handler: a cursor motion with Shift held -- forwards
        to self._on_motion_select_callback."""
        if self._on_motion_select_callback is not None:
            self._on_motion_select_callback(motion)

    def _on_text_key_press(self, symbol: int, modifiers: int) -> pyglet.event.EVENT_HANDLE_STATE:
        """pyglet event handler: fires self._on_enter_callback for Enter/Return,
        forwards everything else to self._on_special_key_callback.

        Always claims the event (returns EVENT_HANDLED) once it's been forwarded
        -- otherwise pyglet keeps walking its handler stack down to the Window's
        own built-in on_key_press, whose default behavior is to close the window
        on Escape. Screens (e.g. SettingScreen, ShellScreen) rely on Escape
        reaching them instead, so that default must never fire."""
        if symbol == pyglet.window.key.ENTER:
            if self._on_enter_callback is not None:
                self._on_enter_callback()
                return pyglet.event.EVENT_HANDLED
        elif self._on_special_key_callback is not None:
            self._on_special_key_callback(symbol, modifiers)
            return pyglet.event.EVENT_HANDLED
        return pyglet.event.EVENT_UNHANDLED

    def run(self) -> None:
        """Starts pyglet's event loop. Blocks until window is closed."""
        pyglet.app.run()