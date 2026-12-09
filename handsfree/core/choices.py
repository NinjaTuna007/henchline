"""Claude's questions on its screen answered from the phone and by voice: its permission prompt (Yes or No) and
its multiple-choice questions (its AskUserQuestion tool), with the keys a person would press there.


Only for a Claude in a terminal, and only the question the phone showed: its record (~/.claude/sessions/<pid>.json,
voice/resume.py) is read again just before a key, and must have left that question after it.
"""

from __future__ import annotations

import time
from typing import Callable

import routing
from voice import resume
from voice.desktop import KEY_SETTLE, Tab, Terminals
from voice.state import CLAUDE_CHOICES, HANDSFREE_LOG, Speaker, log, read_json


class _NotAnswered(Exception):
    """Nothing was pressed for the user's answer: its words say why, for the user."""


_ASKS_ANOTHER = "Claude asks something else now: look again before answering."


def _answerable(speaker: Speaker, asked: object, waiting: str, gone: str) -> tuple[int, dict]:
    """The Claude process behind speaker and its record, when it still shows the question the phone showed: it
    waits for `waiting` (resume.claude_waiting) and its record's statusUpdatedAt is `asked`. Raises _NotAnswered
    with why not (gone: the words for a Claude no longer asking it). Read just before a key is pressed."""
    tab = speaker.tab
    if speaker.agent != "claude" or speaker.in_editor or not tab:
        raise _NotAnswered("Only a Claude in a terminal can be answered from here.")
    pid = routing.claude_pid(speaker, tab)
    if not pid or routing.desktop().terminals.agent_pid(tab) != pid:
        raise _NotAnswered("Another program is in that terminal now, so nothing was pressed.")
    record = resume.claude_session(pid)
    if not record or resume.claude_waiting(pid, record) != waiting:
        raise _NotAnswered(gone)
    if record.get("statusUpdatedAt") != asked:
        raise _NotAnswered(_ASKS_ANOTHER)
    return pid, record


def _left(pid: int, record: dict) -> bool:
    """Claude took the answer: within 5 s its record left that question. It leaves "waiting" at once; a next
    question would be a new statusUpdatedAt."""
    for _ in range(20):
        time.sleep(0.25)
        now = resume.claude_session(pid)
        if not now or now.get("status") != "waiting" or now.get("statusUpdatedAt") != record.get("statusUpdatedAt"):
            return True
    return False


def answer_question(speaker: Speaker, yes: bool, asked: object) -> str:
    """The user's Yes or No, from the phone, to the permission prompt on that Claude's screen: "1" (Enter in a
    Cursor terminal, whose bridge sends no other key: the highlighted choice) for Yes, Escape for No.
    asked: the question the phone showed (its record's statusUpdatedAt, from question_of); another one up now is
    not answered. The record is read again just before the key; a question answered on the laptop in the moment
    between is the accepted race (then Yes types a stray "1", No's Escape stops the tool just allowed).
    "" when answered, else why not."""
    try:
        pid, record = _answerable(speaker, asked, "permission prompt", "Claude isn't asking for permission any more.")
    except _NotAnswered as why:
        return str(why)
    terminals = routing.desktop().terminals
    if not (terminals.press_keys(speaker.tab, "1") if yes else terminals.interrupt(speaker.tab)):
        return "I couldn't press the key in that terminal."
    log(HANDSFREE_LOG, f"answered claude {pid}'s permission prompt from the phone: {'yes' if yes else 'no'}")
    return "" if _left(pid, record) else "I pressed it, but Claude still shows the question."


# Claude's multiple-choice questions (its AskUserQuestion tool), measured on Claude Code 2.1.332: its record says
# "input needed" while they are on its screen; call/hooks/choices.sh kept them (CLAUDE_CHOICES) some 30 ms before
_CHOICES_WAIT = "input needed"
# Kept questions count only when written this long before the question came up (its record's statusUpdatedAt):
# older ones are an earlier question's, or another dialog's
_KEPT_BEFORE_MS = 10_000
# Choices a question may have: its "Type something" and "Chat about this" follow as n+1 and n+2, each one key
_MOST_CHOICES = 7


