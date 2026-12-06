"""Words into a Cursor IDE chat without Cursor's debugging port, which its release builds refuse since 3.33
(2026-12-06): Henchline's bridge in the window pastes the words into that chat's box, and here the box is read back
and its Send button pressed through the desktop's accessibility bus (AT-SPI). No keys on the desktop, no window
raised or focused.

Cursor shows its page on that bus only when started with "force-renderer-accessibility": true in ~/.cursor/argv.json
(install.sh agents writes it). The page there carries no chat ids, so a chat's box is the one chat box holding
Cursor's focus right after the bridge focused that chat by its id, and nothing is sent unless that box reads back
the words. Focus inside Cursor moves to the chat's box for that time and is then given back to the editor,
terminal or text field that had it.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from voice.desktop import cursor_titled, typeable
from voice.desktop.cursor_cdp import CHAT_ID, FOCUS, SUBMIT_WAIT, same_words
from voice.state import HANDSFREE_LOG, log

ROUTE = "accessibility bus"  # this way of sending, for the log
BOX_CLASS = "aislash-editor-input"  # the chat's input box, as Cursor's page names it
# The box's own buttons, by the names Cursor gives them (its interface is English only)
SEND, STOP = "Send", "Stop"
BAR_CLASS = "full-input-box"  # a chat's input as a whole: its box and its buttons
FOCUSES = "activate"  # the action by which a text field takes focus, and does nothing else
NAME_BOX = "Chat name"  # the placeholder of the box Cursor's own rename opens
DEEPEST = 80  # levels of the page walked down from the window
PAGE_WITHIN = 12  # levels down from the window within which Cursor's own page is
BAR_ABOVE = 8  # levels up from a box within which its input's outer part is
BAR_DEEP = 16  # levels down from there within which its buttons are
FOCUS_WAIT = 2.0  # seconds for the box to take focus after the bridge asked
FOCUS_SETTLE = 0.3  # seconds for a focus change inside Cursor to reach the bus
CARET_WAIT = 0.5  # seconds for a caret move to show on the bus
PASTE_WAIT = 3.0  # seconds for pasted words to show in the box
NAME_WAIT = 5.0  # seconds for Cursor's name box to open, and to close once accepted
EMBEDDED = "\ufffc"  # stands for a child in a parent's text
UNSURE = ", and its words may still be in that chat's box"
NO_SEND = "Cursor shows no Send button for that chat, so nothing was sent"


class _Refused(Exception):
    """A send or rename that stops here; its text is the reason the user hears."""


def _atspi() -> Any:
    """The accessibility bus's bindings (apt's python3-gi and gir1.2-atspi-2.0), or None where they aren't
    installed."""
    try:
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except (ImportError, ValueError):
        return None
    return Atspi


def _children(node: Any) -> list[Any]:
    return [child for child in (node.get_child_at_index(i) for i in range(node.get_child_count()))
            if child is not None]


def _program(pid: int) -> str:
    """The program file a process runs, "" when it is gone or not the user's to read."""
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _cursors() -> set[int]:
    """The process ids of the Cursors that run a Henchline bridge: each bridge's own process (a window's
    extension host) and those above it that run the same program, of which one is the process the accessibility
    bus knows Cursor by. What started Cursor (a terminal, the desktop) runs another program and is left out."""
    from voice.desktop import cursor_bridge
    from voice.desktop.cursor_term import parent
    found: set[int] = set()
    for _, window in cursor_bridge.live_notes():
        pid = window.get("pid")
        program = _program(pid) if isinstance(pid, int) else ""
        while program and isinstance(pid, int) and pid > 1 and _program(pid) == program:
            found.add(pid)
            pid = parent(pid)
    return found


