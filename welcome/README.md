# Welcome home

`welcome_home.py` says "welcome home" when your phone comes home, and can then hand you over to a standing Home
chat: an agent that briefs you on what happened while you were out. Any computer on your Tailscale network can run
it, a laptop or a small home server. Several can, in an order you choose, and only one of them greets you.

It asks Tailscale every 30 seconds how it reaches the phone. A path straight over your home network means the phone is
home. A relay or another address means it is out. A phone that doesn't answer (asleep on the Wi-Fi) changes nothing.
The phone has to be out for 20 minutes, and back for two answers in a row, before you are greeted. Nothing is said
at night.

```bash
./install.sh welcome            # a user service, welcome-home.service; journalctl --user -u welcome-home
```

## Settings

`~/.config/henchline/welcome-home.json`:

```json
{
  "phone": "100.64.0.20",
  "home_lan_prefix": "192.168.1.",
  "greeters": ["laptop", "homeserver"],
  "out_minutes": 20,
  "quiet_hours": [23, 7],
  "period_seconds": 30,
  "clips_dir": "~/.local/share/welcome-home",
  "handover": "room",
  "home_chat": "claude in home"
}
```

| Key | What it is |
|---|---|
| `phone` | The phone's Tailscale address or name. Required. |
| `home_lan_prefix` | The start of the addresses on your home network, ending in a dot. Tailscale shows it in `tailscale ping PHONE` when the phone is home. Required. |
| `greeters` | The computers that may greet, by Tailscale name, first choice first. Required. The last one should stay at home (a home server). Another computer counts the phone as home only while it reaches that one over the home network too. |
| `out_minutes` | How long the phone must be out before coming back counts as arriving. Default 20. |
| `quiet_hours` | No greeting from the first hour until the second. Default `[23, 7]`. |
| `period_seconds` | Seconds between looks. Default 30. |
| `clips_dir` | A folder of `welcome-*.wav` clips, for a computer without the talkback voice. `asleep-*.wav` clips play instead when a greeter earlier in the list is asleep ("the laptop's still asleep in your bag"). Default `~/.local/share/welcome-home`. |
| `handover` | `none` (default): greet only. `room`: the Home chat briefs you out loud, and you answer hands-free. `phone`: the Home chat rings you and briefs you on the call, or texts you. |
| `home_chat` | The Home chat, as `"AGENT in WORKSPACE"`, the way `handsfree remind --to` names an agent. Needed for `room` and `phone`. The workspace has to match in full. |

## Which computer greets

When the phone goes out, each computer notes which greeters are at home. When the phone comes back, a computer
greets only if it was at home itself, and no greeter before it in the list that was at home is awake at home now. If
you leave the laptop at home, the laptop greets you. If it went out with you, or comes home asleep in your bag, the
home server greets you. The computers only see each other through Tailscale. A computer that was asleep when you left
and woke up before you got back can still greet a second time.

## Greeting and handover

A computer with talkback installed says the greeting live, in hands-free's own voice. During a phone call, or without
talkback, it plays one of the clips with `aplay`.

With `room` or `phone`, the Home chat gets a message tagged `[henchline · arrival]` that asks for a briefing of about a
minute. The message is never typed as a slash command, and it never passes for your words. With `room` and hands-free
on, hands-free sends your replies to the Home chat. You can answer once its briefing has been said. Nothing is handed
over during a phone call, or when the Home chat isn't running on the computer that greets. Handover needs hands-free
on that computer.

Coming home switches Away off on each computer that sees you arrive (after `out_minutes` out, at night too), the
same switch as the phone's: you're home, so agents may speak and hands-free listens again. After a night arrival that
means an agent finishing a job at 2 a.m. speaks out loud in the room.

## Known limits and future

- A computer asleep when you left that wakes before you get back can greet a second time (above).
- A laptop that comes home asleep and wakes with the phone already home forgets that outing, so its Away stays on
  until you switch it off.
- The Home chat must run on the computer that greets; handing over to a chat on another computer isn't built.
- Planned: a sign-of-life check before greeting (the room's loudness above its quiet level, or the phone unlocked).
