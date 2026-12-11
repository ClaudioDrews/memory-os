"""Session-isolated lifecycle, adapted from the Lucidus recovery adapter.

Capture is incremental and at most once per turn, across process restarts.
A failed/interrupted extraction stays recorded; it is not silently retried.
"""
import contextlib
import hashlib
import logging
import os
import re
import sqlite3
import threading
import unicodedata
from collections import OrderedDict
from contextvars import ContextVar
from . import hooks, state

log = logging.getLogger(__name__)
context = ContextVar('icarus_session', default='')
_lock = threading.RLock()
_sessions = OrderedDict()


def memory_opt_out(message):
    text = unicodedata.normalize('NFKD', message.casefold())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return bool(re.search(r"somente leitura|apenas leitura|read.only|nao (?:memorize|memoriza|guarde|registre|salve|anote)|do not (?:remember|save|store)|don.t (?:remember|save|store)|sem (?:grav|salv)", text))


# An extracted entry that only repeats what this turn injected is a recalled
# memory fed back into the Fabric, not something new.
_RESTATEMENT_THRESHOLD = 0.7   # share of an entry's tokens found in the injected text
_INJECTED_MAX_CHARS = 20000    # injected text kept per turn
_TOKEN_RE = re.compile(r"[^\W_]{3,}")
# Labels of the blocks hooks.pre_llm_call and hooks.on_session_start inject;
# "[qdrant" also covers the "[qdrant-<level>]" variants.
_INJECTED_BLOCK_LABELS = ('[fabric]', '[qdrant', '[sessions]', '[facts]', '[creative]',
                          '[memory-retrieval-warning]', '<memory-context>', '</memory-context>')
# Blocks hooks builds as one flat paragraph instead of indented lines.
_INJECTED_FLAT_LABELS = ('[memory-retrieval-warning]', '<memory-context>')


def _fold_tokens(text):
    """Lowercase, accent-folded words of at least three characters."""
    folded = unicodedata.normalize('NFKD', (text or '').casefold())
    folded = ''.join(c for c in folded if not unicodedata.combining(c))
    return set(_TOKEN_RE.findall(folded))


def _restates_injected(entry, injected):
    """True when an extracted entry only restates the context injected this turn."""
    if not injected:
        return False
    tokens = _fold_tokens(entry['content'] + ' ' + entry['summary'])
    if not tokens:
        return False
    return len(tokens & _fold_tokens(injected)) / len(tokens) >= _RESTATEMENT_THRESHOLD


def _strip_injected_blocks(text):
    """Remove injected memory blocks a user message may already carry.

    hooks.pre_llm_call joins its blocks with a blank line and indents their
    lines, so a block starts at one of the labels and runs through its indented
    lines and blank lines until the first line that is neither. The flat blocks
    (the retrieval warning, the memory-context wrapper) are one paragraph and
    run until the next blank line. Text without a label is returned unchanged.
    """
    if not text or not any(label in text for label in _INJECTED_BLOCK_LABELS):
        return text
    kept = []
    skipping = False
    flat = False
    for line in text.splitlines():
        label = next((name for name in _INJECTED_BLOCK_LABELS if line.lstrip().startswith(name)), '')
        if label:
            skipping, flat = True, label in _INJECTED_FLAT_LABELS
            continue
        if skipping:
            if not line.strip():
                if flat:
                    skipping = False
                continue
            if flat or line[:1].isspace():
                continue
            skipping = False
        kept.append(line)
    return '\n'.join(kept)


def _session(sid):
    if sid not in _sessions:
        _sessions[sid] = {'tokens': set(), 'fabric': set(), 'qdrant': set(), 'sessions': set(), 'pending': OrderedDict(), 'injected': ''}
    _sessions.move_to_end(sid)
    if len(_sessions) > 128:
        # Never evict unpersisted turns; reject excess active sessions instead.
        for key in list(_sessions):
            if key != sid and not _sessions[key]['pending']:
                del _sessions[key]
                break
        else:
            del _sessions[sid]
            raise RuntimeError('Icarus active session limit reached')
    return _sessions[sid]


def on_session_start(session_id='', **kwargs):
    context.set(session_id)
    with _lock:
        _session(session_id)
    # Hermes owns SOUL/MEMORY injection. Do not rewrite MEMORY.md from Fabric.
    # hooks.on_session_start creates the creative state file (cycle += 1) and
    # returns the session context; a failure there must not break the session.
    try:
        return hooks.on_session_start(session_id=session_id, platform=kwargs.get('platform', ''))
    except Exception as exc:
        log.warning('Icarus session start hooks failed: %s: %s', type(exc).__name__, exc)
        return None


