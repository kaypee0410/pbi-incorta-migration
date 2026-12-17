"""The interface every build target implements, and how well a target supports a capability."""
from __future__ import annotations

import enum
import typing
from pathlib import Path


class TargetAdapter(typing.Protocol):
    name: str          # registry key, also the key of data[name] and data["summary"][name]
    title: str         # shown in progress messages and warnings

    def plan(self, data: dict, settings: dict) -> dict:
        """The build plan from pipeline.analyze's output. settings: schema, report_name, check_data, progress."""

    def apply_decisions(self, plan: dict, path: Path) -> int:
        """Apply the recorded decisions file to the plan; returns how many entries they decided."""

    def warnings(self, plan: dict) -> list[str]:
        """The plan's warnings for the run (after the decisions are applied)."""

    def write_package(self, plan: dict, data: dict, out_dir: Path, stem: str) -> dict:
        """Write the build package; returns at least {"zip": Path, "warnings": [...]}."""

    def summary(self, plan: dict, package: dict) -> dict:
        """The counts shown in data["summary"][name]."""

    def advise(self, data: dict) -> None:
        """Keep the target's own wording of the shared findings, open decisions and notes in data[name]["advice"]
        (after its package is built); the shared text stays neutral."""

    def gaps(self, node, functions=()) -> list[str]:
        """Review texts for what the target cannot build from a translated IR node (its capability limits);
        `functions`: the DAX functions of the measure, to name them in the text."""

    def emulator(self, plan: dict, frames: dict) -> object | None:
        """Something that runs the build on saved rows for the reconcile, or None."""


class Support(enum.Enum):
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"
    NOT_IMPLEMENTED = "not_implemented"
    VERSIONED = "versioned"
    FULL = "full"
