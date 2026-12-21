"""What an operation accepts in each input, written above it and checked before it runs.

Only the shape of one value belongs here. Rules that need the ledger, or two inputs at once, stay in the operation.
"""
import functools

from work_result import ResultRefused

BOOL = (lambda value: type(value) is bool, "布尔值", "true or false")
TEXT = (lambda value: isinstance(value, str) and value != "", "非空字符串", "a non-empty string")
FILLED = (lambda value: isinstance(value, str) and value.strip() != "", "非空字符串", "a non-empty string")
STRING = (lambda value: isinstance(value, str), "字符串", "a string")
INTEGER = (lambda value: type(value) is int, "整数", "an integer")
OBJECT = (lambda value: isinstance(value, dict), "对象", "an object")


def between(low, high):
    return (lambda value: type(value) is int and low <= value <= high,
            f"{low} 到 {high} 的整数", f"an integer from {low} to {high}")


POSITIVE = (lambda value: type(value) is int and value > 0, "正整数", "a positive integer")


def one_of(*values):
    names = " / ".join(values)
    return (lambda value: value in values), names, names


def optional(rule):
    ok, zh, en = rule
    return (lambda value: value is None or ok(value)), zh, en


def fields(**rules):
    def wrap(operation):
        @functools.wraps(operation)
        def checked(*args, **given):
            for name, (ok, zh, en) in rules.items():
                if name in given and not ok(given[name]):
                    raise getattr(args[0], "CoreError", ResultRefused)(
                        "invalid_request", f"{name} 须为 {zh}", en=f"{name} must be {en}", field=name)
            return operation(*args, **given)
        return checked
    return wrap
