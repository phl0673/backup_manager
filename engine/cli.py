import argparse
import sys
from pathlib import Path

from .dependencies import DependencyError
from .runtime import Exit


class Parser(argparse.ArgumentParser):
    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(Exit.INVALID, "Invalid arguments. See --help.\n")


def parse_args(restore, argv):
    if not restore and argv and argv[0] == "--ovh":
        parser = Parser(prog=f"{Path(sys.argv[0]).name} --ovh")
        parser.add_argument("--config", type=Path,
                            default=Path(__file__).resolve().parents[1] / "config.yaml")
        parser.set_defaults(action="ovh")
        return parser.parse_args(argv[1:])
    parser = Parser(epilog=None if restore else "Standalone OVH export: --ovh [--config PATH]")
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    if restore:
        listing = commands.add_parser("list")
        listing.add_argument("job")
        for command in (listing, run):
            command.add_argument("--config", type=Path,
                                 default=Path(__file__).resolve().parents[1] / "config.yaml")
        run.add_argument("job")
        selection = run.add_mutually_exclusive_group()
        selection.add_argument("--latest", action="store_true")
        selection.add_argument("--date")
        selection.add_argument("--id", dest="identifier", metavar="STEM")
        run.add_argument("--from", dest="destination", metavar="NAME")
        run.add_argument("--target", metavar="PATH")
    else:
        run.add_argument("job", nargs="?")
        run.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[1] / "config.yaml")
        commands.add_parser("install").add_argument(
            "--config", type=Path, default=Path(__file__).resolve().parents[1] / "config.yaml")
        for action in ("status", "history"):
            commands.add_parser(action)
        validate = commands.add_parser("validate")
        validate.add_argument("--config", type=Path,
                              default=Path(__file__).resolve().parents[1] / "config.yaml")
    return parser.parse_args(argv)


def main(restore=False, argv=None):
    args = parse_args(restore, sys.argv[1:] if argv is None else argv)
    if args.action in ("history", "status"):
        from .backup import show
        return show(args.action)
    try:
        import yaml
        if getattr(yaml, "__version__", "").split(".")[0] != "6":
            raise ImportError
        from .config import ConfigError, load
    except (ImportError, AttributeError):
        print("Missing or incompatible PyYAML. Run workstation_setup.", file=sys.stderr)
        return Exit.FAILED
    try:
        config = load(args.config)
        from .backup import safe_paths
        if not safe_paths(config, args.config):
            return Exit.INVALID
        if restore:
            from .restore import dispatch
            return dispatch(config, args)
        if args.action == "ovh":
            if config.ovh is None:
                raise ConfigError(["Missing ovh configuration"])
            from .services.ovh import run
            return run(config)
        if args.action == "install":
            from .install import install
            install(config, args.config)
            return Exit.OK
        if args.action == "run":
            from .backup import run as execute
            return execute(config, args.job, args.dry_run)
    except ConfigError as exc:
        for error in exc.errors:
            print(f"ERROR {error}", file=sys.stderr)
        return Exit.INVALID
    except (DependencyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return Exit.FAILED
    for warning in config.warnings:
        print(f"WARNING {warning}", file=sys.stderr)
    print("Configuration valid")
    return Exit.OK
