"""
storage.py  -  MongoDB storage with MULTIPLE clusters (mirror + automatic fail-over).

Why this exists
  The old "Telegram DB channel" stored the whole database as a JSON file and re-uploaded it on EVERY save.
  That is slow, hits FloodWait and can bring back OLD settings after a Render restart.
  MongoDB is a real database: saves are instant and survive restarts.

How the multiple URIs work  (so it never gets "full")
  * Put one URI per Render env var:  MONGO_URI, MONGO_URI_2, MONGO_URI_3 ...   (or MONGO_URIS="uri1,uri2")
  * Every change is written to ALL healthy clusters (a live mirror, the data is tiny: ~1-2 MB).
  * A cluster that is FULL / down / slow is skipped automatically and is repaired when it comes back.
  * On start, for every part of the database the NEWEST copy (highest version) wins.
  * More clusters can be added from the bot: /start -> Database -> Add Mongo URI.

Data layout (collection "state")
  one document per top-level key:  {_id: "settings", ver: 41, h: "<md5>", ts: 1730000000.0, v: "<json text>"}
  plus {_id: "_meta", ver: 41, ts: ...}.  Values are stored as JSON TEXT, so any key name is safe in Mongo.
"""
import asyncio
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor

from config import Config

try:  # pymongo is optional: without it the bot simply keeps using the old Telegram storage
    from pymongo import MongoClient, ReplaceOne
    _PYMONGO_ERR = ""
except Exception as _imp_err:  # pragma: no cover - exercised only when pymongo is missing
    MongoClient = ReplaceOne = None
    _PYMONGO_ERR = str(_imp_err)

try:
    import certifi
except Exception:  # pragma: no cover
    certifi = None

COLLECTION = "state"
META_ID = "_meta"
SCHEMA_VERSION = 5
_FULL_WORDS = ("quota", "over your space", "disk full", "no space", "not enough space", "out of disk", "storage limit")


def host_of(uri: str) -> str:
    """Readable host of a Mongo URI (never shows the password)."""
    m = re.search(r"@([^/?,]+)", uri or "") or re.search(r"//([^/?,@]+)", uri or "")
    return (m.group(1) if m else "mongo")[:42]


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8", errors="replace")).hexdigest()


def _looks_full(exc: Exception) -> bool:
    msg = str(exc).lower()
    return getattr(exc, "code", None) in (14031,) or any(w in msg for w in _FULL_WORDS)


class _Node:
    """One MongoDB cluster."""

    def __init__(self, idx: int, uri: str, extra: bool = False):
        self.idx = idx
        self.uri = uri
        self.extra = extra          # added from the bot panel (stored in the DB) instead of an env var
        self.label = f"#{idx} {host_of(uri)}"
        self.client = None
        self.coll = None
        self.ok = False
        self.full = False
        self.err = ""
        self.fail_n = 0
        self.retry_at = 0.0         # while time < retry_at the node is skipped (back-off)
        self.last_ok = 0.0
        self.hashes = {}            # key -> md5 of the text this node is known to hold
        self.vers = {}              # key -> version this node is known to hold
        self.used_kb = None

    def ready(self) -> bool:
        return self.ok and time.time() >= self.retry_at


