"""
Remembers the answers of model calls whose answer does not need to change between runs, so the same question is not paid
for twice: the option planner's impossible-combination rules, the dimension brief, the shared dropdown value lists.

An entry is keyed by a hash of everything that decides the answer: the kind of call, the model, the full system prompt and
the full message. Change any of them (another model, an edited prompt, other dimensions, other fields) and the key is
different, so the old answer is never used for it. Only successful, usable answers are stored.

The entries live in .cache/llm_cache.json (next to schema_cache.json). Delete that file to make every call ask the model again.
Nothing here raises: if the file cannot be read or written the call simply goes to the model.
"""
import hashlib
import json
import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).resolve().parent.parent / ".cache"
_CACHE_FILE = _CACHE_DIR / "llm_cache.json"
MAX_ENTRIES = 500          # the oldest entries are dropped beyond this

_lock = threading.Lock()
_memory: dict[str, dict] | None = None


def make_key(kind: str, model: str, system_prompt: str, message: str) -> str:
    raw = json.dumps([kind, model, system_prompt, message], ensure_ascii=False)
    return f"{kind}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"


def _load() -> dict[str, dict]:
    global _memory
    if _memory is not None:
        return _memory
    _memory = {}
    if _CACHE_FILE.exists():
        try:
            data = json.loads(_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _memory = data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("llm_cache: could not read the cache file, starting empty: %s", e)
    return _memory


def get(key: str) -> dict | None:
    with _lock:
        hit = _load().get(key)
    return json.loads(json.dumps(hit)) if isinstance(hit, dict) else None   # a copy: callers may change it


def put(key: str, value: dict) -> None:
    with _lock:
        mem = _load()
        mem.pop(key, None)
        mem[key] = value                       # re-inserted last = newest
        while len(mem) > MAX_ENTRIES:
            mem.pop(next(iter(mem)))
        try:
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = _CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(mem, ensure_ascii=False), encoding="utf-8")
            tmp.replace(_CACHE_FILE)
        except (OSError, TypeError, ValueError) as e:
            logger.warning("llm_cache: could not save the cache file: %s", e)