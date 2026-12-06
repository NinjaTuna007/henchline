// Henchline's bridge inside Cursor: each window listens on a private Unix socket and takes a few requests about
// one agent chat, by its id: {"open"} brings it to the front (Cursor's composer.openComposer), {"stop"} stops what
// it's doing (composer.cancelComposerStep), {"model", "config"} sets its model
// (cursorai.action.switchToModelSlug), {"rename", "name"} opens Cursor's name box for it (composer.renameChat).
// Since 0.3.0, {"focus"} puts Cursor's own focus in that chat's input box (composer.focusComposer),
// {"paste", "text"} pastes the words there through the clipboard, whose text is put back, and {"name_box"} pastes
// a name into the open name box, accepts or closes it. Since 0.4.0, {"interrupting"} has Cursor's Send stop a
// working turn for the moment of a "send now". Nothing here sends a chat's words:
// Cursor sends a follow-up only from its box, so Henchline reads the box back and presses its Send button through
// the accessibility bus (or, where Cursor still opens its debugging port, writes and sends through that).
// Since 0.2.0, also about this window's own terminals (an agent CLI started in Cursor's terminal panel):
// {"terminals"} lists them (their top process's pid, and since 0.2.2 which one is the window's active terminal and
// which are hidden), and {"type"}, {"enter"}, {"escape"} write into one, but only while the program Henchline
// names (pid and start time) is in front of it, checked here right before each write. A shell or any other program
// in front: nothing is written. The words go as one bracketed paste with its control characters taken out, then
// Enter, as tmux types them.
// And {"run"} types one command line into a terminal whose shell itself is in front, waiting for a command (an
// agent on this computer asked for it with `handsfree cursor-run`; the user's spoken or phone words never come
// this way). Anything running in that terminal: nothing is written.
// The socket and its note are only the user's (0700 folder, 0600 files), under ~/.local/state/ptt/cursor-bridge/.
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const vscode = require("vscode");

const DIR = path.join(os.homedir(), ".local/state/ptt/cursor-bridge");
const CHAT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const VERSION = require("./package.json").version;
const LINE = 4096;  // bytes: one short line is all a request about a chat ever takes
const TYPE_LINE = 1 << 20;  // bytes of a {"type"} request's line, which carries the words
const RUN_LINE = 16384;  // bytes of a {"run"} request's line: one command
const RUN_MOST = 2048;  // characters in that command
const PROMPT_SETTLE = 2000;  // ms a shell may take to be back at its prompt after Ctrl+C
const NOT_A_LINE = /[\x00-\x1f\x7f-\x9f]/;  // a command with any of these (a newline, a tab, ESC) isn't one plain line
const NOT_A_LINE_ALL = new RegExp(NOT_A_LINE.source, "g");  // every one of them, to take out of a name
// Control characters a terminal or a TUI would act on instead of showing: C0 except tab and newline, DEL, and C1.
// ESC above all: "ESC[201~" would end the paste early and type the rest as keys
const CONTROLS = /[\x00-\x08\x0b-\x1f\x7f\x80-\x9f]/g;
let server = null;
let files = [];

// Cursor's stop and model commands act on its selected chat: the most recently focused of those open. Asked with
// {"focused": true}, Henchline has just focused this chat's box and seen a chat box hold focus, so it is the
// selected one wherever its pane is; then it need only be open. Without
// that, the old rule: the chat must be the last listed (refuses a chat in the left pane, never the wrong one).
async function actsOn(chat, focused) {
  if (!focused) await vscode.commands.executeCommand("composer.openComposer", chat);
  const selected = await vscode.commands.executeCommand("composer.getOrderedSelectedComposerIds");
  const listed = Array.isArray(selected) ? selected : [];
  return { ok: focused ? listed.includes(chat) : listed[listed.length - 1] === chat, selected };
}

// /proc/<pid>/stat after the program's name: [state, ppid, pgrp, session, tty, tpgid, …, starttime at 19]
function stat(pid) {
  try {
    const text = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    return text.slice(text.lastIndexOf(")") + 2).split(" ");
  } catch (_) {
    return null;
  }
}

function whole(n) {
  return Number.isSafeInteger(n) && n > 0;
}

