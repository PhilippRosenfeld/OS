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


PROFILES: dict[str, RemoteProfile] = {
    DEFAULT_SHELL: RemoteProfile(commands=unix_commands),
}


def profile_for(host: HostEntry) -> RemoteProfile:
    """The profile of `host` -- the default one if its shell is unknown."""
    return PROFILES.get(host.shell, PROFILES[DEFAULT_SHELL])
