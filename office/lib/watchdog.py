"""Watchdog decisions for observations from a verified native host binding.

The delivery worker owns the durable due row. It checks the row version and
applies the decision in the same transaction as any system letter.
"""

import re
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


#: How each provider says the allowance is used up, as a code or in a sentence. The one list for every host.
#: A plain rate limit (429, "try again in a moment") is not here: it passes without anyone's help.
_SPENT_CODE = re.compile(r"\b(?:insufficient_quota|ACCOUNT_QUOTA|QUOTA_EXHAUSTED|QUOTA|PAYMENT_REQUIRED|usageLimitExceeded|provider\.go-limit)\b")
_SPENT_TEXT = re.compile(
    r"credit balance is too low|insufficient[ _](?:\w+ )?(?:balance|credits?|funds?)\b|\bbalance is insufficient\b"
    r"|\bquota (?:reached|exhausted)\b|\b(?:reached|exhausted) your (?:(?!per(?![a-z])|[rt]pm\b)[\w-]+(?:\.[\w-]+)* ){0,4}quota\b"
    r"|\b(?:hit|reached|exceeded) (?:your |the )?(?:(?:weekly|monthly|5-hour) (?:usage )?|usage )limit\b|\busage limit (?:hit|reached|exceeded)\b|使用上限", re.IGNORECASE)
_STATUS = re.compile(r"^\s*(?:Upstream status )?([1-5]\d\d)\s*:|\b(?:Error|status|HTTP)\s+([1-5]\d\d)\b", re.IGNORECASE)


def host_error(status=None, error=None):
    """Read the host's own words for a failed turn: (HTTP status, whether the quota is used up, which window)."""
    text = error if isinstance(error, str) else ""
    if status is None and (found := _STATUS.search(text)):
        status = int(found[1] or found[2])
    spent = status == 402 or bool(_SPENT_CODE.search(text) or _SPENT_TEXT.search(text))
    window = None
    if spent:
        window = ("five_hour" if re.search(r"5[- ]hour|5\s*小时", text, re.IGNORECASE)
                  else "weekly" if re.search(r"weekly|每周", text, re.IGNORECASE) else None)
    return status, spent, window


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