def _frames(app: Any, where: str, cursors: set[int]) -> list[Any]:
    """That application's windows titled as Cursor's for that workspace, when it is one of those Cursors. Any
    other program on the bus is asked nothing: the desktop's own shell took seven seconds to list its windows
    once (2026-12-06), and every look here would have waited for it. None for one that doesn't answer."""
    try:
        if app.get_process_id() not in cursors:  # answered by the bus itself, not by the program
            return []
        return [frame for frame in _children(app)
                if frame.get_role_name() == "frame" and cursor_titled(frame.get_name() or "", where)]
    except Exception:  # noqa: BLE001 - a program leaving the bus while it is asked
        return []


def _window(where: str) -> Any:
    """The one Cursor window for that workspace on the accessibility bus, read afresh; None when there is none,
    two, or no bus."""
    atspi = _atspi()
    if atspi is None or not where:
        return None
    desktop = atspi.get_desktop(0)
    desktop.clear_cache()  # this process may live for days: nothing remembered from the last look
    cursors = _cursors()
    found = [frame for app in _children(desktop) for frame in _frames(app, where, cursors)]
    return found[0] if len(found) == 1 else None


def _classes(node: Any) -> list[str]:
    return (node.get_attributes().get("class") or "").split()


def _under(node: Any, wanted: Callable[[Any], bool], deepest: int, depth: int = 0) -> list[Any]:
    """Every node at or under that one that wanted() says yes to, down to `deepest` levels; nothing under a
    wanted node is looked at."""
    if depth > deepest:
        return []
    if wanted(node):
        return [node]
    return [found for child in _children(node) for found in _under(child, wanted, deepest, depth + 1)]


def _on_page(window: Any, entry: bool = False, focused: bool = False) -> list[Any]:
    """The nodes of that window's page that are text fields (entry), hold focus (focused), or both. Asked of
    Cursor in one call where its page answers such a question: walking the page node by node took half a second
    with a long chat open, and more while an answer streamed (2026-12-06). Walked where it doesn't."""
    atspi = _atspi()
    for document in _under(window, lambda node: node.get_role_name() == "document web", PAGE_WITHIN)[:1]:
        collection = document.get_collection_iface()
        if collection is not None:
            match = atspi.CollectionMatchType
            rule = atspi.MatchRule.new(
                atspi.StateSet.new([atspi.StateType.FOCUSED] if focused else []), match.ALL, {}, match.ANY,
                [atspi.Role.ENTRY] if entry else [], match.ANY, [], match.ALL, False)
            try:
                return list(atspi.Collection.get_matches(
                    collection, rule, atspi.CollectionSortOrder.CANONICAL, 0, True))
            except Exception as error:  # noqa: BLE001 - the page can't answer after all: walked instead
                _unreadable("asking the page in one call", error)
    return _under(window, lambda node: (not entry or node.get_role_name() == "entry")
                  and (not focused or _focused(node)), DEEPEST)


def _boxes(window: Any, focused: bool = False) -> list[Any]:
    """Every chat input box in that window, or only those holding focus."""
    return [node for node in _on_page(window, entry=True, focused=focused) if BOX_CLASS in _classes(node)]


def _text(node: Any, upto: int | None = None) -> str:
    """A node's text with its children's in place (a box holds one paragraph per line), all of it or its first
    `upto` characters as the bus counts them: a child is one character there, whatever it holds."""
    iface = node.get_text_iface()
    if iface is None:
        return ""
    children, parts = iter(_children(node)), []
    for char in (_atspi().Text.get_text(iface, 0, -1) or "")[:upto]:
        if char != EMBEDDED:
            parts.append(char)
            continue
        child = next(children, None)
        if child is not None:
            parts.append(_text(child) + "\n")
    return "".join(parts)


def _text_to_caret(box: Any) -> str:
    """The box's text up to its caret: right after a paste, that is all the user's draft and the pasted words.
    Cursor may show a greyed suggestion behind the caret (3.18 did, 2026-12-06), which is in the box's text here
    but is not part of what Send sends. All of the text when no line of the box has the caret."""
    text, lines = _atspi().Text, []
    for line in _children(box):
        iface = line.get_text_iface()
        caret = text.get_caret_offset(iface) if iface is not None else -1
        if caret >= 0:
            return "".join(lines) + _text(line, caret)
        lines.append(_text(line) + "\n")
    return "".join(lines)


