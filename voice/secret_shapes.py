"""The shapes secrets usually come in, and hidden(), which replaces them with [hidden]: for text that leaves the
laptop for the phone, which keeps its chats (90 days), where a pasted secret has no business."""

from __future__ import annotations

import re

SECRETS = [  # the shapes secrets usually come in, and what each becomes
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[hidden]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}"
                r"|sk-[A-Za-z0-9_-]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,}"
                r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+)"),
     "[hidden]"),
    # a named one: `token=abc`, `password: abc`, and in JSON `"api_key":"abc"` (the quoted value alone)
    (re.compile(r'(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key)("?\s*[:=]\s*)'
                r'(?:"(?:[^"\\]|\\.)*"|\S+)'),
     r"\1\2[hidden]"),
    (re.compile(r"\b(\w+://[^:/\s@]+:)[^@\s]+@"), r"\1[hidden]@"),  # a password in a URL
]


def hidden(text: str) -> str:
    for shape, instead in SECRETS:
        text = shape.sub(instead, text)
    return text
