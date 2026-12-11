from __future__ import annotations

import json
import os
from pathlib import Path

from .common import ToolError, encoded, digest

CONFIG = Path(os.environ.get("MACFILES_CONFIG_DIR", Path.home() / ".config/macfiles")) / "config.json"
DATA = Path(os.environ.get("MACFILES_DATA_DIR", Path.home() / "Library/Application Support/macfiles"))
DEFAULT = {
    "version": 1,
    "notes": {"enabled": True, "include": "all", "exclude": []},
    "reminders": {"enabled": True, "include": "all", "exclude": []},
    "attachments": "copy-local-images",
}


def validate(config):
    if not isinstance(config, dict) or set(config) != set(DEFAULT) or config["version"] != 1:
        raise ToolError("Invalid config: expected version, notes, reminders, attachments")
    if config["attachments"] not in ("reference", "copy-local-images"):
        raise ToolError("attachments must be reference or copy-local-images")
    for source in ("notes", "reminders"):
        section = config[source]
        if not isinstance(section, dict) or set(section) != {"enabled", "include", "exclude"}:
            raise ToolError("Invalid source configuration keys")
        if type(section["enabled"]) is not bool:
            raise ToolError("enabled must be boolean")
        if section["include"] != "all":
            raise ToolError("include must be all; use exclusions to leave entries out")
        if not isinstance(section["exclude"], list):
            raise ToolError("exclude must be a list of saved selectors")
        for rule in section["exclude"]:
            if (isinstance(rule, dict) and set(rule) in ({"id", "label"}, {"pending", "label"})
                    and all(isinstance(v, str) and v.strip() for v in rule.values())):
                continue
            raise ToolError("Use saved selectors with id and label, or pending and label")
    return config


def load(path: Path):
    try:
        return validate(json.loads(path.read_text()))
    except (OSError, ValueError):
        raise ToolError("Cannot read config; run macfiles setup or correct the JSON") from None


def signature(config):
    return digest(encoded(validate(config)))


def hierarchy(inventory):
    accounts = {a["id"]: a for a in inventory["accounts"]}
    folders = {f["id"]: dict(f) for f in inventory["folders"]}
    if len(folders) != len(inventory["folders"]) or len(accounts) != len(inventory["accounts"]):
        raise ToolError("Duplicate inventory identity")
    visiting = set()

    def visit(fid):
        if fid not in folders or fid in visiting:
            raise ToolError("Incomplete or cyclic folder hierarchy")
        f = folders[fid]
        if "ancestors" in f:
            return f
        if f["account_id"] not in accounts:
            raise ToolError("Folder account is missing")
        visiting.add(fid)
        parent = visit(f["parent_id"]) if f["parent_id"] is not None else None
        if parent and parent["account_id"] != f["account_id"]:
            raise ToolError("Folder parent crosses accounts")
        f["ancestors"] = (parent["ancestors"] + [parent["id"]]) if parent else []
        f["path"] = (parent["path"] if parent else []) + [f["name"]]
        f["account"] = accounts[f["account_id"]]["name"]
        visiting.remove(fid)
        return f

    for fid in folders:
        visit(fid)
    return folders


def select(section, entries, *, notes=False):
    def resolve(rule):
        if isinstance(rule, dict) and 'pending' in rule:
            raise ToolError("A pending exclusion must be resolved before reading content; run macfiles setup")
        if isinstance(rule, dict) and 'id' in rule:
            rule = rule['id']
        matches = [key for key in entries if key == rule]
        if len(matches) != 1:
            raise ToolError("Selection is unresolved or ambiguous; refresh inventory and update config")
        target = matches[0]
        return {key for key, v in entries.items()
                if key == target or (notes and target in v["ancestors"])}

    if section["include"] != "all":
        raise ToolError("include must be all")
    included = set(entries)
    excluded = set()
    for rule in section["exclude"]:
        excluded |= resolve(rule)
    return included - excluded


def auxiliary_settings(config_path, source):
    """Source-local settings for the three independent publishers."""
    path = Path(config_path).with_name(source + '.json')
    if source == 'calendar':
        from .calendar_store import load_settings
        return path, load_settings(path)
    if source == 'messages':
        from .messages import load_settings
        return path, load_settings(path)
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        value = {'enabled': True}
    except (OSError, ValueError):
        raise ToolError('Cannot read Mail settings; correct mail.json') from None
    if not isinstance(value, dict) or set(value) != {'enabled'} or type(value['enabled']) is not bool:
        raise ToolError('Invalid Mail settings; expected enabled to be boolean')
    return path, value


def auxiliary_enabled(config_path, source):
    return auxiliary_settings(config_path, source)[1].get('enabled', True)
