from __future__ import annotations

import json
import math
import os
import tempfile
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

from filelock import FileLock, Timeout

from core.context_management.persistence import dump_view, load_view
from core.context_management.reads import ManualReads


_SAFE_SIMPLE = (str, int, float, bool)

_PARAM_ALLOWLIST = {
    "context_sent",
    "model",
    "prompt",
    "tool_mode",
    "base_directory",
    "active_tools_agent",
    "use_mcp",
    "available_mcp",
    "agent_output_mode",
    "agent_debug",
    "temperature",
    "max_tokens",
    "stream",
}


def _now_ts() -> float:
    try:
        return time.time()
    except Exception:
        return 0.0


def _safe_ts(value: Any) -> float:
    try:
        timestamp = float(value)
        return timestamp if math.isfinite(timestamp) and timestamp > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def session_snippet(value: Any, limit: int = 80) -> str:
    """Return a single-line, bounded excerpt for session descriptions."""
    if not isinstance(value, str):
        return ''
    cleaned = ' '.join(value.split())
    if len(cleaned) > limit:
        if limit < 3:
            return cleaned[:max(0, limit)]
        return cleaned[:limit - 3].rstrip() + '...'
    return cleaned


def format_session_description(item: Dict[str, Any], *, short_id: bool = False) -> str:
    """Format a saved session for listings and interactive choices."""
    timestamp = item.get('updated') or item.get('mtime') or item.get('created')
    when = 'Unknown date'
    if timestamp:
        try:
            when = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(timestamp)))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    sid = str(item.get('id') or '')
    if short_id and len(sid) > 12:
        sid = sid[:12] + '...'
    count = item.get('turn_count', 0)
    parts = [when, f"{count} {'turn' if count == 1 else 'turns'}"]
    if item.get('origin') == 'programmatic':
        parts.append('programmatic')
    if item.get('model'):
        parts.append(session_snippet(item['model'], 40))
    parts.append(f"{sid} [{session_snippet(item.get('kind') or 'session', 20)}]")
    lines = [' · '.join(parts)]
    if item.get('title'):
        lines.append(f"  Title: {session_snippet(item['title'])}")
    lines.append(f"  Started: {session_snippet(item.get('first_user')) or '(no user text)'}")
    if count > 1:
        lines.append(f"  Latest: {session_snippet(item.get('last_user')) or '(no user text)'}")
    return '\n'.join(lines)


def _safe_json_value(value: Any) -> Any:
    if isinstance(value, _SAFE_SIMPLE):
        return value
    if isinstance(value, (list, tuple)):
        return [_safe_json_value(v) for v in value]
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                continue
            out[k] = _safe_json_value(v)
        return out
    try:
        json.dumps(value)
        return value
    except Exception:
        try:
            return str(value)
        except Exception:
            return None


def _extract_turn_context(session, turn: dict) -> List[dict]:
    items: List[dict] = []
    ctx_items = turn.get("context") or []
    if not isinstance(ctx_items, list):
        return items
    for idx, entry in enumerate(ctx_items):
        if not isinstance(entry, dict):
            continue
        ctx_type = entry.get("type")
        ctx_obj = entry.get("context")
        if not ctx_type or not ctx_obj:
            continue
        try:
            data = ctx_obj.get() if hasattr(ctx_obj, "get") else None
        except Exception:
            data = None
        if data is None:
            continue
        items.append(
            {
                "type": str(ctx_type),
                "idx": idx,
                "data": _safe_json_value(data),
            }
        )
    return items


def _serialize_turn(session, turn: dict) -> dict:
    out: Dict[str, Any] = {}
    for key, value in turn.items():
        if key == "context":
            continue
        out[key] = _safe_json_value(value)
    ctx = _extract_turn_context(session, turn)
    if ctx:
        out["context"] = ctx
    return out


def _serialize_contexts(session) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for ctx_type, ctx_list in (session.context or {}).items():
        if ctx_type in ("chat", "prompt"):
            continue
        items: List[dict] = []
        for idx, ctx in enumerate(ctx_list or []):
            try:
                data = ctx.get() if hasattr(ctx, "get") else None
            except Exception:
                data = None
            if data is None:
                continue
            items.append({"id": idx, "data": _safe_json_value(data)})
        if items:
            out[str(ctx_type)] = items
    return out