def _questions(given: object) -> list[dict]:
    """The questions as Claude's tool was given them, kept to what the card and the keys use: [{"question",
    "header", "multiSelect", "options": [{"label", "description"}]}]. [] when they are not in that shape (the tool
    changed): the question is then answered on the laptop, as any other dialog."""
    if not isinstance(given, list) or not given:
        return []
    kept = []
    for question in given:
        options = question.get("options") if isinstance(question, dict) else None
        if not isinstance(options, list) or not 1 <= len(options) <= _MOST_CHOICES \
                or not all(isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"].strip()
                           for o in options):
            return []
        kept.append({"question": str(question.get("question") or ""), "header": str(question.get("header") or ""),
                     "multiSelect": question.get("multiSelect") is True,
                     "options": [{"label": o["label"].strip(), "description": str(o.get("description") or "")}
                                 for o in options]})
    return kept


def _choices_asked(speaker: Speaker, tab: Tab) -> tuple[object, list[dict]]:
    """Which question this Claude shows with its multiple-choice tool (its record's statusUpdatedAt), and the
    questions in it (claude_choices). (None, []) when it shows none."""
    if speaker.agent != "claude":
        return None, []
    pid = routing.claude_pid(speaker, tab)
    record = resume.claude_session(pid) if pid else None
    if not record or resume.claude_waiting(pid, record) != _CHOICES_WAIT:
        return None, []
    kept = read_json(CLAUDE_CHOICES / f"{record.get('sessionId')}.json")
    at, asked = kept.get("at"), record.get("statusUpdatedAt")
    if not (isinstance(at, int) and isinstance(asked, int) and 0 <= asked - at <= _KEPT_BEFORE_MS):
        return None, []
    questions = _questions(kept.get("questions"))
    return (asked, questions) if questions else (None, [])


def claude_choices(speaker: Speaker, tab: Tab) -> list[dict]:
    """The questions this Claude asks on its screen with its multiple-choice tool, as its hook kept them:
    [{"question": "Pick a color", "header": "Color", "multiSelect": false, "options": [{"label": "Red",
    "description": "…"}, …]}, …]. [] when it asks none (or another dialog is up)."""
    return _choices_asked(speaker, tab)[1]


def _press_one(question: dict, chosen: object, terminals: Terminals, tab: Tab) -> list[Callable[[], bool]]:
    """The presses that answer one question (see _press_choices). Raises ValueError, saying why to the user."""
    from voice.desktop import cursor_term, tmux
    cursor = tab.owner == cursor_term.OWNER
    count = len(question["options"])
    name = question["header"] or question["question"]
    if not isinstance(chosen, list):
        raise ValueError(f"{name}: a pick is a list of choice numbers or your words.")
    numbers = [c for c in chosen if isinstance(c, int) and not isinstance(c, bool)]
    words = [" ".join(c.split()) for c in chosen if isinstance(c, str) and c.strip()]
    if len(numbers) + len(words) != len(chosen):
        raise ValueError(f"{name}: a pick is a choice's number or your words.")
    if any(not 1 <= number <= count for number in numbers) or len(set(numbers)) != len(numbers):
        raise ValueError(f"{name}: there are choices 1 to {count}, each picked once.")
    if len(words) > 1:
        raise ValueError(f"{name}: one typed answer at most.")
    if not question["multiSelect"]:
        if len(chosen) != 1:
            raise ValueError(f"{name}: pick one.")
        if words:  # Claude's "Type something": its digit opens the box (a paste alone goes there in a Cursor one)
            return [lambda: terminals.type_line(tab, words[0])] if cursor else \
                [lambda: terminals.press_keys(tab, str(count + 1)), lambda: terminals.type_line(tab, words[0])]
        if cursor and numbers[0] > 1:  # no digit there: the label typed, which Claude gets as the same answer
            label = question["options"][numbers[0] - 1]["label"]
            return [lambda: terminals.type_line(tab, label)]
        return [lambda: terminals.press_keys(tab, str(numbers[0]))]  # a Cursor one's Enter: "1" is highlighted
    if cursor:  # its ticks need digits and its Next needs Tab, neither of which the bridge sends
        raise ValueError(f"{name}: a question with several picks can't be answered in a Cursor terminal from here. "
                         "Answer it on the laptop.")
    if not chosen:
        raise ValueError(f"{name}: pick at least one.")
    if words and tab.owner != tmux.OWNER:  # only a paste reaches its box; elsewhere the words would be lost
        raise ValueError(f"{name}: typed words for a question with several picks go only into a tmux pane from "
                         "here. Answer it on the laptop.")
    presses = [lambda: terminals.press_keys(tab, "".join(map(str, numbers)))] if numbers else []
    if words:  # the paste ticks its box and leaves the highlight there: Tab goes to its Next, Enter moves on
        return [*presses,
                lambda: terminals.type_line(tab, words[0], enter=False),
                lambda: terminals.press_keys(tab, "\t\r")]
    return [*presses, lambda: terminals.press_keys(tab, "\t")]  # the highlight stays on its first choice: Tab moves on


