"""Finds and imports the extensions in the user's Vibe folder, and checks each.

One that cannot be used is left out with a reason, or goes on as it was before a
reload. What is wrong with it must show here: later it would keep sessions from opening.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import importlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import sys
import tomllib
from types import ModuleType
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from vibe.app_server._account_commands import NAME as ACCOUNTS, account_commands
from vibe.app_server.models import ConfigIssue
from vibe.core.config.models import ExtensionsConfig
from vibe.extensions import ExtensionAPI, Tool
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.protocol import RustProvidedToolDefinition

# How deep this process is among subagents that run as a Vibe of their own. Set by
# the extension that starts them, and inherited by what they start.
_SUBAGENT_DEPTH_VARIABLE: Final = "VIBE_SUBAGENT_DEPTH"
_MODULE_PREFIX: Final = "vibe_extension_"
_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")
_COMMAND_NAME: Final = re.compile(r"[a-z][a-z0-9_-]*")
# Nothing that is typed into the prompt or that terminals do not tell apart, such as a
# capital letter with a modifier.
_SHORTCUT: Final = re.compile(
    r"(ctrl\+alt|ctrl|alt)\+([a-z0-9]|up|down|left|right)|f([1-9]|1[0-2])"
)

# A module name for every load. The earlier version of an extension may still run,
# and an import it makes late must find its own modules and not the new ones.
_loads: Final = itertools.count()


class ExtensionLoadError(Exception):
    """An extension that cannot be used, and why."""


def installed_extensions(
    home: Path, earlier: Mapping[str, ExtensionAPI]
) -> tuple[list[ExtensionAPI], ExtensionsConfig, list[ConfigIssue]]:
    settings, problems = _settings(home / "config.toml")
    disabled = settings.disabled
    if os.environ.get(_SUBAGENT_DEPTH_VARIABLE, "0") != "0":
        disabled = [*disabled, *settings.disabled_in_subagents]
    loaded, more = load_extensions(
        home / "extensions", home / "extension-data", disabled=disabled, earlier=earlier
    )
    # Last: ``/login`` of an extension by the user goes before Vibe's.
    return [*loaded, account_commands()], settings, [*problems, *more]


def _settings(config: Path) -> tuple[ExtensionsConfig, list[ConfigIssue]]:
    """``[extensions]`` of the user's own file.

    Not of the merged configuration, to which a project adds: it could turn off an
    extension that guards the user's files, or let one spend more.
    """
    try:
        with config.open("rb") as file:
            document = tomllib.load(file)
    except (OSError, tomllib.TOMLDecodeError):
        # Vibe reports a file it cannot read.
        return ExtensionsConfig(), []
    try:
        return ExtensionsConfig.model_validate(document.get("extensions", {})), []
    except ValidationError as error:
        first = error.errors()[0]
        name = ".".join(["extensions", *map(str, first["loc"])])
        message = f"{name}: {first['msg']}; [extensions] is ignored"
        return ExtensionsConfig(), [ConfigIssue(file=str(config), message=message)]


def load_extensions(
    folder: Path,
    data_root: Path,
    *,
    disabled: Collection[str] = (),
    earlier: Mapping[str, ExtensionAPI] | None = None,
) -> tuple[list[ExtensionAPI], list[ConfigIssue]]:
    """The extensions in ``folder``, and why others were left out.

    One that does not load goes on as in ``earlier``, if it is there.
    """
    if not folder.is_dir():
        return [], []
    # Python remembers the files of a folder, and one may be new.
    importlib.invalidate_caches()
    loaded: list[ExtensionAPI] = []
    problems: list[ConfigIssue] = []
    commands: set[str] = set()
    shortcuts: set[str] = set()
    for path in sorted(folder.iterdir()):
        name = path.stem
        if name == ACCOUNTS:
            message = f"{name} is the name of a part of Vibe; give it another one"
            problems.append(ConfigIssue(file=str(path), message=message))
            continue
        if path.name.startswith(("_", ".")) or name in disabled:
            continue
        source = path / "__init__.py" if path.is_dir() else path
        if source.suffix != ".py" or not source.is_file():
            continue
        try:
            api = _load(name, source, data_root / name)
            _require_free(api, commands, shortcuts)
        # The module is the user's code and can raise anything, SystemExit too.
        except (Exception, SystemExit) as error:
            logger.warning("Extension %s did not load", source, exc_info=True)
            detail = (
                str(error)
                if isinstance(error, ExtensionLoadError)
                else f"{type(error).__name__}: {error}"
            )
            message = f"The extension {name} did not load: {detail}"
            api = (earlier or {}).get(name)
            if api is not None and _is_free(api, commands, shortcuts):
                message += " (its earlier version goes on)"
            else:
                api = None
            problems.append(ConfigIssue(file=str(source), message=message))
        if api is not None:
            commands |= api.commands.keys()
            shortcuts |= _shortcuts(api)
            loaded.append(api)
    return loaded, problems


def _shortcuts(api: ExtensionAPI) -> set[str]:
    return {each.shortcut for each in api.commands.values() if each.shortcut}


def _require_free(
    api: ExtensionAPI, commands: Collection[str], shortcuts: Collection[str]
) -> None:
    for name in sorted(api.commands):
        if name in commands:
            raise ExtensionLoadError(f"/{name} is another extension's")
    for shortcut in sorted(_shortcuts(api)):
        if shortcut in shortcuts:
            raise ExtensionLoadError(f"{shortcut} is another extension's")


def _is_free(
    api: ExtensionAPI, commands: Collection[str], shortcuts: Collection[str]
) -> bool:
    try:
        _require_free(api, commands, shortcuts)
    except ExtensionLoadError:
        return False
    return True


def _load(name: str, source: Path, data_dir: Path) -> ExtensionAPI:
    if not _NAME.fullmatch(name) or "__" in name:
        raise ExtensionLoadError(
            "its name must be lowercase letters, digits and single underscores"
        )
    module = _import(f"{_MODULE_PREFIX}{next(_loads)}_{name}", source)
    register: Any = getattr(module, "extension", None)
    if not callable(register):
        raise ExtensionLoadError("it has no function named extension")
    api = ExtensionAPI(name=name, data_dir=data_dir)
    register(api)
    if len(api.handlers.get("context", ())) > 1:
        # Edits name messages by index, and those of a second handler would name
        # the messages the first one changed.
        raise ExtensionLoadError("it can have one context handler")
    for tool in api.tools.values():
        if not _NAME.fullmatch(tool.name):
            raise ExtensionLoadError(f"{tool.name!r} is not a tool name")
        try:
            json.dumps(tool_definition(api, tool).model_dump(mode="json"))
        except (TypeError, ValueError) as error:
            # Later it would keep every session from opening.
            message = f"its tool {tool.name} is not valid: {error}"
            raise ExtensionLoadError(message) from error
    for command in api.commands.values():
        if not _COMMAND_NAME.fullmatch(command.name):
            raise ExtensionLoadError(f"{command.name!r} is not a command name")
        if not all(
            isinstance(text, str)
            for text in (command.description, command.argument_hint)
        ):
            raise ExtensionLoadError(f"/{command.name} needs a text as description")
        if command.shortcut and not _SHORTCUT.fullmatch(command.shortcut):
            raise ExtensionLoadError(f"{command.shortcut!r} cannot be a shortcut")
    keys = [each.shortcut for each in api.commands.values() if each.shortcut]
    if len(keys) != len(set(keys)):
        raise ExtensionLoadError("two of its commands have the same shortcut")
    return api


def tool_definition(api: ExtensionAPI, tool: Tool) -> RustProvidedToolDefinition:
    from mistralai_vibe_local_harness.protocol import RustProvidedToolDefinition

    return RustProvidedToolDefinition(
        # Core refuses the whole configuration over a tool named like a built-in,
        # and an author cannot know them all.
        name=f"{api.name}__{tool.name}",
        description=tool.description,
        input_schema=dict(tool.input_schema),
        exposure="direct",
    )


def _import(module_name: str, source: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        module_name,
        source,
        submodule_search_locations=(
            [str(source.parent)] if source.name == "__init__.py" else None
        ),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Before it runs: a package imports its own modules through this entry.
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[module_name]
        raise
    return module


__all__ = ["installed_extensions", "load_extensions", "tool_definition"]
