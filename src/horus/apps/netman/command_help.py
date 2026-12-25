"""-h / --help for the commands of netman and of its remote shell."""

import argparse

from horus.kernel.registry import CommandHandler, Registry

HELP_FLAGS = ("-h", "--help")


def argument(name: str, help_text: str, **options) -> tuple[str, dict]:
    """An argument as a command's help page lists it -- `options` as for
    argparse's add_argument (e.g. nargs="?" for an optional one)."""
    return name, {"help": help_text, **options}


def command_with_help(name: str, help_text: str, target: Registry, arguments=(), **page):
    """Like kernel.registry.command, but the command answers -h and --help
    with a page on its usage instead of running. `arguments` (see argument)
    only describe it there -- the command reads argv itself. `page` is passed
    on to argparse (usage, epilog, formatter_class)."""
    parser = argparse.ArgumentParser(prog=name, description=help_text, **page)
    for argument_name, options in arguments:
        parser.add_argument(argument_name, **options)

    def decorator(func: CommandHandler) -> CommandHandler:
        def run(ctx, argv: list[str]) -> None:
            if any(flag in argv for flag in HELP_FLAGS):
                ctx.write_line(parser.format_help().rstrip())
                return
            func(ctx, argv)

        target.register(name, run, help_text)
        return func

    return decorator
