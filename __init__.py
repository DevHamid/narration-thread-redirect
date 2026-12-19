"""Redirect interim assistant narration to a dedicated Telegram thread.

Hermes delivers interim assistant text (commentary emitted before a tool call)
to the conversation chat with ``metadata["_interim_send"] = True``. This plugin
rewrites those sends to a dedicated thread so the conversation stays clean,
while the turn's final answer still goes to the original chat.

Messages sent to the thread are recorded and deleted after 24h, mirroring
progress-thread-redirect's sweep.
"""

import asyncio
import functools
import json
import os
import time

def _setting(name, default=""):
    """Env var wins; otherwise an untracked local.json next to this file."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        with open(os.path.join(os.path.dirname(__file__), "local.json")) as f:
            return str(json.load(f).get(name, default))
    except Exception:
        return default


# No IDs in the repo: set them via env or local.json (gitignored).
TARGET_CHAT_ID = _setting("NARRATION_TARGET_CHAT_ID")
TARGET_THREAD_ID = _setting("NARRATION_TARGET_THREAD_ID")
AUTO_DELETE_S = 24 * 3600
_HISTORY_PATH = os.environ.get(
    "NARRATION_PLUGIN_HISTORY",
    os.path.join(os.environ.get("HERMES_HOME", "/opt/data"), "state", "narration_thread_history.json"),
)

_deleted_mids = set()


def _load_history():
    try:
        with open(_HISTORY_PATH) as f:
            return json.load(f)
    except Exception:
        return []


def _trim_history(h):
    cutoff = time.time() - 2 * AUTO_DELETE_S
    return [e for e in h if float(e.get("sent_ts", 0)) >= cutoff][-5000:]


def _append_history(mid, ts):
    try:
        h = _load_history()
        h.append({"message_id": str(mid), "sent_ts": ts})
        os.makedirs(os.path.dirname(_HISTORY_PATH), exist_ok=True)
        with open(_HISTORY_PATH, "w") as f:
            json.dump(_trim_history(h), f)
    except Exception:
        pass


async def _sweep_expired(adapter):
    """Delete recorded narration messages older than AUTO_DELETE_S."""
    now = time.time()
    h = _load_history()
    stale = [e for e in h if now - float(e.get("sent_ts", 0)) >= AUTO_DELETE_S]
    if not stale:
        return 0
    deleted = 0
    for e in stale:
        mid = e.get("message_id")
        if not mid or mid in _deleted_mids:
            continue
        try:
            ok = bool(await adapter.delete_message(chat_id=TARGET_CHAT_ID, message_id=mid))
            if ok:
                _deleted_mids.add(mid)
                deleted += 1
        except Exception:
            pass
    keep = [e for e in h if str(e.get("message_id")) not in _deleted_mids]
    try:
        with open(_HISTORY_PATH, "w") as f:
            json.dump(_trim_history(keep), f)
    except Exception:
        pass
    return deleted


def _redirect_metadata(metadata):
    """True when this send is interim narration that belongs in the thread."""
    if not metadata:
        return False
    return bool(metadata.get("_interim_send"))


def _patch_telegram_send():
    from plugins.platforms.telegram.adapter import TelegramAdapter

    orig = TelegramAdapter.send
    if getattr(orig, "_narration_thread_redirect_patched", False):
        return

    @functools.wraps(orig)
    async def send(self, chat_id, content, reply_to=None, metadata=None):
        if TARGET_CHAT_ID and _redirect_metadata(metadata) and str(chat_id) != TARGET_CHAT_ID:
            md = dict(metadata)
            md["thread_id"] = TARGET_THREAD_ID
            for k in ("telegram_reply_to_message_id", "direct_messages_topic_id",
                      "telegram_dm_topic_reply_fallback"):
                md.pop(k, None)
            result = await orig(self, TARGET_CHAT_ID, content, None, md)
            mid = getattr(result, "message_id", None)
            if getattr(result, "success", False) and mid:
                _append_history(mid, time.time())
                try:
                    await _sweep_expired(self)
                except Exception:
                    pass
            return result
        return await orig(self, chat_id, content, reply_to, metadata)

    send._narration_thread_redirect_patched = True
    TelegramAdapter.send = send


_IMPLICIT_INTERIM_FLAG = "_narration_interim_active"


def _patch_transport_interim():
    """Stamp ``_interim_send`` on tool-boundary (preamble) stream sends.

    The core transports ``_first_send`` / ``_try_fresh_final`` build their own
    metadata and never set ``_interim_send``, so interim text finalized at a tool
    boundary (``is_turn_final=False``) lands in the DM as a full message.  We wrap
    ``_send_or_edit`` to mark the implicit-interim scope and ``_metadata_for_send``
    to add the marker inside it -- the existing Telegram send wrapper then redirects
    these to the narration thread.  Real turn finals (``is_turn_final=True``) are
    untouched.
    """
    try:
        from gateway.stream_consumer_transport import StreamTransportMixin
    except Exception:
        return

    if getattr(StreamTransportMixin._send_or_edit, "_narration_transport_patched", False):
        return

    _orig_send_or_edit = StreamTransportMixin._send_or_edit
    _orig_metadata_for_send = StreamTransportMixin._metadata_for_send

    async def _send_or_edit(self, text, *, finalize=False, is_turn_final=True, redacted=False):
        if not is_turn_final:
            setattr(self, _IMPLICIT_INTERIM_FLAG, True)
            try:
                return await _orig_send_or_edit(
                    self, text, finalize=finalize, is_turn_final=is_turn_final,
                    redacted=redacted)
            finally:
                setattr(self, _IMPLICIT_INTERIM_FLAG, False)
        return await _orig_send_or_edit(
            self, text, finalize=finalize, is_turn_final=is_turn_final,
            redacted=redacted)

    def _metadata_for_send(self, *, final=False, expect_edits=False):
        meta = _orig_metadata_for_send(self, final=final, expect_edits=expect_edits) or {}
        if getattr(self, _IMPLICIT_INTERIM_FLAG, False):
            meta["_interim_send"] = True
        return meta or None

    _send_or_edit._narration_transport_patched = True
    StreamTransportMixin._send_or_edit = _send_or_edit
    StreamTransportMixin._metadata_for_send = _metadata_for_send


def register(ctx) -> None:
    _patch_telegram_send()
    _patch_transport_interim()


__all__ = ["register"]