def pre_llm_call(session_id='', user_message='', **kwargs):
    if not session_id:
        return None
    context.set(session_id)
    # Legacy recall globals are swapped atomically. Distinct sessions retain
    # their own topic gate and delivered IDs even when callbacks interleave.
    with _lock:
        s = _session(session_id)
        state.session_id = session_id
        hooks._last_query_tokens = s['tokens']
        hooks._injected_fabric = s['fabric']
        hooks._injected_qdrant = s['qdrant']
        hooks._injected_sessions = s['sessions']
        s['injected'] = ''
        try:
            result = hooks.pre_llm_call(session_id=session_id, user_message=user_message, **kwargs)
        finally:
            s['tokens'] = hooks._last_query_tokens
        # What this turn injected: on_session_end drops extracted entries that
        # only restate it, so recalled memory is not fed back into the Fabric.
        text = result.get('context') if isinstance(result, dict) else ''
        s['injected'] = str(text or '')[:_INJECTED_MAX_CHARS]
        return result


def post_llm_call(session_id='', user_message='', assistant_response='', platform='', turn_id='', **kwargs):
    context.set(session_id)
    # Creative tracking runs before the capture guards and is independent of
    # them. hooks.post_llm_call is deliberately not called: its state.exchanges
    # and state.pending_events side effects are only consumed by
    # hooks.on_session_end, which this lifecycle does not use, and they would
    # grow without bound.
    if (assistant_response and not session_id.startswith('cron_') and platform != 'cron'
            and not memory_opt_out(user_message)):
        try:
            hooks._track_creative(assistant_response)
        except Exception as exc:
            log.warning('Icarus creative tracking failed: %s: %s', type(exc).__name__, exc)
    if (os.environ.get('ICARUS_CAPTURE_ENABLED', '1') != '1' or not session_id
            or session_id.startswith('cron_') or platform == 'cron'
            or memory_opt_out(user_message) or hooks._is_social_close(user_message)
            or len(assistant_response.strip()) < 120):
        return
    turn = str(turn_id or hashlib.sha256((user_message + '\0' + assistant_response).encode()).hexdigest())
    with _lock:
        s = _session(session_id)
        pending = s['pending']
        if len(pending) >= 32 and turn not in pending:
            log.warning('Icarus pending turn limit reached; capture skipped')
            return
        pending[turn] = (user_message[:5000], assistant_response[:10000], platform, s['injected'])


def _write_creative_file():
    """Mirror the creative state in CREATIVE.md; never let it break a session.

    hooks.on_session_end is deliberately not used for this: it runs a second
    LLM extraction whenever state.exchanges is not empty, and this lifecycle
    never fills it (hooks.post_llm_call is not called, for that reason).
    """
    try:
        state.write_memory_file(state.load_creative())
    except Exception as exc:
        log.warning('Icarus creative state write failed: %s: %s', type(exc).__name__, exc)


def on_session_end(session_id='', interrupted=False, **kwargs):
    context.set(session_id)
    with _lock:
        s = _sessions.get(session_id)
        items = list(s['pending'].items()) if s else []
        if s:
            s['pending'].clear()
    if interrupted or not items:
        _write_creative_file()
        return
    home = state.hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    for turn, (user, answer, platform, injected) in items:
        with contextlib.closing(sqlite3.connect(home / 'icarus-capture.sqlite3', timeout=30)) as con, con:
            con.execute('CREATE TABLE IF NOT EXISTS turns (session TEXT, turn TEXT, status TEXT, PRIMARY KEY(session,turn))')
            if not con.execute('INSERT OR IGNORE INTO turns VALUES (?,?,?)', (session_id, turn, 'processing')).rowcount:
                continue
        try:
            entries = hooks._llm_extract_entries('User:\n' + _strip_injected_blocks(user) + '\nAssistant:\n' + answer)
            written = 0
            for entry in entries[:2]:
                if _restates_injected(entry, injected):
                    continue
                state.write_entry(entry['type'], entry['content'], entry['summary'],
                                  platform=platform or 'cli', training_value=entry.get('training_value', 'normal'),
                                  source_session_id=session_id, automatic=True, status='completed')
                written += 1
            if not entries:
                status = 'empty_or_unavailable'
            elif written:
                status = 'processed'
            else:
                # Every entry only repeated what this turn injected.
                status = 'restated_context'
        except Exception as exc:
            if 'budget' in str(exc).lower():
                # The daily automatic-capture budget is a deliberate stop, not a
                # transient error: reporting it as 'failed' hides the fact that
                # every later turn today will also be dropped.
                log.warning('Icarus capture skipped: %s — turn recorded as '
                            'budget_reached; raise ICARUS_MAX_DAILY_ENTRIES '
                            '(default 12) to capture more today', exc)
                status = 'budget_reached'
            else:
                log.warning('Icarus capture failed: %s: %s', type(exc).__name__, exc)
                status = 'failed'
        with contextlib.closing(sqlite3.connect(home / 'icarus-capture.sqlite3', timeout=30)) as con, con:
            con.execute('UPDATE turns SET status=? WHERE session=? AND turn=?', (status, session_id, turn))
    _write_creative_file()
