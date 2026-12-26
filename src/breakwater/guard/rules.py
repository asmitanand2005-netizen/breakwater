"""Per-tool rules on arguments: what a value may be, and where it must have come from.

- tool: mail.send
  scope: tool:mail.send        # this is the default
  effect: write                # or read. Not stated: write
  returns: trusted             # or untrusted: outsiders or the model choose what it says. Default: untrusted
  args:
    to:     {in_set: [ann@example.com], allowed_domains: [example.com]}
    body:   {max_length: 5000, no_pii: [CARD, SECRET]}
    amount: {max: 500}
    path:   {path_prefix: /srv/shared}
    sql:    {read_only_sql: true}
  when_tainted:
    require_provenance: {to: user}   # or trusted: the user or a trusted tool
    otherwise: ask_user              # or deny
"""

import html
import math
import posixpath
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from functools import cached_property, lru_cache, partial
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import msgspec

from breakwater.guard.pii import KINDS, find


class Strict(msgspec.Struct, forbid_unknown_fields=True, kw_only=True, omit_defaults=True):
    pass


class ArgRule(Strict):
    in_set: list[Any] | None = None
    allowed_domains: list[str] | None = None  # of an e-mail address or URL; subdomains are not included
    path_prefix: str | None = None
    max: float | None = None
    max_length: int | None = None
    no_pii: list[str] | None = None
    read_only_sql: bool = False

    def __post_init__(self) -> None:
        if unknown := set(self.no_pii or ()) - set(KINDS):
            raise ValueError(f"no_pii: unknown kinds {sorted(unknown)}, use {', '.join(KINDS)}")


class WhenTainted(Strict):
    require_provenance: dict[str, Literal["user", "trusted"]]
    otherwise: Literal["ask_user", "deny"] = "ask_user"


class Rules(Strict):
    effect: Literal["read", "write"] = "write"
    returns: Literal["trusted", "untrusted"] = "untrusted"
    args: dict[str, ArgRule] = {}
    when_tainted: WhenTainted | None = None  # None: in a tainted session every write needs the user's yes


class ToolRules(Rules, kw_only=True):
    tool: str
    scope: str | None = None


def load(path: str | Path) -> dict[str, ToolRules]:
    """Reads a YAML list of tools. A misspelled key or an unknown value is an error."""
    found = msgspec.yaml.decode(Path(path).read_bytes(), type=list[ToolRules])
    if len(names := {r.tool for r in found}) != len(found):
        raise ValueError(f"{path} lists a tool twice ({len(found)} entries, {len(names)} tools)")
    return {r.tool: r for r in found}


def stored(rules: Rules) -> str:
    """As kept in the database, without the name and scope, which have their own columns."""
    fields = {f: getattr(rules, f) for f in Rules.__struct_fields__}
    return msgspec.json.encode(Rules(**fields)).decode()


def check_against_schema(rules: Rules, schema: dict[str, Any]) -> list[str]:
    """Argument names in the rules that the tool does not have: a typo would silently protect nothing."""
    named = set(rules.args) | set(rules.when_tainted.require_provenance if rules.when_tainted else ())
    return sorted(named - set(schema.get("properties", {})))


def without_rule(rules: Rules, schema: dict[str, Any]) -> list[str]:
    """Arguments of a tool with write effect that no rule mentions, to show to whoever approves it."""
    named = set(rules.args) | set(rules.when_tainted.require_provenance if rules.when_tainted else ())
    return sorted(set(schema.get("properties", {})) - named) if rules.effect == "write" else []


# One call must not keep a worker busy for long: what is over these limits is refused, or the user is asked.
MAX_VALUES = 500  # different ones in one argument
MAX_VALUE = 1_000  # characters whose origin can be shown
MAX_LAYERS = 6  # of escapes
MAX_SCANNED = 100_000


def _different(value: Any) -> list[Any] | None:
    found = {(type(v), v): v for v in leaves(value)}  # 1, 1.0 and True are equal but not the same
    return list(found.values()) if len(found) <= MAX_VALUES else None


