"""Replaces personal data and secrets with stable placeholders such as <EMAIL_1>.

Microsoft Presidio's recognizers find cards, IBANs, Aadhaar and PAN numbers. They are called directly, since
its engine would also load a language model to guess names, which marks ordinary words in tool arguments.
So names and addresses are not found.
"""

import re
from collections.abc import Iterable
from functools import cache
from typing import Any

from presidio_analyzer import EntityRecognizer, Pattern, PatternRecognizer
from presidio_analyzer.predefined_recognizers import (
    CreditCardRecognizer,
    IbanRecognizer,
    InAadhaarRecognizer,
    InPanRecognizer,
)

SECRET = (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk|pk|rk|gsk|bw)[-_][A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
    r"|\bA[KS]IA[0-9A-Z]{16}\b|\bglpat-[\w-]{20,}|\bhf_[A-Za-z0-9]{30,}|\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}"
    r"|(?<![\w-])eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"
)
# Bounded, unlike Presidio's own two: those take quadratic time on long hostile input, and its e-mail check
# downloads a list of top-level domains.
EMAIL = r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}"
PAN = r"\b[A-Za-z]{3}[ABCFGHJLPTabcfghjlpt][A-Za-z][0-9]{4}[A-Za-z]\b"
PHONE = r"(?<![\w.])\+\d{1,3}[ -]?(?:\(?\d{2,5}\)?[ -]?){2,4}\d{2,4}(?!\w)"
KINDS = ("SECRET", "EMAIL", "IBAN", "CARD", "AADHAAR", "PAN", "PHONE")  # on overlap the earlier one wins


def _own(kind: str, regex: str) -> PatternRecognizer:
    return PatternRecognizer(kind, patterns=[Pattern(kind, regex, 1.0)], global_regex_flags=re.M)


@cache
def _recognizers() -> dict[str, tuple[EntityRecognizer, float]]:
    """With the lowest score to accept. Presidio scores matches that pass their check digit 1.0."""
    return {
        "SECRET": (_own("SECRET", SECRET), 1.0), "EMAIL": (_own("EMAIL", EMAIL), 1.0),
        "IBAN": (IbanRecognizer(), 1.0), "CARD": (CreditCardRecognizer(), 1.0),
        "AADHAAR": (InAadhaarRecognizer(), 1.0),
        "PAN": (InPanRecognizer(patterns=[Pattern("PAN", PAN, 0.5)]), 0.5),
        "PHONE": (_own("PHONE", PHONE), 1.0),
    }  # fmt: skip


def find(text: str, kinds: Iterable[str] = KINDS) -> list[tuple[int, int, str]]:
    """(start, end, kind), in order and without overlaps."""
    taken: list[tuple[int, int, str]] = []
    used = bytearray(len(text))
    for kind in KINDS:
        if kind in kinds:
            recognizer, minimum = _recognizers()[kind]
            for r in recognizer.analyze(text, recognizer.supported_entities, None):  # type: ignore[arg-type]
                if r.score >= minimum and used.find(1, r.start, r.end) < 0:
                    used[r.start : r.end] = b"\1" * (r.end - r.start)
                    taken.append((r.start, r.end, kind))
    return sorted(taken)


class Redactor:
    """One per session or call: the same value always gets the same placeholder."""

    def __init__(self, kinds: Iterable[str] = KINDS, seen: dict[tuple[str, str], str] | None = None) -> None:
        self._kinds = frozenset(kinds)
        self.seen = seen or {}  # (kind, value) -> placeholder
        self._count: dict[str, int] = {}

    def _placeholder(self, kind: str, value: str) -> str:
        if (kind, value) not in self.seen:
            self._count[kind] = self._count.get(kind, 0) + 1
            self.seen[kind, value] = f"<{kind}_{self._count[kind]}>"
        return self.seen[kind, value]

    def text(self, text: str) -> str:
        out, at = [], 0
        for start, end, kind in find(text, self._kinds):
            out += [text[at:start], self._placeholder(kind, text[start:end])]
            at = end
        return "".join([*out, text[at:]])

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
