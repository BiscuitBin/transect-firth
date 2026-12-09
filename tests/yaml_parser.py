# Copyright 2026 Steven Cutting
# SPDX-License-Identifier: Apache-2.0
"""Minimal strict YAML 1.2 subset parser for validating GitHub Actions YAML files."""

import itertools
import re

type YamlValue = str | int | bool | list[YamlValue] | dict[str, YamlValue] | None

_BLOCK_SCALAR_RE = re.compile(r"^(?P<style>[|>])(?P<chomp>[+-])?(?:\d+)?(?:\s+#.*)?$")
_INT_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)$")
_MIN_QUOTED_LEN = 2


class YamlParseError(ValueError):
    """Raised when a YAML document contains unsupported or malformed syntax."""


def _advance_quote_state(
    text: str,
    idx: int,
    *,
    in_single: bool,
    in_double: bool,
) -> tuple[int, bool, bool, bool]:
    """Update quote/escape state at `idx`.

    Returns:
        Tuple of `(next_idx, in_single, in_double, consumed)`.
    """
    ch = text[idx]
    if ch == "'" and not in_double:
        if in_single and idx + 1 < len(text) and text[idx + 1] == "'":
            return (idx + 2, in_single, in_double, True)
        return (idx + 1, not in_single, in_double, True)
    if ch == '"' and not in_single:
        return (idx + 1, in_single, not in_double, True)
    if ch == "\\" and in_double:
        return (idx + 2, in_single, in_double, True)
    return (idx, in_single, in_double, False)


def _strip_inline_comment(raw: str) -> str:
    """Strip an unquoted `# ...` inline comment from a YAML value fragment.

    Returns:
        Text preceding any unquoted inline comment, stripped of trailing whitespace.
    """
    in_single = False
    in_double = False
    idx = 0
    while idx < len(raw):
        idx, in_single, in_double, consumed = _advance_quote_state(
            raw,
            idx,
            in_single=in_single,
            in_double=in_double,
        )
        if consumed:
            continue
        if (
            raw[idx] == "#"
            and not in_single
            and not in_double
            and (idx == 0 or raw[idx - 1] == " ")
        ):
            return raw[:idx].rstrip()
        idx += 1
    return raw.rstrip()


def _find_mapping_colon(text: str) -> int:
    """Locate the unquoted `:` separating a YAML mapping key from its value.

    Returns:
        Index of the separating `:`, or `-1` if `text` is not a mapping entry.
    """
    in_single = False
    in_double = False
    depth = 0
    idx = 0
    while idx < len(text):
        idx, in_single, in_double, consumed = _advance_quote_state(
            text,
            idx,
            in_single=in_single,
            in_double=in_double,
        )
        if consumed:
            continue
        if not in_single and not in_double:
            ch = text[idx]
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0 and (idx + 1 == len(text) or text[idx + 1] in " \t"):
                return idx
        idx += 1
    return -1


def _split_flow_items(inner: str) -> list[str]:
    """Split comma-separated YAML flow sequence or mapping items respecting quotes and nesting.

    Returns:
        List of trimmed flow item strings.
    """
    items: list[str] = []
    start = 0
    depth = 0
    in_single = False
    in_double = False
    idx = 0
    while idx < len(inner):
        idx, in_single, in_double, consumed = _advance_quote_state(
            inner,
            idx,
            in_single=in_single,
            in_double=in_double,
        )
        if consumed:
            continue
        if not in_single and not in_double:
            ch = inner[idx]
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                items.append(inner[start:idx].strip())
                start = idx + 1
        idx += 1
    tail = inner[start:].strip()
    if tail:
        items.append(tail)
    return items


def _unescape_double_quoted(raw: str) -> str:
    """Decode standard escape sequences inside a double-quoted YAML string.

    Returns:
        Decoded Python string.
    """
    escapes = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
    out: list[str] = []
    idx = 0
    while idx < len(raw):
        ch = raw[idx]
        if ch == "\\" and idx + 1 < len(raw):
            nxt = raw[idx + 1]
            out.append(escapes.get(nxt, nxt))
            idx += 2
            continue
        out.append(ch)
        idx += 1
    return "".join(out)