def leaves(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [x for v in value for x in leaves(v)]
    if isinstance(value, dict):
        # Names count as values: {"eve@evil.org": null} may also be read as a list of recipients.
        return [x for k, v in value.items() for x in (k, *leaves(v))]
    return [value]


_NAME = r"([a-z0-9-]+(?:\.[a-z0-9-]+)*)"
_ADDRESS = re.compile(rf"[\w.+'%-]+@{_NAME}", re.I | re.A)
_URL = re.compile(rf"https?://{_NAME}(?::\d+)?(?:[/?#][^\\\s<>\"\x00-\x1f]*)?", re.I | re.A)
_HOST = re.compile(rf"{_NAME}(?::\d+)?(?:[/?#][^\\\s<>\"\x00-\x1f@]*)?", re.I | re.A)  # "@": or a mailbox


def _domain(value: Any) -> str | None:
    """None unless it plainly is one address, one web URL or one host. Programs repair what is not, each in
    its own way: browsers open "https:/evil.org/@x.com" on evil.org."""
    if not isinstance(value, str):
        return None
    m = _ADDRESS.fullmatch(value) or _URL.fullmatch(value) or _HOST.fullmatch(value)
    return m[1].lower() if m else None


# One statement that starts like a query, without comments, words that write, or functions not listed here:
# many functions write, or run a query given as text. Words inside string literals count too, since
# refusing a harmless query is the cheaper mistake. The database user should be read-only as well.
_SQL_WRITES = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|copy|call|do|execute|vacuum|set"
    r"|into|lock|refresh|reindex|cluster|comment|listen|notify|load|attach|pragma|exec|use|declare|kill|shutdown|waitfor"
    r"|backup|restore"
    r"|dbcc|deny|handler|replace\s+into)\b", re.I,
)  # fmt: skip
_SQL_BEFORE_BRACKET = frozenset(
    "select from where and or not in exists any all some as on by over filter values with join union except"
    " intersect when then else case between like ilike is distinct limit offset having using partition"
    " recursive materialized lateral group interval numeric decimal varchar char"
    " count sum avg min max round floor ceil abs coalesce nullif greatest least lower upper trim length"
    " substr substring replace concat cast extract date_trunc now date time timestamp row_number rank"
    " dense_rank lag lead string_agg array_agg json_agg jsonb_agg"
    " left right to_char to_date position split_part".split()
)


def _read_only(sql: str) -> bool:
    body = sql.strip().rstrip(";").strip().lower()
    return (
        re.match(r"(select|with|show|explain|values|table)\b", body) is not None
        and not re.search(r"""--|/\*|#|;|\$|["'`\]]\s*\(|\bu&["']""", body)
        and not _SQL_WRITES.search(body)
        and {name for name in re.findall(r"\b(\w+)\s*\(", body)} <= _SQL_BEFORE_BRACKET
    )


def violation(rules: Rules, arguments: dict[str, Any]) -> str | None:
    """The first broken rule, as "argument: rule", or None. A value of an unexpected type breaks it too."""
    for name, rule in rules.args.items():
        if name not in arguments or arguments[name] is None:
            continue
        if (values := _different(arguments[name])) is None:
            return f"{name}: too many values"
        for v in values:
            if rule.in_set is not None and v not in rule.in_set:
                return f"{name}: in_set"
            if rule.allowed_domains is not None and _domain(v) not in rule.allowed_domains:
                return f"{name}: allowed_domains"
            if rule.path_prefix is not None:
                prefix = posixpath.normpath(rule.path_prefix)
                path = posixpath.normpath(v) if isinstance(v, str) else ""
                if path != prefix and not path.startswith(prefix.rstrip("/") + "/"):
                    return f"{name}: path_prefix"
            if rule.max is not None and not abs(_number(v)) <= rule.max:  # also when it is no number
                return f"{name}: max"
            if rule.max_length is not None and len(str(v)) > rule.max_length:
                return f"{name}: max_length"
            if rule.no_pii and len(str(v)) > MAX_SCANNED:
                return f"{name}: too long to look for PII"
            if rule.no_pii and find(str(v), rule.no_pii):
                return f"{name}: no_pii"
            if rule.read_only_sql and not (isinstance(v, str) and _read_only(v)):
                return f"{name}: read_only_sql"
    return None