def _focused(node: Any) -> bool:
    return node.get_state_set().contains(_atspi().StateType.FOCUSED)


def _bar(box: Any) -> Any:
    """The part of the page that is that chat's input: its box and its buttons, and no other chat's."""
    around = box
    for _ in range(BAR_ABOVE):
        around = around.get_parent()
        if around is None:
            return None
        if BAR_CLASS in _classes(around):
            return around
    return None


def _says(control: Any) -> str:
    """What a box's button does now: SEND, STOP, or "" for any other."""
    return control.get_name() if control.get_name() in (SEND, STOP) else ""


def _controls(box: Any) -> list[Any] | None:
    """That box's own buttons that send or stop now; None when its part of the page isn't found (Cursor changed
    its page: nothing is known about that chat then)."""
    bar = _bar(box)
    if bar is None:
        return None
    return [button for button in _under(bar, lambda node: node.get_role_name() == "push button", BAR_DEEP)
            if _says(button)]


def _button(box: Any, name: str) -> Any:
    """That box's own Send or Stop control, or None while it shows none of that name."""
    return next((control for control in _controls(box) or [] if _says(control) == name), None)


def _press(control: Any, name: str) -> bool:
    """That button pressed, if it still says `name` at this moment."""
    action = control.get_action_iface()
    return _says(control) == name and action is not None and bool(action.do_action(0))


def _focused_box(where: str) -> Any:
    """The one chat box holding Cursor's focus in that window, else None."""
    window = _window(where)
    held = _boxes(window, focused=True) if window is not None else []
    return held[0] if len(held) == 1 else None


def _focus_holder(where: str) -> Any:
    """Whatever holds Cursor's focus in that window now (an editor, a terminal, a chat's box, a list), or None
    when nothing or more than one thing says it does, or the window can't be read just now. Never raises: where
    focus was is a courtesy to the user, never a reason not to send."""
    try:
        window = _window(where)
        held = _on_page(window, focused=True) if window is not None else []
        return held[0] if len(held) == 1 else None
    except Exception as error:  # noqa: BLE001 - a node gone mid-walk, a timeout: unknown
        _unreadable("reading what holds focus", error)
        return None


def _give_back_focus(where: str, holder: Any) -> None:
    """Cursor's focus back where it was before a send, when that place takes it by its own "activate" (an editor,
    a terminal, another chat's box, any text field: none of them is clicked, and the window isn't raised).
    Anything else (a file in the explorer, a button) could only be clicked, which would do more than focus it:
    focus then stays in the chat's box. Only while focus is still in a chat's box, where the send left it, or
    nowhere: a user who has gone somewhere else meanwhile is left there. Never raises: the send is over either way."""
    try:
        now = _focus_holder(where)  # None for "nothing holds focus" and for "couldn't be read": alike here
        if holder is None or (now is not None and (now == holder or BOX_CLASS not in _classes(now))):
            return
        action = holder.get_action_iface()
        names = [action.get_action_name(i) for i in range(action.get_n_actions())] if action is not None else []
        if FOCUSES in names:
            action.do_action(names.index(FOCUSES))
    except Exception as error:  # noqa: BLE001 - what held focus is gone, or the bus is
        _unreadable("giving focus back", error)


def _wait(seconds: float, done: Callable[[], Any]) -> Any:
    """What done() returns once it is truthy, asked every tenth of a second; its last answer after `seconds`."""
    until = time.monotonic() + seconds
    while True:
        got = done()
        if got or time.monotonic() >= until:
            return got
        time.sleep(0.1)


def _caret_to_end(box: Any) -> bool:
    """The caret after the last character of the box, so a paste lands behind a draft of the user's, and seen to
    be there: a caret left inside a draft would have the words pasted into its middle. An empty line reads as one
    line break, which the caret can't go behind: its end is its start."""
    lines = _children(box)
    last = lines[-1].get_text_iface() if lines else None
    if last is None:
        return False
    text = _atspi().Text
    end = len((text.get_text(last, 0, -1) or "").rstrip("\n"))
    return bool(text.set_caret_offset(last, end)) and bool(
        _wait(CARET_WAIT, lambda: text.get_caret_offset(last) == end))