def _parse_quoted(cleaned: str, line_no: int) -> str:
    """Parse a single- or double-quoted scalar.

    Returns:
        Decoded string content.

    Raises:
        YamlParseError: If the closing quote is missing.
    """
    quote = cleaned[0]
    if len(cleaned) < _MIN_QUOTED_LEN or not cleaned.endswith(quote):
        msg = f"line {line_no}: unterminated quoted scalar"
        raise YamlParseError(msg)
    inner = cleaned[1:-1]
    if quote == "'":
        return inner.replace("''", "'")
    return _unescape_double_quoted(inner)


def _parse_flow_sequence(cleaned: str, line_no: int) -> list[YamlValue]:
    """Parse an inline YAML flow sequence `[a, b]`.

    Returns:
        List of parsed element values.

    Raises:
        YamlParseError: If the closing `]` is missing.
    """
    if not cleaned.endswith("]"):
        msg = f"line {line_no}: unterminated flow sequence"
        raise YamlParseError(msg)
    inner = cleaned[1:-1].strip()
    if not inner:
        return []
    return [_parse_scalar(item, line_no) for item in _split_flow_items(inner)]


def _parse_flow_mapping(cleaned: str, line_no: int) -> dict[str, YamlValue]:
    """Parse an inline YAML flow mapping `{k: v}`.

    Returns:
        Mapping of string keys to parsed values.

    Raises:
        YamlParseError: If the flow mapping is malformed or has duplicate keys.
    """
    if not cleaned.endswith("}"):
        msg = f"line {line_no}: unterminated flow mapping"
        raise YamlParseError(msg)
    inner = cleaned[1:-1].strip()
    if not inner:
        return {}
    mapping: dict[str, YamlValue] = {}
    for item in _split_flow_items(inner):
        colon = _find_mapping_colon(item)
        if colon == -1:
            msg = f"line {line_no}: expected key: value in flow mapping: {item!r}"
            raise YamlParseError(msg)
        key = _parse_key(item[:colon], line_no)
        if key in mapping:
            msg = f"line {line_no}: duplicate mapping key {key!r}"
            raise YamlParseError(msg)
        mapping[key] = _parse_scalar(item[colon + 1 :], line_no)
    return mapping


def _parse_primitive(cleaned: str) -> YamlValue:
    """Parse an unquoted scalar primitive (`bool`, `None`, `int`, or `str`).

    Returns:
        Parsed primitive value.
    """
    if cleaned in {"true", "True", "TRUE"}:
        return True
    if cleaned in {"false", "False", "FALSE"}:
        return False
    if cleaned in {"null", "Null", "NULL", "~"}:
        return None
    if _INT_RE.match(cleaned):
        return int(cleaned)
    return cleaned


def _parse_scalar(raw: str, line_no: int) -> YamlValue:
    """Parse an inline YAML scalar, flow sequence, or flow mapping.

    Returns:
        Parsed Python value (`str`, `int`, `bool`, `list`, `dict`, or `None`).
    """
    cleaned = _strip_inline_comment(raw).strip()
    if not cleaned:
        return None
    if cleaned[0] in {"'", '"'}:
        return _parse_quoted(cleaned, line_no)
    if cleaned.startswith("["):
        return _parse_flow_sequence(cleaned, line_no)
    if cleaned.startswith("{"):
        return _parse_flow_mapping(cleaned, line_no)
    return _parse_primitive(cleaned)


def _parse_key(raw: str, line_no: int) -> str:
    """Parse a mapping key as a string.

    Returns:
        Unquoted string key.

    Raises:
        YamlParseError: If the key is empty or not a scalar string.
    """
    val = _parse_scalar(raw.strip(), line_no)
    if not isinstance(val, str) or not val:
        msg = f"line {line_no}: expected non-empty string mapping key, got {raw!r}"
        raise YamlParseError(msg)
    return val


