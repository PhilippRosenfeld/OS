from horus.apps.netman.commands import reach_service
from horus.apps.netman.screen import NetmanWindow
from horus.apps.wiki.pages import load_pages
from horus.apps.wiki.window import WikiWindow
from horus.apps.window_manager import show_app, show_window
from horus.kernel.commands.command_parser import CommandArgumentParser, CommandParseError
from horus.kernel.registry import command
from horus.network.netd import link_down_reason

WIKI_PORT = 80
WIKI_HOST = "wiki"


def _build_netman_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="netman", add_help=True, description="Start network manager")
    return parser

def _build_wiki_parser() -> CommandArgumentParser:
    parser = CommandArgumentParser(prog="wiki", add_help=True, description="Start wiki browser")
    return parser

_wiki_parser = _build_wiki_parser()
_netman_parser = _build_netman_parser()

@command("netman", help_text="Start network manager", category="user")
def netman(ctx, argv: list[str]) -> None:
    try:
        _netman_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    # brings back a netman still running in the background, or starts one
    show_app(ctx, "netman", lambda: NetmanWindow(ctx))
    
    
@command("wiki", help_text="Start wiki browser", category="user")
def wiki(ctx, argv: list[str]) -> None:
    try:
        _wiki_parser.parse_args(argv)
    except CommandParseError as e:
        ctx.write_line(e.message or e.usage)
        return

    down = link_down_reason(ctx.hardware)
    if down is not None:  # else the name lookup fails first and blames the DNS server
        ctx.write_line(f"wiki: {down}")
        return

    reached = reach_service(ctx, WIKI_HOST, WIKI_PORT, prog="wiki")
    if reached is None:
        return
    entry, ip_address, source_ip, service = reached
    if service.name != "http":
        ctx.write_line(f"wiki: port {WIKI_PORT} on '{WIKI_HOST}' is {service.name}, not http")
        return
    if not load_pages(entry.name):
        ctx.write_line(f"wiki: {entry.name} serves no wiki")
        return
    
    ctx.write_line(f"Opening the wiki ({ip_address})...")
    show_window(ctx, WikiWindow(ctx, entry, WIKI_PORT, source_ip))