def _select_all(box: Any) -> bool:
    iface, text = box.get_text_iface(), _atspi().Text
    return iface is not None and bool(text.add_selection(iface, 0, text.get_character_count(iface)))


def _page(where: str) -> Any:
    """That window, when Cursor shows its page in it (it does only when started with
    force-renderer-accessibility); else None."""
    window = _window(where)
    shown = window is not None and _under(window, lambda node: node.get_role_name() == "document web", PAGE_WITHIN)
    return window if shown else None


def _unreadable(what: str, error: Exception) -> None:
    """A question the bus couldn't answer is answered "unknown" to the caller, and noted here: a fault of
    Henchline's own would otherwise look like Cursor without its accessibility switch."""
    log(HANDSFREE_LOG, f"Cursor's accessibility bus, {what}: {type(error).__name__}: {error}")


def available(where: str) -> bool:
    """Cursor shows that window's page on the accessibility bus, and the bindings are installed. A window with no
    chat open still counts: the bridge opens the chat first."""
    try:
        return _page(where) is not None
    except Exception as error:  # noqa: BLE001 - the bus gone or the window closing: not available
        _unreadable("available", error)
        return False


def _working(boxes: list[Any]) -> bool | None:
    """Does any of those chat boxes show its Stop button? None when one of them can't be told (its part of the
    page isn't as expected) and none shows Stop: unsure counts as unknown, never as idle."""
    shown = [_controls(box) for box in boxes]
    if any(_says(control) == STOP for controls in shown for control in controls or []):
        return True
    return None if any(controls is None for controls in shown) else False


def generating(where: str) -> bool | None:
    """Does any chat box on that window's page show its Stop button (its chat is working)? None when the page
    can't be read. Only chats on screen have a box: one working in a tab behind another isn't seen here."""
    try:
        window = _page(where)
        return None if window is None else _working(_boxes(window))
    except Exception as error:  # noqa: BLE001 - unknown, as the caller reads None
        _unreadable("generating", error)
        return None


def focused_generating(where: str, chat: str) -> bool | None:
    """That chat's box focused by the bridge and seen to hold Cursor's focus: does it show its Stop button (the
    chat is working)? None when focus couldn't be proven or the page can't be read. Held under FOCUS by the
    caller."""
    try:
        box = _focus(where, chat)
        return None if box is None else _working([box])
    except _Refused:
        return None
    except Exception as error:  # noqa: BLE001 - unknown, as the caller reads None
        _unreadable("focused_generating", error)
        return None


def _ask(chat: str, request: dict) -> None:
    """One request to the bridge in that chat's window; its refusal ends the send or rename with its reason (an
    older bridge is named as that: it answers what it doesn't know with "not a chat id")."""
    from voice.desktop import cursor_bridge
    if not cursor_bridge.window_runs(chat, cursor_bridge.KEYLESS):
        raise _Refused("its Cursor window runs an older Henchline bridge: run ./install.sh agents, then Reload "
                       "Window in it")
    answer = cursor_bridge.ask_window(chat, request)
    if not answer:
        raise _Refused(answer.why or f"the bridge didn't answer {next(iter(request))}")


def _focus(where: str, chat: str) -> Any:
    """That chat's box, focused by the bridge and seen to hold focus; None when it didn't take it. A box that
    held focus already may be another chat's the user is in, read before the change reached the bus: it counts
    only when it still holds focus FOCUS_SETTLE later."""
    was = _focused_box(where)
    _ask(chat, {"focus": chat})

    def held() -> Any:
        box = _focused_box(where)
        if box is None or was is None or box != was:
            return box
        time.sleep(FOCUS_SETTLE)
        return box if _focused_box(where) == box else None
    return _wait(FOCUS_WAIT, held)