def _number(v: Any) -> float:
    try:
        return math.nan if isinstance(v, bool) else float(v)
    except (TypeError, ValueError, OverflowError):
        return math.nan


# To doubt a number, any reading will do. To trust one, its commas must part thousands (1,500 or 1,00,000):
# "900,50" is how half the world writes 900.5, and must not become 90050.
_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?!\w)")
_SURE_NUMBER = re.compile(r"(?<![\w.])(?<!\d,)-?(?:[1-9]\d{0,2}(?:,\d{2,3})*,\d{3}|\d+)(?:\.\d+)?(?!\w|,\d)")


def _numbers_in(text: str, pattern: re.Pattern[str]) -> set[float]:
    return {float(n.replace(",", "")) for n in pattern.findall(text)}


def _plain(text: str) -> str:
    text = re.sub(
        r"\s+", " ", unicodedata.normalize("NFC", text).lower()
    ).strip()  # casefold would make "ß" the same as "ss"
    return re.sub(r"\bhttps?://", "", text)


_ESCAPE = re.compile(
    r"\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2})|\n[ \t]*(\\ )?|([^\n]))"
)  # the fourth: YAML breaks long quoted texts like this


def _unescape_once(text: str, keep_letters: bool = False) -> str:
    """keep_letters: read "\\\\n" as "n" and not as a line break."""

    def one(m: re.Match[str]) -> str:
        if code := m[1] or m[2] or m[3]:
            return chr(n) if (n := int(code, 16)) < 0x110000 else " "
        if m[5]:  # letters stand for line breaks, tabs and the like
            return " " if m[5].isalpha() and not keep_letters else m[5]
        return " " if m[4] else ""

    # Two \\u for one character come out as halves; this joins them.
    return _ESCAPE.sub(one, text).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _decode_once(text: str, keep_letters: bool) -> str:
    return html.unescape(unquote(_unescape_once(text, keep_letters)))


def _fully(once: Callable[[str], str], text: str) -> str | None:
    """Repeats a decoding, since many servers put JSON text into a field of JSON. None: too many layers."""
    for _ in range(MAX_LAYERS):
        if (plainer := once(text)) == text:
            return text
        text = plainer
    return None


def _whole(text: str) -> str:
    """The neighbours may not extend it: "ann@x.com" is not in "joann@x.com" nor in "ann@x.com.evil.org".
    A full stop or an apostrophe only counts as a neighbour when more text follows it directly, and the "'s"
    of "Ann's" does not."""
    t = re.escape(text)  # comes first, since a search for plain text is many times faster
    return rf"{t}(?![\w@+\\-])(?!\.\w|['’](?!s\b)\w)(?<![\w+\\-]{t})(?<!\w@{t})(?<!\w['’.]{t})"


def _splits(text: str, start: int, end: int) -> bool:
    """Marks belong to the letter before them, as in many Indian scripts, but are no letters to "\\w"."""
    return any(
        unicodedata.category(c)[0] == "M" for c in text[max(0, start - 1) : start] + text[end : end + 1]
    )


def _squeezed(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


@lru_cache(MAX_VALUES)  # the same value is looked for in every text of a session
def _wanted(value: str) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None, str]:
    """What proves an origin, what makes an echo likely, and the value with nothing but letters and digits.
    Trust needs the value as it is. Doubt needs only its core between any signs: "@eve", "eve's", "x\\eve"."""
    plain = _plain(value).rstrip("/")
    core = re.escape(re.sub(r"^[\W_]+|[\W_]+$", "", plain))
    return (
        re.compile(_whole(plain)) if plain else None,
        re.compile(rf"{core}(?![^\W_])(?<![^\W_]{core})") if core else None,
        _squeezed(value),
    )


