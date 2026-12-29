"""SQLite 共享内容编码。还原后的 JSON 与写入时语义一致，兼容旧版 zlib 数据。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_parts (
    digest TEXT PRIMARY KEY, data BLOB NOT NULL, size INTEGER NOT NULL, tools TEXT
);
CREATE TABLE IF NOT EXISTS trace_refs (
    record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
    digest TEXT NOT NULL REFERENCES trace_parts(digest),
    PRIMARY KEY(record_id, digest)
);
CREATE INDEX IF NOT EXISTS trace_refs_digest ON trace_refs(digest);
CREATE TABLE IF NOT EXISTS trace_aux (
    record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
    status TEXT NOT NULL, flags TEXT NOT NULL, tools TEXT NOT NULL, catalog TEXT,
    stats TEXT NOT NULL, bytes_before INTEGER NOT NULL, first_ms INTEGER
);
CREATE INDEX IF NOT EXISTS trace_aux_status ON trace_aux(status);
CREATE TABLE IF NOT EXISTS trace_marks (
    record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
    pinned INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS trace_marks_pin ON trace_marks(pinned);
"""


def as_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode(
        "utf-8", "replace"
    )


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(rec: dict, compressed: bool) -> tuple[bytes, dict, str | None]:
    """显式路径表替代内联标记，用户 JSON 中相同形状的对象不会被误解为引用。"""
    parts = {}
    refs = []
    inner = {}
    catalog = None

    def pack(obj: Any, path: list) -> Any:
        nonlocal catalog
        is_tools = path == ["input", "available_tools"] and isinstance(obj, list) and bool(obj)
        is_shared = (
            isinstance(obj, str)
            and len(obj) >= 320
            and path
            and path[-1]
            in {
                "text",
                "content",
                "fragment",
                "before",
                "prompt_before",
                "prompt",
                "system_prompt",
                "result",
                "reasoning",
            }
        )
        if is_tools or is_shared:
            raw = as_bytes(obj)
            key = digest(raw)
            if is_tools:
                catalog = key
            parts[key] = (raw, is_tools)
            refs.append((path, key))
            return None
        if isinstance(obj, dict):
            return {k: pack(v, [*path, k]) for k, v in obj.items()}
        if isinstance(obj, list):
            return [pack(v, [*path, i]) for i, v in enumerate(obj)]
        return obj

    if rec.get("meta", {}).get("capture_profile") == "lean":
        raw = as_bytes(rec)
    else:
        inner = pack(rec, [])
        raw = as_bytes({"_llmt_v2": refs, "value": inner} if refs else inner)
    return (zlib.compress(raw, 5) if compressed else raw), parts, catalog


def store_parts(conn: sqlite3.Connection, rid: str, parts: dict) -> None:
    from .insights import estimate_tokens

    if not parts:
        return
    keys = list(parts)
    existing = set()
    for i in range(0, len(keys), 400):
        chunk = keys[i : i + 400]
        params = ",".join("?" for _ in chunk)
        existing.update(
            r[0]
            for r in conn.execute(f"SELECT digest FROM trace_parts WHERE digest IN ({params})", chunk)
        )
    for key in set(keys) - existing:
        raw, is_tools = parts[key]
        tools = None
        if is_tools:
            tools = json.dumps(
                [
                    [
                        t.get("name", ""),
                        estimate_tokens(json.dumps(t, ensure_ascii=False)),
                        t.get("owner", ""),
                    ]
                    for t in json.loads(raw)
                    if isinstance(t, dict)
                ],
                ensure_ascii=False,
            )
        conn.execute(
            "INSERT OR IGNORE INTO trace_parts(digest,data,size,tools) VALUES(?,?,?,?)",
            (key, zlib.compress(raw, 6), len(raw), tools),
        )
    conn.executemany(
        "INSERT OR IGNORE INTO trace_refs(record_id,digest) VALUES(?,?)", ((rid, key) for key in parts)
    )


def decode(conn: sqlite3.Connection, row, *, cache: dict | None = None) -> dict:
    payload = row["payload_blob"]
    data = json.loads(zlib.decompress(payload) if row["payload_compressed"] else payload)
    if "_llmt_v2" not in data or "id" in data or "value" not in data:
        return data
    value = data["value"]
    parts = {}
    for path, key in data["_llmt_v2"]:
        if key not in parts:
            if cache is not None and key in cache:
                raw = cache[key]
            else:
                hit = conn.execute("SELECT data FROM trace_parts WHERE digest=?", (key,)).fetchone()
                if hit is None:
                    raise ValueError(f"共享记录片段缺失 {key[:10]}")
                raw = zlib.decompress(hit[0])
                if digest(raw) != key:
                    raise ValueError(f"共享记录片段校验失败 {key[:10]}")
                if cache is not None and len(raw) <= 512 * 1024:
                    if len(cache) >= 64:
                        cache.clear()
                    cache[key] = raw
            parts[key] = json.loads(raw)
        place = value
        for step in path[:-1]:
            place = place[step]
        place[path[-1]] = parts[key]
    return value


def prune(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "DELETE FROM trace_parts WHERE NOT EXISTS "
        "(SELECT 1 FROM trace_refs WHERE digest=trace_parts.digest)"
    ).rowcount