// The terminal's shell, the program in front of it and the agent are still the ones Henchline checked: the shell
// (same start time) has that program's process group in front; the agent (same start time) is in that group and is
// that program or its child; and nothing else in that group reads the terminal (an editor the agent opened, say).
// "" when so, else why. Asked right before every write.
function stillInFront(check) {
  const shell = stat(check.shell);
  if (!shell || shell[19] !== String(check.shell_born)) return "that terminal's shell is gone";
  if (shell[5] !== String(check.front)) return "another program is in front";
  const front = stat(check.front);
  if (!front || front[19] !== String(check.front_born)) return "another program is in front";
  const agent = stat(check.agent);
  if (!agent || agent[19] !== String(check.agent_born) || agent[2] !== String(check.front) ||
      (check.agent !== check.front && agent[1] !== String(check.front))) {
    return "the agent isn't in front of that terminal any more";
  }
  return readerIn(check.shell, check.front, [check.front, check.agent],
                  "another program the agent started is reading that terminal");
}

// Another process of that process group (but those named) reads the shell's terminal: `why` when so, "" when not
function readerIn(shellPid, group, known, why) {
  let line;
  try { line = fs.readlinkSync(`/proc/${shellPid}/fd/0`); } catch (_) { return "that terminal can't be checked"; }
  let pids = [];
  try { pids = fs.readdirSync("/proc"); } catch (_) { return "that terminal can't be checked"; }
  for (const name of pids) {
    if (!/^\d+$/.test(name)) continue;
    const pid = Number(name);
    if (known.includes(pid)) continue;
    const other = stat(pid);
    if (!other || other[2] !== String(group)) continue;
    let input = "";
    try { input = fs.readlinkSync(`/proc/${pid}/fd/0`); } catch (_) { continue; }
    if (input === line) return why;
  }
  return "";
}

// A terminal's top program by its name (/proc/<pid>/comm): a shell, or something started as the terminal itself
const SHELLS = new Set(["bash", "zsh", "fish", "sh", "dash", "ksh", "mksh", "tcsh", "csh"]);
function programOf(pid) {
  try { return fs.readFileSync(`/proc/${pid}/comm`, "utf8").trim(); } catch (_) { return ""; }
}

// Where a shell sleeps while it waits at its prompt for a key (bash's readline, zsh and fish poll the terminal).
// A shell running a loop or a builtin between commands also leads the foreground group, but isn't asleep there
// (a builtin `read` sleeps there too: the Ctrl+C below ends it, and the second check then finds the prompt)
const PROMPT_WAITS = new Set(["n_tty_read", "wait_woken", "poll_schedule_timeout", "do_select", "do_sys_poll",
  "ep_poll"]);
function atPrompt(pid, fields) {
  let wchan = "";
  try { wchan = fs.readFileSync(`/proc/${pid}/wchan`, "utf8").trim().split(".")[0]; } catch (_) { return false; }
  return fields[0] === "S" && PROMPT_WAITS.has(wchan);
}

// Any other process in that process group (a job started with job control off stays in the shell's group, and
// one that opens /dev/tty itself would read the line): its pid, else 0
function otherInGroup(group) {
  let pids = [];
  try { pids = fs.readdirSync("/proc"); } catch (_) { return -1; }
  for (const name of pids) {
    if (!/^\d+$/.test(name) || Number(name) === group) continue;
    const other = stat(Number(name));
    if (other && other[2] === String(group)) return Number(name);
  }
  return 0;
}

// The terminal's shell (same start time) is in front of it itself and waits at its prompt: it leads its process
// group, that group is the terminal's foreground, nothing else is in that group, and the shell sleeps waiting for
// a key. "" when so, else why. Asked right before every write of a {"run"}.
function shellWaiting(check) {
  const shell = stat(check.shell);
  if (!shell || shell[19] !== String(check.shell_born)) return "that terminal's shell is gone";
  if (!SHELLS.has(programOf(check.shell))) return "that terminal's top program isn't a shell";
  const busy = "something is running in that terminal: its shell isn't waiting for a command";
  if (shell[2] !== String(check.shell) || shell[5] !== String(check.shell)) return busy;
  if (otherInGroup(check.shell) !== 0) return "another program is running in that terminal's shell";
  if (!atPrompt(check.shell, shell)) return busy;
  return "";
}

// {"run": {shell, shell_born, text}}: the answer to send back
function runRequest(check) {
  if (!check || !whole(check.shell) || !whole(check.shell_born)) {
    return Promise.resolve({ ok: false, why: "not a terminal check" });
  }
  const text = check.text;
  if (typeof text !== "string" || !text.trim() || text.length > RUN_MOST || NOT_A_LINE.test(text)) {
    return Promise.resolve({ ok: false, why: "not one plain command line" });
  }
  return oneAtATime(check.shell, () => runCommand(check));
}

