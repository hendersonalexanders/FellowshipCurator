"""Integration discovery.

Built-ins: any module/package under `fellowship_curator.integrations` defining a concrete
`Integration` subclass. External: the `fellowship_curator.integrations` entry-point group.
"""

import importlib
import inspect
import logging
import pkgutil
from importlib.metadata import entry_points

from fellowship_curator.integrations.base import Integration

ENTRY_POINT_GROUP = "fellowship_curator.integrations"
_NOT_INTEGRATIONS = {"base", "http", "helpers"}

log = logging.getLogger(__name__)

type Registry = dict[str, type[Integration]]


def discover() -> Registry:
    registry: Registry = {}
    for info in pkgutil.iter_modules(__path__, prefix=f"{__name__}."):
        if info.name.rsplit(".", 1)[-1] in _NOT_INTEGRATIONS:
            continue
        try:
            module = importlib.import_module(info.name)
        except Exception:
            log.exception("Failed to import integration module %s", info.name)
            continue
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj.__module__.startswith(info.name):
                _register(registry, obj)

    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            _register(registry, ep.load())
        except Exception:
            log.exception("Failed to load integration entry point %s", ep.name)
    return registry


def _register(registry: Registry, obj: object) -> None:
    if not (
        inspect.isclass(obj) and issubclass(obj, Integration) and not inspect.isabstract(obj)
    ):
        return
    if obj.id in registry and registry[obj.id] is not obj:
        log.error("Duplicate integration id %r; ignoring %s", obj.id, obj.__qualname__)
        return
    registry[obj.id] = obj