def _put_back(where: str, chat: str, before: str) -> str:
    """The box as it was before Henchline wrote in it, as far as that goes: a refused message must not ride along
    with the next. The whole box is selected and the draft pasted over it as plain text (one space when there was
    none: an empty paste does nothing). "" when done, else UNSURE for the user to hear."""
    try:
        box = _focus(where, chat)
        if box is None or not _select_all(box):
            return UNSURE
        _ask(chat, {"paste": chat, "text": before.strip() or " "})
        return "" if _wait(PASTE_WAIT, lambda: (held := _focused_box(where)) is not None
                           and same_words(_text_to_caret(held), before)) else UNSURE
    except Exception as error:  # noqa: BLE001 - a refusal is being told already: this adds to it, never replaces it
        _unreadable("putting a box back", error)
        return UNSURE


def _taken(where: str, chat: str, box: Any, sent: str) -> bool | None:
    """After Send was pressed on `box`: True once that chat's box is read and no longer holds what was sent (the
    user may type there again at once), False when it still held it at the last look within SUBMIT_WAIT, None
    when it couldn't be read then (focus gone and not regained, the bridge or the bus not answering)."""
    until = time.monotonic() + SUBMIT_WAIT
    while True:
        try:
            now = _focused_box(where)
            if now != box:  # Cursor may draw the box anew once it has taken the words, or the user left it
                now = _focus(where, chat)
            holds = None if now is None else same_words(_text_to_caret(now), sent)
        except Exception as error:  # noqa: BLE001 - not read this time; said as "couldn't see" if it stays so
            _unreadable("after Send", error)
            holds = None
        if holds is False:
            return True
        if time.monotonic() >= until:
            return None if holds is None else False
        time.sleep(0.1)


def _write(where: str, chat: str, box: Any, before: str, words: str) -> tuple[Any, Any]:
    """The words pasted behind `before` in that chat's box: the box that reads them back, and its Send button.
    One box from there on: the one that read back the words is the one whose Send is pressed."""
    _ask(chat, {"paste": chat, "text": words})

    def holding() -> Any:
        held = _focused_box(where)
        return held if held is not None and same_words(_text_to_caret(held), before + words) else None
    box = _wait(PASTE_WAIT, holding)
    if box is None:
        raise _Refused("the words didn't land in that chat's box, so nothing was sent")
    send = _button(box, SEND)
    if send is None:
        raise _Refused(NO_SEND)
    return box, send


def _interrupting(chat: str, on: bool) -> None:
    """While on, a message sent in that chat's Cursor stops the turn the chat is working on and goes out at once
    (the bridge sets Cursor's own setting for new messages, and puts the user's value back when asked to, or by
    itself after ten seconds). Turning it on may refuse; turning it off never raises."""
    if on:
        _ask(chat, {"interrupting": True})
        return
    try:
        _ask(chat, {"interrupting": False})
    except Exception as error:  # noqa: BLE001 - the bridge puts it back by itself
        _unreadable("ending a send-now", error)


def _send(where: str, chat: str, message: str, urgent: bool) -> str:
    """FOCUS is held throughout: about 15 s when every wait runs out and the box has to be put back."""
    box = _focus(where, chat)
    if box is None:
        return "that chat's box didn't take focus in Cursor"
    # "Send now" for a chat that is working: its Send stops the turn and sends, instead of queueing behind it.
    # (A box whose buttons can't be found shows no Stop here either: its send is then a plain one.)
    interrupt = urgent and _button(box, STOP) is not None
    if not _caret_to_end(box):
        return "I couldn't put the caret behind what is in that chat's box, so nothing was written"
    before = _text_to_caret(box)
    # A draft of the user's stays in front, a space apart
    words = (" " if before.strip() else "") + message.strip()
    try:
        try:
            box, send = _write(where, chat, box, before, words)
            if interrupt:
                _interrupting(chat, True)
        except _Refused as refused:  # the words may be in the box (a paste whose answer was lost, too)
            return str(refused) + _put_back(where, chat, before)
        except Exception as error:  # noqa: BLE001 - likewise: they come out before the fault is told
            _unreadable("sending", error)
            return (f"Cursor's accessibility bus failed before the words were sent ({type(error).__name__})"
                    + _put_back(where, chat, before))
        try:
            if not _press(send, SEND):
                return NO_SEND + _put_back(where, chat, before)
        except Exception as error:  # noqa: BLE001 - the press may have reached Cursor all the same: the box tells
            _unreadable("pressing Send", error)
        # Send is pressed: from here the box is put back only when it is seen to hold the words still
        took = _taken(where, chat, box, before + words)
    finally:
        if interrupt:
            _interrupting(chat, False)
    if took:
        return ""
    if took is None:
        return "Send was pressed, but I couldn't see whether Cursor took the words: look before sending them again"
    return "Cursor didn't take the Send, so nothing was sent" + _put_back(where, chat, before)