def saved_params(data):
    """Read only scalar settings supported by the saved-session format."""
    params = data.get('params') or {}
    if not isinstance(params, dict):
        raise ValueError('Invalid saved session settings')
    return {key: value for key, value in params.items()
            if key in _PARAM_ALLOWLIST and isinstance(value, _SAFE_SIMPLE)}


def _select_params(session) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    try:
        current = session.get_params() or {}
    except Exception:
        current = {}
    for key in _PARAM_ALLOWLIST:
        val = current.get(key)
        if isinstance(val, _SAFE_SIMPLE):
            params[key] = val
    return params


def generate_session_id(prefix: str = "sess") -> str:
    try:
        token = uuid.uuid4().hex[:8]
    except Exception:
        token = "00000000"
    return f"{prefix}_{int(_now_ts())}_{token}"


def serialize_session(session, *, kind: str = "session", title: Optional[str] = None, session_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        chat = session.get_context("chat")
        turns = chat.get("all") if chat else []
    except Exception:
        turns = []

    sid = session_id or getattr(session, "session_uid", None) or generate_session_id("sess")
    updated = _now_ts()
    created = updated
    if kind == 'session':
        created = _safe_ts(session.get_user_data('__session_created__')) or updated
        session.set_user_data('__session_created__', created)
        if title is None:
            title = session.get_user_data('__session_title__', '')
        else:
            session.set_user_data('__session_title__', title)

    payload = {
        "version": 1,
        "id": sid,
        "kind": kind,
        "origin": getattr(session, "session_origin", "interactive"),
        "created": created,
        "updated": updated,
        "title": title or "",
        "params": _select_params(session),
        "chat": [_serialize_turn(session, t) for t in (turns or []) if isinstance(t, dict)],
        "contexts": _serialize_contexts(session),
    }
    if not getattr(session, 'private', False):
        view = dump_view(getattr(session, 'context_projection', None), turns)
        if view:
            payload['compaction'] = view
    return payload


def _resolve_sessions_dir(session, override: Optional[str] = None) -> str:
    if override:
        return os.path.expanduser(override)
    try:
        raw = session.get_option("SESSIONS", "session_directory", fallback="~/.config/iptic-memex/sessions")
        if isinstance(raw, str):
            return os.path.expanduser(raw)
    except Exception:
        pass
    return os.path.expanduser("~/.config/iptic-memex/sessions")


def session_path(session, sid, directory=None):
    """Return the canonical save path for an ID in the configured store."""
    if not isinstance(sid, str) or not sid or sid != os.path.basename(sid) or sid in ('.', '..'):
        raise ValueError('Invalid session ID')
    return os.path.abspath(os.path.join(_resolve_sessions_dir(session, directory),
                                        f'{sid}.ims.json'))


def session_lock(path):
    """Return a crash-released, nonblocking writer lock shared across frontends."""
    directory, filename = os.path.split(os.path.abspath(path))
    return FileLock(os.path.join(directory, '.locks', filename + '.lock'),
                    timeout=0, thread_local=False)


def _writer(session, path):
    lock = getattr(session, '_session_file_lock', None)
    candidate = session_lock(path)
    if lock is not None and lock.lock_file == candidate.lock_file:
        return lock
    return candidate


def retain_session_lock(session, lock):
    """Hold this lock through autosave on close, or until a different file is loaded."""
    if lock is not None:
        lock.acquire()
    old = getattr(session, '_session_file_lock', None)
    session._session_file_lock = lock
    if old is not None:
        old.release()


def resume_session_file(session, path):
    """Load a saved conversation under its writer lock, or fork a checkpoint."""
    data = load_session_data(path)
    if str(data.get('kind') or 'session').lower() == 'checkpoint':
        apply_session_data(session, data, fork=True)
        retain_session_lock(session, None)
        return True
    sid = data.get('id') or generate_session_id()
    destination = session_path(session, sid)
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    lock = _writer(session, destination)
    with lock:
        # A sender may have committed a turn since the initial ID lookup.
        data = load_session_data(path)
        if (data.get('id') or sid) != sid:
            raise ValueError('Session identity changed while loading')
        apply_session_data(session, {**data, 'id': sid})
        retain_session_lock(session, lock)
    return False


def save_session(session, *, kind: str = "session", title: Optional[str] = None,
                 session_id: Optional[str] = None, directory: Optional[str] = None,
                 params: Optional[dict] = None) -> str:
    if getattr(session, 'private', False):
        raise PermissionError('Saving sessions is unavailable in a private session')
    sid = session_id or getattr(session, "session_uid", None)
    if not sid:
        sid = generate_session_id("sess" if kind == "session" else "ckpt")
    if kind == "checkpoint":
        sid = generate_session_id("ckpt")

    data = serialize_session(session, kind=kind, title=title, session_id=sid)
    if params is not None:
        data["params"] = params
    out_dir = _resolve_sessions_dir(session, directory)
    os.makedirs(out_dir, exist_ok=True)
    path = session_path(session, sid, directory)
    with _writer(session, path):
        stream = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=out_dir,
                                             delete=False)
        try:
            with stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(stream.name, path)
        finally:
            if os.path.exists(stream.name):
                os.unlink(stream.name)
    return path


