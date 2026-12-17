# narration-thread-redirect

A Hermes Agent plugin that moves **interim assistant narration** — the
commentary an agent emits between tool calls ("Let me verify…", "Checking the
build…") — into a dedicated Telegram thread, while the turn's **final answer**
still lands in the conversation chat.

Without it, every interim line is delivered as its own message in the chat you
are talking to. With it, the chat stays clean and the play-by-play is readable
in one thread.

## How it works

Hermes marks interim sends with `metadata["_interim_send"] = True` (see
`gateway/stream_consumer_fallback.py::_send_commentary`). The plugin wraps
`TelegramAdapter.send` and, for those sends only:

- rewrites `chat_id` to the target group and sets `thread_id` to the target thread
- drops reply anchors (`telegram_reply_to_message_id`, `direct_messages_topic_id`,
  `telegram_dm_topic_reply_fallback`) so the thread does not spam replies
- records the sent message id and deletes it after 24 hours (same retention
  model as `progress-thread-redirect`)

Final responses carry no `_interim_send` flag, so they are untouched.

## Configuration

Environment variables (read at plugin load):

| Variable | Default | Meaning |
|---|---|---|
| `NARRATION_TARGET_CHAT_ID` | `-1003628710660` | Telegram group that holds the thread |
| `NARRATION_TARGET_THREAD_ID` | `59539` | Thread (topic) id for narration |
| `NARRATION_PLUGIN_HISTORY` | `$HERMES_HOME/state/narration_thread_history.json` | Sent-message ledger for the 24h sweep |

Enable it in `config.yaml`:

```yaml
plugins:
  enabled:
    - narration-thread-redirect
```

Then reload the gateway (`s6-svc -r /run/hermes-service/gateway-<profile>`).

## Notes

- Telegram only: the patch targets `plugins.platforms.telegram.adapter.TelegramAdapter`.
- Idempotent: re-registering does not double-wrap `send`.
- The 24h sweep piggybacks on sends; a thread with no traffic keeps its
  messages until the next narration send.
