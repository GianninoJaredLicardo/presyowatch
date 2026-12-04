"""
In-memory cache for Firestore reads, to stay within the daily read quota.

Every Model query (find/all/first/count/get) is cached per collection. Any write through the
Model layer (save/delete/Payment.claim) clears that collection's cache straight away, so the
app always sees its own changes. Changes made outside this process (Firebase console, seed
scripts, a second server process) show up after at most TTL_SECONDS.

This relies on the app running as ONE process (see Procfile: 1 gunicorn worker, many threads).
Set PRESYOWATCH_CACHE_TTL=0 to turn the cache off.
"""
import os
import threading
import time

TTL_SECONDS = float(os.environ.get("PRESYOWATCH_CACHE_TTL", 300))
MAX_ENTRIES_PER_COLLECTION = 2000

_lock = threading.Lock()
_store = {}        # collection -> {key: (expires_at, value)}
_generation = {}   # collection -> int, bumped on every write


def generation(collection):
    with _lock:
        return _generation.get(collection, 0)


def get(collection, key):
    """(True, value) on a fresh hit, else (False, None)."""
    if TTL_SECONDS <= 0:
        return False, None
    with _lock:
        entry = _store.get(collection, {}).get(key)
        if entry and entry[0] > time.monotonic():
            return True, entry[1]
    return False, None


def put(collection, key, value, gen):
    """Store a value read when the collection was at generation `gen`. Skipped if a write
    happened meanwhile, so a slow read can't put pre-write data back into the cache."""
    if TTL_SECONDS <= 0:
        return
    with _lock:
        if _generation.get(collection, 0) != gen:
            return
        bucket = _store.setdefault(collection, {})
        if len(bucket) >= MAX_ENTRIES_PER_COLLECTION:
            bucket.clear()
        bucket[key] = (time.monotonic() + TTL_SECONDS, value)


def invalidate(collection):
    with _lock:
        _generation[collection] = _generation.get(collection, 0) + 1
        _store.pop(collection, None)


def clear():
    with _lock:
        for c in list(_generation) + list(_store):
            _generation[c] = _generation.get(c, 0) + 1
        _store.clear()
