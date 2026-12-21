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
    """Return every TelegramAdapter class object live in this process.

    The loader can import the platform module under more than one name
    (``plugins.platforms.telegram.adapter`` vs ``hermes_plugins.platforms__telegram.adapter``),
    which yields distinct class objects.  Scan sys.modules so none is missed.
    """
    classes = []
    seen = set()
    for _name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        cls = getattr(mod, "TelegramAdapter", None)
        if isinstance(cls, type) and id(cls) not in seen:
            seen.add(id(cls))
            classes.append(cls)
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
        if isinstance(cls, type) and id(cls) not in seen:
            seen.add(id(cls))
            classes.append(cls)
    return classes


_SEND_LOG = os.path.join(
    os.environ.get("HERMES_HOME", "/opt/data"), "state", "narration_send.log")


def _log_send(**kw):
    """Append one JSON line per send so redirect behaviour is observable."""
    try:
        path = _SEND_LOG
        if os.path.exists(path) and os.path.getsize(path) > 400_000:
            os.replace(path, path + ".1")
        kw["ts"] = time.time()
        with open(path, "a") as f:
            f.write(json.dumps(kw) + "\n")
    except Exception:
        pass


def _patch_telegram_send():
    for TelegramAdapter in _telegram_adapter_classes():
        orig = getattr(TelegramAdapter, "send", None)
        if orig is None:
            continue
        if getattr(orig, "_narration_send_version", 0) == _PATCH_VERSION:
            continue
        prev = getattr(orig, "_narration_orig", None)
        if prev is not None:
            orig = prev

        @functools.wraps(orig)
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            _scoped_interim = _INTERIM_SCOPE.get()
            md_in = metadata if isinstance(metadata, dict) else {}
            _thread_in = str(md_in.get("thread_id") or "")
            _already = (str(chat_id) == TARGET_CHAT_ID
                        and _thread_in == TARGET_THREAD_ID)
            _log_send(cls=TelegramAdapter.__module__, chat=str(chat_id),
                      thread=_thread_in,
                      interim_marker=bool(md_in.get("_interim_send")),
                      notify=bool(md_in.get("notify")),
                      scope=bool(_scoped_interim),
                      text=str(content)[:60])
            # Narration belongs in the narration thread even when the session
            # itself lives in another topic of the same group.
            _progress_thread = _thread_in in _PROGRESS_THREADS
            _omh_recall = str(content).lstrip().startswith("🧠 OMH —")
            # In a DM only the final answer belongs; anything that is not flagged
            # notify=True is mid-turn narration and goes to the narration thread.
            _dm_non_final = (str(chat_id) in _DM_CHATS and not md_in.get("notify")
                             and len(str(content)) <= 400)  # long text = answer, keep in DM
            if (TARGET_CHAT_ID and not _progress_thread
                    and (_redirect_metadata(metadata) or _scoped_interim
                         or _omh_recall or _dm_non_final)
                    and not _already):
                md = dict(metadata)
                md["thread_id"] = TARGET_THREAD_ID
                for k in ("telegram_reply_to_message_id", "direct_messages_topic_id",
                          "telegram_dm_topic_reply_fallback"):
                    md.pop(k, None)
                result = await orig(self, TARGET_CHAT_ID, content, None, md)
                mid = getattr(result, "message_id", None)
                _log_send(redirected=True, ok=bool(getattr(result, "success", False)),
                          mid=str(mid or ""))
                if getattr(result, "success", False) and mid:
                    _append_history(mid, time.time())
                    try:
                        await _sweep_expired(self)
                    except Exception:
                        pass
                return result
            return await orig(self, chat_id, content, reply_to, metadata)

        send._narration_thread_redirect_patched = True
        send._narration_send_version = _PATCH_VERSION
        send._narration_orig = orig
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

_PATCH_VERSION = 13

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


def _is_telegram(adapter) -> bool:
    mod = type(adapter).__module__
    return mod.startswith("plugins.platforms.telegram") or mod.startswith(
        "hermes_plugins.platforms__telegram")


# Dedupe real narration messages: the same preamble text can be pushed more than
# once at a boundary; one thread message per distinct text per 5 minutes.
_RECENT_TEXT: dict = {}


