// The bridge's terminal requests run in node against a stub `vscode` module and a fake /proc (stat files only):
// `node bridge_stub.js EXTENSION_JS`, with HOME set to a throwaway folder. Exits non-zero on the first failure.
const assert = require("assert");
const fs = require("fs");
const Module = require("module");
const net = require("net");
const os = require("os");
const path = require("path");

const sent = [];  // [terminal name, text] for every sendText
function terminal(name, pid, options) {
  return { name, processId: Promise.resolve(pid), creationOptions: options || {},
           sendText: (text, execute) => { assert.strictEqual(execute, false); sent.push([name, text]); } };
}
// Cursor's settings at the user's level, and the extension's own storage (kept across windows and restarts)
const settings = {};
const written = [];  // [key, value] for every settings write
const elsewhere = {};  // what Cursor itself ("defaultValue") or the workspace ("workspaceValue") says of a key
let unwritable = false;  // settings.json can't be written (open with unsaved edits)
const settingsApi = {
  inspect: (key) => ({ defaultValue: "queue", globalValue: settings[key], ...elsewhere }),
  update: async (key, value, target) => {
    assert.strictEqual(target, 1);
    if (unwritable) throw new Error("Unable to write into user settings");
    written.push([key, value]);
    if (value === undefined) delete settings[key]; else settings[key] = value;
  },
};
const stored = {};
const globalState = { get: (key) => stored[key], update: async (key, value) => { stored[key] = value; } };
const vscode = {
  env: { remoteName: undefined },
  window: { terminals: [terminal("bash", 300), terminal("pseudo", 301, { pty: {} }),
                        terminal("slow", 302), terminal("other", 310)] },
  workspace: { name: "ws", workspaceFolders: [], getConfiguration: () => settingsApi },
  ConfigurationTarget: { Global: 1 },
  commands: { executeCommand: (id, ...args) => run(id, ...args), getCommands: async () => [] },
};
// What Cursor would do with a command: each is noted; a paste takes the clipboard's text; `open` are the chats
// this window has open
const ran = [];  // [command id, first argument]
const pastes = [];
let clipboard = "mine";
let open = [];
vscode.env.clipboard = { readText: async () => clipboard, writeText: async (text) => { clipboard = text; } };
async function run(id, argument) {
  if (id === "composer.getOrderedSelectedComposerIds") return open;
  ran.push(argument === undefined ? [id] : [id, argument]);
  if (id === "editor.action.clipboardPasteAction") pastes.push(clipboard);
  if (id === "composer.renameChat") await new Promise(() => {});  // waits in its name box, as Cursor's does
  return undefined;
}
vscode.window.terminals[2].processId = new Promise(() => {});  // never resolves: skipped after a second

const realResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  return request === "vscode" ? "vscode" : realResolve.call(this, request, ...rest);
};
require.cache.vscode = { id: "vscode", filename: "vscode", loaded: true, exports: vscode };

// /proc/<pid>/stat: state ppid pgrp session tty tpgid … starttime (the 20th field after the name)
const procs = {};  // /proc/<pid>/stat → its text
const inputs = {};  // /proc/<pid>/fd/0 → where it points
function proc(pid, tpgid, start, { ppid = 1, pgrp = pid, stdin = "/dev/pts/1", comm = "bash", state = "S",
                                   wchan = "poll_schedule_timeout.constprop.0" } = {}) {
  const fields = [state, ppid, pgrp, pid, 34817, tpgid, 0, 0, 0, 0, 0, 0, 0, 0, 0, 20, 0, 1, 0, start, 0];
  procs[`/proc/${pid}/stat`] = `${pid} (a b) ${fields.join(" ")}\n`;
  procs[`/proc/${pid}/comm`] = `${comm}\n`;
  procs[`/proc/${pid}/wchan`] = wchan;
  inputs[`/proc/${pid}/fd/0`] = stdin;
}
function gone(pid) {
  delete procs[`/proc/${pid}/stat`];
  delete procs[`/proc/${pid}/comm`];
  delete procs[`/proc/${pid}/wchan`];
  delete inputs[`/proc/${pid}/fd/0`];
}
function missing() {
  const e = new Error("ENOENT");
  e.code = "ENOENT";
  return e;
}
const realReadlink = fs.readlinkSync;
fs.readlinkSync = function (file, ...rest) {
  if (typeof file === "string" && file.startsWith("/proc/")) {
    if (inputs[file] === undefined) throw missing();
    return inputs[file];
  }
  return realReadlink.call(this, file, ...rest);
};
const realReaddir = fs.readdirSync;
fs.readdirSync = function (dir, ...rest) {
  if (dir === "/proc") return [...new Set(Object.keys(procs).map((f) => f.split("/")[2]))].concat(["self", "net"]);
  return realReaddir.call(this, dir, ...rest);
};
const realRead = fs.readFileSync;
fs.readFileSync = function (file, ...rest) {
  if (typeof file === "string" && file.startsWith("/proc/")) {
    if (procs[file] === undefined) throw missing();
    return procs[file];
  }
  return realRead.call(this, file, ...rest);
};

