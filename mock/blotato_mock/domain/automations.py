"""Example automations: one trigger + typed steps with named outcomes (04 §6, abridged).

Versioned and immutable. `ask` is the question step (`wait_for_reply` in the docs).
Durations are seconds (`timeout_s`), not ISO 8601.
"""

import copy

from .model import Automation, Trigger

H = 3600


def _comment_trigger(keyword: str) -> Trigger:
    return {
        "type": "comment_received",
        "posts": "any",
        "match": {"type": "keyword", "any": [keyword], "mode": "word"},
        "reentry": "once_per_post",
    }


PRICING: Automation = {
    "automation_id": "A1",
    "version": 3,
    "priority": 0,
    "trigger": _comment_trigger("pricing"),
    "vars": {"pricing_url": "https://example.com/pricing"},
    "start": "ask_email",
    "steps": {
        "ask_email": {
            "type": "private_reply",
            "text": "Hi {{contact.username}}! Reply with your email and I'll send our pricing.",
            "on": {"next": "ack"},
        },
        "ack": {
            "type": "public_reply",
            "variants": ["Sent you a DM!", "Check your DMs!", "Just sent it to you!"],
            "on": {"next": "wait_email"},
        },
        "wait_email": {
            "type": "ask",
            "field": "email",
            "check": {"type": "email"},
            "skip_if_known": True,
            "timeout_s": 72 * H,
            "reprompt": {"text": "Hmm, that doesn't look like an email. Can you send it again?", "max": 2},
            "on": {"captured": "send_link"},
        },
        "send_link": {
            "type": "send_dm",
            "text": "Thanks! Here is our pricing:",
            "buttons": [{"type": "url", "title": "See pricing", "url": "{{vars.pricing_url}}"}],
            "on": {"next": "end"},
        },
        "end": {"type": "end"},
    },
}

GUIDE: Automation = {
    "automation_id": "A2",
    "version": 1,
    "priority": 0,
    "trigger": _comment_trigger("guide"),
    "vars": {"guide_url": "https://example.com/guide.pdf"},
    "start": "ask_email",
    "steps": {
        "ask_email": {
            "type": "private_reply",
            "text": "Want the free guide? Reply with your email.",
            "on": {"next": "wait_email"},
        },
        "wait_email": {
            "type": "ask",
            "field": "email",
            "check": {"type": "email"},
            "timeout_s": 72 * H,
            "reprompt": {"text": "Please send a valid email.", "max": 2},
            "on": {"captured": "send_guide"},
        },
        "send_guide": {
            "type": "send_dm",
            "text": "Here is your guide: {{vars.guide_url}}",
            "on": {"next": "end"},
        },
        "end": {"type": "end"},
    },
}

SHIRT: Automation = {
    "automation_id": "A3",
    "version": 1,
    "priority": 0,
    "trigger": _comment_trigger("shirt"),
    "start": "ask_size",
    "steps": {
        "ask_size": {
            "type": "private_reply",
            "text": "Which size do you want: S, M or L?",
            "on": {"next": "wait_size"},
        },
        "wait_size": {
            "type": "ask",
            "field": "size",
            "timeout_s": 24 * H,
            "check": {
                "type": "choice",
                "options": [
                    {"value": "S", "title": "Small"},
                    {"value": "M", "title": "Medium"},
                    {"value": "L", "title": "Large"},
                ],
            },
            "on": {"captured": "confirm"},
        },
        "confirm": {
            "type": "send_dm",
            "text": "Size {{contact.size}} is reserved for you.",
            "on": {"next": "end"},
        },
        "end": {"type": "end"},
    },
}

ALL: list[Automation] = [PRICING, GUIDE, SHIRT]


def with_reply_delay(automation: Automation, seconds: int) -> Automation:
    """A copy with a shorter private-reply deadline, e.g. for backlog tests."""
    changed = copy.deepcopy(automation)
    changed["trigger"]["max_reply_delay_s"] = seconds
    return changed
