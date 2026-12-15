#!/bin/sh
# Install or remove the pieces, each on its own:
#   ./install.sh ptt|talkback|handsfree|call|agents|welcome|all ...
#   ./install.sh remove ptt|talkback|handsfree|call|agents|welcome|all ...
#   ./install.sh venv          (the venv with every piece's packages alone: what the tests need)
# Python packages go into one private venv (~/.local/share/henchline/venv);
# nothing is installed into the system or the user's own Python. Removing a
# piece leaves the venv, voice models and wake-word recordings in place
# (./install.sh remove venv removes the venv).
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
share="$HOME/.local/share"
venv="$share/henchline/venv"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
kokoro="$share/talkback"  # Kokoro model files (the worker reads them here)
kokoro_url="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
apt_dir=/usr/lib/python3/dist-packages
snippet_name="agents/AGENTS-snippet.md"  # how ~/.claude/CLAUDE.md imports the agent rules

say() { printf '%s\n' "$*"; }
usage() { sed -n '2,/^set -eu$/{/^set -eu$/!p}' "$0" | sed 's/^# \{0,1\}//'; }  # the header above, up to set -eu

# --- the private venv -------------------------------------------------------

venv_python() { env -u PYTHONPATH "$venv/bin/python3" -s "$@"; }

make_venv() {
  if [ ! -x "$venv/bin/pip" ]; then  # pip last in: without it the venv is half made
    say "Creating the venv in $venv"
    rm -rf "$venv"
    env -u PYTHONPATH /usr/bin/python3 -m venv "$venv" || { rm -rf "$venv"; say "python3 -m venv failed: sudo apt install python3-venv"; exit 1; }
    venv_python -m pip install -q --upgrade pip
  fi
  # Only PyQt5 and evdev come from apt: the whole system site would bring
  # packages built for another numpy (an apt pandas crashed scikit-learn)
  mkdir -p "$venv/system"
  # (gi: the accessibility bus, for Cursor's chats; it needs python3-gi and gir1.2-atspi-2.0)
  for path in "$apt_dir/PyQt5" "$apt_dir/evdev" "$apt_dir"/sip.cpython-*.so "$apt_dir/gi"; do
    if [ -e "$path" ]; then ln -sfn "$path" "$venv/system/${path##*/}"; fi
  done
  site=$(venv_python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
  # The real path: a venv reached through a link (an install test's throwaway HOME) must not name the link
  echo "$(cd "$venv" && pwd -P)/system" > "$site/apt-packages.pth"
}

need_apt() {
  for name in PyQt5 evdev; do
    if [ ! -e "$venv/system/$name" ]; then
      say "Missing from apt: $name. Run: sudo apt install python3-venv python3-pyqt5 python3-evdev curl"
      exit 1
    fi
  done
}

pip_install() {  # requirement files, by name
  for name in "$@"; do set -- "$@" -r "$root/requirements/$name.txt"; shift; done
  venv_python -m pip install -q "$@"
}

start_or_restart() {  # a rerun brings running units onto the new code, interpreter and settings
  for unit in "$@"; do
    if systemctl --user is-active --quiet "$unit"; then systemctl --user restart "$unit"; fi
  done
}

with_gpu() {  # the CUDA libraries, only with an NVIDIA GPU
  if command -v nvidia-smi >/dev/null; then pip_install cuda; fi
}

pip_handsfree() {  # hands-free's packages: Whisper and the wake word
  pip_install ptt handsfree
  # openwakeword without its tflite dependency, which has no Python 3.12 build: only its ONNX models are used
  venv_python -m pip install -q --no-deps openwakeword==0.6.0
}

# --- the pieces --------------------------------------------------------------

install_venv() {  # the venv with every piece's packages and nothing else: the unit tests' interpreter (CI runs this)
  make_venv
  need_apt
  pip_install ptt talkback call
  pip_handsfree
  say "The venv has every piece's packages: $venv"
}

remove_venv() {
  rm -rf "$venv"
  say "The venv removed ($venv); the pieces' units still point at it: ./install.sh remove them, or ./install.sh venv"
}

install_ptt() {
  make_venv
  need_apt
  pip_install ptt
  with_gpu
  id -nG | grep -qw input || say "Note: the hotkey needs the input group: sudo usermod -aG input $(id -un) (then log in again)"
  mkdir -p "$bin" "$units" "$HOME/.config/ptt"
  ln -sfn "$root/ptt/ptt.py" "$bin/ptt"
  install -m 644 "$root/ptt/system/ptt.service" "$units/ptt.service"
  [ -f "$HOME/.config/ptt/config.json" ] || install -m 644 "$root/ptt/system/config.example.json" "$HOME/.config/ptt/config.json"
  systemctl --user daemon-reload
  systemctl --user enable ptt.service
  systemctl --user restart ptt.service  # starts it, or brings a running one onto the new code
  say "Push-to-talk: on, and at every login. Hold the Copilot key (F23) and speak."
}

talkback_done=""
install_talkback() {  # hands-free and the agent rules need it too: once is enough
  [ -z "$talkback_done" ] || return 0
  talkback_done=1
  make_venv
  pip_install talkback
  mkdir -p "$kokoro" "$bin"
  for file in kokoro-v1.0.onnx voices-v1.0.bin; do
    if [ ! -s "$kokoro/$file" ]; then
      say "Downloading $file"
      curl -fL --progress-bar -o "$kokoro/$file.part" "$kokoro_url/$file"  # never a half file under the real name
      mv "$kokoro/$file.part" "$kokoro/$file"
    fi
  done
  ln -sfn "$root/talkback/scripts/say.py" "$bin/talkback"
  say "Talkback: the talkback command speaks. ./install.sh agents tells your agents about it."
}

builtin_mic() {
  # A mic on the same sound card as the speakers: same clock, so the canceller
  # lines up (a USB webcam mic drifted against them). The default output's card
  # first; with earbuds as the default, the first card that has both.
  card=$(pactl get-default-sink 2>/dev/null | sed -n 's/^alsa_output\.\(.*\)\.[^.]*$/\1/p')
  outputs=$(pactl list short sinks | awk '{print $2}' | sed -n 's/^alsa_output\.\(.*\)\.[^.]*$/\1/p')
  for card in $card $outputs; do
    mic=$(pactl list short sources | awk '{print $2}' | grep "^alsa_input\.$card\." | grep -v monitor | head -n 1)
    if [ -n "$mic" ]; then printf '%s\n' "$mic"; return 0; fi
  done
}

handsfree_done=""
# NVIDIA's Nemotron Speech Streaming (sherpa-onnx's int8 export, ~630 MB) and its tokenizer, for hint words: turns
# are heard while the user talks, the words ready a moment after they stop. Without it Whisper transcribes turns.
NEMOTRON=sherpa-onnx-nemotron-speech-streaming-en-0.6b-560ms-int8-2026-04-25
install_nemotron() {
  dir="$share/handsfree/nemotron"
  if [ ! -f "$dir/bpe.vocab" ]; then
    tmp=$(mktemp -d)
    # Only the four files used are unpacked; any step failing leaves Whisper in charge, never a half install
    if curl -fsSL "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$NEMOTRON.tar.bz2" |
         tar xj -C "$tmp" "$NEMOTRON/encoder.int8.onnx" "$NEMOTRON/decoder.int8.onnx" "$NEMOTRON/joiner.int8.onnx" \
           "$NEMOTRON/tokens.txt" &&
       curl -fsSL -o "$tmp/tokenizer.json" "https://huggingface.co/nvidia/nemotron-speech-streaming-en-0.6b/resolve/main/tokenizer.json" &&
       mkdir -p "$dir" && cp "$tmp/$NEMOTRON"/* "$tmp/tokenizer.json" "$dir/" &&
       (cd "$root" && venv_python -c 'from voice.speech import nemotron as n; n.build_vocab(n.MODEL_DIR / "tokenizer.json", n.MODEL_DIR / "bpe.vocab")'); then
      say "Nemotron streaming: hands-free turns are heard as you talk (\"streaming\": false in ~/.config/ptt/config.json turns it off)"
    else
      rm -f "$dir/bpe.vocab"
      say "Nemotron didn't install (offline?): Whisper transcribes hands-free turns. Run ./install.sh handsfree again later."
    fi
    rm -rf "$tmp"
  fi
}

install_handsfree() {  # the call needs it too: once is enough
  [ -z "$handsfree_done" ] || return 0
  handsfree_done=1
  install_talkback
  need_apt
  pip_handsfree
  with_gpu
  venv_python -c 'from openwakeword.utils import download_models; download_models(model_names=["none"])' >/dev/null 2>&1 ||
    { say "Wake word feature models: download failed (offline?). Run ./install.sh handsfree again later."; exit 1; }
  # "hey Jarvis": openWakeWord's published model, a wake word that needs no recordings of your voice
  venv_python -c "from openwakeword.utils import download_models; download_models(['hey_jarvis'], '$share/handsfree')" \
    >/dev/null 2>&1 || say "The hey Jarvis model did not download (offline?): hey Claude still works once trained."
  install_nemotron
  # Whistle (Cactus Compute, Apache-2.0, 17 MB): confirms the wake word fast on battery; without it, Whisper does
  if [ ! -f "$share/handsfree/whistle/whistle.cact" ]; then
    mkdir -p "$share/handsfree/whistle"
    CACTUS_TELEMETRY=0 DO_NOT_TRACK=1 "$venv/bin/cactus" download whistle --out "$share/handsfree/whistle" >/dev/null 2>&1 &&
      say "Whistle: fast wake words on battery" ||
      say "Whistle didn't download (offline?): Whisper confirms wake words. Run ./install.sh handsfree again later."
  fi
  mic=$(builtin_mic || true)
  mkdir -p "$units" "$HOME/.config/pipewire" "$bin"
  conf="$HOME/.config/pipewire/talkback-echo-cancel.conf"
  if [ -n "$mic" ]; then
    sed "s|@MIC@|$mic|" "$root/handsfree/system/talkback-echo-cancel.conf" > "$conf"
    say "Echo canceller listens to $mic"
  else
    grep -v "@MIC@" "$root/handsfree/system/talkback-echo-cancel.conf" > "$conf"
    say "Echo canceller listens to the default mic: none found on the output's sound card"
  fi
  install -m 644 "$root/handsfree/system/talkback-echo-cancel.service" "$units/talkback-echo-cancel.service"
  install -m 644 "$root/handsfree/system/handsfree.service" "$units/handsfree.service"
  ln -sfn "$root/handsfree/handsfree.py" "$bin/handsfree"
  systemctl --user daemon-reload
  start_or_restart talkback-echo-cancel.service handsfree.service
  say "Hands-free: handsfree on (then it starts again at login)."
  [ -f "$share/handsfree/hey_jarvis_v0.1.onnx" ] && say "\"Hey Jarvis\" wakes it."
  say "\"Hey Claude\" needs your voice first:"
  say "  handsfree/tools/wakeword_collect.py, then handsfree/tools/wakeword_train.py"
}

install_call() {
  install_handsfree  # a call is hands-free with the phone as mic and speaker
  if command -v claude >/dev/null; then  # the terminal side of a Claude Code conversation, in the call's chat
    "$root/call/hooks/claude_hooks.py" add && say "Claude Code: hooks show your terminal prompts and its replies in a call's chat, and its multiple-choice questions on the phone"
  fi
  pip_install call
  # the phone's own voice (Piper Jenny, ~64 MB, hash pinned in voice/phonevoice.py): the laptop serves it, so the
  # phone downloads it with no internet of its own; a rerun keeps the files already there
  (cd "$root" && venv_python -m voice.phonevoice prepare >/dev/null 2>&1) &&
    say "Phone voice: Jenny is ready for the phone (Voices, then Phone, in the app's call menu)" ||
    say "The phone voice didn't download (offline?): the phone plays the laptop's voice. Run ./install.sh call again later."
  command -v openssl >/dev/null || { say "The call page needs openssl"; exit 1; }
  mkdir -p "$bin" "$units"
  ln -sfn "$root/call/server.py" "$bin/voice-call"
  # host.json: this computer's identity and address for the phones. From Tailscale when it is here; without it the
  # address and how https is done are yours to say, once, and the server waits for that
  venv_python "$root/call/server.py" init || { say "Then run ./install.sh call again"; exit 1; }
  tls="$share/henchline/call"
  if [ ! -s "$tls/cert.pem" ]; then  # its own certificate, for when there is no https name in front
    mkdir -p "$tls"
    # the certificate names this machine on the tailnet when it is on one (the one reader of `tailscale status`:
    # call/tailscale.py), else by its hostname alone
    set -- $(cd "$root" && venv_python -c 'from call import tailscale
me = tailscale.self_node(); print(tailscale.ipv4_in(me), tailscale.name_in(me))')
    if [ $# -eq 2 ]; then ip=$1; name=$2; names="IP:$ip,DNS:$name"; else name=$(hostname -s); names="DNS:$name"; fi
    openssl req -x509 -newkey rsa:2048 -nodes -days 825 -keyout "$tls/key.pem" -out "$tls/cert.pem" \
      -subj "/CN=$name" -addext "subjectAltName=$names" 2>/dev/null
    chmod 600 "$tls/key.pem"
  fi
  install -m 644 "$root/call/system/call.service" "$units/call.service"
  systemctl --user daemon-reload
  systemctl --user enable call.service
  systemctl --user restart call.service
  # Pairing is the first step: a computer with host.json lets only paired phones in ("browser_page": true in
  # host.json opens the browser call page without pairing). The code is good for five minutes, and `voice-call
  # pair` shows a new one; a phone already paired keeps working, so a rerun shows no code
  paired=$(venv_python "$root/call/server.py" devices list 2>/dev/null | awk '$2 == "active"' | grep -c . || true)
  if [ "$paired" -gt 0 ]; then
    say "Phones paired: $paired (voice-call pair adds one)"
  else
    say "Pair your phone now (Henchline: Settings, Computers, Pair a computer). Later: voice-call pair"
    venv_python "$root/call/server.py" pair
  fi
}

install_agents() {
  install_talkback
  ln -sfn "$root/talkback" "$share/talkback/skill"
  snippet="$root/$snippet_name"
  if [ -d "$HOME/.claude" ]; then
    mkdir -p "$HOME/.claude/skills"
    ln -sfn "$root/talkback" "$HOME/.claude/skills/talkback"
    case "$snippet" in "$HOME"/*) import="~/${snippet#"$HOME"/}" ;; *) import="$snippet" ;; esac
    grep -qF "$snippet_name" "$HOME/.claude/CLAUDE.md" 2>/dev/null || printf '\n@%s\n' "$import" >> "$HOME/.claude/CLAUDE.md"
    say "Claude Code: imports the snippet from ~/.claude/CLAUDE.md"
  fi
  if [ -d "$HOME/.cursor" ]; then
    mkdir -p "$HOME/.cursor/rules" "$HOME/.cursor/skills"
    # The Cursor rule is the same snippet under Cursor's header, made here so there is one copy of the text
    { printf -- '---\ndescription: Talkback, tone marks, hands-free messages, calling the user and files (from henchline/agents/AGENTS-snippet.md)\nalwaysApply: true\n---\n\n'
      cat "$snippet"; } > "$HOME/.cursor/rules/voice.mdc"
    ln -sfn "$root/talkback" "$HOME/.cursor/skills/talkback"
    keys="$HOME/.config/Cursor/User/keybindings.json"
    if [ -f "$keys" ] && ! grep -q "composer.focusComposer" "$keys"; then
      python3 - "$keys" <<'PYEOF'
import sys
path = sys.argv[1]
text = open(path).read()
entry = '    {\n        "key": "ctrl+alt+shift+f12",\n        "command": "composer.focusComposer"\n    },\n'
i = text.index("[") + 1
open(path, "w").write(text[:i] + "\n" + entry + text[i:].lstrip("\n"))
PYEOF
    fi
    # The bridge: each Cursor window opens a chat by its id, so phone messages reach that very chat
    if command -v cursor >/dev/null; then
      vsix="$(mktemp --suffix=.vsix)"
      python3 "$root/cursor-bridge/pack.py" "$vsix" && cursor --install-extension "$vsix" >/dev/null 2>&1 \
        && say "Cursor: Henchline bridge extension installed (each chat its own on the phone)"
      # Its reload helper: a first install starts in open windows without a reload, so Henchline can reload a
      # window still running an older bridge (only while nothing in it is working) instead of asking you to
      python3 "$root/cursor-bridge/pack.py" "$vsix" reload && cursor --install-extension "$vsix" >/dev/null 2>&1 \
        && say "Cursor: Henchline reload helper installed (loads a newer bridge when a window is idle)"
      rm -f "$vsix"
      # Into an IDE chat with no keys on the desktop, even with the screen locked: the bridge pastes the words
      # into the chat's box and Henchline presses its Send button through the accessibility bus. Cursor shows its
      # page there only when started with force-renderer-accessibility (its own argv.json key), and then takes
      # a screen reader to be attached unless editor.accessibilitySupport says otherwise, so that is set to off
      # where the user hasn't set it. The debugging port Henchline used before is taken out of Cursor's desktop entries:
      # Cursor 3.33 and later refuse it and don't start.
      if python3 - "$HOME/.local/share/applications" "$HOME/.cursor/argv.json" \
        "$HOME/.config/Cursor/User/settings.json" <<'PYEOF'
import re, sys
from pathlib import Path
apps, argv, settings = (Path(arg) for arg in sys.argv[1:4])
OLD_FLAG = " --remote-debugging-port=9333"
MARK = "  // Henchline"  # ends each line added here, so uninstalling takes out these lines and no others


def is_cursor(text):
    return bool(re.search(r"^(Name=Cursor|StartupWMClass=Cursor)\s*$", text, re.M))


def has_key(text, key):
    """That key set in the file, on a line of its own or behind a brace or comma; a commented-out one isn't."""
    return re.search(rf'(^|[{{,])[ \t]*"{re.escape(key)}"\s*:\s*("[^"]*"|[^\s,}}]+)', text, re.M)


def with_key(text, key, value):
    """A JSON-with-comments object with `"key": value` as its first entry; None when it already has that key (the
    user's own choice stands) or isn't an object."""
    opened = re.search(r"^\s*\{", text, re.M)
    if has_key(text, key) or not opened:
        return None
    rest = text[opened.end():]
    # A comma only when an entry follows: comments alone don't count, and a comma before } isn't JSON
    entries = re.sub(r"/\*.*?\*/|^\s*//[^\n]*$", "", rest, flags=re.S | re.M)
    comma = "" if entries.lstrip().startswith("}") else ","
    line = f'\n\t"{key}": {value}{comma}{MARK}'
    return text[:opened.end()] + line + (rest if rest.startswith("\n") else "\n" + rest)


for desktop_entry in sorted(apps.glob("*.desktop")) if apps.is_dir() else []:
    text = desktop_entry.read_text(errors="replace")
    if is_cursor(text) and OLD_FLAG in text:
        desktop_entry.write_text(text.replace(OLD_FLAG, ""))
        print(f"Cursor: debugging port taken out of {desktop_entry.name} (Cursor 3.33 and later refuse it)")
for path, key, value, said in (
        (argv, "force-renderer-accessibility", "true",
         "Cursor: shows its chats on the accessibility bus from its next start (argv.json)"),
        (settings, "editor.accessibilitySupport", '"off"',
         "Cursor: editor.accessibilitySupport set to off, so it doesn't take Henchline for a screen reader")):
    text = path.read_text(errors="replace") if path.exists() else "{\n}\n"
    edited = with_key(text, key, value)
    if edited is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(edited)
        print(said)
    elif has_key(text, key) and has_key(text, key).group(2) != value:
        print(f"Cursor: {path.name} already sets {key} to something else; left as it is. Henchline reaches Cursor's "
              f"chats with the screen locked only with {key}: {value}")
PYEOF
      then :; else say "Cursor: its desktop entries, argv.json or settings couldn't be read or changed"; fi
      # The accessibility bus's bindings come from apt, linked into the venv hands-free and the call run in
      if [ -x "$venv/bin/pip" ]; then
        make_venv
        if ! venv_python -c 'import gi; gi.require_version("Atspi", "2.0")' 2>/dev/null; then
          say "Cursor: for its chats with the screen locked: sudo apt install python3-gi gir1.2-atspi-2.0,"
          say "  then ./install.sh agents again"
        fi
      else
        say "Cursor: its chats are typed into once ./install.sh handsfree (or call) is installed"
      fi
    fi
    say "Cursor: rule ~/.cursor/rules/voice.mdc, chat-focus key ctrl+alt+shift+f12"
  fi
  if [ -d "$HOME/.codex" ]; then
    if [ -e "$HOME/.codex/AGENTS.md" ] && [ ! -L "$HOME/.codex/AGENTS.md" ]; then
      grep -qF "## Talkback" "$HOME/.codex/AGENTS.md" || cat "$snippet" >> "$HOME/.codex/AGENTS.md"
    else
      ln -sfn "$snippet" "$HOME/.codex/AGENTS.md"
    fi
    say "Codex: ~/.codex/AGENTS.md"
  fi
}

install_welcome() {  # any node on the tailnet: talkback (if installed) speaks, else aplay plays a clip
  make_venv
  command -v tailscale >/dev/null || { say "Welcome home needs tailscale"; exit 1; }
  mkdir -p "$units"
  sed "s|@SCRIPT@|$root/welcome/welcome_home.py|" "$root/welcome/system/welcome-home.service" > "$units/welcome-home.service"
  systemctl --user daemon-reload
  if [ -f "$HOME/.config/henchline/welcome-home.json" ]; then
    systemctl --user enable welcome-home.service
    systemctl --user restart welcome-home.service  # starts it, or brings a running one onto the new code
    say "Welcome home: watching for your phone (journalctl --user -u welcome-home)"
  else
    say "Welcome home: write ~/.config/henchline/welcome-home.json first (welcome/README.md), then run this again"
  fi
}

# --- removal: what install put in place, nothing else -------------------------

remove_unit() {
  systemctl --user disable --now "$1" 2>/dev/null || true
  rm -f "$units/$1"
}

remove_link() {  # only if it still points into this repository
  case "$(readlink "$1" 2>/dev/null || true)" in "$root"/*) rm -f "$1" ;; esac
}

remove_ptt() {
  remove_unit ptt.service
  remove_link "$bin/ptt"
  systemctl --user daemon-reload
  say "Push-to-talk removed (settings kept in ~/.config/ptt)"
}

remove_talkback() {
  remove_link "$bin/talkback"
  say "Talkback removed (Kokoro models kept in $kokoro)"
}

remove_handsfree() {
  "$bin/handsfree" off 2>/dev/null || true
  remove_unit handsfree.service
  remove_unit talkback-echo-cancel.service
  rm -f "$HOME/.config/pipewire/talkback-echo-cancel.conf"
  remove_link "$bin/handsfree"
  systemctl --user daemon-reload
  say "Hands-free removed (wake word model and recordings kept in $share/handsfree)"
}

remove_call() {
  remove_unit call.service
  if [ -f "$HOME/.claude/settings.json" ]; then "$root/call/hooks/claude_hooks.py" remove; fi
  remove_link "$bin/voice-call"
  systemctl --user daemon-reload
  say "Call page removed (its certificate kept in $share/henchline/call)"
}

remove_agents() {
  # Cursor's desktop entries without the debugging port an older Henchline added (the package's own file was
  # never touched), and Cursor's argv.json and settings without the lines this installer added
  for desktop_entry in "$HOME"/.local/share/applications/*.desktop; do
    if grep -q -- " --remote-debugging-port=9333" "$desktop_entry" 2>/dev/null; then
      sed -i 's/ --remote-debugging-port=9333//' "$desktop_entry"
    fi
  done
  for added in "$HOME/.cursor/argv.json" "$HOME/.config/Cursor/User/settings.json"; do
    if grep -q -- "  // Henchline\$" "$added" 2>/dev/null; then sed -i '\|  // Henchline$|d' "$added"; fi
  done
  remove_link "$share/talkback/skill"
  remove_link "$HOME/.claude/skills/talkback"
  remove_link "$HOME/.cursor/skills/talkback"
  remove_link "$HOME/.codex/AGENTS.md"
  rm -f "$HOME/.cursor/rules/voice.mdc"
  if [ -f "$HOME/.claude/CLAUDE.md" ]; then
    # without the import line, and without the blank line left before it at the end
    kept=$(sed "\|^@.*/$snippet_name\$|d" "$HOME/.claude/CLAUDE.md")
    printf '%s\n' "$kept" > "$HOME/.claude/CLAUDE.md"
  fi
  say "Agent rules removed (the Cursor keybinding stays; on its own it does nothing)"
}

remove_welcome() {
  remove_unit welcome-home.service
  systemctl --user daemon-reload
  say "Welcome home removed (settings kept in ~/.config/henchline/welcome-home.json)"
}

# --- arguments ---------------------------------------------------------------

action=install
for arg in "$@"; do case "$arg" in -h|--help) usage; exit 0 ;; esac; done
if [ "${1:-}" = remove ]; then action=remove; shift; fi
if [ $# -eq 0 ]; then usage; exit 1; fi
for piece in "$@"; do
  case "$piece" in
    all) set -- ptt talkback handsfree agents; break ;;  # the call needs a phone paired: ./install.sh call
    ptt|talkback|handsfree|call|agents|welcome|venv) ;;
    *) say "Unknown piece: $piece"; exit 1 ;;
  esac
done
for piece in "$@"; do "${action}_$piece"; done
if [ "$action" = install ]; then say "Check anything that is still missing: $root/doctor.py $*"; fi