async function runCommand(check) {
  const terminal = await terminalOf(check.shell);
  if (!terminal) return { ok: false, why: "that terminal isn't in this window" };
  let why = shellWaiting(check);
  if (why) return { ok: false, why };
  // Ctrl+C first, to the shell alone: a line half typed at its prompt (or an open quote) is dropped, not run
  // together with this command, and a vi-mode prompt is back in insert mode, so the line isn't taken as vi
  // commands. Cursor's own "run a command in a terminal" does the same
  terminal.sendText("\x03", false);
  // The shell redraws its prompt after Ctrl+C, and a prompt that runs programs (a git status) has them in its
  // group for a moment: the line goes once the shell waits alone again, within PROMPT_SETTLE (+100 ms)
  for (let waited = 0; ; waited += 100) {
    await pause(100);
    why = shellWaiting(check);
    if (!why) break;
    if (waited >= PROMPT_SETTLE) return { ok: false, why: why + ": nothing was typed but Ctrl+C" };
  }
  terminal.sendText(check.text + "\r", false);
  return { ok: true };
}

function validCheck(check) {
  return check && whole(check.shell) && whole(check.shell_born) && whole(check.front) && whole(check.front_born) &&
    whole(check.agent) && whole(check.agent_born);
}

function withinASecond(promise) {
  return Promise.race([Promise.resolve(promise), new Promise((resolve) => setTimeout(() => resolve(undefined), 1000))]);
}

// This window's terminals that run on this computer as processes: pseudoterminals (an extension's own) have none,
// and a remote window's pids are another computer's. Each says whether it is this window's active terminal (the
// one its terminal panel shows, or showed last) and whether it is hidden: started hidden from the user, so it
// isn't in the panel's list at all (Cursor's own agent starts its shells so, and brings them back after a restart)
async function localTerminals() {
  if (vscode.env.remoteName) return [];
  const found = [];
  const active = vscode.window.activeTerminal;
  for (const terminal of vscode.window.terminals) {
    const options = terminal.creationOptions || {};
    if (options.pty) continue;
    let pid;
    try { pid = await withinASecond(terminal.processId); } catch (_) { pid = undefined; }
    if (whole(pid)) {
      found.push({ pid, name: String(terminal.name || ""), active: terminal === active,
                   hidden: options.hideFromUser === true });
    }
  }
  return found;
}

async function terminalOf(shell) {
  if (vscode.env.remoteName) return undefined;
  for (const terminal of vscode.window.terminals) {
    if ((terminal.creationOptions || {}).pty) continue;
    let pid;
    try { pid = await withinASecond(terminal.processId); } catch (_) { pid = undefined; }
    if (pid === shell) return terminal;
  }
  return undefined;
}