def _fold_block_lines(lines: list[str]) -> str:
    """Fold YAML `>` block scalar lines into a single string.

    Returns:
        Folded scalar content without trailing chomping applied yet.
    """
    if not lines:
        return ""
    parts: list[str] = [lines[0]]
    for prev, cur in itertools.pairwise(lines):
        if not prev or not cur:
            parts.append("\n" + cur)
        else:
            parts.append(" " + cur)
    return "".join(parts)


class _Parser:
    """Line-oriented recursive-descent parser for a strict YAML 1.2 subset."""

    def __init__(self, text: str) -> None:
        self._lines = text.splitlines()
        self._pos = 0

    def _skip_ignorable(self) -> None:
        while self._pos < len(self._lines):
            stripped = self._lines[self._pos].strip()
            if not stripped or stripped.startswith("#"):
                self._pos += 1
            else:
                break

    def _peek_indent(self) -> int | None:
        self._skip_ignorable()
        if self._pos >= len(self._lines):
            return None
        line = self._lines[self._pos]
        if "\t" in line[: len(line) - len(line.lstrip(" \t"))]:
            msg = f"line {self._pos + 1}: tab indentation is not allowed in YAML"
            raise YamlParseError(msg)
        return len(line) - len(line.lstrip(" "))

    def parse_root(self) -> YamlValue:
        """Parse the full YAML document from the top indentation level.

        Returns:
            Root YAML value.

        Raises:
            YamlParseError: If trailing unparsed content remains.
        """
        indent = self._peek_indent()
        if indent is None:
            return None
        value = self._parse_block(indent)
        self._skip_ignorable()
        if self._pos < len(self._lines):
            msg = f"line {self._pos + 1}: unexpected trailing content: {self._lines[self._pos]!r}"
            raise YamlParseError(msg)
        return value

    def _parse_block(self, min_indent: int) -> YamlValue:
        indent = self._peek_indent()
        if indent is None or indent < min_indent:
            return None
        stripped = self._lines[self._pos][indent:]
        if stripped == "-" or stripped.startswith("- "):
            return self._parse_sequence(indent)
        if _find_mapping_colon(stripped) != -1:
            return self._parse_mapping(indent)
        return self._parse_plain_multiline(indent)

    def _parse_block_scalar(self, parent_indent: int, style: str, chomp: str) -> str:
        raw_lines: list[str] = []
        block_indent: int | None = None
        while self._pos < len(self._lines):
            line = self._lines[self._pos]
            if not line.strip():
                raw_lines.append("")
                self._pos += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent <= parent_indent:
                break
            if block_indent is None:
                block_indent = indent
            raw_lines.append(line[block_indent:] if len(line) >= block_indent else "")
            self._pos += 1

        trailing_blanks = 0
        while raw_lines and not raw_lines[-1]:
            raw_lines.pop()
            trailing_blanks += 1

        body = _fold_block_lines(raw_lines) if style == ">" else "\n".join(raw_lines)
        if not body and chomp != "+":
            return ""
        if chomp == "-":
            return body
        if chomp == "+":
            return body + "\n" * (1 + trailing_blanks)
        return body + "\n"

    def _parse_plain_multiline(self, start_indent: int) -> YamlValue:
        first_line_no = self._pos + 1
        first_raw = _strip_inline_comment(self._lines[self._pos][start_indent:]).strip()
        self._pos += 1
        parts = [first_raw]
        while self._pos < len(self._lines):
            line = self._lines[self._pos]
            if not line.strip() or line.lstrip(" ").startswith("#"):
                break
            indent = len(line) - len(line.lstrip(" "))
            if indent <= start_indent:
                break
            parts.append(_strip_inline_comment(line[indent:]).strip())
            self._pos += 1
        return _parse_scalar(" ".join(parts), first_line_no)

    def _parse_value_after_colon(self, key_indent: int, rest: str, line_no: int) -> YamlValue:
        block_match = _BLOCK_SCALAR_RE.match(rest)
        if block_match is not None:
            return self._parse_block_scalar(
                key_indent,
                block_match.group("style"),
                block_match.group("chomp") or "",
            )
        cleaned = _strip_inline_comment(rest).strip()
        if cleaned:
            parts = [cleaned]
            while self._pos < len(self._lines):
                line = self._lines[self._pos]
                if not line.strip() or line.lstrip(" ").startswith("#"):
                    break
                indent = len(line) - len(line.lstrip(" "))
                if indent <= key_indent:
                    break
                parts.append(_strip_inline_comment(line[indent:]).strip())
                self._pos += 1
            return _parse_scalar(" ".join(parts), line_no)

        next_indent = self._peek_indent()
        if next_indent is None or next_indent <= key_indent:
            # GitHub Actions accepts a sequence aligned with its mapping key (e.g. `steps:\n- ...`)
            if next_indent == key_indent and self._lines[self._pos][next_indent:].startswith("-"):
                return self._parse_sequence(next_indent)
            return None
        return self._parse_block(next_indent)

    def _parse_mapping(
        self,
        indent: int,
        initial: dict[str, YamlValue] | None = None,
    ) -> dict[str, YamlValue]:
        result: dict[str, YamlValue] = {} if initial is None else initial
        while True:
            cur_indent = self._peek_indent()
            if cur_indent is None or cur_indent < indent:
                break
            if cur_indent > indent:
                msg = f"line {self._pos + 1}: unexpected indentation in mapping"
                raise YamlParseError(msg)
            line_no = self._pos + 1
            content = self._lines[self._pos][indent:]
            if content == "-" or content.startswith("- "):
                break
            colon = _find_mapping_colon(content)
            if colon == -1:
                msg = f"line {line_no}: expected mapping entry, got {content!r}"
                raise YamlParseError(msg)
            key = _parse_key(content[:colon], line_no)
            if key in result:
                msg = f"line {line_no}: duplicate mapping key {key!r}"
                raise YamlParseError(msg)
            rest = content[colon + 1 :].strip()
            self._pos += 1
            result[key] = self._parse_value_after_colon(indent, rest, line_no)
        return result

    def _parse_sequence(self, indent: int) -> list[YamlValue]:
        items: list[YamlValue] = []
        while True:
            cur_indent = self._peek_indent()
            if cur_indent is None or cur_indent < indent:
                break
            if cur_indent > indent:
                msg = f"line {self._pos + 1}: unexpected indentation in sequence"
                raise YamlParseError(msg)
            line_no = self._pos + 1
            content = self._lines[self._pos][indent:]
            if content != "-" and not content.startswith("- "):
                break
            rest = content[2:] if content.startswith("- ") else ""
            item_indent = indent + 2
            self._pos += 1
            items.append(self._parse_sequence_item(indent, item_indent, rest, line_no))
        return items

    def _parse_sequence_item(
        self,
        dash_indent: int,
        item_indent: int,
        rest: str,
        line_no: int,
    ) -> YamlValue:
        stripped = rest.lstrip(" ")
        extra_spaces = len(rest) - len(stripped)
        if not stripped or stripped.startswith("#"):
            next_indent = self._peek_indent()
            if next_indent is None or next_indent <= dash_indent:
                return None
            return self._parse_block(next_indent)

        effective_indent = item_indent + extra_spaces
        colon = _find_mapping_colon(stripped)
        if colon != -1:
            key = _parse_key(stripped[:colon], line_no)
            val_rest = stripped[colon + 1 :].strip()
            entry: dict[str, YamlValue] = {
                key: self._parse_value_after_colon(effective_indent, val_rest, line_no),
            }
            return self._parse_mapping(effective_indent, initial=entry)

        block_match = _BLOCK_SCALAR_RE.match(stripped)
        if block_match is not None:
            return self._parse_block_scalar(
                dash_indent,
                block_match.group("style"),
                block_match.group("chomp") or "",
            )
        return _parse_scalar(stripped, line_no)


def parse_yaml(text: str) -> YamlValue:
    """Parse a YAML 1.2 document into Python primitives, lists, and dicts.

    Returns:
        Parsed root YAML value.
    """
    return _Parser(text).parse_root()