def prune_sessions(session, *, kind: str = "session", limit: Optional[int] = None, directory: Optional[str] = None) -> int:
    origin = getattr(session, 'session_origin', 'interactive')
    if limit is None:
        try:
            key = "session_autosave_limit" if kind == "session" else "session_checkpoint_limit"
            if origin == 'programmatic':
                key = 'programmatic_' + key
            raw = session.get_option("SESSIONS", key, fallback=None)
            if isinstance(raw, int):
                limit = raw
            elif isinstance(raw, str) and raw.strip().isdigit():
                limit = int(raw.strip())
        except Exception:
            limit = None
    if not limit or limit <= 0:
        return 0
    items = list_sessions(session, directory=directory, origin=origin)
    filtered = [it for it in items if (it.get("kind") or "session") == kind]
    if len(filtered) <= limit:
        return 0
    removed = 0
    for it in filtered[limit:]:
        path = it.get("path")
        if not path:
            continue
        try:
            with session_lock(path):
                # A concurrent send may have refreshed this entry since listing.
                if os.path.getmtime(path) == it['mtime']:
                    os.remove(path)
                    removed += 1
        except (OSError, Timeout):
            continue
    return removed


def load_session_data(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get('chat', []), list):
        raise ValueError('Invalid saved session')
    if any(not isinstance(turn, dict) for turn in data.get('chat', [])):
        raise ValueError('Invalid saved transcript')
    return data