const extension = require(path.resolve(process.argv[2]));
const { terminalRequest, runRequest, localTerminals } = extension._test;
const check = { shell: 300, shell_born: 5000, front: 400, front_born: 6000, agent: 400, agent_born: 6000 };

function ask(sock, line) {
  return new Promise((resolve) => {
    const conn = net.createConnection(sock);
    let got = "";
    conn.on("data", (d) => { got += d; });
    conn.on("close", () => resolve(got));
    conn.on("error", () => resolve(got));
    conn.write(line);
  });
}

(async () => {
  proc(300, 400, 5000);
  proc(400, 400, 6000);

  // Only real, local terminals, each with its pid; one that never says its pid is left out
  assert.deepStrictEqual(await localTerminals(), [{ pid: 300, name: "bash", active: false, hidden: false },
                                                  { pid: 310, name: "other", active: false, hidden: false }]);
  // Which is the window's active terminal, and which was started hidden from the user
  vscode.window.activeTerminal = vscode.window.terminals[3];
  vscode.window.terminals[0].creationOptions = { hideFromUser: true };
  assert.deepStrictEqual(await localTerminals(), [{ pid: 300, name: "bash", active: false, hidden: true },
                                                  { pid: 310, name: "other", active: true, hidden: false }]);
  vscode.window.terminals[0].creationOptions = { hideFromUser: "yes" };  // only true is hidden
  assert.strictEqual((await localTerminals())[0].hidden, false);
  vscode.window.activeTerminal = undefined;
  vscode.window.terminals[0].creationOptions = {};
  vscode.env.remoteName = "ssh-remote";
  assert.deepStrictEqual(await localTerminals(), []);
  vscode.env.remoteName = undefined;

  // One bracketed paste with no control characters in it, then Enter
  let said = await terminalRequest({ type: { ...check, text: "one\r\n\ntwo \x1b[201~x\x07\ty", enter: true } });
  assert.deepStrictEqual(said, { ok: true });
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x1b[200~one\n\ntwo [201~x\ty\x1b[201~"], ["bash", "\r"]]);

  // Another program in front, a reused pid, the shell gone: nothing written
  proc(300, 300, 5000);
  said = await terminalRequest({ type: { ...check, text: "rm -rf ~", enter: true } });
  assert.strictEqual(said.ok, false);
  assert.match(said.why, /another program is in front/);
  proc(300, 400, 5000);
  proc(400, 400, 6001);
  assert.strictEqual((await terminalRequest({ escape: check })).ok, false);
  proc(400, 400, 6000);
  proc(300, 400, 4999);
  assert.match((await terminalRequest({ enter: check })).why, /shell is gone/);
  proc(300, 400, 5000);
  assert.deepStrictEqual(sent, []);

  // Escape and Enter after the same check; a terminal of another window, a bad check, too many words: refused
  assert.deepStrictEqual(await terminalRequest({ escape: check }), { ok: true });
  assert.deepStrictEqual(await terminalRequest({ enter: check }), { ok: true });
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x1b"], ["bash", "\r"]]);
  assert.match((await terminalRequest({ enter: { ...check, shell: 999 } })).why, /isn't in this window/);
  assert.match((await terminalRequest({ enter: { ...check, front: "400" } })).why, /not a terminal check/);
  assert.match((await terminalRequest({ type: { ...check, text: 7 } })).why, /no words/);
  assert.deepStrictEqual(sent, []);

  // A wrapper in front: its agent child must still be there, in its group (`sh -c 'claude; exec bash'`)
  const wrapped = { ...check, front: 390, front_born: 5900 };
  proc(300, 390, 5000);
  proc(390, 390, 5900, { ppid: 300 });
  proc(400, 390, 6000, { ppid: 390, pgrp: 390 });
  assert.deepStrictEqual(await terminalRequest({ enter: wrapped }), { ok: true });
  gone(400);  // the agent exited; the wrapper's shell is about to take the terminal
  assert.match((await terminalRequest({ type: { ...wrapped, text: "rm -rf ~", enter: true } })).why,
               /agent isn't in front/);
  proc(400, 390, 6000, { ppid: 1, pgrp: 390 });  // the same agent, but no longer the wrapper's child
  assert.match((await terminalRequest({ enter: wrapped })).why, /agent isn't in front/);
  proc(400, 400, 6000, { ppid: 390 });  // in a group of its own
  assert.match((await terminalRequest({ enter: wrapped })).why, /agent isn't in front/);
  assert.deepStrictEqual(sent.splice(0), [["bash", "\r"]]);
  gone(390);
  proc(300, 400, 5000);
  proc(400, 400, 6000);

  // Another program in the agent's group reading the terminal (an editor it opened): nothing written
  proc(450, 400, 6500, { ppid: 400, pgrp: 400 });
  assert.match((await terminalRequest({ enter: check })).why, /reading that terminal/);
  proc(450, 400, 6500, { ppid: 400, pgrp: 400, stdin: "pipe:[7]" });  // its own pipe: fine
  proc(460, 460, 6600, { ppid: 400 });  // another group on the terminal: not in front
  assert.deepStrictEqual(await terminalRequest({ enter: check }), { ok: true });
  assert.deepStrictEqual(sent.splice(0), [["bash", "\r"]]);
  gone(450);
  gone(460);

  // Two messages to one terminal at once: each paste with its own Enter, never interleaved
  await Promise.all([terminalRequest({ type: { ...check, text: "a", enter: true } }),
                     terminalRequest({ type: { ...check, text: "b", enter: true } })]);
  assert.deepStrictEqual(sent.splice(0).map((s) => s[1]), ["\x1b[200~a\x1b[201~", "\r", "\x1b[200~b\x1b[201~", "\r"]);

  // The program in front changes between the words and their Enter: the Enter isn't sent
  const typing = terminalRequest({ type: { ...check, text: "hi", enter: true } });
  setTimeout(() => proc(300, 300, 5000), 20);
  said = await typing;
  assert.strictEqual(said.ok, false);
  assert.match(said.why, /not sent/);
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x1b[200~hi\x1b[201~"]]);
  proc(300, 400, 5000);

  // {"run"}: one command line into a terminal whose shell itself is in front, Ctrl+C first for a half-typed line
  const idle = { shell: 300, shell_born: 5000 };
  proc(300, 300, 5000);
  assert.deepStrictEqual(await runRequest({ ...idle, text: "claude --continue" }), { ok: true });
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x03"], ["bash", "claude --continue\r"]]);
  // Not one plain line: nothing written
  for (const text of ["a\nb", "a\rb", "a\tb", "x\x1b[201~", "", "   ", "\u0085x", "y".repeat(2049), 7]) {
    assert.match((await runRequest({ ...idle, text })).why, /not one plain command line/);
  }
  assert.match((await runRequest({ shell: "300", shell_born: 5000, text: "ls" })).why, /not a terminal check/);
  assert.match((await runRequest(null)).why, /not a terminal check/);
  // Anything running in it (an agent in front), a reused pid, a terminal of another window, the top program not
  // a shell, another program of the shell's group reading the terminal: nothing written
  proc(300, 400, 5000);
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /isn't waiting for a command/);
  proc(300, 300, 5000, { pgrp: 299 });
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /isn't waiting for a command/);
  proc(300, 300, 4999);
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /shell is gone/);
  proc(300, 300, 5000, { comm: "claude" });
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /isn't a shell/);
  proc(300, 300, 5000);
  assert.match((await runRequest({ shell: 999, shell_born: 5000, text: "ls" })).why, /isn't in this window/);
  proc(470, 300, 6700, { ppid: 300, pgrp: 300, stdin: "pipe:[9]" });  // a job with job control off: in its group
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /running in that terminal's shell/);
  gone(470);
  // The shell leads the foreground group but isn't asleep at its prompt (a loop between its commands, running)
  proc(300, 300, 5000, { wchan: "do_wait" });
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /isn't waiting for a command/);
  proc(300, 300, 5000, { state: "R" });
  assert.match((await runRequest({ ...idle, text: "ls" })).why, /isn't waiting for a command/);
  proc(300, 300, 5000, { wchan: "n_tty_read" });
  assert.deepStrictEqual(await runRequest({ ...idle, text: "ls" }), { ok: true });
  sent.splice(0);
  proc(300, 300, 5000);
  assert.deepStrictEqual(sent, []);
  // A prompt that runs a program in the shell's group for a moment after Ctrl+C: the line waits for it to end
  const settling = runRequest({ ...idle, text: "ls" });
  setTimeout(() => proc(480, 300, 6800, { ppid: 300, pgrp: 300, stdin: "pipe:[4]" }), 30);  // after the Ctrl+C
  setTimeout(() => gone(480), 450);
  assert.deepStrictEqual(await settling, { ok: true });
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x03"], ["bash", "ls\r"]]);
  // Something starts in it after the Ctrl+C and stays: the command isn't typed
  const running = runRequest({ ...idle, text: "ls" });
  setTimeout(() => proc(300, 400, 5000), 20);
  said = await running;
  assert.match(said.why, /nothing was typed but Ctrl\+C/);
  assert.deepStrictEqual(sent.splice(0), [["bash", "\x03"]]);
  proc(300, 400, 5000);

  // Over its socket: the note says its version, chat requests keep their 4 KB line, words may be longer
  const subscriptions = [];
  // A window reloaded in the middle of a "send now" left Cursor interrupting: the next bridge to start puts the
  // user's own value back
  const NEW = "cursor.composer.queueMessageDefaultBehavior";
  settings[NEW] = "stop-and-send";
  stored["henchline.newMessagesBefore"] = { own: "steer" };
  extension.activate({ subscriptions, globalState });
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.deepStrictEqual([settings[NEW], stored["henchline.newMessagesBefore"]], ["steer", undefined]);
  delete settings[NEW];
  written.length = 0;
  const dir = path.join(os.homedir(), ".local/state/ptt/cursor-bridge");
  const sock = path.join(dir, `${process.pid}.sock`);
  for (let i = 0; i < 50 && !fs.existsSync(path.join(dir, `${process.pid}.json`)); i++) {
    await new Promise((r) => setTimeout(r, 20));
  }
  const note = JSON.parse(realRead(path.join(dir, `${process.pid}.json`), "utf8"));
  const shipped = require(path.join(path.dirname(path.resolve(process.argv[2])), "package.json")).version;
  assert.strictEqual(note.version, shipped);
  const listed = JSON.parse(await ask(sock, JSON.stringify({ terminals: true }) + "\n"));
  assert.strictEqual(listed.ok, true);
  assert.deepStrictEqual(listed.terminals.map((t) => t.pid), [300, 310]);
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ open: "nope" }) + "\n")).why, /not a chat id/);
  assert.strictEqual(await ask(sock, JSON.stringify({ open: "x".repeat(5000) }) + "\n"), "");
  // Bytes, not characters: a chat request's line over 4 KB in UTF-8 is cut off, a long message is not
  assert.strictEqual(await ask(sock, JSON.stringify({ open: "\u00e9".repeat(2100) }) + "\n"), "");  // 4.2 KB
  const long = "word ".repeat(4000) + "\u00e9\u4e2d";
  said = JSON.parse(await ask(sock, JSON.stringify({ type: { ...check, text: long, enter: true } }) + "\n"));
  assert.deepStrictEqual(said, { ok: true });
  assert.strictEqual(sent.splice(0)[0][1], "\x1b[200~" + long + "\x1b[201~");
  // A {"run"} over the socket; its line may be longer than a chat request's, not longer than 16 KB
  proc(300, 300, 5000);
  const command = "cd '/a b' && claude --continue \u00e9";
  said = JSON.parse(await ask(sock, JSON.stringify({ run: { ...idle, text: command } }) + "\n"));
  assert.deepStrictEqual(said, { ok: true });
  assert.deepStrictEqual(sent.splice(0).map((s) => s[1]), ["\x03", command + "\r"]);
  assert.strictEqual(await ask(sock, JSON.stringify({ run: { ...idle, text: "x".repeat(17000) } }) + "\n"), "");
  assert.deepStrictEqual(sent, []);
  proc(300, 400, 5000);

  // Words for a chat's box: focus goes to that chat, the words are pasted without control characters, and the
  // clipboard has its own text again; nothing here sends them
  const chat = "12345678-1234-1234-1234-123456789abc";
  open = [chat];
  ran.length = 0;
  said = JSON.parse(await ask(sock, JSON.stringify({ paste: chat, text: "one\r\ntwo\x1b[201~" }) + "\n"));
  assert.deepStrictEqual(said, { ok: true });
  assert.deepStrictEqual(ran.splice(0), [["composer.focusComposer", chat], ["editor.action.clipboardPasteAction"]]);
  assert.deepStrictEqual(pastes.splice(0), ["one\ntwo[201~"]);
  // Answered as soon as Cursor has the paste; the clipboard's own text is back a moment later, and a paste
  // asked for meanwhile waits for that (else it would save the first one's words as the user's)
  assert.strictEqual(clipboard, "one\ntwo[201~");
  said = JSON.parse(await ask(sock, JSON.stringify({ paste: chat, text: long }) + "\n"));  // may be a long line
  assert.deepStrictEqual([said, pastes.splice(0)], [{ ok: true }, [long]]);
  await new Promise((resolve) => setTimeout(resolve, 400));
  assert.strictEqual(clipboard, "mine");
  ran.length = 0;
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ paste: chat, text: "\x07" }) + "\n")).why, /no words/);
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ paste: "nope", text: "x" }) + "\n")).why, /not a chat id/);
  assert.deepStrictEqual([ran, pastes], [[], []]);
  // A clipboard that can't be read is answered with the reason at once, and nothing is pasted or overwritten
  const readText = vscode.env.clipboard.readText;
  vscode.env.clipboard.readText = async () => { throw new Error("clipboard busy"); };
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ paste: chat, text: "x" }) + "\n")).why, /clipboard busy/);
  vscode.env.clipboard.readText = readText;
  assert.deepStrictEqual([pastes, clipboard], [[], "mine"]);
  ran.length = 0;
  // A chat this window doesn't have open gets no paste: Cursor's focus command says yes to any id
  const other = "99999999-1234-1234-1234-123456789abc";
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ paste: other, text: "x" }) + "\n")).why, /isn't open/);
  assert.deepStrictEqual([ran.splice(0), pastes], [[["composer.focusComposer", other]], []]);
  // A lone space is pasted: over a whole selected box it is how Henchline empties it again
  assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ paste: chat, text: " " }) + "\n")), { ok: true });
  assert.deepStrictEqual([ran.splice(0).length, pastes.splice(0)], [2, [" "]]);
  assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ focus: chat }) + "\n")), { ok: true });
  assert.deepStrictEqual(ran.splice(0), [["composer.focusComposer", chat]]);
  // A rename only opens Cursor's name box (its command waits there) and pastes nothing by itself
  said = JSON.parse(await ask(sock, JSON.stringify({ rename: chat, name: "new name" }) + "\n"));
  assert.deepStrictEqual([said, ran.splice(0), pastes], [{ ok: true }, [["composer.renameChat", chat]], []]);
  // The name box's steps, each asked for by Henchline once it has seen the box: the name as one plain line
  said = JSON.parse(await ask(sock, JSON.stringify({ name_box: "paste", name: " new\n\x1bname " }) + "\n"));
  assert.deepStrictEqual([said, pastes.splice(0)], [{ ok: true }, ["new  name"]]);
  assert.deepStrictEqual(ran.splice(0), [["editor.action.clipboardPasteAction"]]);  // no chat focused: the box is
  assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ name_box: "accept" }) + "\n")), { ok: true });
  assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ name_box: "close" }) + "\n")), { ok: true });
  assert.deepStrictEqual(ran.splice(0), [["workbench.action.acceptSelectedQuickOpenItem"],
                                         ["workbench.action.closeQuickOpen"]]);
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ name_box: "paste", name: " " }) + "\n")).why, /no name/);
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ name_box: "type" }) + "\n")).why, /not a name box step/);
  // "Send now": Cursor's own setting has its Send stop a working turn, and the user's value comes back after
  for (const own of [undefined, "steer"]) {
    if (own === undefined) delete settings[NEW]; else settings[NEW] = own;
    assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ interrupting: true }) + "\n")), { ok: true });
    assert.strictEqual(settings[NEW], "stop-and-send");
    // asked twice (a second send-now before the first ended): the user's value is still the one remembered
    await ask(sock, JSON.stringify({ interrupting: true }) + "\n");
    assert.deepStrictEqual(JSON.parse(await ask(sock, JSON.stringify({ interrupting: false }) + "\n")), { ok: true });
    assert.strictEqual(settings[NEW], own);
    assert.strictEqual(NEW in settings, own !== undefined);  // no value of the user's: the key is gone again
  }
  written.length = 0;
  await ask(sock, JSON.stringify({ interrupting: false }) + "\n");  // nothing remembered: nothing written
  assert.deepStrictEqual(written, []);
  const on = JSON.stringify({ interrupting: true }) + "\n";
  const off = JSON.stringify({ interrupting: false }) + "\n";
  // A Cursor without that setting, or a workspace that sets it itself, is refused: nothing written or remembered
  elsewhere.defaultValue = undefined;
  assert.match(JSON.parse(await ask(sock, on)).why, /no stop-and-send/);
  delete elsewhere.defaultValue;
  elsewhere.workspaceValue = "steer";
  assert.match(JSON.parse(await ask(sock, on)).why, /workspace's own settings/);
  delete elsewhere.workspaceValue;
  assert.deepStrictEqual([written, stored["henchline.newMessagesBefore"]], [[], undefined]);
  // Settings that can't be written: refused with the reason, and nothing stays remembered to be "put back" later
  unwritable = true;
  assert.match(JSON.parse(await ask(sock, on)).why, /Unable to write/);
  unwritable = false;
  assert.strictEqual(stored["henchline.newMessagesBefore"], undefined);
  await ask(sock, off);
  assert.deepStrictEqual(written, []);
  // Already stop-and-send with nothing remembered (the user's own choice, or another window mid-send): left as
  // it is, and not remembered as the value to put back
  settings[NEW] = "stop-and-send";
  assert.deepStrictEqual(JSON.parse(await ask(sock, on)), { ok: true });
  await ask(sock, off);
  assert.deepStrictEqual([written, settings[NEW]], [[], "stop-and-send"]);
  assert.strictEqual(stored["henchline.newMessagesBefore"], undefined);
  delete settings[NEW];
  // Never asked to end it (Henchline died mid-send): the bridge puts the user's value back by itself
  const realTimeout = global.setTimeout;
  global.setTimeout = (work, ms, ...rest) => realTimeout(work, ms >= 10000 ? 30 : ms, ...rest);  // its ten seconds
  await ask(sock, on);
  assert.strictEqual(settings[NEW], "stop-and-send");
  await new Promise((resolve) => realTimeout(resolve, 120));
  assert.deepStrictEqual([settings[NEW], stored["henchline.newMessagesBefore"]], [undefined, undefined]);
  // A restore that can't be written just then is said, and tried again by itself
  await ask(sock, on);
  unwritable = true;
  assert.match(JSON.parse(await ask(sock, off)).why, /Unable to write/);
  assert.strictEqual(settings[NEW], "stop-and-send");
  unwritable = false;
  await new Promise((resolve) => realTimeout(resolve, 120));
  assert.deepStrictEqual([settings[NEW], stored["henchline.newMessagesBefore"]], [undefined, undefined]);
  global.setTimeout = realTimeout;
  written.length = 0;
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ interrupting: "yes" }) + "\n")).why, /not a chat id/);
  await new Promise((resolve) => setTimeout(resolve, 400));
  assert.strictEqual(clipboard, "mine");
  // Cursor 3.33 has no "cycle model" command: the request is gone
  assert.match(JSON.parse(await ask(sock, JSON.stringify({ cycle: chat }) + "\n")).why, /not a chat id/);
  assert.deepStrictEqual([ran, pastes], [[], []]);
  extension.deactivate();
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
