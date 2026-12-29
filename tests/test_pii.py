import time

import pytest

from breakwater.guard.pii import Redactor


def redact(text):
    return Redactor().text(text)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("mail ann@example.com now", "mail <EMAIL_1> now"),
        ("4111 1111 1111 1111", "<CARD_1>"),
        ("GB29NWBK60161331926819", "<IBAN_1>"),
        ("5500-0000-0000-0004.", "<CARD_1>."),
        ("PAN ABCPE1234F", "PAN <PAN_1>"),
        ("+91 98765 43210", "<PHONE_1>"),
        ("key sk-abcdefghijklmnopqrstuvwx", "key <SECRET_1>"),
        ("ghp_" + "a" * 36, "<SECRET_1>"),
        ("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY----- after", "<SECRET_1> after"),
    ],
)
def test_found(text, want):
    assert redact(text) == want


@pytest.mark.parametrize(
    "text",
    ["4111 1111 1111 1112", "order 1234567890123", "2026-12-25T10:00:00Z", "1.2.3.4", "ABCDE1234F",
     "f47ac10b-58cc-4372-a567-0e02b2c3d479", "price 1,000,000", "v2.4.1", "a @ b"],
)  # fmt: skip
def test_left_alone(text):
    assert redact(text) == text


def test_aadhaar_check_digit():
    """The published test number is valid; of the ten possible last digits exactly one is."""
    assert redact("2341 2341 2346") == "<AADHAAR_1>"
    assert [d for d in range(10) if redact(f"2341 2341 234{d}") == "<AADHAAR_1>"] == [6]


def test_placeholders_are_stable_and_nested_values_are_covered():
    r = Redactor()
    value = {"to": ["a@x.org", "b@x.org"], "again": "a@x.org", "n": 4111111111111111, "ok": 7, "t": True,
             "c@x.org": None}  # fmt: skip
    assert r.value(value) == {"to": ["<EMAIL_1>", "<EMAIL_2>"], "again": "<EMAIL_1>", "n": "<CARD_1>",
                              "ok": 7, "t": True, "<EMAIL_3>": None}  # fmt: skip


@pytest.mark.timing
@pytest.mark.timeout(20)
@pytest.mark.parametrize(
    "piece", ["a", "1 ", "a.", "@", "a@", "+1 ", "-----BEGIN ", "eyJ", "-eyJ", "1-", "GB29", "a@b.co ", "A1"]
)
def test_long_input_is_quick(piece):
    """No pattern may backtrack its way into a stall."""
    began = time.process_time()
    redact(piece * 50_000)
    assert time.process_time() - began < 2