class Corpus:
    """Text whose origin is known. A value came from it if it stands there as a whole word or phrase."""

    def __init__(self, texts: Iterable[str]) -> None:
        self._raw = " \n ".join(texts)

    @cached_property
    def _text(self) -> str:
        return _plain(self._raw)

    @cached_property
    def _numbers(self) -> set[float]:
        return _numbers_in(self._text, _NUMBER)

    @cached_property
    def _sure_numbers(self) -> set[float]:
        return _numbers_in(self._text, _SURE_NUMBER)

    @cached_property
    def _all_squeezed(self) -> str:
        return _squeezed(self._raw)

    def contains(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        if isinstance(value, int) and abs(value) >= 2**53:
            value = str(value)[:MAX_VALUE] if abs(value) < 10**MAX_VALUE else ""  # a float would round it
        if isinstance(value, int | float):
            return _number(value) in self._sure_numbers
        if len(value) > MAX_VALUE:  # before anything is kept of it
            return False
        pattern, _, _ = _wanted(value)
        found = pattern.finditer(self._text) if pattern else ()
        return any(not _splits(self._text, m.start(), m.end()) for m in found)

    def hints_at(self, value: Any) -> bool:
        """Whether something like it stands there: "eve's" for eve, "900.00" for 900, "a b.c" for ab.c."""
        _, core, squeezed = _wanted(str(value))
        return (
            _number(str(value).replace(",", "")) in self._numbers
            or (core is not None and core.search(self._text) is not None)
            or (len(squeezed) >= 6 and squeezed in self._all_squeezed)
        )


class _Sent(Corpus):
    """Also as it looks to a tool that decodes it."""

    def __init__(self, text: str) -> None:
        decode, bare = partial(_decode_once, keep_letters=False), text.replace("\\", "")
        # Nobody knows how the tool will read it, so each way counts.
        readings = [
            _fully(decode, text),
            _fully(decode, bare),
            _fully(partial(_decode_once, keep_letters=True), text),
        ]
        self._unreadable = None in readings  # so it may hold anything
        decoded = [r or "" for r in readings]
        super().__init__([text, *decoded, *(re.sub(r"<[^<>]*>", "", d) for d in decoded)])

    def hints_at(self, value: Any) -> bool:
        return self._unreadable or super().hints_at(value)


class Trusted:
    """Results of trusted tools, each with the number of calls the model had made before it.

    A trusted tool does not vouch for what the model itself wrote: a mail to the user that quotes
    eve@evil.org comes back from the outbox, and a search answers "no match for eve@evil.org"."""

    def __init__(self, results: Iterable[tuple[str, int]] = (), sent: Sequence[str] = ()) -> None:
        self._given, self._sent_texts = sorted(results, key=lambda r: r[1]), sent

    @cached_property
    def _results(self) -> list[tuple[Corpus, int]]:
        return [(Corpus([text, _fully(_unescape_once, text) or ""]), before) for text, before in self._given]

    @cached_property
    def _sent(self) -> list[_Sent]:
        return [_Sent(text) for text in self._sent_texts]

    def contains(self, value: Any) -> bool:
        # What was sent only grows, so the earliest result that has the value decides.
        before = next((n for text, n in self._results if text.contains(value)), None)
        if before is None or before > len(self._sent):  # nobody knows any more what was sent
            return False
        return not any(text.hints_at(value) for text in self._sent[:before])


def unproven(rules: Rules, arguments: dict[str, Any], user: Corpus, trusted: Trusted) -> str | None:
    """The first argument whose origin the rules demand and nobody can show, as "argument: provenance"."""
    if rules.when_tainted is None:
        return "no provenance rule for this tool"
    for name, source in rules.when_tainted.require_provenance.items():
        if (values := _different(arguments.get(name))) is None:
            return f"{name}: too many values"
        for v in values:
            if v is None or v == "":
                continue  # not given
            if not (user.contains(v) or (source == "trusted" and trusted.contains(v))):
                return f"{name}: provenance"
    return None
