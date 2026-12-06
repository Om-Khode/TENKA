# Unity avatar protocol

The Unity avatar is **optional and not actively developed**. This page is the wire format
for an avatar or any other frontend that wants to show TENKA as a character. If it and
`assistant/io/unity_bridge.py` disagree, the code wins.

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
followed by that many bytes, at most 1,000,000. Nothing is acknowledged; a command sent
while no avatar is connected is dropped.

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

## Events (port 7778)

Each has an `event` field.

| `event` | Fields | Effect |
| --- | --- | --- |
| `start_listening` | — | Start recording, as push-to-talk does |
| `stop_listening` | — | Stop recording and run the turn |
| `avatar_clicked` | — | Plays `wave` |
| `chat_message` | `text`: string | A typed message |

Unknown events are ignored.