def list_sessions(session, directory: Optional[str] = None, *, origin='interactive') -> List[Dict[str, Any]]:
    def _safe_str(value: Any) -> str:
        if isinstance(value, str):
            return value
        if value is None:
            return ""
        try:
            return str(value)
        except Exception:
            return ""

    def _user_messages(chat: Any) -> List[str]:
        if not isinstance(chat, list):
            return []
        messages = []
        for turn in chat:
            if not isinstance(turn, dict):
                continue
            role = _safe_str(turn.get("role")).lower()
            if role != "user":
                continue
            meta = turn.get('meta')
            if isinstance(meta, dict) and meta.get('auto_submit'):
                continue
            msg = turn.get("message")
            if msg is None:
                msg = turn.get("content")
            snippet = session_snippet(msg)
            if not snippet and not msg and not turn.get('context'):
                continue
            messages.append(snippet)
        return messages

    out_dir = _resolve_sessions_dir(session, directory)
    if not os.path.isdir(out_dir):
        return []
    items: List[Dict[str, Any]] = []
    for fname in os.listdir(out_dir):
        if not fname.endswith(".ims.json"):
            continue
        path = os.path.join(out_dir, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                mtime = os.fstat(f.fileno()).st_mtime
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        saved_origin = data.get('origin', 'interactive')
        if origin is not None and saved_origin != origin:
            continue
        params = data.get("params") if isinstance(data.get("params"), dict) else {}
        model = _safe_str(params.get("model"))
        created = _safe_ts(data.get("created"))
        updated = _safe_ts(data.get("updated"))
        messages = _user_messages(data.get("chat"))
        items.append(
            {
                "id": data.get("id") or fname,
                "kind": data.get("kind") or "session",
                "title": data.get("title") or "",
                "path": path,
                "mtime": mtime,
                "origin": saved_origin,
                "created": created,
                "updated": updated,
                "model": model,
                "first_user": messages[0] if messages else '',
                "last_user": messages[-1] if messages else '',
                "turn_count": len(messages),
            }
        )
    items.sort(
        key=lambda x: (
            x.get('updated') or x.get('mtime') or x.get('created') or 0.0,
            str(x.get('id') or ''),
        ),
        reverse=True,
    )
    return items


def resolve_session_path(session, target: str, directory: Optional[str] = None) -> str:
    if not target:
        return ""
    if os.path.isfile(target):
        return target
    items = list_sessions(session, directory=directory, origin=None)
    for it in items:
        if it.get("id") == target:
            return it.get("path") or ""
    for it in items:
        path = it.get("path") or ""
        if os.path.basename(path).startswith(target):
            return path
    return ""


def latest_session_path(session, directory: Optional[str] = None) -> str:
    items = list_sessions(session, directory=directory)
    if not items:
        return ""
    return items[0].get("path") or ""


def _build_turn_context(session, ctx_items: Iterable[dict]) -> List[dict]:
    out: List[dict] = []
    for idx, entry in enumerate(ctx_items or []):
        if not isinstance(entry, dict):
            continue
        ctx_type = entry.get("type")
        data = entry.get("data")
        if not ctx_type:
            continue
        try:
            ctx_obj = session.create_context(ctx_type, data)
        except Exception:
            ctx_obj = None
        if not ctx_obj:
            continue
        out.append({"type": ctx_type, "idx": idx, "context": ctx_obj})
    return out


def apply_session_data(session, data: Dict[str, Any], *, fork: bool = False, restore_params=True) -> None:
    if getattr(session, '_active_run_id', None):
        raise RuntimeError('Cannot load a session during an active run')
    if not isinstance(data, dict):
        return

    session.session_origin = data.get("origin", "interactive")
    session_id = data.get("id")
    if fork or not session_id:
        session_id = generate_session_id("sess")
    try:
        session.session_uid = session_id
        session.set_user_data("session_uid", session_id)
        session.set_user_data('__session_created__', _now_ts() if fork else data.get('created'))
        session.set_user_data('__session_title__', data.get('title') or '')
    except Exception:
        pass

    # Apply params (best-effort, safe subset only)
    params = data.get("params")
    if restore_params and isinstance(params, dict):
        for key, value in params.items():
            if key in _PARAM_ALLOWLIST:
                try:
                    session.set_option(key, value)
                except Exception:
                    pass

    # Clear non-chat/prompt contexts and rebuild session-level contexts
    try:
        for ctx_type in list(session.context.keys()):
            if ctx_type not in ("chat", "prompt"):
                session.remove_context_type(ctx_type)
    except Exception:
        pass

    contexts = data.get("contexts")
    if isinstance(contexts, dict):
        for ctx_type, items in contexts.items():
            if ctx_type in ("chat", "prompt"):
                continue
            if not isinstance(items, list):
                continue
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                data_val = entry.get("data")
                try:
                    session.add_context(ctx_type, data_val)
                except Exception:
                    continue

    # Clear previous manual state even for legacy saves with no compaction data.
    if isinstance(getattr(session, 'context_projection', None), ManualReads):
        session.context_projection = None

    # Rebuild chat
    try:
        chat = session.get_context("chat") or session.add_context("chat")
    except Exception:
        chat = None
    if chat:
        turns_out: List[dict] = []
        turns = data.get("chat")
        if isinstance(turns, list):
            for idx, t in enumerate(turns):
                if not isinstance(t, dict):
                    continue
                ctx_items = _build_turn_context(session, t.get("context") or [])
                t_copy = dict(t)
                t_copy["context"] = ctx_items if ctx_items else None
                # Ensure meta includes id/index
                meta = t_copy.get("meta")
                if not isinstance(meta, dict):
                    meta = {}
                if "id" not in meta:
                    try:
                        meta["id"] = chat._short_id(idx + 1)
                    except Exception:
                        meta["id"] = str(idx + 1)
                if "index" not in meta:
                    meta["index"] = idx + 1
                t_copy["meta"] = meta
                turns_out.append(t_copy)
        try:
            chat.conversation = turns_out
        except Exception:
            pass

        if 'compaction' in data and getattr(session, 'context_projection', None) is None:
            try:
                session.context_projection = load_view(data['compaction'], chat.get('all'))
            except (KeyError, TypeError, ValueError, AttributeError):
                message = 'Invalid or outdated compaction state. Using the original history.'
                if getattr(session, 'ui', None):
                    session.ui.emit('warning', {'message': message})
                else:
                    import warnings
                    warnings.warn(message, stacklevel=2)
