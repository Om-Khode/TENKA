# Unity avatar protocol

The Unity avatar is **optional and not actively developed**. TENKA's own window is the notch;
the avatar is an add-on that shows the same conversation as a character. This page is the
wire format, so an existing avatar keeps working and anyone can write another frontend.

Source of truth: `assistant/io/unity_bridge.py` (the bridge), `on_unity_event` in
`assistant/main.py` (events), and the `send_command` call sites. If this page and the code
disagree, the code wins.

## Turning it on

Off by default. Set `UNITY_ENABLED=true` in `.env`, or `/set unity_enabled true` and restart.
A stored value wins over `.env`. With it off, no port is opened and every command below is
dropped.

## Transport

TENKA is the **server** on two loopback TCP ports; the avatar connects as a client to both.

| Port | Config | Direction |
| --- | --- | --- |
| 7777 | `UNITY_COMMAND_PORT` | TENKA → avatar: commands |
| 7778 | `UNITY_EVENT_PORT` | avatar → TENKA: events |

Every message is one JSON object, UTF-8, framed as a 4-byte big-endian unsigned length
followed by that many bytes. A frame over 1,000,000 bytes closes the connection. A new
connection on 7777 replaces the previous one. Nothing is acknowledged; a command sent while no
avatar is connected is dropped.

## Commands (port 7777)

Each has an `action` field; the other fields are listed.

| `action` | Fields | When |
| --- | --- | --- |
| `set_avatar_hide_config` | `peek_duration`, `peek_interval_min`, `peek_interval_max`, `sliver`, `lerp_speed` (numbers, from `AVATAR_*` in `config.py`) | Once, as soon as the avatar connects |
| `set_expression` | `value`: `neutral`, `happy`, `sad`, `angry`, `worried`, `surprised` | Reply emotion (`UNITY_EXPRESSION_MAP`), recording started, a refused request |
| `play_animation` | `name`: `thinking`, `wave`, `task_complete` | Thinking, a finished task, the avatar clicked |
| `set_talking` | `value`: boolean | Speech starts and ends |
| `show_subtitle` | `text`: string | What the person said (prefixed `You: `) and what TENKA says |
| `show_thought` | `state`: `thinking` or `done`; `text`: string, optional | Around desktop and browser tasks; `text` is the result |
| `show_keyboard` | `value`: the string `"true"` or `"false"` | A desktop task starts and ends |
| `hide_avatar` | — | "Hide" asked for |
| `show_avatar` | — | "Show yourself" asked for |

For turns at this computer, the words in `show_subtitle` and `show_thought` also reach the
notch (chat, status, cards); the rest is decoration (expressions, animations, the keyboard
prop). The avatar is never the only place something is shown to you.

## Events (port 7778)

Each has an `event` field.

| `event` | Fields | Effect |
| --- | --- | --- |
| `start_listening` | — | Start recording, as push-to-talk does |
| `stop_listening` | — | Stop recording and run the turn |
| `avatar_clicked` | — | Plays `wave` |
| `chat_message` | `text`: string | A typed message |

Unknown events are ignored (logged at debug level).
