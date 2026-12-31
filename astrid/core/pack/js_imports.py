"""The module imports and default export of one TypeScript or JSX source file.

``packs validate`` and ``packs add`` ask whether a pack's editor entry really imports
the editor SDK and its manifest. A quoted name inside a comment, a string or a template
is not an import, so the source is read as tokens, with comments, strings, templates and
regular-expression literals set aside, rather than searched as text. Nothing is compiled
or run; the pinned builder judges what actually bundles.

JSX text is not tokenised as JSX: an apostrophe in it starts a string that ends at the
line's end, so a misread stays on its line and never reaches an import.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ["ModuleImport", "exports_default", "module_imports"]

_WORD = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_NUMBER = re.compile(r"[0-9][A-Za-z0-9_.]*")
# After one of these a ``/`` starts a regular expression; after anything else it divides.
_REGEX_AFTER_PUNCT = frozenset("(,=:[!&|?{};+-*%<>~^")
_REGEX_AFTER_WORD = frozenset({"return", "typeof", "case", "do", "else", "in", "of", "void", "delete", "throw", "new", "yield", "await"})
_CLAUSE_PUNCT = frozenset("{},*")

Token = tuple[str, str]


@dataclass(frozen=True)
class ModuleImport:
    """One ``import`` or ``export ... from`` of a module specifier."""

    specifier: str
    # Names something from the module (``import x from``, ``export * from``), unlike ``import 'x'``.
    binds: bool
    # ``import type ...``: erased by the compiler, so it brings in no module.
    type_only: bool


def _tokens(source: str) -> list[Token]:
    tokens: list[Token] = []
    i, n = 0, len(source)
    while i < n:
        char = source[i]
        if char.isspace():
            i += 1
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif char in "\"'":
            i, value = _string(source, i)
            tokens.append(("str", value))
        elif char == "`":
            i = _template(source, i)
            tokens.append(("template", ""))
        elif char == "/" and _regex_allowed(tokens):
            i = _regex(source, i)
            tokens.append(("regex", ""))
        elif (word := _WORD.match(source, i)) is not None:
            tokens.append(("word", word.group()))
            i = word.end()
        elif (number := _NUMBER.match(source, i)) is not None:
            tokens.append(("number", number.group()))
            i = number.end()
        else:
            tokens.append(("punct", char))
            i += 1
    return tokens


def _regex_allowed(tokens: list[Token]) -> bool:
    if not tokens:
        return True
    kind, value = tokens[-1]
    if kind == "punct":
        return value in _REGEX_AFTER_PUNCT
    return kind == "word" and value in _REGEX_AFTER_WORD


def _string(source: str, start: int) -> tuple[int, str]:
    quote = source[start]
    i, n = start + 1, len(source)
    while i < n and source[i] not in (quote, "\n"):
        i += 2 if source[i] == "\\" else 1
    value = source[start + 1 : min(i, n)]
    if i < n and source[i] == quote:
        i += 1
    return min(i, n), value


def _template(source: str, start: int) -> int:
    i, n, depth = start + 1, len(source), 0
    while i < n:
        char = source[i]
        if char == "\\":
            i += 2
            continue
        if depth == 0 and char == "`":
            return i + 1
        if source.startswith("${", i):
            depth += 1
            i += 2
            continue
        if depth and char == "}":
            depth -= 1
        i += 1
    return n


def _regex(source: str, start: int) -> int:
    i, n, in_class = start + 1, len(source), False
    while i < n and source[i] != "\n":
        char = source[i]
        if char == "\\":
            i += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            i += 1
            while i < n and (source[i].isalpha()):
                i += 1
            return i
        i += 1
    return min(i, n)


def module_imports(source: str) -> list[ModuleImport]:
    """Every static import, dynamic import with a literal, and ``export ... from`` in *source*."""
    tokens = _tokens(source)
    found: list[ModuleImport] = []
    for index, (kind, value) in enumerate(tokens):
        if kind != "word" or value not in ("import", "export"):
            continue
        if index and tokens[index - 1] == ("punct", "."):
            continue
        following = tokens[index + 1 : index + 4]
        if value == "import" and following[:1] and following[0][0] == "str":
            found.append(ModuleImport(following[0][1], binds=False, type_only=False))
        elif (
            value == "import"
            and len(following) == 3
            and following[0] == ("punct", "(")
            and following[1][0] == "str"
            and following[2] == ("punct", ")")
        ):
            found.append(ModuleImport(following[1][1], binds=True, type_only=False))
        else:
            clause = _clause_import(tokens, index + 1)
            if clause is not None:
                found.append(clause)
    return found


def _clause_import(tokens: list[Token], start: int) -> ModuleImport | None:
    """The module a ``import <clause> from 'x'`` or ``export <clause> from 'x'`` names."""
    type_only = (
        start + 1 < len(tokens)
        and tokens[start] == ("word", "type")
        and tokens[start + 1] != ("word", "from")
    )
    for index in range(start, len(tokens) - 1):
        kind, value = tokens[index]
        if kind == "word":
            if value == "from" and tokens[index + 1][0] == "str":
                return ModuleImport(tokens[index + 1][1], binds=index > start, type_only=type_only)
        elif kind != "punct" or value not in _CLAUSE_PUNCT:
            return None
    return None


def exports_default(source: str) -> bool:
    """Whether *source* has an ``export default`` or an ``export { x as default }``."""
    tokens = _tokens(source)
    for index, token in enumerate(tokens):
        if token != ("word", "export") or index + 1 >= len(tokens):
            continue
        if tokens[index + 1] == ("word", "default"):
            return True
        if tokens[index + 1] == ("punct", "{"):
            for position in range(index + 2, len(tokens) - 1):
                if tokens[position] == ("punct", "}"):
                    break
                if tokens[position] == ("word", "as") and tokens[position + 1] == ("word", "default"):
                    return True
    return False
