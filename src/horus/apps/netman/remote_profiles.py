"""The kinds of remote systems there are. A new one is a new RemoteProfile in
PROFILES; a host picks its own by name (HostEntry.shell)."""

from horus.apps.netman.remote_shell import RemoteProfile
from horus.kernel.registry import Registry, command
from horus.network.hosts import DEFAULT_SHELL, HostEntry

unix_commands = Registry()


@command("hostname", help_text="Show the name of this host", target=unix_commands)
def hostname(ctx, argv):
    ctx.write_line(ctx.remote_host.name)


@command("whoami", help_text="Show the user you are logged in as", target=unix_commands)
def whoami(ctx, argv):
    ctx.write_line(ctx.effective_user)


@command("pwd", help_text="Show the current directory", target=unix_commands)
def pwd(ctx, argv):
    ctx.write_line(ctx.cwd)


def _share_file_command(name: str, help_text: str) -> None:
    """Offers the local shell's command `name` here too -- it works on the
    filesystem of its context, which in a remote shell is the host's."""
    def run(ctx, argv):
        from horus.kernel.commands import cmd_fs  # imported late: that package imports netman itself
        getattr(cmd_fs, name)(ctx, argv)

    unix_commands.register(name, run, help_text)


_share_file_command("ls", "List current directory content")
_share_file_command("cd", "Change current directory")
_share_file_command("cat", "Print a file's contents")
_share_file_command("mkdir", "Create a new directory")
_share_file_command("rm", "Remove a file or directory")
_share_file_command("chmod", "Change file/directory permissions")
_share_file_command("chattr", "Toggle protected/hidden/immutable flags")
_share_file_command("encrypt", "Encrypt a file")
_share_file_command("decrypt", "Decrypt a file")


PROFILES: dict[str, RemoteProfile] = {
    DEFAULT_SHELL: RemoteProfile(commands=unix_commands),
}


def profile_for(host: HostEntry) -> RemoteProfile:
    """The profile of `host` -- the default one if its shell is unknown."""
    return PROFILES.get(host.shell, PROFILES[DEFAULT_SHELL])