def _press_choices(questions: list[dict], picks: object, terminals: Terminals, tab: Tab) -> list[Callable[[], bool]]:
    """The presses that answer Claude's questions with the user's picks, in order, as a person would at its screen
    (measured on Claude Code 2.1.332). Per question: a choice's digit, which moves on; or its "Type something"
    digit, then the words and Enter. A pick-several question: each choice's digit (a tick), then Tab; with words,
    those pasted into its box, then Tab and Enter. After the last question, "1" on the review screen it shows for
    several questions or a pick-several one. In a Cursor terminal, whose bridge sends only Enter, Escape and
    pasted words: Enter for a first choice, a choice's label pasted with Enter for another, the words pasted with
    Enter; pick-several questions are answered on the laptop.
    picks: one list per question of choice numbers (1-based) or typed words. The first question's "Chat about
    this" (its choice count + 2) alone, with no other picks, ends the questions there (Escape in a Cursor
    terminal). Raises ValueError, saying why to the user, before anything is pressed."""
    from voice.desktop import cursor_term
    if not isinstance(picks, list) or not picks or len(picks) > len(questions):
        raise ValueError(f"Send one pick list for each of Claude's {len(questions)} questions.")
    chat = len(questions[0]["options"]) + 2
    if picks[0] == [chat] and not any(picks[1:]):
        # Its digit, on a pick-one or a pick-several question alike (measured); Escape in a Cursor terminal, which
        # sends no digit: it declines the questions too, without the "wants to clarify"
        if tab.owner == cursor_term.OWNER:
            return [lambda: terminals.interrupt(tab)]
        return [lambda: terminals.press_keys(tab, str(chat))]
    if len(picks) != len(questions):
        raise ValueError(f"Send one pick list for each of Claude's {len(questions)} questions.")
    presses = [press for question, chosen in zip(questions, picks)
               for press in _press_one(question, chosen, terminals, tab)]
    if len(questions) > 1 or any(question["multiSelect"] for question in questions):
        presses.append(lambda: terminals.press_keys(tab, "1"))  # "1. Submit answers"
    return presses


def answer_choices(speaker: Speaker, picks: object, asked: object) -> str:
    """The user's picks for the questions Claude asks on its screen with its multiple-choice tool (claude_choices),
    from the phone's card or by voice, pressed there as the user would (_press_choices). asked: the question they
    answer (its record's statusUpdatedAt, as question_of sent it); another one up now is not answered. A press
    that fails part way leaves the rest unpressed, said so. "" when answered, else why not."""
    try:
        pid, record = _answerable(speaker, asked, _CHOICES_WAIT, "Claude isn't asking its question any more.")
        now, questions = _choices_asked(speaker, speaker.tab)
        if not questions:
            raise _NotAnswered("Claude's question can't be read, so nothing was pressed: answer it on the laptop.")
        if now != asked:  # its questions read after the record: they must still be the ones the user answers
            raise _NotAnswered(_ASKS_ANOTHER)
        presses = _press_choices(questions, picks, routing.desktop().terminals, speaker.tab)
    except (_NotAnswered, ValueError) as why:
        return str(why)
    for number, press in enumerate(presses):
        if number:
            time.sleep(KEY_SETTLE)  # its next question drawn before the next key
        if not press():
            log(HANDSFREE_LOG, f"claude {pid}'s question: press {number + 1} of {len(presses)} failed")
            return "I couldn't press the keys in that terminal." if not number else \
                "I couldn't press all the keys in that terminal: look at its screen, the question is half answered."
    log(HANDSFREE_LOG, f"answered claude {pid}'s question ({len(questions)} asked, {len(presses)} presses)")
    return "" if _left(pid, record) else "I pressed the keys, but Claude still shows the question."
