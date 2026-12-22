"""C preprocessor for device tree sources, in pure Python.

``socc check --preprocess`` runs the system's ``clang``, ``gcc`` or ``cpp``.
Where there is none (Windows, a browser), this module does the same job for
what ``.dts`` files use: ``#include``, ``#define`` (object-like, function-like
and variadic, with ``#`` and ``##``), ``#undef``, ``#if`` and its relatives,
``#error``, and dtc's own ``/include/``.

It behaves like ``cpp -undef -D__DTS__ -x assembler-with-cpp``: a line that
starts with ``#`` and is no directive, such as ``#address-cells = <1>;``, is
text.  Unlike ``cpp -P`` it remembers which file and line each line came from.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, FrozenSet, List, NamedTuple, Optional, Tuple

# include(name, including file, "<" or '"') -> (path, text), or None if not found
IncludeFunc = Callable[[str, str, str], Optional[Tuple[str, str]]]

MAX_DEPTH = 64
# A board has some 0.3 MB; the limits stop macros that grow without end.
MAX_OUTPUT = 32 * 1024 * 1024  # characters
MAX_TOKENS = 5 * 1000 * 1000   # tokens looked at in macro expansion


class PreprocessError(ValueError):
    """The source cannot be preprocessed; the message starts with file:line."""


class Macro(NamedTuple):
    params: Optional[Tuple[str, ...]]  # None for an object-like macro
    body: Tuple[str, ...]              # tokens
    variadic: bool


class Result(NamedTuple):
    text: str
    origin: List[Tuple[str, int]]  # for each line of text, its file and line


_TOKEN = re.compile(
    r'"(?:[^"\\\n]|\\.)*"'                 # string
    r"|\.?[0-9](?:[eEpP][+-]|[\w.])*"      # number, by the C definition
    r"|[A-Za-z_]\w*"
    r"|\#\#|\s+|.",
    re.S,
)
_IDENT = re.compile(r"[A-Za-z_]\w*")
_COMMENT = re.compile(r'"(?:[^"\\\n]|\\.)*"|/\*.*?\*/|//[^\n]*', re.S)
_DIRECTIVE = re.compile(
    r"\s*#\s*(include|define|undef|ifdef|ifndef|if|elif|else|endif|error|warning|pragma|line)"
    r"(?![\w-])\s*(.*)", re.S)
_DTC_INCLUDE = re.compile(r'\s*/include/\s*"([^"\n]+)"\s*$')
_DEFINE = re.compile(r"([A-Za-z_]\w*)(\(([^)]*)\))?(.*)", re.S)


def _strip_comments(text: str) -> str:
    """Remove comments and join continued lines, keeping the line count."""
    def replace(m: "re.Match[str]") -> str:
        s = m.group(0)
        if s[0] == '"':
            return s
        return " " + "\n" * s.count("\n")
    return _COMMENT.sub(replace, text)


def _is_ident(tok: str) -> bool:
    return tok[0].isalpha() or tok[0] == "_"


class _Unclosed(Exception):
    """A macro call whose closing parenthesis is on a later line."""


class Preprocessor:
    def __init__(self, include: IncludeFunc, defines: Optional[Dict[str, str]] = None,
                 missing: Optional[Dict[str, Tuple[str, int]]] = None):
        """*missing*: skip files that are not found, and put them in this dict with
        the place of their first ``#include``."""
        self._include = include
        self._missing = missing
        self._macros: Dict[str, Macro] = {}
        self._lines: List[str] = []
        self._origin: List[Tuple[str, int]] = []
        self._size = 0
        self._budget = MAX_TOKENS
        self._once: set = set()
        for name, value in (defines or {"__DTS__": "1"}).items():
            self._macros[name] = Macro(None, tuple(_TOKEN.findall(value)), False)

    def run(self, path: str, text: str) -> Result:
        self._file(path, text, 0)
        return Result("\n".join(self._lines) + "\n", self._origin)

    # ── files and directives ─────────────────────────────────────────────

    def _file(self, path: str, text: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise PreprocessError(f"{path}:1: files include each other more than {MAX_DEPTH} deep")
        text = text.replace("\r\n", "\n")
        lines = _strip_comments(text).split("\n")
        # one entry per open #if: [this branch is taken, a branch was taken, parent active]
        stack: List[List[bool]] = []
        i = 0
        while i < len(lines):
            line, number = lines[i], i + 1
            i += 1
            while line.endswith("\\") and i < len(lines):
                line = line[:-1] + lines[i]
                i += 1
            active = not stack or stack[-1][0]
            where = f"{path}:{number}"
            m = _DIRECTIVE.match(line) if "#" in line else None
            if m:
                self._directive(m.group(1), m.group(2).strip(), stack, active, path, where, depth)
                continue
            if not active:
                continue
            m = _DTC_INCLUDE.match(line) if "/include/" in line else None
            if m:
                self._open(m.group(1), '"', path, where, depth)
                continue
            while True:
                try:
                    out = self._text(line, where)
                    break
                except _Unclosed:
                    if i >= len(lines) or _DIRECTIVE.match(lines[i]):
                        raise PreprocessError(f"{where}: unterminated macro call") from None
                    line += "\n" + lines[i]
                    i += 1
            if out.strip():
                self._emit(out, path, number)
        if stack:
            raise PreprocessError(f"{path}:{len(lines)}: #endif is missing")

    def _emit(self, out: str, path: str, number: int) -> None:
        out = out.replace("\n", " ")
        self._size += len(out) + 1
        if self._size > MAX_OUTPUT:
            raise PreprocessError(f"{path}:{number}: the preprocessed source is too large")
        self._lines.append(out)
        self._origin.append((path, number))

    def _directive(self, name: str, rest: str, stack: List[List[bool]], active: bool,
                   path: str, where: str, depth: int) -> None:
        if name in ("if", "ifdef", "ifndef"):
            taken = False
            if active:
                if name == "if":
                    taken = self._condition(rest, where)
                else:
                    word = _IDENT.match(rest)
                    if not word:
                        raise PreprocessError(f"{where}: #{name} without a macro name")
                    taken = (word.group(0) in self._macros) == (name == "ifdef")
            stack.append([taken, taken, active])
        elif name in ("elif", "else", "endif"):
            if not stack:
                raise PreprocessError(f"{where}: #{name} without #if")
            top = stack[-1]
            if name == "endif":
                stack.pop()
            else:
                taken = top[2] and not top[1] and (name == "else" or self._condition(rest, where))
                top[0], top[1] = taken, top[1] or taken
        elif not active or name in ("warning", "line"):
            return
        elif name == "pragma":
            if rest == "once":
                self._once.add(path)
        elif name == "error":
            raise PreprocessError(f"{where}: #error {rest}")
        elif name == "undef":
            self._macros.pop(rest, None)
        elif name == "define":
            self._define(rest, where)
        else:  # include
            if rest[:1] not in ('"', "<"):
                rest = "".join(self._expand(_TOKEN.findall(rest), frozenset(), where)).strip()
            m = re.match(r'"([^"]+)"|<([^>]+)>', rest)
            if not m:
                raise PreprocessError(f'{where}: #include expects "FILE" or <FILE>')
            self._open(m.group(1) or m.group(2), rest[0], path, where, depth)

    def _open(self, name: str, kind: str, path: str, where: str, depth: int) -> None:
        found = self._include(name, path, kind)
        if found is None:
            if self._missing is None:
                raise PreprocessError(f"{where}: {name}: no such file")
            file, _, line = where.rpartition(":")
            self._missing.setdefault(name, (file, int(line)))
            return
        if found[0] not in self._once:
            self._file(found[0], found[1], depth + 1)

    def _define(self, rest: str, where: str) -> None:
        m = _DEFINE.match(rest)
        if not m:
            raise PreprocessError(f"{where}: #define without a macro name")
        params: Optional[Tuple[str, ...]] = None
        variadic = False
        if m.group(2) is not None:
            names = [p.strip() for p in m.group(3).split(",")] if m.group(3).strip() else []
            if names and names[-1].endswith("..."):
                variadic = True
                names[-1] = names[-1][:-3].strip() or "__VA_ARGS__"
            params = tuple(names)
        self._macros[m.group(1)] = Macro(params, tuple(_TOKEN.findall(m.group(4).strip())), variadic)

    # ── macro expansion ──────────────────────────────────────────────────

    def _text(self, line: str, where: str) -> str:
        macros = self._macros
        for word in _IDENT.findall(line):
            if word in macros:
                return "".join(self._expand(_TOKEN.findall(line), frozenset(), where, True))
        return line

    def _expand(self, tokens: List[str], hidden: FrozenSet[str], where: str,
                more: bool = False) -> List[str]:
        """Expand *tokens*.  *more*: a call may go on in the next line."""
        self._budget -= len(tokens)
        if self._budget < 0:
            raise PreprocessError(f"{where}: macros expand to too much text")
        out: List[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            macro = self._macros.get(tok)
            if macro is None or tok in hidden:
                out.append(tok)
                continue
            if macro.params is None:
                body = self._paste(list(macro.body), {}, {})
            else:
                call = self._arguments(tokens, i, more)
                if call is None:
                    out.append(tok)
                    continue
                args, i = call
                body = self._substitute(tok, macro, args, hidden, where)
            replaced = self._expand(body, hidden | {tok}, where)
            # a macro whose text ends in the name of a function-like one takes
            # its arguments from the text that follows: rescan both together
            last = next((t for t in reversed(replaced) if not t.isspace()), "")
            following = self._macros.get(last)
            if (following is not None and following.params is not None and last not in hidden
                    and last != tok and self._arguments(tokens, i, more) is not None):
                tail = len(replaced) - 1 - replaced[::-1].index(last)
                out.extend(replaced[:tail])
                tokens = replaced[tail:] + tokens[i:]
                i = 0
                continue
            out.extend(replaced)
        return out

    @staticmethod
    def _arguments(tokens: List[str], i: int, more: bool) -> Optional[Tuple[List[List[str]], int]]:
        while i < len(tokens) and tokens[i].isspace():
            i += 1
        if i >= len(tokens) or tokens[i] != "(":
            return None
        i += 1
        depth, args = 0, [[]]  # type: int, List[List[str]]
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if tok == ")" and depth == 0:
                return args, i
            if tok == "," and depth == 0:
                args.append([])
                continue
            depth += (tok == "(") - (tok == ")")
            args[-1].append(tok)
        if more:
            raise _Unclosed
        return None

    def _substitute(self, name: str, macro: Macro, args: List[List[str]],
                    hidden: FrozenSet[str], where: str) -> List[str]:
        params = macro.params or ()
        if not params and len(args) == 1 and not "".join(args[0]).strip():
            args = []
        if macro.variadic and len(args) >= len(params):
            head = args[:len(params) - 1]
            tail: List[str] = []
            for k, arg in enumerate(args[len(params) - 1:]):
                tail.extend(([","] if k else []) + arg)
            args = head + [tail]
        elif macro.variadic and len(args) == len(params) - 1:
            args = args + [[]]
        if len(args) != len(params):
            raise PreprocessError(
                f"{where}: macro {name} takes {len(params)} arguments, {len(args)} given")
        raw = {p: _trim(a) for p, a in zip(params, args)}
        full = {p: self._expand(a, hidden, where) for p, a in raw.items()}
        return self._paste(list(macro.body), raw, full)

    @staticmethod
    def _paste(body: List[str], raw: Dict[str, List[str]], full: Dict[str, List[str]]) -> List[str]:
        """Put the arguments in *body* and apply ``#`` and ``##``."""
        if "##" not in body and not raw:
            return body
        out: List[str] = []
        i = 0
        while i < len(body):
            tok = body[i]
            nxt = i + 1
            while nxt < len(body) and body[nxt].isspace():
                nxt += 1
            if tok == "#" and nxt < len(body) and body[nxt] in raw:
                text = "".join(raw[body[nxt]]).replace("\\", "\\\\").replace('"', '\\"')
                out.append(f'"{text}"')
                i = nxt + 1
                continue
            if tok == "##":
                while out and out[-1].isspace():
                    out.pop()
                right = raw.get(body[nxt], [body[nxt]]) if nxt < len(body) else []
                if right:
                    left = out.pop() if out else ""
                    out.extend(_TOKEN.findall(left + right[0]))
                    out.extend(right[1:])
                i = nxt + 1
                continue
            if tok in raw:
                pasted = nxt < len(body) and body[nxt] == "##"
                out.extend(raw[tok] if pasted else full[tok])
            else:
                out.append(tok)
            i += 1
        return out

    # ── #if ──────────────────────────────────────────────────────────────

    def _condition(self, text: str, where: str) -> bool:
        text = re.sub(r"\bdefined\s*(?:\(\s*(\w+)\s*\)|(\w+))",
                      lambda m: "1" if (m.group(1) or m.group(2)) in self._macros else "0", text)
        tokens = [t for t in self._expand(_TOKEN.findall(text), frozenset(), where) if not t.isspace()]
        try:
            return _Expression(tokens).value() != 0
        except (ValueError, IndexError, ZeroDivisionError, RecursionError):
            raise PreprocessError(f"{where}: cannot evaluate #if {text}") from None


def _trim(tokens: List[str]) -> List[str]:
    start, end = 0, len(tokens)
    while start < end and tokens[start].isspace():
        start += 1
    while end > start and tokens[end - 1].isspace():
        end -= 1
    return tokens[start:end]


class _Expression:
    """Integer expression of an ``#if``."""

    _LEVELS = (("||",), ("&&",), ("|",), ("^",), ("&",), ("==", "!="),
               ("<", ">", "<=", ">="), ("<<", ">>"), ("+", "-"), ("*", "/", "%"))
    _TWO = {"||", "&&", "==", "!=", "<=", ">=", "<<", ">>"}

    def __init__(self, tokens: List[str]):
        self._t: List[str] = []
        for tok in tokens:
            if self._t and self._t[-1] + tok in self._TWO:
                self._t[-1] += tok
            else:
                self._t.append(tok)
        self._i = 0

    def value(self) -> int:
        result = self._ternary()
        if self._i != len(self._t):
            raise ValueError
        return result

    def _next(self, tok: str) -> bool:
        if self._i < len(self._t) and self._t[self._i] == tok:
            self._i += 1
            return True
        return False

    def _ternary(self) -> int:
        cond = self._binary(0)
        if not self._next("?"):
            return cond
        yes = self._ternary()
        if not self._next(":"):
            raise ValueError
        no = self._ternary()
        return yes if cond else no

    def _binary(self, level: int) -> int:
        if level == len(self._LEVELS):
            return self._unary()
        left = self._binary(level + 1)
        while self._i < len(self._t) and self._t[self._i] in self._LEVELS[level]:
            op = self._t[self._i]
            self._i += 1
            left = self._apply(op, left, self._binary(level + 1))
        return left

    @staticmethod
    def _apply(op: str, a: int, b: int) -> int:
        if op in ("<<", ">>"):
            if not 0 <= b < 64:
                raise ValueError
            return a << b if op == "<<" else a >> b
        if op in ("/", "%"):
            quotient = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
            return quotient if op == "/" else a - quotient * b
        return int({
            "||": lambda: a != 0 or b != 0, "&&": lambda: a != 0 and b != 0,
            "|": lambda: a | b, "^": lambda: a ^ b, "&": lambda: a & b,
            "==": lambda: a == b, "!=": lambda: a != b, "<": lambda: a < b, ">": lambda: a > b,
            "<=": lambda: a <= b, ">=": lambda: a >= b,
            "+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b,
        }[op]())

    def _unary(self) -> int:
        tok = self._t[self._i]
        self._i += 1
        if tok == "(":
            result = self._ternary()
            if not self._next(")"):
                raise ValueError
            return result
        if tok in ("!", "-", "+", "~"):
            operand = self._unary()
            return {"!": int(operand == 0), "-": -operand, "+": operand, "~": ~operand}[tok]
        if _is_ident(tok):
            return 0
        digits = tok.rstrip("uUlL")
        if len(digits) > 1 and digits[0] == "0" and digits.isdigit():
            return int(digits, 8)
        return int(digits, 0)
