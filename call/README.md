# The phone call

`./install.sh call` runs a small web server (`call/server.py`, user unit `call.service`) that the Henchline app and the browser call page talk to, writes this computer's `~/.config/henchline/host.json` (`voice-call init`: its name and https address for the phones) and shows a pairing code: pair the phone first, since only a paired phone gets in (`voice-call pair` shows a fresh code any time). With Tailscale, nothing else is needed: the server sits behind `tailscale serve` at `https://<laptop's Tailscale name>/` with a real certificate, once Tailscale lets your user configure it (`sudo tailscale set --operator=$USER`, and HTTPS enabled for the tailnet); until then `./install.sh call` stops, saying so, before the server is enabled (or give `voice-call init` an address of yours: `--base-url` with `--tls`). A server whose host.json is already written keeps running when Tailscale later won't serve it, on the laptop's Tailscale address with a certificate of its own (`https://<laptop's Tailscale IP>:8790`), and then nobody gets in: the app refuses that certificate and the page takes only signed requests. The ways out: let Tailscale serve it again (`sudo tailscale set --operator=$USER; systemctl --user restart call`), or `"browser_page": true` in host.json, which a browser then uses after accepting the certificate once. Without Tailscale, see [Your own network](#your-own-network). Open the address on the phone and tap **Call**: your mic goes into a virtual sink that hands-free listens to instead of the laptop mic, and talkback plays into another one that is streamed to the phone, so the laptop stays quiet. The phone's browser cancels its own echo. A call turns hands-free and talkback on, and leaves them on when it ends.

- On a call the line is open: just talk, no wake word needed; talking over the agent and switching agents work as at home.
- The round button shows hands-free's state in the tray's colours (green listening, red recording, yellow transcribing, grey only the button gets in). **Hold** it to talk; **tap** it to turn the open line off in a noisy place, so noise cannot cut the agent off, and on again.
- The chat shows what the agents say and when a spoken message went out; typed messages go to the agent that spoke last, and typed switch commands switch.
- Nothing is typed while the laptop's screen is locked: agents in a terminal tab still get your words (over Konsole's D-Bus, no keys), the Cursor editor does not. Cursor's command-line agent in a terminal tab works.
- Keep the page in front: phone browsers may stop the microphone in the background (the Android app does not).

`--host tailscale` keeps the self-signed way even when `tailscale serve` would work.

The Android app, Henchline: [android/README.md](android/README.md).

## Your own network

Tailscale is the case that needs no settings, not a requirement. host.json says where the server listens and how
https is done, and `voice-call init` writes it once (`./install.sh call` runs it; an existing file is kept):

- `"tls": "tailscale"` (the default, what `init` writes when Tailscale is there): behind `tailscale serve`, else its
  own certificate on the Tailscale address.
- `"tls": "proxy"`: plain http on loopback (`"listen": "127.0.0.1:8790"` unless told otherwise); whatever serves
  `base_url` does https. Any VPN and any reverse proxy with a real certificate will do, for example Caddy with
  `this.computer.example { reverse_proxy 127.0.0.1:8790 }`:
  `voice-call init --base-url https://this.computer.example/ --tls proxy`.
- `"tls": "own"`: its own certificate (`cert` and `key` in host.json, else the self-signed one `./install.sh call`
  made in `~/.local/share/henchline/call`), listening on `listen`:
  `voice-call init --base-url https://this.computer.example:8790/ --tls own --listen 0.0.0.0:8790`. The
  computer's signed description then names that certificate's key, and the app takes that key for this computer
  once you have compared the fingerprint and paired: a self-signed certificate works with nothing installed on
  the phone, under whatever name it carries. With no authority behind the certificate, the fingerprint is all
  that says the computer is yours, and the app says so as you pair: compare it. The pin adds a way in and closes
  none: a certificate from Let's Encrypt, or from an authority of your own installed on the phone (Settings,
  Security, Install a certificate, CA certificate), is taken under that name as before. A new certificate with a
  new key is taken on the computer's signed word the next time the app looks (within hours, or Check now):
  restart the call server right after replacing the file, since it reads the certificate as it starts and
  `voice-call directory` reads it when run. The certificate named is host.json's: `--cert` for one run must be
  that same file.

The command line (`--listen`, `--host`, `--port`, `--behind-proxy`, `--cert`/`--key`) wins over host.json for one run. Welcome home
still asks Tailscale where the phone is; nothing else does.

## The signed host API

With `~/.config/henchline/host.json` the server also serves a versioned API (`/api/v1`) for phones paired with
this computer (more than one computer per phone); `--api-v1` asks for it by name and means the same.

- `voice-call pair` shows the address, the key's fingerprint and a five-minute one-time code;
  `voice-call devices list` / `voice-call devices revoke ID` manage paired phones.
- `voice-call backup --output FILE` copies the host database (paired phones, the request ledger, chat history).
  The database's format is upgraded automatically and one way (version 2 adds where each chat event came from):
  to go back to an older build, restore the backup taken before the upgrade.
- Agents' texts to the phone are kept as chat history in `~/.local/share/henchline/host.sqlite3` for
  `ledger_days` (in host.json, default 30), so paired phones can read them; older ones are pruned and not
  taken in again. What is said on a call (your words as heard, the agents' talkback, lines typed in a terminal) is
  kept there the same way, for phones that ask for it. A paired phone's list of this computer's chats gives each
  one's last line and time from that history, and also lists, as not running, the chats heard from in the last
  three days that have no agent running now (a timer's or a script's texts, under Reminders).
- With `"legacy_routes": true` in host.json's capabilities (`init` writes it), the server's other routes (texts,
  agents, the call...) take a request signed by a paired phone, as that phone (revoking it cuts it off there too),
  and nothing else: the browser call page does not work on this computer. `"browser_page": true` in host.json
  opens it: an unsigned request then gets in with the call page's Origin. Know what that opens: the Origin is not
  a password, so these routes then trust any program that can reach the server and sends the call page's Origin,
  which means every device on your network and every process on this computer, and such a program can type into
  your agents. Without browser_page only a request signed by a paired phone's key is taken. A signed upload (a
  shared file, a voice message) is kept only if what arrived matches the digest the phone signed.
  host.json's `base_url` should be the call page's own `https://` address: notification links use it when the
  call page hasn't been opened yet. Unlike `/api/v1`, these routes keep no ledger of request ids: a signature
  is never accepted twice, but a phone that retries with a fresh one makes the route run again.

