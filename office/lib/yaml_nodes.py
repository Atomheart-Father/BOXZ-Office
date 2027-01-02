"""Read and change the YAML that DeepSeek Harness keeps its settings in.

Python has no YAML reader of its own. This one covers what that app's settings page and its users write: block and flow
collections, every scalar style, folded lines and comments, read by the YAML 1.2 core schema as the app does. Every value
knows where it is written, so one value can change while the rest of the file stays as it is. Whatever it does not know
(anchors, tags, `? ` keys, a second document) raises `Unreadable`: a file is never half understood.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass


class Unreadable(ValueError):
    """The text is outside what this module reads."""


@dataclass
class Node:
    value: object                         # What it says, as plain Python data.
    start: int                            # Where it is written; an absent value stands right after its colon or dash.
    end: int
    children: dict | list | None = None   # The nodes of a collection, by key or in order.
    column: int | None = None             # Where the keys of a block mapping stand; None inside { }.
    after: int = 0                        # Right after the colon of its key, or after a key in { } that has none.


def _shape(pattern, flags=0):
    return re.compile(pattern, flags | re.A)  # To YAML only ASCII blanks are blank: a no-break space is text.


def _fold(gap):
    """What a line break inside a value reads as: one is a space, each further one is kept."""
    return "\n" * (gap.count("\n") - 1) or " "


_BLANK = _shape(r"[ \t]+|\r?\n|(?<!\S)#[^\n]*")
_REST = _shape(r"[ \t]*(?:(?<=\s)#[^\n]*|\r)?(?=\n|\Z)")
_DASH = _shape(r"-(?=\s|\Z)")
_BREAK = _shape(r"[ \t]*(?:\r?\n[ \t]*)+")
_QUOTED = _shape(r"""\"(?:[^"\\]|\\.)*\"|'(?:[^']|'')*'""", re.S)
_FIRST = r"""(?:[^\s\-?:,\[\]{}#&*!|>'"%@`]|[\-?:](?="""
# Plain text and how it may start, on its own and inside { } or [ ], where brackets and commas end it.
_PLAIN = {False: r"(?:(?<=\S)#|[ \t]*(?:[^\s:#]|:(?=\S)))",
          True: r"(?:(?<=\S)#|[ \t]*(?:[^\s:#,\[\]{}]|:(?=[^\s,\[\]{}])))"}
_LINE = {flow: _shape(part + "+") for flow, part in _PLAIN.items()}
_START = {False: _shape(_FIRST + r"\S))"), True: _shape(_FIRST + r"[^\s,\[\]{}]))")}
_KEY = _shape(rf"""(\"(?:[^"\\\n]|\\.)*\"|'(?:[^'\n]|'')*'|{_FIRST}\S)){_PLAIN[False]}*?)[ \t]*:(?=\s|\Z)""")
_PARAGRAPH = _shape(r"([|>])(?:([1-9])([+-])?|([+-])([1-9])?)?([ \t]*(?:(?<=\s)#[^\n]*)?)(?:\r?\n|\Z)")
_EMPTY = _shape(r"\[\s*\]")
_ESCAPE = _shape(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|(\r?\n)[ \t]*|(.))"
                 r"|([ \t]*(?:\r?\n[ \t]*)+)", re.S)
_ESCAPED = {"0": "\0", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
            "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029", " ": " ", "\t": "\t", '"': '"', "/": "/", "\\": "\\"}
_WORDS = {"": None, "~": None, **dict.fromkeys(("null", "Null", "NULL"), None),
          **dict.fromkeys(("true", "True", "TRUE"), True), **dict.fromkeys(("false", "False", "FALSE"), False)}
