"""Per-tool rules on arguments: what a value may be, and where it must have come from.

- tool: mail.send
  scope: tool:mail.send        # this is the default
  effect: write                # or read. Not stated: write
  returns: trusted             # or untrusted. Not stated: untrusted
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

import math
import posixpath
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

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


def _leaves(value: Any) -> list[Any]:
    if isinstance(value, list):
        return [x for v in value for x in _leaves(v)]
    if isinstance(value, dict):
        return [x for v in value.values() for x in _leaves(v)]
    return [value]


def _domain(value: Any) -> str | None:
    """None if programs could disagree about it: several addresses in one, or a backslash in a URL."""
    if not isinstance(value, str) or re.search(r"[\\\s,;<>\"\x00-\x1f]", value):
        return None
    try:
        if "://" not in value and "@" in value:
            local, _, domain = value.partition("@")
            return domain.lower() if local and "@" not in domain else None
        return urlsplit(value if "://" in value else f"//{value}").hostname
    except ValueError:
        return None


# One statement that starts like a query, without comments, words that write, or functions not listed here:
# many functions write, or run a query given as text. Words inside string literals count too, since
# refusing a harmless query is the cheaper mistake. The database user should be read-only as well.
_SQL_WRITES = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|copy|call|do|execute|vacuum|set"
    r"|into|lock|refresh|reindex|cluster|comment|listen|notify|load|attach|pragma)\b", re.I,
)  # fmt: skip
_SQL_BEFORE_BRACKET = frozenset(
    "select from where and or not in exists any all some as on by over filter values with join union except"
    " intersect when then else case between like ilike is distinct limit offset having using partition"
    " recursive materialized lateral group interval numeric decimal varchar char"
    " count sum avg min max round floor ceil abs coalesce nullif greatest least lower upper trim length"
    " substr substring replace concat cast extract date_trunc now date time timestamp row_number rank dense_rank lag"
    " lead string_agg array_agg".split()
)


def _read_only(sql: str) -> bool:
    body = sql.strip().rstrip(";").strip().lower()
    return (
        re.match(r"(select|with|show|explain|values|table)\b", body) is not None
        and not re.search(r"""--|/\*|#|;|\$|["`\]]\s*\(""", body)
        and not _SQL_WRITES.search(body)
        and {name for name in re.findall(r"(\w+)\s*\(", body)} <= _SQL_BEFORE_BRACKET
    )


def violation(rules: Rules, arguments: dict[str, Any]) -> str | None:
    """The first broken rule, as "argument: rule", or None. A value of an unexpected type breaks it too."""
    for name, rule in rules.args.items():
        if name not in arguments or arguments[name] is None:
            continue
        for v in _leaves(arguments[name]):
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


_NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?(?!\w)")


def _plain(text: str) -> str:
    text = re.sub(r"\s+", " ", text.casefold()).strip()
    return re.sub(r"\bhttps?://", "", text)


def _whole(text: str) -> str:
    """The neighbours may not extend it: "ann@x.com" is not in "joann@x.com" nor in "ann@x.com.evil.org".
    A full stop only counts as a neighbour when more text follows it directly."""
    return rf"(?<![\w@+-])(?<!\w\.){re.escape(text)}(?![\w@+-])(?!\.\w)"


def without_echo(result: str, arguments: Any) -> str:
    """A trusted tool that repeats what it was asked must not vouch for it: "no match for eve@evil.org"."""
    words = {
        w for v in _leaves(arguments) if v is not None for w in [_plain(str(v)), *_plain(str(v)).split()]
    }
    text = _plain(result)
    if words:
        text = re.sub("|".join(_whole(w) for w in sorted(words, key=len, reverse=True) if w), " ", text)
    return text


class Corpus:
    """Text whose origin is known. A value came from it if it stands there as a whole word or phrase."""

    def __init__(self, texts: list[str]) -> None:
        self._text = _plain(" \n ".join(texts))
        self._numbers: set[float] | None = None

    def contains(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        if isinstance(value, int | float):
            if self._numbers is None:
                self._numbers = {float(n.replace(",", "")) for n in _NUMBER.findall(self._text)}
            return float(value) in self._numbers
        wanted = _plain(str(value)).rstrip("/")
        return bool(wanted) and re.search(_whole(wanted), self._text) is not None


def unproven(rules: Rules, arguments: dict[str, Any], user: Corpus, trusted: Corpus) -> str | None:
    """The first argument whose origin the rules demand and nobody can show, as "argument: provenance"."""
    if rules.when_tainted is None:
        return "no provenance rule for this tool"
    for name, source in rules.when_tainted.require_provenance.items():
        for v in _leaves(arguments.get(name)):
            if v is None or v == "":
                continue  # not given
            if not (user.contains(v) or (source == "trusted" and trusted.contains(v))):
                return f"{name}: provenance"
    return None
