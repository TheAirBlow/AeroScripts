"""Per-script TOML config stored in ~/.config/aeroscripts/<name>.toml."""
import json
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
BIN = Path.home() / ".local/bin/aeroscripts"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "aeroscripts"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "aeroscripts"

def link_name(script):
    """Link name of a script: subfolders prefix it with '<folder>-'."""
    rel = Path(script).resolve().relative_to(SCRIPTS)
    return "-".join((*rel.parent.parts, rel.stem))

def path(name):
    return CONFIG_DIR / f"{name}.toml"

def read(name):
    try:
        return tomllib.loads(path(name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"[!] Invalid config {path(name)}: {e}")

def coerce(raw, like):
    """Converts an env/CLI string to the type of the default value."""
    if isinstance(like, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(like, (int, float)):
        return type(like)(raw)
    if isinstance(like, list):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return raw

def load(name, defaults):
    """Merges defaults, the config file and AERO_<NAME>_<KEY> env vars, in that order."""
    cfg = dict(defaults)
    for key, value in read(name).items():
        if key in defaults:
            cfg[key] = value
        else:
            print(f"[!] {path(name)}: unknown key '{key}' ignored", file=sys.stderr)
    prefix = "AERO_" + name.upper().replace("-", "_") + "_"
    for key, default in defaults.items():
        raw = os.environ.get(prefix + key.upper())
        if raw is not None and not isinstance(default, dict):
            cfg[key] = coerce(raw, default)
    return cfg

def _value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return f"[{', '.join(_value(v) for v in value)}]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(str(k), ensure_ascii=False)} = {_value(v)}" for k, v in value.items()) + " }"
    return json.dumps(str(value), ensure_ascii=False)

def dumps(data):
    return "".join(f"{key} = {_value(value)}\n" for key, value in data.items())

def save(name, data):
    """Writes the config atomically with mode 600, since it can hold tokens."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    target = path(name)
    tmp = target.with_suffix(".toml.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(dumps(data))
    os.replace(tmp, target)

def save_overrides(name, cfg, defaults):
    """Stores only values that differ from the defaults, so later default changes still apply."""
    save(name, {k: v for k, v in cfg.items() if k in defaults and v != defaults[k]})
