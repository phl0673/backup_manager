import argparse
import sys
from pathlib import Path

from .config import ConfigError, load
from .runtime import Exit


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(Exit.INVALID, "Invalid arguments. See --help.\n")


def main(restore=False, argv=None):
    parser = Parser()
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    if restore:
        commands.add_parser("list").add_argument("job")
        run.add_argument("job")
        selection = run.add_mutually_exclusive_group()
        selection.add_argument("--latest", action="store_true")
        selection.add_argument("--date")
        run.add_argument("--from", dest="destination", metavar="NAME")
        run.add_argument("--target", metavar="PATH")
    else:
        run.add_argument("job", nargs="?")
        for action in ("install", "status", "history"):
            commands.add_parser(action)
        validate = commands.add_parser("validate")
        validate.add_argument("--config", type=Path,
                              default=Path(__file__).resolve().parents[1] / "config.yaml")
    args = parser.parse_args(argv)
    if args.action != "validate":
        print(f"{args.action} is not implemented", file=sys.stderr)
        return Exit.UNIMPLEMENTED
    try:
        config = load(args.config)
    except ConfigError as exc:
        for error in exc.errors:
            print(f"ERROR {error}", file=sys.stderr)
        return Exit.INVALID
    for warning in config.warnings:
        print(f"WARNING {warning}", file=sys.stderr)
    print("Configuration valid")
    return Exit.OK
