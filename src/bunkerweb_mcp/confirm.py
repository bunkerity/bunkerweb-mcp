"""The question a person answers before a destructive tool runs.

Every name in it comes from the model's arguments or from BunkerWeb data that other people can
write, and a person decides on what they read: hidden characters are marked and long names are
cut. A question never denies what the call then does: names are compared as the BunkerWeb API
compares them, and a stored name the database may also match is told. Reads go to the client, never
through the cache, so that a target that changed after the question gives another question.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from pydantic import BaseModel

from .tools.cache_handlers import _build_cache_key
from .tools.params import (
    BunkerWebClientProtocol,
    CacheDeleteBulkParams,
    ConfigsDeleteParams,
    DeleteServiceParams,
    InstancesDeleteParams,
    InstanceTargetParams,
    PluginDeleteParams,
)
from .tools.service_writes import _service_data

LOGGER = logging.getLogger(__name__)

#: For the whole preview, however many reads it takes.
PREVIEW_TIMEOUT = 5.0
# In a list, five names of this length are shown. A single target is shown up to the second one.
_SHOWN = 5
_NAME_LENGTH = 60
_TARGET_LENGTH = 255
# Characters outside category C that show as nothing.
_INVISIBLE = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2028\u2029\u2800\u3164\uffa0"
)
# The API deletes only what was added through these.
_DELETABLE = ("ui", "api")

#: Reads what goes with the target and returns the whole question.
_Details = Callable[[], Awaitable[str]]
#: A template and the untrusted values that fill it.
_Name = tuple[str, ...]


def _hidden(char: str) -> bool:
    """Control, format (bidi overrides included), unassigned, or drawn as nothing."""
    return (
        unicodedata.category(char)[0] == "C"
        or char in _INVISIBLE
        or "\ufe00" <= char <= "\ufe0f"
        or "\U000e0100" <= char <= "\U000e01ef"
    )


def _clean(value: object, limit: int = _NAME_LENGTH) -> str:
    """Make an untrusted name safe to show: one line, hidden characters marked, both ends kept."""
    text = "".join("\ufffd" if _hidden(char) else char for char in str(value))
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    tail = limit // 2
    return f"{text[: limit - tail - 3]}...{text[-tail:]}"


def _listed(names: Iterable[str]) -> str:
    """Name the first five and count the rest."""
    names = list(names)
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return ", ".join(map(_clean, names[:_SHOWN])) + more


def _named(names: Iterable[_Name]) -> str:
    """A single name in full, or a list of short ones."""
    names = list(names)
    if len(names) == 1:
        template, *values = names[0]
        return template.format(*(_clean(value, _TARGET_LENGTH) for value in values))
    return _listed(template.format(*values) for template, *values in names)


def _target(verb: str, noun: str, names: Iterable[_Name]) -> str:
    names = list(names)
    if len(names) == 1:
        return f"{verb} {noun} {_named(names)}?"
    return f"{verb} {len(names)} {noun}s: {_named(names)}?"


def _fold(value: object) -> str:
    """A name without what MariaDB and MySQL can ignore: case, accents, trailing spaces."""
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKD", str(value)).casefold())
    # shortcut: not the collation itself (a letter such as "o with stroke" is not folded); compare
    # with the database's own rules if BunkerWeb ever tells which collation it runs.
    return "".join(c for c in text if unicodedata.category(c)[0] not in "MC").rstrip(" ")


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _rows(response: object) -> list[dict[str, Any]]:
    """The list in an API answer; anything else means the preview cannot be read."""
    data = getattr(response, "data", None)
    if not isinstance(data, list):
        raise ValueError("Expected a list")
    return data


def _delete_service(
    params: DeleteServiceParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    target = _target("Delete", "service", [("{}", params.service)])

    async def details() -> str:
        settings = _service_data(
            await client.get_service(params.service, full=False, methods=True, with_drafts=True)
        )
        # What the service stores itself: not what it inherits, not what a default or a
        # template gives it.
        stored = sum(
            not (
                isinstance(entry, dict)
                and (entry.get("global") or entry.get("method") == "default")
            )
            for entry in settings.values()
        )
        configs = _rows(
            await client.list_configs(
                service=params.service, config_type=None, with_drafts=True, with_data=False
            )
        )
        own = sum(config.get("method") != "default" for config in configs)
        return f"{target} It has {_count(stored, 'setting')} and {_count(own, 'custom config')}."

    return target, details


def _delete_instances(
    params: InstancesDeleteParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    names = list(dict.fromkeys(params.instances))

    def target(hosts: list[str]) -> str:
        return _target("Delete", "instance", [("{}", host) for host in hosts])

    async def details() -> str:
        rows = _rows(await client.list_instances())
        deletable = {row.get("hostname") for row in rows if row.get("method") in _DELETABLE}
        verb = "is" if len(rows) == 1 else "are"
        text = f"{_count(len(rows), 'instance')} {verb} registered; the hosts keep running."
        # The API compares hostnames exactly, whatever the database does.
        if skipped := sum(name not in deletable for name in names):
            text += (
                f" {skipped} named here will be skipped (unknown, or not added by the UI or API)."
            )
        return f"{target(sorted(names, key=lambda name: name not in deletable))} {text}"

    return target(names), details


def _config_kind(value: object) -> str:
    """The API stores ``modsec-crs`` as ``modsec_crs``."""
    return str(value).lower().replace("-", "_")


def _delete_configs(
    params: ConfigsDeleteParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    # Each key as the API compares it (it strips the type and the name), and the name to show.
    names: dict[tuple[str, str, str], _Name] = {}
    for config in params.configs:
        service, kind, name = config.service or "global", config.type.strip(), config.name.strip()
        names[(service, _config_kind(kind), name)] = ("{}/{} ({})", kind, name, service)

    def target(keys: Iterable[tuple[str, str, str]]) -> str:
        return _target("Delete", "custom config", [names[key] for key in keys])

    async def details() -> str:
        rows = _rows(
            await client.list_configs(
                service=None, config_type=None, with_drafts=True, with_data=True
            )
        )
        stored = {
            (
                str(row.get("service") or "global"),
                _config_kind(row.get("type")),
                str(row.get("name")),
            ): row
            for row in rows
            if row.get("method") in _DELETABLE
        }
        folded: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
        for key in stored:
            folded.setdefault((_fold(key[0]), key[1], _fold(key[2])), []).append(key)
        held = names.keys() & stored.keys()
        near = {
            key: [
                other
                for other in folded.get((_fold(key[0]), key[1], _fold(key[2])), [])
                if other not in names
            ]
            for key in names
        }
        text = []
        if held:
            holds = "It holds" if len(names) == 1 else "They hold"
            lines = sum(len(str(stored[key].get("data") or "").splitlines()) for key in held)
            text.append(f"{holds} {_count(lines, 'line')}.")
        if others := dict.fromkeys(other for key in names for other in near[key]):
            lead = (
                "It may also delete" if held else "BunkerWeb holds no exact match, but may delete"
            )
            found = _named(("{}/{} ({})", kind, name, service) for service, kind, name in others)
            text.append(f"{lead} the stored {found}.")
        if skipped := sum(key not in held and not near[key] for key in names):
            text.append(
                f"{skipped} named here will be skipped (missing, or not managed by the UI or API)."
            )
        acted = sorted(names, key=lambda key: 0 if key in held else 1 if near[key] else 2)
        return f"{target(acted)} {' '.join(text)}"

    return target(names), details


def _quotable(text: str) -> str:
    """Free text that stays inside its quotes: no other quote, no brackets."""
    out = []
    for char in text:
        kind = unicodedata.category(char)
        label = unicodedata.name(char, "")
        if (
            char in '"`'
            or kind in ("Pi", "Pf")
            or any(word in label for word in ("QUOTATION MARK", "APOSTROPHE", "PRIME"))
        ):
            out.append("'")
        elif char not in "()" and (kind in ("Ps", "Pe") or char in "<>\ufe64\ufe65\uff1c\uff1e"):
            out.append(" ")
        else:
            out.append(char)
    return "".join(out)


def _uninstall_plugin(
    params: PluginDeleteParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    target = _target("Uninstall", "plugin", [("{}", params.plugin_id)])

    async def details() -> str:
        rows = _rows(await client.list_plugins(plugin_type="ui", with_data=False))
        plugin = next((row for row in rows if row.get("id") == params.plugin_id), None)
        if plugin is None:
            raise ValueError("No such UI plugin")
        name = _clean(_quotable(str(plugin.get("name", ""))))
        version = str(plugin.get("version", ""))
        if not re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6}){1,2}", version):
            version = "?"
        settings = _count(len(plugin.get("settings") or {}), "setting")
        return (
            f'{target} It is "{name}" version {version}, with {settings}. '
            "Its setting values, jobs and cache files are removed too."
        )

    return target, details


def _stop_instances(
    params: InstanceTargetParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    hostname = params.hostname
    target = (
        "Stop every instance?"
        if hostname is None
        else _target("Stop", "instance", [("{}", hostname)])
    )

    async def details() -> str:
        hosts = [str(row.get("hostname")) for row in _rows(await client.list_instances())]
        if not hosts or (hostname is not None and hostname not in hosts):
            raise ValueError("No such instance")
        again = "no tool here can start"
        if hostname is not None:
            total = _count(len(hosts), "registered instance")
            return f"{target} It is 1 of {total}. It stops serving traffic and {again} it again."
        they, them = ("It stops", "it") if len(hosts) == 1 else ("They stop", "them")
        count = _count(len(hosts), "instance")
        return (
            f"{target} That is {count}: {_listed(hosts)}. "
            f"{they} serving traffic and {again} {them} again."
        )

    return target, details


_CacheKey = tuple[str, str, str, str]


def _cache_names(rows: Iterable[_CacheKey]) -> str:
    return _named(("{}/{}/{} ({})", plugin, job, file, svc) for svc, plugin, job, file in rows)


def _delete_cache_files(
    params: CacheDeleteBulkParams, client: BunkerWebClientProtocol
) -> tuple[str, _Details]:
    # Each key as BunkerWeb 1.6.18 and later compare it (stripped, every "_" of a "folder:" name
    # read as "/"), with every file name that some version can make of it.
    keys: dict[_CacheKey, set[str]] = {}
    for key in map(_build_cache_key, params.files):
        sent = new = key.file_name.strip()
        forms = {sent}
        if sent.startswith("folder:"):
            new = sent.replace("_", "/")
            # 1.6.17 and earlier drop the prefix.
            forms |= {new, new.removeprefix("folder:")}
        exact = (key.service or "global", key.plugin.strip(), key.job_name.strip(), new)
        keys.setdefault(exact, set()).update(map(_fold, forms | {new}))

    def target(order: Iterable[_CacheKey]) -> str:
        names = [("{}/{}/{} ({})", p, j, f, s) for s, p, j, f in order]
        return _target("Delete", "cache file", names)

    async def details() -> str:
        rows = _rows(
            await client.list_cache(service=None, plugin=None, job_name=None, with_data=False)
        )
        stored = dict.fromkeys(
            (
                str(row.get("service") or "global"),
                str(row.get("plugin")),
                str(row.get("job_name")),
                str(row.get("file_name")),
            )
            for row in rows
        )
        held = keys.keys() & stored.keys()
        folded: dict[tuple[str, str], list[_CacheKey]] = {}
        for row in stored:
            folded.setdefault((_fold(row[0]), _fold(row[2])), []).append(row)
        # What may match although it is not the key: the database can ignore case, accents and
        # trailing spaces, and 1.6.14 and earlier ignore the plugin.
        close = {
            key: [
                row
                for row in folded.get((_fold(key[0]), _fold(key[2])), [])
                if row not in held and _fold(row[3]) in forms
            ]
            for key, forms in keys.items()
        }
        # No spelling reaches a "folder:" name with "_" in it: the API reads each one as "/".
        stuck = dict.fromkeys(
            row
            for found in close.values()
            for row in found
            if row[3].startswith("folder:") and "_" in row[3]
        )
        near = {key: [row for row in found if row not in stuck] for key, found in close.items()}
        others = dict.fromkeys(row for found in near.values() for row in found)
        single = len(keys) == 1
        text = []
        if held:
            text.append(
                "BunkerWeb holds it; it comes back only when its job runs again."
                if single
                else f"BunkerWeb holds {len(held)} of them; "
                "they come back only when their jobs run again."
            )
        if others:
            lead = (
                "It may also delete" if held else "BunkerWeb holds no exact match, but may delete"
            )
            text.append(f"{lead} the stored {_cache_names(others)}.")
            if not held:
                text.append("What is deleted comes back only when its job runs again.")
        if stuck:
            text.append(
                f"BunkerWeb holds the stored {_cache_names(stuck)}, but cannot delete it by name: "
                "its API reads every _ in a folder: name as /."
            )
        if not text:
            text.append(
                "BunkerWeb does not hold it."
                if single
                else "BunkerWeb holds 0 of them; they come back only when their jobs run again."
            )
        acted = sorted(keys, key=lambda key: 0 if key in held else 1 if near[key] else 2)
        return f"{target(acted)} {' '.join(text)}"

    return target(keys), details


_QUESTIONS: dict[str, Callable[[Any, BunkerWebClientProtocol], tuple[str, _Details]]] = {
    "delete_service": _delete_service,
    "delete_instances": _delete_instances,
    "delete_configs": _delete_configs,
    "uninstall_plugin": _uninstall_plugin,
    "stop_instances": _stop_instances,
    "delete_cache_files": _delete_cache_files,
}
CONFIRMED_TOOLS = frozenset(_QUESTIONS)


async def preview(name: str, params: BaseModel, client: BunkerWebClientProtocol) -> str:
    """Return the question for one call of a confirmed tool.

    Args:
        name: One of ``CONFIRMED_TOOLS``.
        params: The tool's validated parameters.
        client: BunkerWeb client, read directly.

    Returns:
        The target and what goes with it, or the target alone when that cannot be read in time.
    """
    target, details = _QUESTIONS[name](params, client)
    try:
        async with asyncio.timeout(PREVIEW_TIMEOUT):
            return await details()
    except Exception as exc:  # noqa: BLE001 - no preview must not mean no question
        # The type only: the message may hold the arguments.
        LOGGER.warning("No confirmation preview for %s: %s", name, type(exc).__name__)
        return target