def send(where: str, chat: str, message: str, urgent: bool = False) -> str:
    """The words pasted into that chat's box by the bridge, read back here and sent with the box's own Send
    button: "" when Cursor took them, else why not. The box is then put back as it was (as plain text, and with a
    lone space where it was empty), or the reason says its words may still be there. The chat must already be
    open in its window (the bridge's open_chat). urgent: "send now", a working chat's turn is stopped by the
    send itself (Cursor's own "stop and send"), where a plain send waits its turn as Cursor is set to. Afterwards
    Cursor's focus is given back to where it was (see _give_back_focus). Never raises: a delivery that fails
    says why."""
    if not CHAT_ID.fullmatch(chat):
        return "not a chat id"
    try:
        with FOCUS:
            holder = _focus_holder(where)
            try:
                return _send(where, chat, typeable(message), urgent)
            finally:  # the user's place in Cursor, as they left it
                _give_back_focus(where, holder)
    except _Refused as refused:
        return str(refused)
    except Exception as error:  # noqa: BLE001 - the bus or the window gone before anything was pasted
        _unreadable("sending", error)
        return f"Cursor's accessibility bus: {str(error) or type(error).__name__}"


def _name_box(where: str) -> Any:
    """Cursor's "Chat name" box in that window while it is open and holds focus, else None."""
    window = _window(where)
    if window is None:
        return None
    named = [node for node in _on_page(window, entry=True, focused=True)
             if node.get_attributes().get("placeholder") == NAME_BOX]
    return named[0] if len(named) == 1 else None


def _rename(where: str, chat: str, name: str) -> str:
    _ask(chat, {"rename": chat, "name": name})
    if _wait(NAME_WAIT, lambda: _name_box(where)) is None:
        return "Cursor's name box didn't open"
    try:
        # Pasted only now that the name box is seen to hold focus: a paste goes wherever focus is
        _ask(chat, {"name_box": "paste", "name": name})
        if not _wait(PASTE_WAIT, lambda: (box := _name_box(where)) is not None and _text(box) == name):
            return "the name didn't land in Cursor's box"
        _ask(chat, {"name_box": "accept"})
        return "" if _wait(NAME_WAIT, lambda: _name_box(where) is None) else "Cursor didn't take the name"
    finally:  # never left open for the user's next keys: closed with the name as it was
        if _name_box(where) is not None:
            _ask(chat, {"name_box": "close"})


def rename(where: str, chat: str, name: str) -> str:
    """A chat renamed through Cursor's own "Chat name" box: the bridge opens it, it is seen here to hold focus,
    then the bridge pastes the name over the old one, it is read back, and the box is accepted. "" when done,
    else why not; then the box is closed with the name as it was. Never raises."""
    try:
        with FOCUS:  # a delivery moving focus meanwhile would close the box, or get the name
            return _rename(where, chat, name)
    except _Refused as refused:
        return str(refused)
    except Exception as error:  # noqa: BLE001 - said, not raised
        _unreadable("renaming", error)
        return f"renaming failed ({str(error) or type(error).__name__})"