def _is_duplicate(text: str) -> bool:
    now = time.time()
    key = " ".join(text.split())[:400]
    last = _RECENT_TEXT.get(key)
    _RECENT_TEXT[key] = now
    for k, ts in list(_RECENT_TEXT.items()):
        if now - ts > 300:
            _RECENT_TEXT.pop(k, None)
    return last is not None and now - last < 300


async def _post_narration(adapter, text: str) -> bool:
    """Post one preamble into the narration thread, bypassing draft streaming."""
    try:
        result = await adapter.send(
            chat_id=TARGET_CHAT_ID, content=text, reply_to=None,
            metadata={"thread_id": TARGET_THREAD_ID, "_interim_send": True})
    except Exception as e:
        _log_send(narration_error=repr(e)[:120])
        return False
    mid = getattr(result, "message_id", None)
    ok = bool(getattr(result, "success", False))
    _log_send(narration_posted=True, ok=ok, mid=str(mid or ""), text=text[:60])
    if ok and mid:
        _append_history(mid, time.time())
        try:
            await _sweep_expired(adapter)
        except Exception:
            pass
    return ok


def _patch_transport_interim():
    """Redirect tool-boundary preambles to the narration thread.

    Preambles ("Root cause isolated. Now fixing the blocker:") are finalized at
    each tool boundary through ``_send_or_edit(..., is_turn_final=False)``.  With
    Telegram draft streaming enabled that text never reaches ``adapter.send`` --
    it is pushed as a transient draft in the DM, so a send-level wrapper can't
    catch it.  We intercept at the transport: the boundary text is posted
    straight into the narration thread and the draft path is skipped for it.

    Deliberately NOT redirected: ``_seal_overflow_heads`` (a long answer split
    across messages) and turn finals.
    """
    try:
        from gateway.stream_consumer_transport import StreamTransportMixin
    except Exception as e:
        _record_patch_state(transport_patched=False, error=repr(e))
        return

    if getattr(StreamTransportMixin._send_or_edit, "_narration_patch_version", 0) == _PATCH_VERSION:
        _record_patch_state(transport_patched=True, already=True)
        return
    # Reload: unwrap the previous version before installing this one.
    prev = getattr(StreamTransportMixin._send_or_edit, "_narration_orig", None)
    if prev is not None:
        StreamTransportMixin._send_or_edit = prev

    _orig_send_or_edit = StreamTransportMixin._send_or_edit

    async def _send_or_edit(self, text, *, finalize=False, is_turn_final=True, redacted=False):
        caller = ""
        try:
            caller = sys._getframe(1).f_code.co_name
        except Exception:
            caller = ""
        if (not is_turn_final) or finalize:
            _log_send(transport=True, caller=caller, finalize=bool(finalize),
                      turn_final=bool(is_turn_final), chat=str(getattr(self, "chat_id", "")),
                      chars=len(text or ""), text=str(text or "")[:40])
        if caller in _PREAMBLE_CALLERS and TARGET_CHAT_ID:
            adapter = getattr(self, "adapter", None)
            if adapter is not None and _is_telegram(adapter):
                body = (self._clean_for_display(text)
                        if hasattr(self, "_clean_for_display") else text)
                body = (body or "").strip()
                if not body:
                    return True
                if not finalize:
                    # Mid-stream frame: don't open a draft in the DM either.
                    return True
                if _is_duplicate(body):
                    return True
                if await _post_narration(adapter, body):
                    return True
                # Post failed (thread gone / bot kicked): fall back to the DM.
                _log_send(narration_fallback=True, text=body[:60])
        return await _orig_send_or_edit(
            self, text, finalize=finalize, is_turn_final=is_turn_final,
            redacted=redacted)

    _send_or_edit._narration_transport_patched = True
    _send_or_edit._narration_patch_version = _PATCH_VERSION
    _send_or_edit._narration_orig = _orig_send_or_edit
    StreamTransportMixin._send_or_edit = _send_or_edit
    _record_patch_state(transport_patched=True, already=False)