class MongoStore:
    def __init__(self):
        self.nodes = []
        self.version = 0
        self.last_error = ""
        self._pool = None
        self._lock = None
        self._mark_cb = None

    # ------------------------------------------------------------------ helpers
    @property
    def available(self) -> bool:
        return MongoClient is not None

    @property
    def import_error(self) -> str:
        return _PYMONGO_ERR

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _get_pool(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mongo")
        return self._pool

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._get_pool(), fn, *args)

    @property
    def healthy(self) -> list:
        return [n for n in self.nodes if n.ok]

    @property
    def enabled(self) -> bool:
        """True when at least one cluster is connected right now."""
        return any(n.ok for n in self.nodes)

    @property
    def configured(self) -> bool:
        return bool(self.nodes)

    def _fail(self, node: _Node, exc: Exception):
        node.ok = False
        node.err = f"{type(exc).__name__}: {exc}"[:200]
        node.fail_n += 1
        self.last_error = f"{node.label}: {node.err}"
        if _looks_full(exc):
            node.full = True
            node.retry_at = time.time() + 3600      # check again in an hour (maybe you freed space)
            print(f"[Mongo] {node.label} is FULL - skipped. Other clusters keep working.")
        else:
            node.retry_at = time.time() + min(600, 20 * (2 ** min(node.fail_n - 1, 5)))
            print(f"[Mongo] {node.label} failed ({node.err}) - retry in {int(node.retry_at - time.time())}s")
        if self._mark_cb:
            try:
                self._mark_cb(node)
            except Exception:
                pass

    def _okay(self, node: _Node):
        node.ok = True
        node.full = False
        node.err = ""
        node.fail_n = 0
        node.retry_at = 0.0
        node.last_ok = time.time()

    # ------------------------------------------------------------------ blocking (thread) functions
    @staticmethod
    def _t_connect(node: _Node):
        kw = dict(
            serverSelectionTimeoutMS=7000, connectTimeoutMS=7000, socketTimeoutMS=20000,
            appName="flyton-bot", maxPoolSize=4, retryWrites=True,
        )
        low = node.uri.lower()
        if certifi is not None and (low.startswith("mongodb+srv://") or "tls=true" in low or "ssl=true" in low):
            kw["tlsCAFile"] = certifi.where()
        node.client = MongoClient(node.uri, **kw)
        node.client.admin.command("ping")
        node.coll = node.client[Config.MONGO_DB_NAME][COLLECTION]

    @staticmethod
    def _t_read(node: _Node):
        return list(node.coll.find({}))

    @staticmethod
    def _t_write(node: _Node, items: list, ver: int, ts: float):
        reqs = []
        for key, text, digest in items:
            reqs.append(ReplaceOne({"_id": key}, {"_id": key, "ver": ver, "h": digest, "ts": ts, "v": text}, upsert=True))
        reqs.append(ReplaceOne({"_id": META_ID}, {"_id": META_ID, "ver": ver, "ts": ts, "schema": SCHEMA_VERSION, "app": "flyton"}, upsert=True))
        node.coll.bulk_write(reqs, ordered=True)   # ordered: _meta is written last, only if everything before it worked

    @staticmethod
    def _t_stats(node: _Node):
        st = node.client[Config.MONGO_DB_NAME].command("dbstats")
        return float(st.get("storageSize") or st.get("dataSize") or 0) / 1024.0

    @staticmethod
    def _t_close(node: _Node):
        try:
            if node.client is not None:
                node.client.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ connect / heal / add / remove
    async def connect(self, uris: list, extra_uris: list = None) -> int:
        """Connects every URI in parallel. Returns how many clusters are connected."""
        if not self.available:
            self.last_error = f"pymongo is not installed ({_PYMONGO_ERR}). Add 'pymongo' to requirements.txt"
            print(f"[Mongo] {self.last_error}")
            return 0
        known = {n.uri for n in self.nodes}
        fresh = []
        for uri, extra in [(u, False) for u in (uris or [])] + [(u, True) for u in (extra_uris or [])]:
            uri = (uri or "").strip()
            if uri and uri not in known:
                known.add(uri)
                node = _Node(len(self.nodes) + 1, uri, extra)
                self.nodes.append(node)
                fresh.append(node)
        if not fresh:
            return len(self.healthy)
        results = await asyncio.gather(*[self._run(self._t_connect, n) for n in fresh], return_exceptions=True)
        for node, res in zip(fresh, results):
            if isinstance(res, Exception):
                self._fail(node, res)
            else:
                self._okay(node)
                print(f"[Mongo] Connected {node.label}")
        return len(self.healthy)

    async def heal(self) -> list:
        """Retries clusters that were down / full. Returns the nodes that came back."""
        back = []
        for node in self.nodes:
            if node.ok or time.time() < node.retry_at:
                continue
            try:
                await self._run(self._t_connect, node)
            except Exception as exc:
                self._fail(node, exc)
                continue
            self._okay(node)
            node.hashes, node.vers = {}, {}     # unknown content -> the next save() re-syncs everything it needs
            await self._refresh_node_index(node)
            back.append(node)
            print(f"[Mongo] {node.label} is back online")
        return back

    async def _refresh_node_index(self, node: _Node):
        """Reads what a (re)connected node already holds so the next save only sends the difference."""
        try:
            docs = await self._run(self._t_read, node)
        except Exception as exc:
            self._fail(node, exc)
            return
        node.hashes, node.vers = {}, {}
        for d in docs:
            key = d.get("_id")
            if key == META_ID or not isinstance(d.get("v"), str):
                continue
            node.hashes[key] = _md5(d["v"])
            node.vers[key] = int(d.get("ver") or 0)

    async def add_node(self, uri: str) -> tuple:
        """Adds a cluster at run time (bot panel). Returns (ok, message)."""
        uri = (uri or "").strip()
        if not self.available:
            return False, "pymongo is not installed on the server."
        if not re.match(r"^mongodb(\+srv)?://", uri, re.I):
            return False, "A Mongo URI starts with mongodb:// or mongodb+srv://"
        if any(n.uri == uri for n in self.nodes):
            return False, "This cluster is already connected."
        node = _Node(len(self.nodes) + 1, uri, extra=True)
        try:
            await self._run(self._t_connect, node)
        except Exception as exc:
            await self._run(self._t_close, node)
            return False, f"Could not connect: {type(exc).__name__}: {str(exc)[:160]}"
        self._okay(node)
        self.nodes.append(node)
        await self._refresh_node_index(node)
        return True, node.label

    async def remove_node(self, idx: int) -> bool:
        for node in list(self.nodes):
            if node.idx == int(idx) and node.extra:
                self.nodes.remove(node)
                await self._run(self._t_close, node)
                return True
        return False

    async def close(self):
        for node in self.nodes:
            try:
                await asyncio.wait_for(self._run(self._t_close, node), timeout=4)
            except Exception:
                pass
        if self._pool is not None:
            self._pool.shutdown(wait=False)
            self._pool = None

    # ------------------------------------------------------------------ load
    async def load(self):
        """
        Reads every connected cluster and returns the freshest data as a dict
        (newest version of every key wins), or None when no cluster holds any data yet.
        """
        ready = self.healthy
        if not ready:
            return None
        results = await asyncio.gather(*[self._run(self._t_read, n) for n in ready], return_exceptions=True)
        best = {}
        for node, res in zip(ready, results):
            if isinstance(res, Exception):
                self._fail(node, res)
                continue
            node.hashes, node.vers = {}, {}
            for d in res:
                key = d.get("_id")
                ver = int(d.get("ver") or 0)
                if key == META_ID:
                    self.version = max(self.version, ver)
                    continue
                text = d.get("v")
                if not isinstance(text, str):
                    continue
                node.hashes[key] = _md5(text)
                node.vers[key] = ver
                if key not in best or ver > best[key][0]:
                    best[key] = (ver, text)
        if not best:
            return None
        data = {}
        for key, (ver, text) in best.items():
            try:
                data[key] = json.loads(text)
                self.version = max(self.version, ver)
            except Exception as exc:
                print(f"[Mongo] Ignoring unreadable key {key!r}: {exc}")
        return data

    # ------------------------------------------------------------------ save
    async def save(self, data: dict, force: bool = False) -> int:
        """
        Mirrors `data` to every healthy cluster. Only keys that changed (per cluster) are sent.
        Returns how many clusters were written. 0 = nothing could be written (all down / full).
        """
        if not self.nodes:
            return 0
        async with self._get_lock():
            docs = {}
            for key, value in data.items():
                try:   # serialised HERE (event-loop thread): the data cannot change while it is being converted
                    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
                except Exception as exc:
                    print(f"[Mongo] Could not serialise {key!r}: {exc}")
                    continue
                docs[key] = (text, _md5(text))
            jobs = []
            for node in self.nodes:
                if not node.ready():
                    continue
                items = [(k, t, h) for k, (t, h) in docs.items() if force or node.hashes.get(k) != h]
                if items:
                    jobs.append((node, items))
            if not jobs:
                return len(self.healthy)
            ver = self.version + 1
            ts = time.time()
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*[self._run(self._t_write, n, items, ver, ts) for n, items in jobs], return_exceptions=True),
                    timeout=60,
                )
            except asyncio.TimeoutError:
                results = [asyncio.TimeoutError("write timed out")] * len(jobs)
            wrote = 0
            for (node, items), res in zip(jobs, results):
                if isinstance(res, Exception):
                    self._fail(node, res)
                    continue
                for key, _text, digest in items:
                    node.hashes[key] = digest
                    node.vers[key] = ver
                self._okay(node)
                wrote += 1
            if wrote:
                self.version = ver
            return wrote

    # ------------------------------------------------------------------ status (for the Database panel)
    async def refresh_usage(self):
        for node in self.healthy:
            try:
                node.used_kb = await self._run(self._t_stats, node)
            except Exception:
                node.used_kb = None

    def status(self) -> list:
        out = []
        for n in self.nodes:
            out.append({
                "idx": n.idx, "label": n.label, "ok": n.ok, "full": n.full, "err": n.err,
                "keys": len(n.vers), "ver": max(n.vers.values()) if n.vers else 0,
                "used_kb": n.used_kb, "extra": n.extra, "last_ok": n.last_ok,
            })
        return out


store = MongoStore()