_NUMBERS = ((_shape(r"[-+]?[0-9]+"), int), (_shape(r"0o[0-7]+"), lambda text: int(text[2:], 8)),
            (_shape(r"0x[0-9a-fA-F]+"), lambda text: int(text[2:], 16)),
            (_shape(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"), float),
            (_shape(r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"), lambda text: float(text.replace(".", ""))))


def entries(text):
    """The (start, end) of every entry in a file that is one list; an empty list `[]` has none."""
    skip = _Reader(text).skip
    first = skip(0)
    empty = _EMPTY.match(text, first)
    if skip(empty.end() if empty else first) == len(text):
        return []
    if re.search(r"(?am)^(?!-(?:--)?(?:\s|\Z)|#|\s|\Z)", text) or text[text.rfind("\n", 0, first) + 1:first]:
        raise Unreadable("not a plain list of entries")
    starts = [match.start() for match in re.finditer(r"(?am)^-(?=\s|\Z)", text)]
    return list(zip(starts, [*starts[1:], len(text)]))


def read_entry(text, start, end):
    """The one entry written between `start` and `end`, positions counted in the whole text."""
    reader = _Reader(text[:end])
    node = reader.sequence(start)
    if reader.skip(node.end) != end:
        raise reader.error(node.end)
    return node.children[0]


def put(text, node, keys, value):
    """`text` with `value` set under `keys`, from a mapping read in it. Missing mappings are added; the rest stays."""
    key, *deeper = keys
    old = node.children.get(key)
    if deeper and old is not None and old.value is not None:
        if not isinstance(old.value, dict):
            raise Unreadable(f"{key} is not a mapping")
        return put(text, old, deeper, value)
    for name in reversed(deeper):
        value = {name: value}
    written = json.dumps(value, ensure_ascii=False)
    if old is not None:
        gap = text[old.after:old.start] or " "
        if text[old.after - 1] != ":":  # `{name}`: a key that stands alone.
            gap = ":" + gap
        if node.column is not None and "\n" in gap:  # It stood below its key; one value goes beside it.
            gap, written = " ", written + gap[:gap.rindex("\n")]
        return text[:old.after] + gap + written + text[old.end:]
    written = json.dumps(key, ensure_ascii=False) + ": " + written
    if node.column is None:
        last = max((child.end for child in node.children.values()), default=node.start + 1)
        return text[:last] + (", " if node.children else "") + written + text[last:]
    line = text.find("\n", node.end)
    line = len(text) if line < 0 else line
    return text[:line] + "\n" + " " * node.column + written + text[line:]


class _Reader:
    def __init__(self, text):
        self.text = text

    def error(self, at):
        return Unreadable(f"line {self.text.count(chr(10), 0, at) + 1} is written in a way Office does not read")

    def skip(self, at):
        """Past spaces, line ends and comments."""
        while match := _BLANK.match(self.text, at):
            at = match.end()
        return at

    def column(self, at):
        line = self.text[self.text.rfind("\n", 0, at) + 1:at]
        if "\t" in line:
            raise self.error(at)
        return len(line)

    def block(self, at, parent):
        """The value written from `at`, inside a collection whose keys or dashes stand at column `parent`."""
        if _DASH.match(self.text, at):
            return self.sequence(at)
        if _KEY.match(self.text, at):
            return self.mapping(at)
        if self.text[at] in "|>":
            return self.paragraph(at, parent)
        return self.flow(at) if self.text[at] in "{[" else self.scalar(at, parent)

    def value_after(self, at, column, *, key):
        """What follows a key's colon or an entry's dash; that key or dash stands at `column`."""
        if not _REST.match(self.text, at):
            at = self.skip(at)
            if key and (_DASH.match(self.text, at) or _KEY.match(self.text, at)):
                raise self.error(at)
            return self.block(at, column)
        inside = self.skip(at)
        if inside < len(self.text) and (self.column(inside) > column or
                                        key and self.column(inside) == column and _DASH.match(self.text, inside)):
            return self.block(inside, column)
        return Node(None, at, at)

    def mapping(self, at):
        node = Node({}, at, at, {}, self.column(at))
        while match := _KEY.match(self.text, at):
            key = self.word(match[1])
            if key in node.children:
                raise self.error(at)
            child = node.children[key] = self.value_after(match.end(), node.column, key=True)
            node.value[key], node.end, child.after = child.value, child.end, match.end()
            at = self.skip(child.end)
            if at == len(self.text) or self.column(at) < node.column:
                return node
            if self.column(at) > node.column:
                break
        raise self.error(at)

    def sequence(self, at):
        node, column = Node([], at, at, []), self.column(at)
        while _DASH.match(self.text, at) and self.column(at) == column:
            child = self.value_after(at + 1, column, key=False)
            node.children.append(child)
            node.value.append(child.value)
            node.end = child.end
            at = self.skip(child.end)
        return node

    def flow(self, at):
        """A collection in { } or [ ]."""
        mapping = self.text[at] == "{"
        node = Node({}, at, at, {}) if mapping else Node([], at, at, [])
        at = self.skip(at + 1)
        while (char := self.text[at:at + 1]) and char != ("}" if mapping else "]"):
            child = self.flow(at) if char in "{[" and not mapping else self.scalar(at)
            at = self.skip(child.end)
            if mapping:
                key = self.word(self.text[child.start:child.end])
                if key in node.children or "\n" in key and self.text[child.start] not in "\"'":
                    raise self.error(at)
                child, after = Node(None, child.end, child.end), child.end
                if self.text[at:at + 1] == ":":
                    after = at + 1
                    child, at = Node(None, after, after), self.skip(after)
                    if self.text[at:at + 1] not in (",", "}"):
                        child = self.flow(at) if self.text[at:at + 1] in ("{", "[") else self.scalar(at)
                        at = self.skip(child.end)
                child.after = after
                node.children[key], node.value[key] = child, child.value
            else:
                node.children.append(child)
                node.value.append(child.value)
            if self.text[at:at + 1] == ",":
                at = self.skip(at + 1)
            elif self.text[at:at + 1] != ("}" if mapping else "]"):
                raise self.error(at)
        if not char:
            raise self.error(at)
        node.end = at + 1
        return node

    def scalar(self, at, parent=None):
        """A quoted or plain value; `parent` is None inside { } and [ ]."""
        if match := _QUOTED.match(self.text, at):
            return Node(self.word(match[0]), at, match.end())
        flow = parent is None
        if not _START[flow].match(self.text, at):
            raise self.error(at)
        text, joint, end, begin = "", "", at, at
        while line := _LINE[flow].match(self.text, begin):
            text, end = text + joint + line[0], line.end()
            gap = _BREAK.match(self.text, end)
            begin = gap.end() if gap else len(self.text)
            if self.text[begin:begin + 1] in ("", "#") or not flow and self.column(begin) <= parent:
                break
            joint = _fold(gap[0])
        return Node(self.plain(text), at, end)

    def word(self, text):
        """A key or a quoted value as the string it stands for."""
        if text[0] not in "\"'":
            return text
        if text[0] == "'":
            return _BREAK.sub(lambda gap: _fold(gap[0]), text[1:-1]).replace("''", "'")

        def said(match):
            code = match[1] or match[2] or match[3]
            if code and int(code, 16) < 0x110000:
                return chr(int(code, 16))
            if match[6]:
                return _fold(match[6])
            if match[4]:
                return ""
            if match[5] not in _ESCAPED:
                raise Unreadable(f"unknown escape {match[0]}")
            return _ESCAPED[match[5]]
        return _ESCAPE.sub(said, text[1:-1])

    @staticmethod
    def plain(text):
        if text in _WORDS:
            return _WORDS[text]
        return next((number(text) for shape, number in _NUMBERS if shape.fullmatch(text)), text)

    def paragraph(self, at, parent):
        """Text kept line by line (|) or folded (>)."""
        head = _PARAGRAPH.match(self.text, at)
        if not head:
            raise self.error(at)
        keep, indent = head[3] or head[4], head[2] or head[5]
        indent = indent and parent + int(indent)
        lines, stops, at = [], [], head.end()
        while at < len(self.text):
            stop = self.text.find("\n", at)
            line = self.text[at:None if stop < 0 else stop].rstrip("\r")
            if stop < 0:
                stop = len(self.text)
                if not line.strip(" "):
                    break
            if line.strip(" "):
                depth = len(line) - len(line.lstrip(" "))
                if depth < (indent or parent + 1):
                    break
                indent = indent or depth
            lines.append(line)
            stops.append(stop)
            at = stop + 1
        first = next((index for index, line in enumerate(lines) if line.strip(" ")), 0)
        lines = [line[indent:] if lines[first].strip(" ") else "" for line in lines]
        last = max((index + 1 for index, line in enumerate(lines) if line), default=0)
        text, joint, deeper = "".join(line + "\n" for line in lines[:first]), "", False
        for line in lines[first:last]:
            if head[1] == "|":
                text, joint = text + joint + line, "\n"
            elif line[:1] in (" ", "\t"):
                joint = "\n" if joint == " " else "\n\n" if joint == "\n" and not deeper else joint
                text, joint, deeper = text + joint + line, "\n", True
            elif not line:
                text, joint = (text + "\n", joint) if joint == "\n" else (text, "\n")
            else:
                text, joint, deeper = text + joint + line, " ", False
        if last and keep != "-":
            text += "\n"
        if keep == "+":
            text += "\n" * (len(lines) - last)
        counted = len(lines) if keep == "+" else last
        return Node(text, head.start(), stops[counted - 1] if counted else head.end(6))
