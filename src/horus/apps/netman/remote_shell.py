"""A shell on a remote host. The window is the same for every kind of
system; what differs -- commands, prompt, texts, colors -- is described by a
RemoteProfile (see remote_profiles.py)."""

from dataclasses import dataclass

from horus.apps.shell_window import ShellWindow
from horus.display.screen_buffer import ScreenBuffer
from horus.filesystem.seed import build_host_fs
from horus.kernel.registry import Registry
from horus.network.connection import Connection
from horus.network.hosts import HostEntry
from horus.session.context import Context


@dataclass(frozen=True)
class RemoteProfile:
    """How one kind of remote system looks and talks. `prompt` and the
    `welcome` lines may use {user} and {host}, `unknown_command` may use
    {command}. Colors left at None follow the local screen."""
    commands: Registry
    prompt: str = "{user}@{host}> "
    welcome: tuple[str, ...] = ("Connected to {host}.", "Type 'help' for commands.", "")
    unknown_command: str = "{command}: Command not found"
    text_color: tuple[int, int, int] | None = None
    border_color: tuple[int, int, int] | None = None


class RemoteShellWindow(ShellWindow):
    """A shell window on `host`, logged in as `user`. It runs as an "ssh"
    process and holds a connection from `source_ip` to the host's `port` as
    long as it is open."""

    def __init__(self, ctx: Context, host: HostEntry, user: str, port: int, source_ip: str,
                 profile: RemoteProfile) -> None:
        names = {"user": user, "host": host.name}
        super().__init__(ctx, f"{user}@{host.name}", commands=profile.commands,
                         prompt=profile.prompt.format(**names),
                         welcome=[line.format(**names) for line in profile.welcome],
                         border_color=profile.border_color, process_name="ssh")
        self.host = host
        self.user = user
        self.port = port
        self.profile = profile
        self._source_ip = source_ip
        self._connection: Connection | None = None

    def on_open(self) -> None:
        ports = self.parent_ctx.port_table
        if ports is not None and self.pid is not None:
            self._connection = ports.open_connection(self._source_ip, self.host.ip, self.port, "tcp", self.pid)

    def on_close(self) -> None:
        if self.input is not None:
            self.input.cancel_job()  # a transfer ends with the connection
        if self._connection is not None:
            self.parent_ctx.port_table.close_connection(self._connection)
            self._connection = None

    def _setup(self) -> None:
        super()._setup()
        self.ctx.remote_host = self.host  # what the profile's commands act on
        self.ctx.user = self.ctx.effective_user = self.user
        self.ctx.users = None  # a remote user gets no rights from a local one of the same name
        self.ctx.process_table = None  # what runs on the host doesn't show up in the local process list
        self.ctx.local_ctx = self.parent_ctx  # for commands that reach back, e.g. get
        filesystems = self.parent_ctx.host_filesystems
        if self.host.name not in filesystems:
            open_fs = self.parent_ctx.open_host_fs or build_host_fs
            filesystems[self.host.name] = open_fs(self.host.name)
        self.ctx.fs = filesystems[self.host.name]  # the host's own files -- the local ones are out of reach
        home = f"/home/{self.user}"
        self.ctx.cwd = home if self.ctx.fs.exists(home) else "/"

    def on_colors_changed(self, fg, bg, retroactive: bool) -> None:
        # a profile that sets its own text color keeps it
        super().on_colors_changed(None if self.profile.text_color is not None else fg, bg, retroactive)

    def _new_surface(self, width: int, height: int) -> ScreenBuffer:
        surface = super()._new_surface(width, height)
        if self.profile.text_color is not None:
            surface.default_fg = self.profile.text_color
            surface.clear()
        return surface

    def _submit(self, line: str) -> None:
        words = line.split()
        if words and self.commands.lookup(words[0]) is None:  # answered in the system's own words
            self.ctx.write_line(self.profile.unknown_command.format(command=words[0]))
            return
        super()._submit(line)
