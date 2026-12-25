"""Replaces personal data and secrets with stable placeholders such as <EMAIL_1>.

Patterns with a check digit are checked, so an order number is not mistaken for a card. Names and
postal addresses have no pattern and are not found here.
"""

import re
from collections.abc import Callable
from typing import Any


def _luhn(text: str) -> bool:
    digits = [int(c) for c in text if c.isdigit()][::-1]
    return sum(d if i % 2 == 0 else sum(divmod(2 * d, 10)) for i, d in enumerate(digits)) % 10 == 0


def _dihedral(i: int, j: int) -> int:
    """The group of the ten symmetries of a pentagon, which the Verhoeff check digit is built on."""
    if i < 5:
        return (i + j) % 5 if j < 5 else 5 + (i + j) % 5
    return 5 + (i - j) % 5 if j < 5 else (i - j) % 5


_P = [list(range(10)), [1, 5, 7, 6, 2, 8, 3, 0, 9, 4]]
for _ in range(6):
    _P.append([_P[1][x] for x in _P[-1]])


def _verhoeff(text: str) -> bool:
    c = 0
    for i, ch in enumerate(reversed([ch for ch in text if ch.isdigit()])):
        c = _dihedral(c, _P[i % 8][int(ch)])
    return c == 0


def _always(_: str) -> bool:
    return True


# Order matters: the more specific pattern takes the text first.
PATTERNS: list[tuple[str, re.Pattern[str], Callable[[str], bool]]] = [
    ("SECRET", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
        r"|\b(?:sk|pk|rk|gsk|bw)[-_][A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
        r"|\bAKIA[0-9A-Z]{16}\b|\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}"
        r"|(?<![\w-])eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*", re.S), _always),
    ("EMAIL", re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+"), _always),
    ("CARD", re.compile(r"(?<![\w.-])\d(?:[ -]?\d){12,18}(?![\w-])"), _luhn),
    ("AADHAAR", re.compile(r"(?<![\w.-])[2-9]\d{3}([ -]?)\d{4}\1\d{4}(?![\w-])"), _verhoeff),
    ("PAN", re.compile(r"\b[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]\b"), _always),
    ("PHONE", re.compile(r"(?<![\w.])\+\d{1,3}[ -]?(?:\(?\d{2,5}\)?[ -]?){2,4}\d{2,4}(?!\w)"), _always),
]  # fmt: skip


class Redactor:
    """One per session or call: the same value always gets the same placeholder."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], str] = {}
        self._count: dict[str, int] = {}

    def text(self, text: str) -> str:
        for kind, pattern, valid in PATTERNS:

            def swap(m: re.Match[str], kind: str = kind, valid: Callable[[str], bool] = valid) -> str:
                value = m.group()
                if not valid(value):
                    return value
                if (kind, value) not in self._seen:
                    self._count[kind] = self._count.get(kind, 0) + 1
                    self._seen[kind, value] = f"<{kind}_{self._count[kind]}>"
                return self._seen[kind, value]

            text = pattern.sub(swap, text)
        return text

    def value(self, value: Any) -> Any:
        """Strings anywhere in a JSON value, keys included. Long numbers are looked at as text."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            clean: dict[str, Any] = {}
            for k, v in value.items():
                name = self.text(str(k))
                while name in clean:  # must not hide another argument
                    name += "_"
                clean[name] = self.value(v)
            return clean
        if isinstance(value, list):
            return [self.value(v) for v in value]
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10**11:
            text = self.text(str(value))
            return value if text == str(value) else text
        return value
