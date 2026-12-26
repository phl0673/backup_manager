import re
from pathlib import Path

import yaml

from .cron import valid_schedule
from .models import Config, Destination, Hook, Job, OvhConfig
from .paths import overlaps, parse_path

HOOKS = ("pre_backup", "post_backup", "pre_restore", "post_restore")
MODES = {"copy": "tree", "mirror": "tree", "snapshot": "tgz"}
MISSING = object()


class ConfigError(ValueError):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("\n".join(errors))


class Loader(yaml.SafeLoader):
    def __init__(self, stream):
        super().__init__(stream)
        self.errors = []

    def compose_node(self, parent, index):
        if getattr(self.peek_event(), "tag", None) is not None:
            raise yaml.YAMLError("Explicit YAML tags are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node)
            line = key_node.start_mark.line + 1
            if type(key) is not str:
                self.errors.append(f"Line {line} requires a string key")
                continue
            if key in result:
                self.errors.append(f"Duplicate YAML key on line {line}")
                continue
            result[key] = self.construct_object(value_node)
        return result


# Avoid YAML 1.1 coercion of names such as 'on' and 'no'.
Loader.yaml_implicit_resolvers = {
    key: [(tag, regex) for tag, regex in entries if not tag.endswith((":bool", ":int"))]
    for key, entries in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
Loader.add_implicit_resolver("tag:yaml.org,2002:int", re.compile(r"^-?(0|[1-9][0-9]*)$"),
                             list("-0123456789"))
Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile("^(true|false)$", re.I),
                             list("tTfF"))


def parse(text):
    loader = None
    try:
        loader = Loader(text)
        data = loader.get_single_data()
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError, KeyError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" on line {mark.line + 1}" if mark else ""
        raise ConfigError(["Invalid YAML" + location]) from None
    finally:
        if loader:
            loader.dispose()
    return Validator(loader.errors).validate(data)


def load(path):
    try:
        return parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        raise ConfigError(["Cannot read UTF-8 configuration"]) from None


class Validator:
    def __init__(self, errors):
        self.errors = errors
        self.paths = []

    def mapping(self, data, at, fields):
        if type(data) is not dict:
            self.errors.append(f"{at} must be a mapping")
            return {}
        allowed = fields.split()
        for key in data:
            if key in allowed:
                continue
            label = key if isinstance(key, str) and re.fullmatch(r"[a-z_]{1,40}", key) else "?"
            self.errors.append(f"{at} unknown field {label}")
        return data

    def field(self, data, at, key, kind, default=MISSING, minimum=0):
        value = data.get(key, default)
        if value is MISSING:
            self.errors.append(f"{at}.{key} is required")
        elif type(value) is not kind:
            self.errors.append(f"{at}.{key} must be {kind.__name__}")
        elif kind is int and value < minimum:
            self.errors.append(f"{at}.{key} must be at least {minimum}")
        elif kind is str and (not value.strip() or not value.isprintable()):
            self.errors.append(f"{at}.{key} must be nonempty printable text")
        else:
            return value
        return kind()

    def name(self, data, at, seen):
        name = self.field(data, at, "name", str)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            self.errors.append(f"{at}.name is unsafe")
        elif name in seen:
            self.errors.append(f"{at}.name is duplicate")
        seen.add(name)
        return name

    def location(self, data, at, key, backend="local"):
        remote = backend != "local"
        mount = None
        if "required_mount" in data:
            if remote:
                self.errors.append(f"{at}.required_mount requires local storage")
            try:
                mount = parse_path(self.field(data, at, "required_mount", str))
            except (ValueError, RuntimeError):
                self.errors.append(f"{at}.required_mount is unsafe")
        try:
            path = parse_path(self.field(data, at, key, str), remote)
        except (ValueError, RuntimeError):
            self.errors.append(f"{at}.{key} is unsafe")
            return None, mount
        if not remote and not mount and any(
                path.is_relative_to(base) for base in ("/mnt", "/media", "/run/media")):
            self.errors.append(f"{at}.required_mount is required under common mount roots")
        if mount and path == mount:
            self.errors.append(f"{at}.{key} must be below required_mount")
        if mount and not path.is_relative_to(mount):
            self.errors.append(f"{at}.{key} outside required_mount")
        source = key == "source"
        for other, provider, was_source, label, owner, point in self.paths:
            if (not source and not was_source and backend == provider and path == other
                    and self.owner.casefold() != owner.casefold() and mount == point):
                continue
            if backend == provider and not (source and was_source) and overlaps(path, other):
                self.errors.append(f"{at}.{key} overlaps {label}")
        self.paths.append((path, backend, source, f"{at}.{key}", self.owner, mount))
        return path, mount

    def destinations(self, data, at):
        items = self.field(data, at, "destinations", list)
        if not items:
            self.errors.append(f"{at}.destinations cannot be empty")
        seen = set()
        for index, item in enumerate(items):
            loc = f"{at}.destinations[{index}]"
            d = self.mapping(item, loc, "name dest path crypt required_mount")
            name = self.name(d, loc, seen)
            backend = self.field(d, loc, "dest", str)
            if backend not in ("local", "gdrive"):
                self.errors.append(f"{loc}.dest must be local or gdrive")
            path, mount = self.location(d, loc, "path", backend)
            yield Destination(name, backend, path, mount,
                              self.field(d, loc, "crypt", bool, self.crypt))

    def strings(self, data, at, key, default=MISSING):
        items = self.field(data, at, key, list, default)
        for i, item in enumerate(items):
            if type(item) is not str or not item.strip() or not item.isprintable():
                self.errors.append(f"{at}.{key}[{i}] must be nonempty printable text")
        return tuple(items)

    def hooks(self, data, at, key):
        for i, item in enumerate(self.field(data, at, key, list, [])):
            loc = f"{at}.{key}[{i}]"
            hook = self.mapping(item, loc, "command timeout")
            command = self.strings(hook, loc, "command")
            if not command:
                self.errors.append(f"{loc}.command cannot be empty")
            yield Hook(command, self.field(hook, loc, "timeout", int, 300, 1))

    def job(self, item, at, seen):
        data = self.mapping(item, at, "name enabled source required_mount mode format "
                            "destinations exclude verify retention_days " + " ".join(HOOKS))
        name = self.name(data, at, seen)
        self.owner = name
        source, mount = self.location(data, at, "source")
        mode = self.field(data, at, "mode", str)
        fmt = self.field(data, at, "format", str)
        if MODES.get(mode) != fmt:
            self.errors.append(f"{at} invalid mode/format combination")
        retention = None
        if fmt == "tree":
            if "retention_days" in data:
                self.errors.append(f"{at}.retention_days forbidden for tree")
        else:
            retention = self.field(data, at, "retention_days", int, self.retention)
        return Job(name, self.field(data, at, "enabled", bool, True), source, mount,
                   mode, fmt, tuple(self.destinations(data, at)),
                   self.field(data, at, "verify", bool, self.verify), retention,
                   self.strings(data, at, "exclude", []),
                   {key: tuple(self.hooks(data, at, key)) for key in HOOKS})

    def validate(self, data):
        root = self.mapping(data, "config", "schedule log_retention_days defaults jobs ovh")
        schedule = self.field(root, "config", "schedule", str)
        if not valid_schedule(schedule):
            self.errors.append("Invalid cron schedule")
        days = self.field(root, "config", "log_retention_days", int, 30)
        defaults = self.mapping(root.get("defaults", {}), "defaults", "crypt verify retention_days")
        self.crypt = self.field(defaults, "defaults", "crypt", bool, True)
        self.verify = self.field(defaults, "defaults", "verify", bool, True)
        self.retention = self.field(defaults, "defaults", "retention_days", int, 30)
        seen = set()
        items = self.field(root, "config", "jobs", list)
        jobs = tuple(self.job(item, f"jobs[{i}]", seen) for i, item in enumerate(items))
        ovh = None
        if "ovh" in root:
            from .services.ovh import zone_name
            settings = self.mapping(root["ovh"], "ovh", "zone output retention_days")
            retention = self.field(settings, "ovh", "retention_days", int, 365, minimum=1)
            try:
                zone = zone_name(self.field(settings, "ovh", "zone", str))
            except ValueError:
                self.errors.append("ovh.zone must be an ASCII DNS zone name")
                zone = ""
            try:
                output = parse_path(self.field(settings, "ovh", "output", str))
                if any(output.is_relative_to(p) for p in ("/mnt", "/media", "/run/media")):
                    self.errors.append("ovh.output requires local storage")
                for path, backend, _, label, *_ in self.paths:
                    if backend == "local" and overlaps(output, path):
                        self.errors.append(f"ovh.output overlaps {label}")
                ovh = OvhConfig(zone, output, retention)
            except (ValueError, RuntimeError):
                self.errors.append("ovh.output is unsafe")
        if self.errors:
            raise ConfigError(self.errors)
        return Config(schedule, days, jobs, ovh)
