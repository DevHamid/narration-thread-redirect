"""Redirect interim assistant narration to a dedicated Telegram thread.

Hermes delivers interim assistant text (commentary emitted before a tool call)
to the conversation chat with ``metadata["_interim_send"] = True``. This plugin
rewrites those sends to a dedicated thread so the conversation stays clean,
while the turn's final answer still goes to the original chat.

Messages sent to the thread are recorded and deleted after 24h, mirroring
progress-thread-redirect's sweep.
"""

import asyncio
import contextvars
import functools
import json
import os
import sys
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


def _telegram_adapter_classes():
    """Return the TelegramAdapter class(es) actually importable in this process."""
    classes = []
    seen = set()
    for name in (
        "plugins.platforms.telegram.adapter",
        "hermes_plugins.platforms__telegram.adapter",
    ):
        try:
            import importlib
            mod = importlib.import_module(name)
        except Exception:
            continue
        cls = getattr(mod, "TelegramAdapter", None)
        if cls is not None and id(cls) not in seen:
            seen.add(id(cls))
            classes.append(cls)
    return classes


def _patch_telegram_send():
    for TelegramAdapter in _telegram_adapter_classes():
        orig = getattr(TelegramAdapter, "send", None)
        if orig is None or getattr(orig, "_narration_thread_redirect_patched", False):
            continue

        @functools.wraps(orig)
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            _scoped_interim = _INTERIM_SCOPE.get()
            if (TARGET_CHAT_ID and (_redirect_metadata(metadata) or _scoped_interim)
                    and str(chat_id) != TARGET_CHAT_ID):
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


import contextvars

# True only while the stream transport is finalizing a TOOL-BOUNDARY preamble
# (``_push_update`` with ``is_turn_final=False``).  ContextVar so the awaited
# adapter.send inside that call sees it, without leaking into sibling tasks.
_INTERIM_SCOPE: contextvars.ContextVar = contextvars.ContextVar(
    "narration_interim_scope", default=False)

# Which caller means "tool-boundary preamble".  ``_seal_overflow_heads`` also
# sends with is_turn_final=False but that text is part of a long ANSWER being
# split across messages -- redirecting it would tear the answer in two.
_PREAMBLE_CALLERS = frozenset({"_push_update"})

_PATCH_STATE = os.path.join(
    os.environ.get("HERMES_HOME", "/opt/data"), "state", "narration_patch.json")


def _record_patch_state(**extra):
    """Write pid/ts so a live process can be proven to hold the patch."""
    try:
        os.makedirs(os.path.dirname(_PATCH_STATE), exist_ok=True)
        data = {"pid": os.getpid(), "ts": time.time()}
        data.update(extra)
        with open(_PATCH_STATE, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


def _patch_transport_interim():
    """Redirect tool-boundary preambles to the narration thread.

    Preambles ("Root cause isolated. Now fixing the blocker:") are finalized at
    each tool boundary through ``_send_or_edit(..., is_turn_final=False)``, whose
    send metadata never carries ``_interim_send`` -- so the Telegram wrapper below
    never sees them and every tool call posts a full message.  We mark that exact
    scope and let the send wrapper redirect it.

    Deliberately NOT redirected: ``_seal_overflow_heads`` (a long answer split
    across messages) and turn finals.
    """
    try:
        from gateway.stream_consumer_transport import StreamTransportMixin
    except Exception as e:
        _record_patch_state(transport_patched=False, error=repr(e))
        return

    if getattr(StreamTransportMixin._send_or_edit, "_narration_transport_patched", False):
        _record_patch_state(transport_patched=True, already=True)
        return

    _orig_send_or_edit = StreamTransportMixin._send_or_edit

    async def _send_or_edit(self, text, *, finalize=False, is_turn_final=True, redacted=False):
        caller = ""
        if not is_turn_final:
            try:
                caller = sys._getframe(1).f_code.co_name
            except Exception:
                caller = ""
        if caller in _PREAMBLE_CALLERS:
            token = _INTERIM_SCOPE.set(True)
            try:
                return await _orig_send_or_edit(
                    self, text, finalize=finalize, is_turn_final=is_turn_final,
                    redacted=redacted)
            finally:
                _INTERIM_SCOPE.reset(token)
        return await _orig_send_or_edit(
            self, text, finalize=finalize, is_turn_final=is_turn_final,
            redacted=redacted)

    _send_or_edit._narration_transport_patched = True
    StreamTransportMixin._send_or_edit = _send_or_edit
    _record_patch_state(transport_patched=True, already=False)


def register(ctx) -> None:
    _patch_telegram_send()
    _patch_transport_interim()


__all__ = ["register"]
