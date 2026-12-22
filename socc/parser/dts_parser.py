"""Device Tree Source (DTS) file parser.

dtc is the reference: what it accepts must give the same tree here, and what it
rejects as a syntax error is an error here.  tests/test_parser_dtc.py compares
the two.  Four things differ on purpose:

* A file without ``/dts-v1/`` is a fragment (a .dtsi, a snippet).  References
  that it leaves open are kept instead of rejected.
* A macro that the preprocessor did not expand is kept in ``<...>`` as text,
  ``"FOO"`` or ``"( FOO + 1 )"``, so that it does not hide other errors.
* A property or node that is defined and deleted in the same body is gone; dtc
  keeps the property and rejects the node.
* References to missing labels in property values are kept as ``"&label"``, so
  that a rule can say which device is affected.

With ``missing``, a dict, ``parse_dts`` reads a board whose tree lacks something,
e.g. one written for a patched kernel: see :meth:`DTSParser._lacks`.
"""

import operator
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union


class DTSSyntaxError(SyntaxError):
    """The input is not valid DTS."""


class Cells(list):
    """An integer array whose elements are not 32 bits wide.

    Used for ``[00 11]``, ``/bits/ 8 <...>`` and ``/incbin/``; a plain list
    holds 32-bit cells.
    """

    def __init__(self, values: Sequence[Any] = (), bits: int = 32):
        super().__init__(values)
        self.bits = bits


class TokenType(Enum):
    """Token type enumeration."""
    KEYWORD = "KEYWORD"  # /dts-v1/, /delete-node/, /bits/
    NODE_START = "NODE_START"  # {
    NODE_END = "NODE_END"  # }
    EQUALS = "EQUALS"  # =
    SEMICOLON = "SEMICOLON"  # ;
    COMMA = "COMMA"  # ,
    LPAREN = "LPAREN"  # (
    RPAREN = "RPAREN"  # )
    LANGLE = "LANGLE"  # <
    RANGLE = "RANGLE"  # >
    STRING = "STRING"  # "string"
    NUMBER = "NUMBER"  # 0x123, 123, 'c'
    PHANDLE = "PHANDLE"  # &ref_name, &{/path}
    LABEL = "LABEL"  # label:
    NODE_NAME = "NODE_NAME"  # node_name or node@addr, or a stray word in a value
    SLASH = "SLASH"  # /
    BYTESTRING = "BYTESTRING"  # [00 11 ff], value is the hex digits
    INCBIN = "INCBIN"  # /incbin/, value is the directory of the file it is in
    OPERATOR = "OPERATOR"  # + - * % | ^ ~ ! ? : & && || << >> <= >= == !=
    EOF = "EOF"


@dataclass
class Token:
    """A single lexer token."""
    __slots__ = ("type", "value", "line", "column")  # there are some 40,000 in a board
    type: TokenType
    value: str
    line: int
    column: int


_SINGLE = {
    "{": TokenType.NODE_START, "}": TokenType.NODE_END, "=": TokenType.EQUALS,
    ";": TokenType.SEMICOLON, ",": TokenType.COMMA, "(": TokenType.LPAREN,
    ")": TokenType.RPAREN, "<": TokenType.LANGLE, ">": TokenType.RANGLE,
    "/": TokenType.SLASH,
}

# Tokens that dtc-lexer.l accepts everywhere.
_COMMON = r"""
    (?P<SKIP>(?:[ \t\r\n\f\v]+|/\*[\s\S]*?\*/|//[^\n]*)+)
  | (?P<LINE>^\#(?:line)?[ \t]+[0-9]+[ \t]+"(?:[^\\"]|\\.)*"(?:[ \t]+[0-9]+)*)
  | (?P<STRING>"[^"\\]*(?:\\.[^"\\]*)*")
  | (?P<INCLUDE>/include/[ \t\r\n\f\v]*"[^"\\]*(?:\\.[^"\\]*)*")
  | (?P<KEYWORD>/(?:dts-v1|plugin|memreserve|bits|delete-property|delete-node|omit-if-no-ref|incbin)/)
  | (?P<PHANDLE>&(?:[A-Za-z_]\w*|\{[\w,.+*\#?@/-]*\}))
  | (?P<LABEL>[A-Za-z_]\w*:)
"""
_FLAGS = re.VERBOSE | re.MULTILINE | re.ASCII
# After `{`, `;` and some keywords a name follows, which may look like a number
# (`4g-lte-pwren`); everywhere else digits are a number.
_NAME_RE = re.compile(_COMMON + r"""
  | \\?(?P<NAME>[\w,.+*\#?@-]+)
  | (?P<CHAR>'(?:[^'\\]|\\.)*')
  | (?P<SINGLE>[{}=;,()<>/])
  | (?P<BYTES>\[)
""", _FLAGS)
_VALUE_RE = re.compile(_COMMON + r"""
  | (?P<NUMBER>(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:ULL|LL|UL|U|L)?(?!\w))
  | (?P<OPERATOR><<|>>|<=|>=|==|!=|&&|\|\||[-+*%|^~!?:&])
  | (?P<SINGLE>[{}=;,()<>/])
  | (?P<NAME>[A-Za-z_]\w*)
  | (?P<CHAR>'(?:[^'\\]|\\.)*')
  | (?P<BYTES>\[)
""", _FLAGS)
_BYTES_RE = re.compile(r"""
    [ \t\r\n\f\v]+ | /\*[\s\S]*?\*/ | //[^\n]* | [A-Za-z_]\w*:
  | (?P<BYTE>[0-9a-fA-F]{2})
""", _FLAGS)