def _patch_relay_send():
    """Relay-fronted sessions (multiplexed profiles) send through RelayAdapter.

    Those never touch TelegramAdapter.send in this process, so narration from a
    relayed profile has to be re-pointed here too.
    """
    try:
        from gateway.relay.adapter import RelayAdapter
    except Exception as e:
        _record_patch_state(relay_patched=False, relay_error=repr(e)[:120])
        return
    orig = getattr(RelayAdapter, "send", None)
    if orig is None:
        return
    if getattr(orig, "_narration_relay_version", 0) == _PATCH_VERSION:
        return
    prev = getattr(orig, "_narration_orig", None)
    if prev is not None:
        orig = prev

    @functools.wraps(orig)
    async def send(self, chat_id, content, reply_to=None, metadata=None):
        md_in = metadata if isinstance(metadata, dict) else {}
        interim = bool(md_in.get("_interim_send")) or _INTERIM_SCOPE.get()
        thread_in = str(md_in.get("thread_id") or "")
        _log_send(cls="RelayAdapter", chat=str(chat_id), thread=thread_in,
                  interim_marker=bool(md_in.get("_interim_send")),
                  scope=bool(_INTERIM_SCOPE.get()), text=str(content)[:60])
        if (TARGET_CHAT_ID and interim
                and not (str(chat_id) == TARGET_CHAT_ID and thread_in == TARGET_THREAD_ID)):
            md = dict(md_in)
            md["thread_id"] = TARGET_THREAD_ID
            for k in ("telegram_reply_to_message_id", "direct_messages_topic_id",
                      "telegram_dm_topic_reply_fallback"):
                md.pop(k, None)
            result = await orig(self, TARGET_CHAT_ID, content, None, md)
            _log_send(redirected=True, via="relay",
                      ok=bool(getattr(result, "success", False)),
                      mid=str(getattr(result, "message_id", "") or ""))
            return result
        return await orig(self, chat_id, content, reply_to, metadata)

    send._narration_relay_version = _PATCH_VERSION
    send._narration_orig = orig
    RelayAdapter.send = send


def _patch_telegram_draft():
    """Log draft frames: DMs stream commentary as drafts, which never hit send()."""
    for TelegramAdapter in _telegram_adapter_classes():
        orig = getattr(TelegramAdapter, "send_draft", None)
        if orig is None:
            continue
        if getattr(orig, "_narration_draft_version", 0) == _PATCH_VERSION:
            continue
        prev = getattr(orig, "_narration_orig", None)
        if prev is not None:
            orig = prev

        @functools.wraps(orig)
        async def send_draft(self, chat_id, draft_id, content, metadata=None):
            md_in = metadata if isinstance(metadata, dict) else {}
            _log_send(cls="draft", chat=str(chat_id), draft_id=str(draft_id),
                      thread=str(md_in.get("thread_id") or ""),
                      chars=len(content or ""), text=str(content or "")[:60])
            return await orig(self, chat_id, draft_id, content, metadata)

        send_draft._narration_draft_version = _PATCH_VERSION
        send_draft._narration_orig = orig
        TelegramAdapter.send_draft = send_draft


# Status lines the gateway/plugins emit mid-turn without the interim marker.
_PROGRESS_THREADS = frozenset({"3235"})  # progress plugin owns these sends
_DM_CHATS = frozenset({"410848670"})  # finals only; narration goes to the thread


def _patch_send_commentary():
    """Commentary (assistant text before a tool call) is narration by definition.

    ``_send_commentary`` is the only place that delivers it, and its own metadata
    marker is not always stamped, so redirect here rather than in the adapter.
    """
    try:
        from gateway.stream_consumer_fallback import StreamFallbackMixin
    except Exception as e:
        _record_patch_state(commentary_patched=False, commentary_error=repr(e)[:120])
        return
    orig = getattr(StreamFallbackMixin, "_send_commentary", None)
    if orig is None:
        return
    if getattr(orig, "_narration_commentary_version", 0) == _PATCH_VERSION:
        return
    prev = getattr(orig, "_narration_orig", None)
    if prev is not None:
        orig = prev

    @functools.wraps(orig)
    async def _send_commentary(self, text):
        adapter = getattr(self, "adapter", None)
        if TARGET_CHAT_ID and adapter is not None and _is_telegram(adapter):
            body = (self._clean_for_display(text) if hasattr(self, "_clean_for_display") else text) or ""
            body = body.strip()
            if body and not _is_duplicate(body) and await _post_narration(adapter, body):
                return True
        return await orig(self, text)

    _send_commentary._narration_commentary_version = _PATCH_VERSION
    _send_commentary._narration_orig = orig
    StreamFallbackMixin._send_commentary = _send_commentary


def register(ctx) -> None:
    _patch_telegram_send()
    _patch_telegram_draft()
    _patch_relay_send()
    _patch_send_commentary()
    _patch_transport_interim()


__all__ = ["register"]