function pause(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// ms for Cursor to take a paste in before the clipboard gets its own text back. A paste Cursor takes later than
// this would paste that text instead: Henchline reads the box back before anything is sent or accepted, and
// puts the box back when it doesn't hold the words
const PASTE_SETTLE = 300;

// Clipboard pastes run one after another: two would paste each other's words
let pasting = Promise.resolve();

// The words pasted where Cursor's focus is, and the clipboard's own text put back (a copied picture or file is
// not text and is lost: an extension can read and write the clipboard's text only). Answered once Cursor has the
// paste command; the clipboard is put back PASTE_SETTLE later, and the next paste waits for that
function pasted(text) {
  let asked;
  const sent = new Promise((resolve, reject) => { asked = { resolve, reject }; });
  const whole = async () => {
    let mine;  // the clipboard's own text, once read: only then is there something to put back
    try {
      mine = await vscode.env.clipboard.readText();
      await vscode.env.clipboard.writeText(text);
      await vscode.commands.executeCommand("editor.action.clipboardPasteAction");
      asked.resolve();
      await pause(PASTE_SETTLE);
    } catch (e) {
      asked.reject(e);  // (after the paste was answered this does nothing)
    } finally {
      if (mine !== undefined) await vscode.env.clipboard.writeText(mine);
    }
  };
  pasting = pasting.then(whole, whole).then(() => {}, () => {});
  return sent;
}

// {"interrupting": true}: until {"interrupting": false}, a message sent in this Cursor stops the turn its chat is
// working on and goes out at once: Cursor's own setting for new messages, set to "stop-and-send" at the user's
// level, with the user's own value remembered. Cursor has no command for "send now", and the button for it shows
// only under the mouse; its Send button does what this setting says. The user's value is put back when asked,
// by itself after INTERRUPTING_MOST (Henchline asks within a second or two), and when a bridge starts and finds
// it still remembered (its window was reloaded in between)
const NEW_MESSAGES = "cursor.composer.queueMessageDefaultBehavior";
const INTERRUPTS = "stop-and-send";
const INTERRUPTING_MOST = 10000;  // ms
const REMEMBERED = "henchline.newMessagesBefore";  // {own: the user's value, or null for none set}
let memory = null;  // the extension's own storage, across windows and restarts
let givingUp = null;

async function interrupting(on) {
  const settings = vscode.workspace.getConfiguration();
  const now = settings.inspect(NEW_MESSAGES) || {};
  const again = () => {
    givingUp = setTimeout(() => { interrupting(false).then(undefined, () => {}); }, INTERRUPTING_MOST);
  };
  if (!on) {
    clearTimeout(givingUp);
    const before = memory.get(REMEMBERED);
    if (before) {
      try {
        await settings.update(NEW_MESSAGES, before.own === null ? undefined : before.own,
                              vscode.ConfigurationTarget.Global);
      } catch (e) {
        // (settings.json open with unsaved edits, say.) The value stays remembered and is tried again, here
        // after INTERRUPTING_MOST and by the next bridge to start
        again();
        throw e;
      }
      await memory.update(REMEMBERED, undefined);
    }
    return { ok: true };
  }
  if (now.defaultValue === undefined) {
    return { ok: false, why: "this Cursor has no stop-and-send for new messages" };  // before 3.25 or so
  }
  const here = now.workspaceFolderValue !== undefined ? now.workspaceFolderValue : now.workspaceValue;
  if (here !== undefined && here !== INTERRUPTS) {
    // The user's level, which is all that is written here, wouldn't be what Cursor goes by in this window
    return { ok: false, why: "this workspace's own settings say what a new message does" };
  }
  if (now.globalValue === INTERRUPTS && !memory.get(REMEMBERED)) {
    // Already so: the user's own choice, or another window's bridge mid-send whose note hasn't reached this
    // one. Nothing to write and nothing to remember: remembering it would make it the value to put back
    return { ok: true };
  }
  const mine = !memory.get(REMEMBERED);
  if (mine) await memory.update(REMEMBERED, { own: now.globalValue === undefined ? null : now.globalValue });
  try {
    await settings.update(NEW_MESSAGES, INTERRUPTS, vscode.ConfigurationTarget.Global);
  } catch (e) {
    // Nothing was changed, so nothing is to be put back later (a value left remembered would one day be
    // written over whatever the user has set since)
    if (mine) await memory.update(REMEMBERED, undefined);
    throw e;
  }
  clearTimeout(givingUp);
  again();
  return { ok: true };
}

// {"paste": chat, "text"}: focus goes to that chat's box in the same breath as the paste, so the words can't land
// where the user's focus was a moment before (a file, a terminal). Cursor's focus command says yes to any id, so
// the chat must be one this window has open
async function pasteInto(chat, text) {
  const words = text.replace(/\r\n?/g, "\n").replace(CONTROLS, "");
  // (a lone space is words: pasted over a whole selected box, it is how Henchline empties it again)
  if (!words) return { ok: false, why: "no words" };
  await vscode.commands.executeCommand("composer.focusComposer", chat);
  const open = await vscode.commands.executeCommand("composer.getOrderedSelectedComposerIds");
  if (!Array.isArray(open) || !open.includes(chat)) return { ok: false, why: "that chat isn't open in this window" };
  await pasted(words);
  return { ok: true };
}

// {"name_box": "paste", "name"}, {"name_box": "accept"}, {"name_box": "close"}: Cursor's "Chat name" box, which
// {"rename"} opened. Henchline asks for the paste only once it has seen that box hold focus (a paste goes wherever
// focus is, and nothing here can see where that is), reads the name back, and then asks to accept
async function nameBox(step, name) {
  if (step === "paste") {
    const line = typeof name === "string" ? name.replace(NOT_A_LINE_ALL, " ").trim() : "";
    if (!line || line.length > 120) return { ok: false, why: "no name given" };
    await pasted(line);
  } else if (step === "accept") {
    await vscode.commands.executeCommand("workbench.action.acceptSelectedQuickOpenItem");
  } else if (step === "close") {
    await vscode.commands.executeCommand("workbench.action.closeQuickOpen");
  } else {
    return { ok: false, why: "not a name box step" };
  }
  return { ok: true };
}

// Requests for one terminal run one after another: two messages' pastes and Enters never interleave
const queues = new Map();
function oneAtATime(shell, work) {
  const next = (queues.get(shell) || Promise.resolve()).then(work, work);
  const settled = next.then(() => {}, () => {});
  queues.set(shell, settled);
  settled.then(() => { if (queues.get(shell) === settled) queues.delete(shell); });
  return next;
}

// One of {"type"}, {"enter"}, {"escape"}: the answer to send back
function terminalRequest(asked) {
  const kind = ["type", "enter", "escape"].find((k) => asked[k] !== undefined);
  const check = asked[kind];
  if (!validCheck(check)) return Promise.resolve({ ok: false, why: "not a terminal check" });
  return oneAtATime(check.shell, () => writeTerminal(kind, check));
}

async function writeTerminal(kind, check) {
  if (kind === "type" && typeof check.text !== "string") return { ok: false, why: "no words" };
  const terminal = await terminalOf(check.shell);
  if (!terminal) return { ok: false, why: "that terminal isn't in this window" };
  let why = stillInFront(check);
  if (why) return { ok: false, why };
  if (kind === "escape") { terminal.sendText("\x1b", false); return { ok: true }; }
  if (kind === "enter") { terminal.sendText("\r", false); return { ok: true }; }
  const words = check.text.replace(/\r\n?/g, "\n").replace(CONTROLS, "");
  terminal.sendText("\x1b[200~" + words + "\x1b[201~", false);
  if (check.enter !== true) return { ok: true };
  await pause(words.length > 2048 ? 300 : 150);  // the agent takes the paste in before its Enter
  why = stillInFront(check);
  if (why) return { ok: false, why: why + ": the words were written but not sent" };
  terminal.sendText("\r", false);
  return { ok: true };
}

function activate(context) {
  memory = context.globalState;
  interrupting(false).then(undefined, () => {});  // a value left set by a window that was reloaded mid-send
  fs.mkdirSync(DIR, { recursive: true, mode: 0o700 });
  const base = path.join(DIR, String(process.pid));
  const sock = base + ".sock";
  try { fs.unlinkSync(sock); } catch (_) {}
  server = net.createServer((conn) => {
    const chunks = [];
    let size = 0;
    let handled = false;  // one request per connection: whatever follows its line is ignored
    conn.on("data", async (chunk) => {
      if (handled) return;
      chunks.push(chunk);
      size += chunk.length;
      const head = chunks[0].toString("latin1", 0, 7);
      const wordy = head === '{"type"' || head === '{"paste';  // the two requests that carry words
      if (size > (wordy ? TYPE_LINE : head.startsWith('{"run"') ? RUN_LINE : LINE)) {
        handled = true;
        conn.destroy();
        return;
      }
      if (!chunk.includes(10)) return;
      handled = true;
      const buffered = Buffer.concat(chunks).toString("utf8");  // whole, so no character is cut between chunks
      let answer;
      try {
        const asked = JSON.parse(buffered.split("\n")[0]);
        if (asked && asked.terminals === true) {
          conn.end(JSON.stringify({ ok: true, version: VERSION, terminals: await localTerminals() }) + "\n");
          return;
        }
        if (asked && asked.run !== undefined) {
          conn.end(JSON.stringify(await runRequest(asked.run)) + "\n");
          return;
        }
        if (asked && (asked.type !== undefined || asked.enter !== undefined || asked.escape !== undefined)) {
          conn.end(JSON.stringify(await terminalRequest(asked)) + "\n");
          return;
        }
        if (typeof asked.commands === "string" && /^[a-z]{2,20}$/i.test(asked.commands)) {
          // Which of Cursor's commands an extension can reach that name a word ("model", "rename"): to find a way
          // to do something from the phone. Their names only: nothing is run
          const word = asked.commands.toLowerCase();
          const all = await vscode.commands.getCommands(true);
          conn.end(JSON.stringify({ ok: true, commands: all.filter((c) => c.toLowerCase().includes(word)) }) + "\n");
          return;
        }
        if (typeof asked.stop === "string" && CHAT_ID.test(asked.stop)) {
          // The phone's stop button: that chat stops what it's doing, as its own stop button does
          // Cursor's stop takes no chat id and works on the selected chat, which must be this one
          const check = await actsOn(asked.stop, asked.focused === true);
          if (!check.ok) {
            conn.end(JSON.stringify({ ok: false, why: "another chat is selected", selected: check.selected }) + "\n");
            return;
          }
          await vscode.commands.executeCommand("composer.cancelComposerStep");
          conn.end(JSON.stringify({ ok: true }) + "\n");
          return;
        }
        if (typeof asked.model === "string" && CHAT_ID.test(asked.model) && asked.config && typeof asked.config.modelId === "string") {
          // A chat's model, by Cursor's own "Switch to Model Slug": it sets the selected chat's model and, as a
          // change made in Cursor itself does, the default for new chats
          const check = await actsOn(asked.model, asked.focused === true);
          if (!check.ok) {
            conn.end(JSON.stringify({ ok: false, why: "another chat is selected", selected: check.selected }) + "\n");
            return;
          }
          const config = { modelId: String(asked.config.modelId), params: Array.isArray(asked.config.params) ? asked.config.params : [] };
          await vscode.commands.executeCommand("cursorai.action.switchToModelSlug", { modelIdWithParams: JSON.stringify(config) });
          conn.end(JSON.stringify({ ok: true }) + "\n");
          return;
        }
        if (typeof asked.interrupting === "boolean") {
          conn.end(JSON.stringify(await interrupting(asked.interrupting)) + "\n");
          return;
        }
        if (typeof asked.focus === "string" && CHAT_ID.test(asked.focus)) {
          await vscode.commands.executeCommand("composer.focusComposer", asked.focus);
          conn.end(JSON.stringify({ ok: true }) + "\n");
          return;
        }
        if (typeof asked.paste === "string" && CHAT_ID.test(asked.paste) && typeof asked.text === "string") {
          conn.end(JSON.stringify(await pasteInto(asked.paste, asked.text)) + "\n");
          return;
        }
        if (typeof asked.rename === "string" && CHAT_ID.test(asked.rename) && typeof asked.name === "string" &&
            asked.name.trim().length > 0 && asked.name.length <= 120) {
          // The phone's /rename for an editor chat: Cursor's own rename, given the chat
          // It opens Cursor's own "Chat name" box and waits there: not awaited, Henchline has the box filled in
          // ({"name_box"} below, or through the debugging port)
          vscode.commands.executeCommand("composer.renameChat", asked.rename).then(undefined, () => {});
          conn.end(JSON.stringify({ ok: true }) + "\n");
          return;
        }
        if (typeof asked.name_box === "string") {
          conn.end(JSON.stringify(await nameBox(asked.name_box, asked.name)) + "\n");
          return;
        }
        if (typeof asked.open !== "string" || !CHAT_ID.test(asked.open)) throw new Error("not a chat id");
        await vscode.commands.executeCommand("composer.openComposer", asked.open);
        // The chat words will be typed into must be the selected one now (Henchline picked this window by the
        // chat's transcript; a chat in another window, or focus moved, says no)
        // (Cursor lists every chat open side by side, in pane order, not the focused one last: a second chat
        // open beside it refused every text to the first, 2026-11-16. openComposer has just made this one the
        // selected chat in its pane, so it must be among them.)
        // {"strict": true} (Henchline about to type with keys, which go to the focused chat) keeps the old rule:
        // the last listed. Every other way of sending finds or focuses the box by the chat's id: only "open".
        const selected = await vscode.commands.executeCommand("composer.getOrderedSelectedComposerIds");
        const listed = Array.isArray(selected) ? selected : [];
        const open = asked.strict === true ? listed[listed.length - 1] === asked.open : listed.includes(asked.open);
        answer = open ? { ok: true } : { ok: false, why: "another chat is selected", selected };
      } catch (e) {
        answer = { ok: false, why: String(e && e.message ? e.message : e) };
      }
      conn.end(JSON.stringify(answer) + "\n");
    });
    conn.on("error", () => {});
  });
  server.listen(sock, () => {
    fs.chmodSync(sock, 0o600);
    const folders = (vscode.workspace.workspaceFolders || []).map((f) => f.uri.fsPath);
    fs.writeFileSync(base + ".json", JSON.stringify({ pid: process.pid, sock, version: VERSION,
      workspace: vscode.workspace.name || "", folders }), { mode: 0o600 });
  });
  files = [sock, base + ".json"];
  context.subscriptions.push({ dispose: deactivate });
}

function deactivate() {
  if (server) { server.close(); server = null; }
  for (const f of files) { try { fs.unlinkSync(f); } catch (_) {} }
  files = [];
}

module.exports = { activate, deactivate, _test: { stillInFront, terminalRequest, runRequest, localTerminals } };