_NAME_FOLLOWS = ("/delete-property/", "/delete-node/", "/omit-if-no-ref/")
_ESCAPE_RE = re.compile(rb"\\(?:x([0-9a-fA-F]{0,2})|([0-7]{1,3})|([\s\S]))")
_ESCAPES = {b"a": b"\a", b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r",
            b"t": b"\t", b"v": b"\v"}
_MAX_INCLUDE_DEPTH = 100


def decode_source(raw: bytes) -> str:
    """Decode a DTS file; dtc itself does not care about the encoding."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _unescape(text: str, line: int) -> str:
    """Resolve the escape sequences of a string or character literal."""
    if "\\" not in text:
        return text

    def resolve(match: "re.Match") -> bytes:
        hexa, octal, char = match.groups()
        if hexa is not None:
            if not hexa:
                raise DTSSyntaxError(f"\\x without hexadecimal digits at line {line}")
            return bytes([int(hexa, 16)])
        if octal is not None:
            return bytes([int(octal, 8) & 0xFF])
        return _ESCAPES.get(char, char)

    raw = _ESCAPE_RE.sub(resolve, text.encode("utf-8", "replace"))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _parse_int(text: str) -> int:
    """Convert a C integer literal; a leading 0 means octal."""
    digits = text.rstrip("UL")
    base = 16 if digits[:2] in ("0x", "0X") else 8 if digits[0] == "0" else 10
    return int(digits, base)


def _find_file(name: str, directory: Optional[str], include_dirs: Sequence[str]) -> Path:
    """Locate a file named by /include/ or /incbin/ the way dtc does."""
    dirs = ([directory] if directory is not None else []) + list(include_dirs)
    for candidate in (Path(d) / name for d in dirs):
        if candidate.is_file():
            return candidate
    raise DTSSyntaxError(f"cannot find {name!r} (searched: {', '.join(map(str, dirs)) or 'nowhere'})")


class DTSTokenizer:
    """DTS file tokenizer.

    *path* is the file that *content* comes from; ``/include/`` and
    ``/incbin/`` look next to it, then in *include_dirs*.
    """

    def __init__(self, content: str, path: Optional[str] = None,
                 include_dirs: Sequence[str] = ()):
        self.content = content
        self.path = path
        self.include_dirs = [str(d) for d in include_dirs]
        self.tokens: List[Token] = []
        self._regex = _VALUE_RE

    def tokenize(self) -> List[Token]:
        """Tokenize DTS content into a list of tokens."""
        line = self._scan(self.content, self.path, None, 0)
        self.tokens.append(Token(TokenType.EOF, "", line, 1))
        return self.tokens

    def _scan(self, text: str, path: Optional[str], outer_line: Optional[int], depth: int) -> int:
        """Append the tokens of *text*; return its last line number.

        Tokens of an included file carry the line of the ``/include/`` in the
        main file, because line numbers are reported against that one.
        """
        add = self.tokens.append
        regex = self._regex
        directory = str(Path(path).parent) if path is not None else None
        pos, line, line_start, size = 0, 1, 0, len(text)

        def fail(message: str) -> DTSSyntaxError:
            where = f" of included file {path}" if outer_line is not None else ""
            return DTSSyntaxError(f"{message} at line {line}, column {pos - line_start + 1}{where}")

        while pos < size:
            match = regex.match(text, pos)
            if match is None:
                raise fail(self._describe(text, pos))
            kind = match.lastgroup
            end = match.end()
            if kind == "SKIP":
                if end - pos > 1 or text[pos] == "\n":  # mostly one space
                    newlines = text.count("\n", pos, end)
                    if newlines:
                        line += newlines
                        line_start = text.rfind("\n", pos, end) + 1
                pos = end
                continue

            at = outer_line or line
            column = pos - line_start + 1
            if kind == "SINGLE":
                char = text[pos]
                add(Token(_SINGLE[char], char, at, column))
                if char == "{" or char == ";":
                    regex = _NAME_RE
            elif kind == "NUMBER":
                add(Token(TokenType.NUMBER, match.group(), at, column))
            elif kind == "NAME":
                add(Token(TokenType.NODE_NAME, match.group("NAME"), at, column))
                regex = _VALUE_RE
            elif kind == "PHANDLE":
                add(Token(TokenType.PHANDLE, match.group(), at, column))
            elif kind == "LABEL":
                add(Token(TokenType.LABEL, text[pos:end - 1], at, column))
            elif kind == "OPERATOR":
                add(Token(TokenType.OPERATOR, match.group(), at, column))
            elif kind == "STRING":
                add(Token(TokenType.STRING, _unescape(text[pos + 1:end - 1], line), at, column))
                line, line_start = self._newlines(text, pos, end, line, line_start)
            elif kind == "KEYWORD":
                word = match.group()
                if word == "/incbin/":
                    add(Token(TokenType.INCBIN, directory or "", at, column))
                else:
                    add(Token(TokenType.KEYWORD, word, at, column))
                    if word in _NAME_FOLLOWS:
                        regex = _NAME_RE
                    elif word != "/plugin/":
                        regex = _VALUE_RE
            elif kind == "BYTES":
                pos += 1
                digits = []
                while text[pos:pos + 1] != "]":
                    match = _BYTES_RE.match(text, pos)
                    if match is None:
                        raise fail("Unclosed byte string" if pos >= size
                                   else f"Invalid byte string: {text[pos:pos + 10]!r}")
                    if match.lastgroup == "BYTE":
                        digits.append(match.group())
                    line, line_start = self._newlines(text, pos, match.end(), line, line_start)
                    pos = match.end()
                add(Token(TokenType.BYTESTRING, "".join(digits), at, column))
                regex = _VALUE_RE
                end = pos + 1
            elif kind == "CHAR":
                char = _unescape(match.group()[1:-1], line).encode("utf-8")
                if len(char) != 1:
                    raise fail(f"Character literal {match.group()} is not one character")
                add(Token(TokenType.NUMBER, str(char[0]), at, column))
            elif kind == "INCLUDE":
                name = match.group().split('"', 1)[1][:-1]
                if depth == _MAX_INCLUDE_DEPTH:
                    raise fail("Includes nested too deeply")
                try:
                    included = _find_file(name, directory, self.include_dirs)
                    content = decode_source(included.read_bytes())
                except (DTSSyntaxError, OSError) as exc:
                    raise fail(f"/include/: {exc}") from None
                self._regex = regex
                self._scan(content, str(included), at, depth + 1)
                regex = self._regex
                line, line_start = self._newlines(text, pos, end, line, line_start)
            # else: LINE, a marker left by cpp
            pos = end

        self._regex = regex
        return line

    @staticmethod
    def _newlines(text: str, pos: int, end: int, line: int, line_start: int) -> Tuple[int, int]:
        """Account for the newlines in ``text[pos:end]``."""
        newlines = text.count("\n", pos, end)
        if newlines:
            return line + newlines, text.rfind("\n", pos, end) + 1
        return line, line_start

    @staticmethod
    def _describe(text: str, pos: int) -> str:
        """Say why no token starts at *pos*."""
        if text.startswith("/*", pos):
            return "Unclosed comment"
        if text[pos] == '"':
            return "Unclosed string literal"
        if text[pos] in "0123456789":
            number = re.compile(r"\w+", re.ASCII).match(text, pos)
            return f"Invalid number {number.group()!r}"  # type: ignore[union-attr]
        return f"Unexpected character {text[pos]!r}"


def _divide(a: int, b: int) -> int:
    if b == 0:
        raise DTSSyntaxError("Division by zero")
    return a // b


def _modulo(a: int, b: int) -> int:
    if b == 0:
        raise DTSSyntaxError("Division by zero")
    return a % b


# operator -> (precedence, function on unsigned 64-bit integers)
_BINARY = {
    "||": (1, lambda a, b: bool(a) or bool(b)),
    "&&": (2, lambda a, b: bool(a) and bool(b)),
    "|": (3, operator.or_),
    "^": (4, operator.xor),
    "&": (5, operator.and_),
    "==": (6, operator.eq), "!=": (6, operator.ne),
    "<": (7, operator.lt), ">": (7, operator.gt),
    "<=": (7, operator.le), ">=": (7, operator.ge),
    "<<": (8, lambda a, b: a << b if b < 64 else 0),
    ">>": (8, lambda a, b: a >> b if b < 64 else 0),
    "+": (9, operator.add), "-": (9, operator.sub),
    "*": (10, operator.mul), "/": (10, _divide), "%": (10, _modulo),
}
_U64 = (1 << 64) - 1
_MAX_PARENTHESES = 100
# Linux gives up on deeper trees (FDT_MAX_DEPTH in drivers/of/fdt.c).
_MAX_NODE_DEPTH = 64
# Up to this number of children a loop is faster than a table of their names
_MANY_CHILDREN = 32


class DTSParser:
    """DTS parser: converts token list into a nested dict tree."""

    def __init__(self, tokens: List[Token], include_dirs: Sequence[str] = (),
                 keep_unreferenced: bool = False,
                 missing: Optional[Dict[str, int]] = None):
        self.tokens = tokens
        self.pos = 0
        self._missing = missing
        self._macros: Dict[str, int] = {}  # words left in <...> -> line
        self._refs: Set[str] = set()  # references in property values; "&status" may be text
        self._detached: Dict[str, Dict[str, Any]] = {}  # missing label -> its blocks
        self.include_dirs = include_dirs
        self._root: Dict[str, Any] = {}
        self._labels: Dict[str, Dict[str, Any]] = {}  # label -> live node
        self._complete = False  # /dts-v1/ without /plugin/: nothing may stay open
        self._suspects: List[Tuple[Dict[str, Any], str]] = []  # see _check_duplicates
        self._merged: Set[int] = set()  # id of nodes that revive a deleted one
        self._relabelled: Set[str] = set()  # labels seen on a second node
        self._omittable = False
        self._keep_unreferenced = keep_unreferenced
        # id(node) -> (the node, its children by name), for nodes with many children
        self._names: Dict[int, Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]] = {}

    def _current(self) -> Token:
        """Return the current token."""
        return self.tokens[self.pos]

    def _advance(self) -> Token:
        """Consume and return the current token."""
        token = self.tokens[self.pos]
        if token.type is not TokenType.EOF:
            self.pos += 1
        return token

    def _expect(self, token_type: TokenType, what: str) -> Token:
        """Consume the current token, raising DTSSyntaxError if its type doesn't match."""
        token = self.tokens[self.pos]
        if token.type is not token_type:
            raise self._unexpected(what)
        return self._advance()

    def _unexpected(self, what: str) -> DTSSyntaxError:
        """Error for the current token where *what* should be."""
        token = self._current()
        if token.type is TokenType.EOF:
            return DTSSyntaxError(f"Expected {what}, got the end of the file (line {token.line})")
        hint = ""
        if token.type is TokenType.NODE_NAME and re.fullmatch(r"[A-Za-z_]\w*", token.value):
            hint = ("; if it is a macro, run with --preprocess and --include"
                    " <linux>/include, if it is text, quote it")
        found = f'"{token.value}"' if token.type is TokenType.STRING else (token.value or "[]")
        return DTSSyntaxError(
            f"Expected {what}, got {found!r} at line {token.line}, column {token.column}{hint}")

    # ── file level ───────────────────────────────────────────────────────

    def parse(self) -> Dict[str, Any]:
        """Parse the entire DTS file into a nested dict."""
        root: Dict[str, Any] = {"type": "root", "children": [], "properties": {}}
        self._root = root
        version = False

        # Top-level blocks are merged in source order, as dtc does: every
        # `/ { }` block folds into one root node and every `&label { }` block
        # into its target, so deletes and re-definitions apply in sequence.
        while self._current().type is not TokenType.EOF:
            labels = self._parse_labels()
            tok = self._current()
            if labels and tok.type is not TokenType.PHANDLE and tok.value != "/memreserve/":
                raise self._unexpected("a reference such as &label after the label")
            if tok.type is TokenType.KEYWORD:
                if root["children"] and tok.value in ("/dts-v1/", "/plugin/", "/memreserve/"):
                    raise DTSSyntaxError(f"{tok.value} at line {tok.line} must precede the nodes")
                self._advance()
                if tok.value in ("/dts-v1/", "/plugin/"):
                    version = version or tok.value == "/dts-v1/"
                    if tok.value == "/plugin/":
                        root["plugin"] = True
                    self._complete = version and "plugin" not in root
                elif tok.value == "/memreserve/":
                    self._parse_integer()
                    self._parse_integer()
                elif tok.value == "/delete-node/":
                    ref = self._parse_reference()
                    if not self._delete_reference(ref) and not self._lacks(ref, tok.line):
                        if version:
                            raise DTSSyntaxError(f"Label or path {ref} not found (line {tok.line})")
                        root.setdefault("deleted_nodes", []).append(ref)
                elif tok.value == "/omit-if-no-ref/":
                    ref = self._parse_reference()
                    target = self._find_ref(ref)
                    if target is not None:
                        target["omit_if_no_ref"] = self._omittable = True
                    elif version and not self._lacks(ref, tok.line):
                        raise DTSSyntaxError(f"Label or path {ref} not found (line {tok.line})")
                else:
                    self.pos -= 1
                    raise self._unexpected("a node")
                self._expect(TokenType.SEMICOLON, "';'")
            elif tok.type is TokenType.SLASH:
                self._advance()
                node = self._new_node("/", labels, tok.line)
                self._parse_body(node, 1)
                self._add_child(root, node)
            elif tok.type is TokenType.PHANDLE:
                # `&label { ... };` override (standard in board DTS files and
                # overlay sources)
                self._advance()
                node = self._new_node(tok.value[1:], labels, tok.line)
                node["override"] = True
                self._parse_body(node, 1)
                # An overlay applies `&{/path}` to the base tree, never to itself.
                in_base = "plugin" in root and tok.value.startswith("&{")
                target = None if in_base else self._find_ref(tok.value)
                if target is not None:
                    self._merge_node(target, node)
                elif self._complete and self._lacks(tok.value, tok.line):
                    self._detach(node)
                elif self._complete:
                    raise DTSSyntaxError(f"Label or path {tok.value} not found (line {tok.line})")
                else:
                    root["children"].append(node)
                    self._index_labels(node)
            else:
                raise self._unexpected("a node such as '/ { ... };' or '&label { ... };'")

        if not root["children"]:
            raise DTSSyntaxError("No device tree in the input")
        self._finish_detached()
        if not root.get("plugin"):
            self._merge_pending_overrides()
        self._check_duplicates()
        if self._omittable and not self._keep_unreferenced and (self._complete or root.get("plugin")):
            self._omit_unreferenced()
        if self._missing is not None or self._complete:
            root["dangling"] = self._dangling()
            root["macros"] = self._macros
        return root

    def _dangling(self) -> Dict[str, int]:
        """References in property values that lead nowhere -> line of the node."""
        found: Dict[str, int] = {}
        for node in _walk(self._root):
            for value in node["properties"].values():
                for item in value if isinstance(value, list) else (value,):
                    for ref in item if isinstance(item, list) else (item,):
                        if (isinstance(ref, str) and ref in self._refs
                                and self._find_ref(ref) is None):
                            found.setdefault(ref, node["line"])
        return found

    def _lacks(self, ref: str, line: int) -> bool:
        """Note that the tree has no node *ref*; False if that is an error.

        A board for a patched kernel extends labels and uses macros that this
        tree does not have.  dtc refuses it, and so does this parser unless the caller
        gave a dict for what is missing: reference -> line of its first use.
        """
        if self._missing is None:
            return False
        self._missing.setdefault(ref, line)
        return True

    def _detach(self, node: Dict[str, Any]) -> None:
        """Keep a block whose target is missing, as a root node of its own.

        Its children may be complete, such as a PMIC on a missing I2C bus, and
        the rest of the board refers to them.  Whether the device is enabled is
        known only if a block says so.
        """
        known = self._detached.get(node["name"])
        if known is not None:
            self._merge_node(known, node)
            return
        self._detached[node["name"]] = node
        self._root["children"].append(node)
        self._index_labels(node)

    def _finish_detached(self) -> None:
        for node in self._detached.values():
            node["properties"].setdefault("status", "disabled")

    def _parse_labels(self) -> List[str]:
        labels: List[str] = []
        while self._current().type is TokenType.LABEL:
            labels.append(self._advance().value)
        return labels

    def _parse_reference(self) -> str:
        return self._expect(TokenType.PHANDLE, "a reference such as &label").value

    # ── tree building ────────────────────────────────────────────────────

    @staticmethod
    def _new_node(name: str, labels: List[str], line: int) -> Dict[str, Any]:
        """Create an empty node; ``label`` is the first of ``labels``."""
        return {"type": "node", "name": name,
                "label": labels[0] if labels else None, "labels": labels,
                "properties": {}, "children": [], "line": line}

    def _add_child(self, parent: Dict[str, Any], child: Dict[str, Any],
                   in_tree: bool = True) -> None:
        """Add *child*, folding it into an existing sibling of the same name.

        *in_tree* is False while *parent* is still being parsed: its labels
        cannot be referenced yet.
        """
        existing = self._child(parent, child["name"])
        if existing is not None:
            self._merge_node(existing, child, in_tree)
        else:
            self._revive(parent.get("deleted", {}).get(child["name"]), child)
            parent["children"].append(child)
            if id(parent) in self._names:
                self._names[id(parent)][1][child["name"]] = child
            if in_tree:
                self._index_labels(child)

    def _revive(self, deleted: Optional[Dict[str, Any]], node: Dict[str, Any]) -> None:
        """Note which nodes dtc merges into deleted ones, see _check_duplicates().

        dtc only marks a deleted node, so gpio-keys in rk3399-nanopi4-common.dtsi of
        FriendlyElec's kernel, deleted and defined anew, may set debounce-interval
        twice in a child that the deleted node had as well.
        """
        if deleted is None:
            return
        self._merged.add(id(node))
        before = self._ever_below(deleted)
        for child in node["children"]:
            self._revive(before.get(child["name"]), child)

    @staticmethod
    def _ever_below(node: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Children of *node* by name, deleted ones included."""
        return {**node.get("deleted", {}), **{c["name"]: c for c in node["children"]}}

    def _index_labels(self, node: Dict[str, Any]) -> None:
        for each in _walk(node):
            for label in each["labels"]:
                self._index_label(label, each)

    def _index_label(self, label: str, node: Dict[str, Any]) -> None:
        known = self._labels.setdefault(label, node)
        if known is not node:
            self._relabelled.add(label)

    def _child(self, parent: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
        children = parent["children"]
        if len(children) > _MANY_CHILDREN:
            # The table keeps the node alive, so its id is not given to another one
            if id(parent) not in self._names:
                self._names[id(parent)] = parent, {
                    child["name"]: child for child in children if "override" not in child}
            return self._names[id(parent)][1].get(name)
        for child in children:
            if child["name"] == name and "override" not in child:
                return child
        return None

    def _merge_node(self, target: Dict[str, Any], src: Dict[str, Any],
                    in_tree: bool = True) -> None:
        """Merge *src* into *target* (deletions first, then additions).

        A property or node that *src* deletes and then defines again is no
        longer inherited from *target*, but the new definition survives.
        """
        for prop in src.get("deleted_properties", ()):
            target["properties"].pop(prop, None)
        for name in src.get("deleted_nodes", ()):
            self._remove_child(target, name)
        target["properties"].update(src["properties"])
        for child in src["children"]:
            self._add_child(target, child, in_tree)
        for label in src["labels"]:
            if label not in target["labels"]:
                target["labels"].append(label)
                if in_tree:
                    self._index_label(label, target)
        target["label"] = target["labels"][0] if target["labels"] else None

    def _remove_child(self, parent: Dict[str, Any], name: str) -> None:
        """Remove the child called *name* and forget the labels below it."""
        child = self._child(parent, name)
        if child is None:
            return
        children = parent["children"]
        del children[next(i for i, each in enumerate(children) if each is child)]
        if id(parent) in self._names:
            del self._names[id(parent)][1][name]
        earlier = parent.setdefault("deleted", {}).get(name)
        parent["deleted"][name] = child
        if earlier is not None:
            child["deleted"] = {**self._ever_below(earlier), **child.get("deleted", {})}
        for node in _walk(child):
            for label in node["labels"]:
                if self._labels.get(label) is node:
                    del self._labels[label]
                    if label in self._relabelled:
                        for other in _walk(self._root):
                            if label in other.get("labels", ()):
                                self._labels.setdefault(label, other)

    def _delete_reference(self, ref: str) -> bool:
        """Remove the node that *ref* designates; False if there is none."""
        target = self._find_ref(ref)
        if target is not None:
            for parent in _walk(self._root):
                if any(child is target for child in parent["children"]):
                    self._remove_child(parent, target["name"])
                    return True
        return False

    def _find_ref(self, ref: str) -> Optional[Dict[str, Any]]:
        """Find the node for ``&label``, ``&{/path}`` or ``&{label/path}``."""
        if not ref.startswith("&{"):
            return self._labels.get(ref[1:])
        start, *parts = ref[2:-1].split("/")
        node = self._labels.get(start) if start else self._child(self._root, "/")
        for part in parts:
            if part and node is not None:
                node = self._child(node, part)
        return node

    def _merge_pending_overrides(self) -> None:
        """Resolve ``&label`` overrides that preceded their target in a fragment.

        Overrides that still do not resolve are kept as root children so
        downstream consumers still see them.
        """
        children = self._root["children"]
        i = 0
        while i < len(children):
            child = children[i]
            target = self._find_ref("&" + child["name"]) if "override" in child else None
            if target is None:
                i += 1
            else:
                del children[i]
                self._merge_node(target, child)

    def _check_duplicates(self) -> None:
        """Reject what dtc rejects once all blocks are merged.

        A property or child may be defined twice in one body only if that body
        overrides a node that exists or has existed; a label may name one node only.
        The body of a missing node overrides one that is not in this tree.
        """
        if not self._suspects and not self._relabelled:
            return
        live = {id(node): node for node in _walk(self._root)}
        merged = self._merged.union(
            id(node) for block in self._detached.values() for node in _walk(block))
        for node, message in self._suspects:
            if id(node) in live and id(node) not in merged:
                raise DTSSyntaxError(message)
        for label in sorted(self._relabelled):
            nodes = [node for node in live.values() if label in node.get("labels", ())]
            if len(nodes) > 1:
                raise DTSSyntaxError(f"Label {label!r} is on several nodes: " + ", ".join(
                    f"{node['name']} (line {node['line']})" for node in nodes))

    def _omit_unreferenced(self) -> None:
        """Drop ``/omit-if-no-ref/`` nodes that no property refers to; keep their labels
        as a list, for advice such as which pin group to use."""
        referenced = set()
        for node in _walk(self._root):
            if "override" in node and not node["name"].startswith("{"):
                referenced.add(id(self._find_ref("&" + node["name"])))
            for value in node["properties"].values():
                for item in value if isinstance(value, list) else (value,):
                    for ref in item if isinstance(item, list) else (item,):
                        if isinstance(ref, str) and ref.startswith("&"):
                            referenced.add(id(self._find_ref(ref)))
        for node in _walk(self._root):
            for child in list(node["children"]):
                if child.get("omit_if_no_ref") and id(child) not in referenced:
                    self._root.setdefault("omitted_labels", []).extend(child["labels"])
                    self._remove_child(node, child["name"])

    # ── node bodies ──────────────────────────────────────────────────────

    def _parse_body(self, node: Dict[str, Any], depth: int) -> None:
        """Parse ``{ ... };`` into *node*."""
        start = self._expect(TokenType.NODE_START, "'{'")
        if depth > _MAX_NODE_DEPTH:
            raise DTSSyntaxError(
                f"Nodes nested deeper than {_MAX_NODE_DEPTH} levels at line {start.line}")
        tokens = self.tokens
        subnodes = False
        while True:
            token = tokens[self.pos]
            kind = token.type
            if kind is TokenType.NODE_NAME or kind is TokenType.LABEL:
                subnodes = self._parse_member(node, depth, subnodes)
            elif kind is TokenType.NODE_END:
                self.pos += 1
                self._expect(TokenType.SEMICOLON, "';' after '}'")
                return
            elif kind is TokenType.KEYWORD and token.value == "/delete-property/":
                self._advance()
                name = self._expect(TokenType.NODE_NAME, "a property name").value
                if subnodes:
                    raise DTSSyntaxError(
                        f"/delete-property/ {name} at line {token.line} must precede the subnodes")
                self._expect(TokenType.SEMICOLON, "';'")
                node["properties"].pop(name, None)
                node.setdefault("deleted_properties", []).append(name)
            elif kind is TokenType.KEYWORD and token.value == "/delete-node/":
                self._advance()
                name = self._expect(TokenType.NODE_NAME, "a node name").value
                self._expect(TokenType.SEMICOLON, "';'")
                self._remove_child(node, name)
                node.setdefault("deleted_nodes", []).append(name)
                subnodes = True
            elif kind is TokenType.KEYWORD and token.value == "/omit-if-no-ref/":
                subnodes = self._parse_member(node, depth, subnodes)
            else:
                raise self._unexpected("a property, a node or '}'")

    def _parse_member(self, node: Dict[str, Any], depth: int, subnodes: bool) -> bool:
        """Parse a property or a child of *node*; return whether a child was seen.

        *subnodes* says so for the preceding members.
        """
        labels = self._parse_labels()
        omittable = False
        while self._current().value == "/omit-if-no-ref/":
            self._advance()
            omittable = True
            labels += self._parse_labels()
        token = self._expect(TokenType.NODE_NAME, "a property or a node")
        name = token.value
        kind = self.tokens[self.pos].type
        if kind is TokenType.NODE_START:
            child = self._new_node(name, labels, token.line)
            if omittable:
                child["omit_if_no_ref"] = self._omittable = True
            self._parse_body(child, depth + 1)
            if self._child(node, name) is not None:
                self._suspects.append((node, f"Node {name!r} is defined twice in the same"
                                             f" node, the second time at line {token.line}"))
            self._add_child(node, child, in_tree=False)
            return True

        if omittable:
            raise self._unexpected("'{'")
        value: Any = True  # boolean (valueless) property, e.g. regulator-always-on;
        if kind is TokenType.EQUALS:
            self.pos += 1
            value = self._parse_property_value()
        self._expect(TokenType.SEMICOLON, "';'" if kind is TokenType.EQUALS else "'=', '{' or ';'")
        if "@" in name:
            raise DTSSyntaxError(f"Property {name!r} at line {token.line} has a unit address")
        if subnodes:
            raise DTSSyntaxError(
                f"Property {name!r} at line {token.line} must precede the subnodes")
        if name in node["properties"]:
            self._suspects.append((node, f"Property {name!r} is defined twice in the same"
                                         f" node, the second time at line {token.line}"))
        node["properties"][name] = value
        return False

    # ── property values ──────────────────────────────────────────────────

    def _parse_property_value(self) -> Any:
        """Parse a property value up to the next semicolon.

        A single string, reference or array is returned as it is, several of
        them as a list.
        """
        values: List[Any] = []
        while True:
            self._parse_labels()
            token = self._current()
            kind = token.type
            if kind is TokenType.LANGLE:
                self.pos += 1
                values.append(self._parse_cells(32))
            elif kind is TokenType.STRING:
                # dtc 1.7.0 decompiles a string list to "a\0b", not "a", "b"
                self.pos += 1
                values.extend(token.value.split("\0"))
            elif kind is TokenType.PHANDLE:
                self.pos += 1
                values.append(token.value)
                self._refs.add(token.value)
            elif kind is TokenType.BYTESTRING:
                self.pos += 1
                values.append(Cells(bytes.fromhex(token.value), 8))
            elif kind is TokenType.KEYWORD and token.value == "/bits/":
                self.pos += 1
                width = _parse_int(self._expect(TokenType.NUMBER, "8, 16, 32 or 64").value)
                if width not in (8, 16, 32, 64):
                    raise DTSSyntaxError(
                        f"Array elements must be 8, 16, 32 or 64 bits wide (line {token.line})")
                self._expect(TokenType.LANGLE, "'<'")
                values.append(self._parse_cells(width))
            elif kind is TokenType.INCBIN:
                values.append(self._parse_incbin())
            elif kind is TokenType.NODE_NAME and self._lacks(token.value, token.line):
                self.pos += 1
                values.append(token.value)
                if self._current().type is TokenType.LPAREN:
                    self._parse_macro_expression(always=True)
            else:
                raise self._unexpected("a value")
            self._parse_labels()
            if self._current().type is not TokenType.COMMA:
                break
            self.pos += 1
        return values[0] if len(values) == 1 else values

    def _parse_cells(self, bits: int) -> List[Any]:
        """Parse an array up to and including its ``>``."""
        mask = (1 << bits) - 1
        array: List[Any] = [] if bits == 32 else Cells(bits=bits)
        tokens = self.tokens
        while True:
            token = tokens[self.pos]
            kind = token.type
            if kind is TokenType.NUMBER:
                array.append(self._parse_integer() & mask)
            elif kind is TokenType.LPAREN:
                # Like dtc, keep the low bits only: (-1) is 0xffffffff.
                macro = self._parse_macro_expression()
                array.append(self._parse_integer() & mask if macro is None else macro)
            elif kind is TokenType.NODE_NAME:
                array.append(token.value)
                self._macros.setdefault(token.value, token.line)
                self.pos += 1
            elif kind is TokenType.PHANDLE:
                if bits != 32:
                    raise DTSSyntaxError(f"{token.value} needs an array with 32-bit"
                                         f" elements (line {token.line})")
                array.append(token.value)
                self._refs.add(token.value)
                self.pos += 1
            elif kind is TokenType.LABEL:
                self.pos += 1
            elif kind is TokenType.RANGLE:
                self.pos += 1
                return array
            else:
                raise self._unexpected("a number, a reference or '>'")

    def _parse_macro_expression(self, always: bool = False) -> Optional[str]:
        """Consume ``( ... )`` and return its text if it contains a macro, or *always*.

        Otherwise return None and consume nothing.
        """
        depth, macro, end = 0, always, self.pos
        while True:
            token = self.tokens[end]
            if token.type is TokenType.LPAREN:
                depth += 1
            elif token.type is TokenType.RPAREN:
                depth -= 1
            elif token.type is TokenType.NODE_NAME:
                macro = True
            elif token.type in (TokenType.SEMICOLON, TokenType.EOF):
                return None  # unbalanced, reported by _parse_integer()
            end += 1
            if depth == 0:
                break
        if not macro:
            return None
        text = " ".join(token.value for token in self.tokens[self.pos:end])
        self.pos = end
        return text

    def _parse_incbin(self) -> Cells:
        """Parse ``/incbin/("file"[, offset, size])``."""
        token = self._advance()
        self._expect(TokenType.LPAREN, "'('")
        name = self._expect(TokenType.STRING, "a file name").value
        offset, size = 0, None
        if self._current().type is TokenType.COMMA:
            self._advance()
            offset = self._parse_integer()
            self._expect(TokenType.COMMA, "','")
            size = self._parse_integer()
        self._expect(TokenType.RPAREN, "')'")
        try:
            data = _find_file(name, token.value or None, self.include_dirs).read_bytes()
        except (DTSSyntaxError, OSError) as exc:
            raise DTSSyntaxError(f"/incbin/ at line {token.line}: {exc}") from None
        return Cells(data[offset:] if size is None else data[offset:offset + size], 8)

    # ── integer expressions ──────────────────────────────────────────────

    def _parse_integer(self, depth: int = 0) -> int:
        """Parse a literal or a parenthesised expression to an unsigned 64-bit value."""
        token = self._current()
        if token.type is TokenType.NUMBER:
            self.pos += 1
            try:
                value = _parse_int(token.value)
            except ValueError:
                value = -1
            if not 0 <= value <= _U64:
                raise DTSSyntaxError(f"Invalid number {token.value!r} at line {token.line},"
                                     f" column {token.column}")
            return value
        if token.type is not TokenType.LPAREN:
            raise self._unexpected("a number or '('")
        if depth == _MAX_PARENTHESES:
            raise DTSSyntaxError(f"Parentheses nested too deeply at line {token.line}")
        self.pos += 1
        value = self._parse_ternary(depth + 1)
        self._expect(TokenType.RPAREN, "an operator or ')'")
        return value

    def _parse_ternary(self, depth: int) -> int:
        pending = []  # (condition, value if true) of `a ? b : c ? d : e`
        while True:
            value = self._parse_binary(depth, 1)
            if self._current().value != "?":
                break
            if depth == _MAX_PARENTHESES:
                raise DTSSyntaxError(
                    f"Expression nested too deeply at line {self._current().line}")
            self._advance()
            if_true = self._parse_ternary(depth + 1)
            if self._current().value != ":":
                raise self._unexpected("':'")
            self._advance()
            pending.append((value, if_true))
        for condition, if_true in pending:
            if condition:
                return if_true
        return value

    def _parse_binary(self, depth: int, lowest: int) -> int:
        """Parse operators that bind at least as tightly as *lowest*."""
        left = self._parse_unary(depth)
        while True:
            token = self._current()
            precedence, function = _BINARY.get(token.value, (0, None))
            if function is None or precedence < lowest or token.type is TokenType.STRING:
                return left
            self._advance()
            right = self._parse_binary(depth, precedence + 1)
            try:
                left = int(function(left, right)) & _U64
            except DTSSyntaxError as exc:
                raise DTSSyntaxError(f"{exc} at line {token.line}, column {token.column}") from None

    def _parse_unary(self, depth: int) -> int:
        operators = []
        while self._current().type is TokenType.OPERATOR and self._current().value in "-~!":
            operators.append(self._advance().value)
        value = self._parse_integer(depth)
        for sign in reversed(operators):
            value = {"-": -value, "~": ~value, "!": int(not value)}[sign] & _U64
        return value


def _walk(node: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Yield *node* and everything below it in document order."""
    stack = [node]
    while stack:
        each = stack.pop()
        yield each
        stack.extend(reversed(each["children"]))


def parse_dts(content: str, path: Optional[Union[str, Path]] = None,
              include_dirs: Sequence[str] = (), keep_unreferenced: bool = False,
              missing: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Parse DTS text and return the nested dict tree.

    *path* and *include_dirs* tell where ``/include/`` and ``/incbin/`` look
    for files.  With *missing* a ``&label { ... }`` block without its target is
    no error; the dict receives each such reference and its first line.  Nor is
    ``function = LED_FUNCTION_WAN;`` with a macro that no header defines: the name is
    kept as text and goes to the dict, without a "&".  *keep_unreferenced* keeps
    ``/omit-if-no-ref/`` nodes, as ``dtc -@`` does.
    """
    tokens = DTSTokenizer(content, None if path is None else str(path), include_dirs).tokenize()
    return DTSParser(tokens, include_dirs, keep_unreferenced, missing).parse()
