"""Watchdog decisions for observations from a verified native host binding.

The delivery worker owns the durable due row. It checks the row version and
applies the decision in the same transaction as any system letter.
"""

from dataclasses import dataclass
from typing import Literal


def shell_tool(name):
    return isinstance(name, str) and name.lower() in ("bash", "shell", "execute", "terminal")


@dataclass(frozen=True)
class ToolCall:
    binding_id: str
    generation: int
    turn_id: str
    native_id: str


@dataclass(frozen=True)
class ToolObservation:
    call: ToolCall
    # Verified samples of the associated process tree, not inferred from missing output.
    process_tree_idle: bool | None = None
    process_tree_root: tuple[int, str] | None = None
    # What the next look compares with.
    sample: dict | None = None


@dataclass(frozen=True)
class QuotaDecision:
    blocked: bool
    notify: bool


def quota_decision(
    was_blocked: bool,
    *,
    status: int | None = None,
    limit_window: Literal["five_hour", "weekly"] | None = None,
    reason: str | None = None,
) -> QuotaDecision:
    """Recognize exhaustion and notify once per blocked episode."""
    exhausted = reason == "quota_exhausted" or status == 402 or (
        status == 429 and limit_window in ("five_hour", "weekly")
    )
    return QuotaDecision(
        blocked=was_blocked or exhausted,
        notify=exhausted and not was_blocked,
    )
