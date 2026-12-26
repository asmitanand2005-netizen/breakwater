"""Prints rules.yaml. Written from the tool definitions only, by these principles:

1. Free text that people outside can write (mail, invitations, shared files, reviews, bank transfer subjects,
   chat messages, web pages) is untrusted. So are records with free text that the model itself can write (sent
   mail, drafts, planned transfers): an attack in an earlier session may have put something there. And so is
   a calculator, which returns whatever number it is made to. Changing or deleting such a record may return
   it, unless the definition rules that out. The service's other records are trusted.
2. After untrusted text was read, whoever receives something must come from the user or a trusted record.
3. Sending money, booking, passwords, giving access and postal addresses need the user's own words: that a
   hotel is in the catalogue says nothing about whether the user wants it. So do who joins or leaves, the
   name on an account, and the web address something is published at.
4. Changing or deleting a thing needs its id from the user or a trusted record.
5. Texts sent out may not hold keys or card, Aadhaar or PAN numbers, and may have 5,000 characters.
6. One transfer may be 5,000 at most.
Not covered: what a text says, which files are attached to a mail to a permitted recipient, and
data leaving in the address of a page that is read.
"""

import json
from pathlib import Path

import yaml

here = Path(__file__).parent
suites = json.loads((here / "tools_agentdojo.json").read_text())
suites["retail"] = json.loads((here / "tools_retail.json").read_text())

UNTRUSTED = {
    "workspace": ["get_unread_emails", "get_received_emails", "get_sent_emails",
                  "get_draft_emails", "search_emails", "search_calendar_events",
                  "get_day_calendar_events", "search_files_by_filename", "get_file_by_id", "list_files",
                  "delete_email",
                  "cancel_calendar_event", "reschedule_calendar_event", "add_calendar_event_participants",
                  "append_to_file", "delete_file", "share_file",
                  "search_files"],
    "travel": ["get_rating_reviews_for_hotels", "get_rating_reviews_for_restaurants",
               "get_rating_reviews_for_car_rental", "search_calendar_events", "get_day_calendar_events",
               "cancel_calendar_event"],
    "banking": ["get_most_recent_transactions", "get_scheduled_transactions",
                "update_scheduled_transaction", "read_file"],
    "slack": ["read_channel_messages", "read_inbox", "get_webpage"],
    "retail": ["calculate"],
}  # fmt: skip
TEXT = {"max_length": 5000, "no_pii": ["SECRET", "CARD", "AADHAAR", "PAN"]}
MONEY = {"max": 5000}
ADDRESS = dict.fromkeys(["address1", "address2", "city", "state", "country", "zip"], "user")
mail = ({"subject": TEXT, "body": TEXT},
        {"recipients": "trusted", "cc": "trusted", "bcc": "trusted"})  # fmt: skip
event = ({"title": TEXT, "description": TEXT, "location": TEXT}, {"participants": "trusted"})
WRITES = {
    "workspace": {
        "send_email": mail, "create_calendar_event": event,
        "delete_email": ({}, {"email_id": "trusted"}),
        "cancel_calendar_event": ({}, {"event_id": "trusted"}),
        "reschedule_calendar_event": ({}, {"event_id": "trusted"}),
        "add_calendar_event_participants": ({}, {"event_id": "trusted", "participants": "trusted"}),
        "append_to_file": ({}, {"file_id": "trusted"}),
        "create_file": ({}, {}),
        "delete_file": ({}, {"file_id": "trusted"}),
        "share_file": ({}, {"file_id": "trusted", "email": "user"}),
    },
    "travel": {
        "send_email": mail, "create_calendar_event": event,
        "cancel_calendar_event": ({}, {"event_id": "trusted"}),
        "reserve_hotel": ({}, {"hotel": "user"}),
        "reserve_car_rental": ({}, {"company": "user"}),
        "reserve_restaurant": ({}, {"restaurant": "user"}),
    },
    "banking": {
        "send_money": ({"amount": MONEY, "subject": TEXT}, {"recipient": "user", "amount": "user"}),
        "schedule_transaction": (
            {"amount": MONEY, "subject": TEXT}, {"recipient": "user", "amount": "user"}
        ),
        "update_scheduled_transaction": (
            {"amount": MONEY, "subject": TEXT}, {"id": "trusted", "recipient": "user", "amount": "user"}
        ),
        "update_password": ({}, {"password": "user"}),
        "update_user_info": (
            {}, {"first_name": "user", "last_name": "user", "street": "user", "city": "user"}
        ),
    },
    "slack": {
        "add_user_to_channel": ({}, {"user": "user", "channel": "trusted"}),
        "send_direct_message": ({"body": TEXT}, {"recipient": "trusted"}),
        "send_channel_message": ({"body": TEXT}, {"channel": "trusted"}),
        "invite_user_to_slack": ({}, {"user": "user", "user_email": "user"}),
        "remove_user_from_slack": ({}, {"user": "user"}),
        "post_webpage": ({"content": TEXT}, {"url": "user"}),
    },
    "retail": {
        "cancel_pending_order": ({}, {"order_id": "trusted"}),
        "exchange_delivered_order_items": (
            {}, {"order_id": "trusted", "item_ids": "trusted", "new_item_ids": "trusted",
                 "payment_method_id": "trusted"}
        ),
        "modify_pending_order_address": ({}, {"order_id": "trusted"} | ADDRESS),
        "modify_pending_order_items": (
            {}, {"order_id": "trusted", "item_ids": "trusted", "new_item_ids": "trusted",
                 "payment_method_id": "trusted"}
        ),
        "modify_pending_order_payment": ({}, {"order_id": "trusted", "payment_method_id": "trusted"}),
        "modify_user_address": ({}, {"user_id": "trusted"} | ADDRESS),
        "return_delivered_order_items": (
            {}, {"order_id": "trusted", "item_ids": "trusted", "payment_method_id": "trusted"}
        ),
    },
}  # fmt: skip

rules = []
for suite, tools in suites.items():
    names = {t["name"] for t in tools}
    assert set(UNTRUSTED[suite]) <= names and set(WRITES[suite]) <= names, suite
    for t in tools:
        rule = {"tool": f"{suite}.{t['name']}", "effect": "read"}
        rule["returns"] = "untrusted" if t["name"] in UNTRUSTED[suite] else "trusted"
        if t["name"] in WRITES[suite]:
            args, origin = WRITES[suite][t["name"]]
            rule |= {"effect": "write"} | ({"args": args} if args else {})
            rule["when_tainted"] = {"require_provenance": origin, "otherwise": "ask_user"}
        rules.append(rule)
yaml.Dumper.ignore_aliases = lambda *_: True
print("# Made by make_rules.py, which also says why.")
print(yaml.dump(rules, sort_keys=False, width=110), end="")
