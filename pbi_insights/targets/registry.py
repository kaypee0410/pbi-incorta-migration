"""Registered build targets: name -> a factory that returns a TargetAdapter."""
from __future__ import annotations

from typing import Callable

from .base import TargetAdapter

_FACTORIES: dict[str, Callable[[], TargetAdapter]] = {}


def register(name: str, factory: Callable[[], TargetAdapter]) -> None:
    _FACTORIES[name] = factory


def get(name: str) -> TargetAdapter:
    """A new adapter of the target `name`; KeyError for a target that is not registered."""
    if name not in _FACTORIES:
        raise KeyError(f"unknown target: {name} (registered: {', '.join(names())})")
    return _FACTORIES[name]()


def names() -> list[str]:
    return sorted(_FACTORIES)
