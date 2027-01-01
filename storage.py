"""SQLite (WAL) + 压缩载荷高性能存储引擎。

特性：
- 元数据与高频过滤字段存入 SQLite 索引列，列表查询与看板统计均为毫秒级，无需全量解压。
- 完整记录载荷使用 zlib 压缩存入 BLOB，兼顾空间占用与按 ID O(1) 读取速度。
- 自动探测 SQLite FTS5 trigram 全文检索，对 >=3 字符关键字启用倒排索引，短词自动回退 INSTR。
- 短连接 + 写锁串行化，WAL 模式下读与写互不阻塞。
- 启动时自动无损迁移旧版 v0.1.0 的 ``records/*.jsonl[.gz]`` 文件。
"""

from __future__ import annotations

import contextlib
import copy
import gzip
import json
import sqlite3
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from . import codec, insights, privacy


def _json_default(o: Any) -> Any:
    """JSON 序列化兜底：无法序列化的对象转为 dict/str。"""
    if hasattr(o, "model_dump"):
        try:
            return o.model_dump()
        except Exception:
            pass
    if hasattr(o, "__dict__"):
        try:
            return o.__dict__
        except Exception:
            pass
    return str(o)


def _resolve_base_dir(plugin, config: dict) -> Path:
    custom = (config or {}).get("storage_dir")
    if custom:
        return Path(str(custom))
    plugin_name = getattr(plugin, "name", None) or "astrbot_plugin_llm_trace"
    try:
        from astrbot.api.star import StarTools

        data_dir = StarTools.get_data_dir(plugin_name)
        if data_dir:
            return Path(data_dir)
    except Exception:
        pass
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "plugin_data" / plugin_name
    except Exception:
        return Path.cwd() / "data" / "plugin_data" / plugin_name


def _extract_token_stats(usage: Any) -> tuple[int | None, int | None, int | None]:
    """兼容不同 provider / AstrBot TokenUsage 结构，提取 (prompt, completion, total)。"""
    if not isinstance(usage, dict):
        return None, None, None

    def _int_or_none(v: Any) -> int | None:
        if isinstance(v, bool) or v is None:
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    prompt = _int_or_none(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _int_or_none(usage.get("input_tokens"))
    if prompt is None:
        io = _int_or_none(usage.get("input_other"))
        ic = _int_or_none(usage.get("input_cached"))
        if io is not None or ic is not None:
            prompt = (io or 0) + (ic or 0)

    completion = _int_or_none(usage.get("completion_tokens"))
    if completion is None:
        completion = _int_or_none(usage.get("output_tokens"))
    if completion is None:
        completion = _int_or_none(usage.get("output"))

    total = _int_or_none(usage.get("total_tokens"))
    if total is None and (prompt is not None or completion is not None):
        total = (prompt or 0) + (completion or 0)
    return prompt, completion, total


_TRUNCATED_SUFFIX = "\n...[已截断]"


def _truncate_str(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    cut = max(0, limit - len(_TRUNCATED_SUFFIX))
    return text[:cut] + _TRUNCATED_SUFFIX, True


class Storage:
    SCHEMA_VERSION = 4

    def __init__(self, plugin, config: dict):
        self.plugin = plugin
        self.config = config
        self.base_dir = _resolve_base_dir(plugin, config)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.records_dir = self.base_dir / "records"
        self.db_path = self.base_dir / "trace.db"

        self._write_lock = threading.Lock()
        self._has_fts5 = False
        self._fts_pending = False
        self._closed = False
        self.revision = 0
        self._cache: dict = {}

        self._init_db()
        self.migrate_legacy_files()

    # ------------------------------------------------------------------ 连接管理

    @contextlib.contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        """按次短生命周期连接：无空闲句柄占用（Windows 友好），WAL 模式由库文件持久化。"""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            if write:
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """标记存储已关闭（短连接模式下无残留打开的句柄）。"""
        self._closed = True

    def _init_db(self) -> None:
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS migrated_files (
                    filename TEXT PRIMARY KEY,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    imported_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY,
                    ts REAL NOT NULL,
                    day TEXT NOT NULL,
                    event_id TEXT NOT NULL DEFAULT '',
                    umo TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '',
                    provider_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    attribution_mode TEXT NOT NULL DEFAULT 'trace',
                    msg_count INTEGER NOT NULL DEFAULT 0,
                    tool_count INTEGER NOT NULL DEFAULT 0,
                    change_count INTEGER NOT NULL DEFAULT 0,
                    has_output INTEGER NOT NULL DEFAULT 0,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    total_tokens INTEGER,
                    input_chars INTEGER NOT NULL DEFAULT 0,
                    output_chars INTEGER NOT NULL DEFAULT 0,
                    plugins_json TEXT NOT NULL DEFAULT '[]',
                    prompt_preview TEXT NOT NULL DEFAULT '',
                    output_preview TEXT NOT NULL DEFAULT '',
                    search_text TEXT NOT NULL DEFAULT '',
                    payload_blob BLOB NOT NULL,
                    payload_compressed INTEGER NOT NULL DEFAULT 1,
                    raw_bytes INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_records_ts ON records(ts DESC);
                CREATE INDEX IF NOT EXISTS idx_records_day ON records(day);
                CREATE INDEX IF NOT EXISTS idx_records_umo_ts ON records(umo, ts DESC);
                CREATE INDEX IF NOT EXISTS idx_records_model_ts ON records(model, ts DESC);

                CREATE TABLE IF NOT EXISTS record_plugins (
                    record_id TEXT NOT NULL,
                    plugin_name TEXT NOT NULL,
                    ts REAL NOT NULL,
                    PRIMARY KEY (record_id, plugin_name),
                    FOREIGN KEY (record_id) REFERENCES records(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_rp_plugin_ts ON record_plugins(plugin_name, ts DESC);
                """
            )
            conn.executescript(codec.SCHEMA)
            # 读取当前 schema_version
            ver_row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            prev_ver = int(ver_row["value"]) if ver_row and str(ver_row["value"]).isdigit() else 0

            # 探测 FTS5 trigram 支持（外部内容表模式，避免重复存储 search_text 原文）
            try:
                missing_fts = not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='records_fts'"
                ).fetchone()
                if prev_ver < 3:
                    # 迁移旧版独立 FTS5 表到轻量外部内容表，并瘦身 search_text
                    conn.execute("DROP TABLE IF EXISTS records_fts")
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
                        search_text,
                        content='records',
                        content_rowid='rowid',
                        tokenize='trigram'
                    )
                    """
                )
                self._has_fts5 = True
            except sqlite3.OperationalError:
                self._has_fts5 = False

            if prev_ver < 3:
                self._migrate_to_v3_in_conn(conn)

            # 历史外部索引的条数可能完全一致，仍有部分词条指向过期正文。
            # 大库校验及可能的重建放在线程里，在此之前用 INSTR 查询。
            if self._has_fts5:
                ready = conn.execute("SELECT value FROM meta WHERE key='trace_fts_verified'").fetchone()
                populated = conn.execute("SELECT 1 FROM records LIMIT 1").fetchone()
                if prev_ver >= 3 and populated and (missing_fts or not ready or ready[0] != "4"):
                    conn.execute("DELETE FROM meta WHERE key='trace_fts_verified'")
                    self._has_fts5 = False
                    self._fts_pending = True
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key,value) VALUES('trace_fts_verified','4')"
                    )
            else:
                conn.execute("DELETE FROM meta WHERE key='trace_fts_verified'")
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )

    def verify_search_index(self, *, force=False) -> str:
        """仅修复可重建的索引。完整性检查对照 records.search_text，不修改记录表。"""
        if not self._fts_pending and not (force and self._has_fts5):
            return "ready" if self._has_fts5 else "unavailable"
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = "verified"
            check = "INSERT INTO records_fts(records_fts, rank) VALUES('integrity-check', 1)"
            try:
                conn.execute(check)
            except sqlite3.DatabaseError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_CORRUPT:
                    raise
                conn.rollback()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO records_fts(records_fts) VALUES('rebuild')")
                conn.execute(check)
                result = "rebuilt"
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('trace_fts_verified','4')")
            conn.commit()
            self._has_fts5 = True
            self._fts_pending = False
            return result

    # ------------------------------------------------------------------ 兼容迁移

    def migrate_legacy_files(self) -> int:
        """无损导入旧版 records/*.jsonl[.gz] 文件，已导入过的文件自动跳过。"""
        if not self.records_dir.exists():
            return 0
        files = sorted(self.records_dir.glob("*.jsonl*"))
        if not files:
            return 0

        imported = 0
        for path in files:
            try:
                st = path.stat()
            except OSError:
                continue
            with self._connect(write=False) as conn:
                row = conn.execute(
                    "SELECT mtime, size FROM migrated_files WHERE filename = ?",
                    (path.name,),
                ).fetchone()
            if row and abs(row["mtime"] - st.st_mtime) < 1e-6 and row["size"] == st.st_size:
                continue

            recs = self._read_legacy_file(path)
            with self._write_lock, self._connect(write=True) as conn:
                conn.execute("BEGIN")
                try:
                    for r in recs:
                        if isinstance(r, dict) and r.get("id"):
                            if self._insert_record_in_tx(conn, r, ignore_existing=True):
                                imported += 1
                    conn.execute(
                        "INSERT OR REPLACE INTO migrated_files(filename, mtime, size, imported_at) VALUES (?, ?, ?, ?)",
                        (path.name, st.st_mtime, st.st_size, time.time()),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        return imported

    @staticmethod
    def _read_legacy_file(path: Path) -> list[dict]:
        recs: list[dict] = []
        try:
            opener = (
                (lambda p: gzip.open(p, "rt", encoding="utf-8"))
                if str(path).endswith(".gz")
                else (lambda p: open(p, "r", encoding="utf-8"))
            )
            with opener(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        continue
        except (OSError, ValueError):
            pass
        return recs

    # ------------------------------------------------------------------ 辅助提取与截断

    @staticmethod
    def _record_plugins(r: dict) -> list[str]:
        """提取记录中出现的插件名（去重排序）。"""
        names: set[str] = set()
        inp = r.get("input") or {}
        if isinstance(inp, dict):
            sp = inp.get("system_prompt")
            if isinstance(sp, dict):
                for a in sp.get("annotations") or []:
                    if isinstance(a, dict) and a.get("plugin"):
                        names.add(str(a["plugin"]))
            for a in inp.get("system_prompt_annotations") or []:
                if isinstance(a, dict) and a.get("plugin"):
                    names.add(str(a["plugin"]))
            for a in inp.get("prompt_annotations") or []:
                if isinstance(a, dict) and a.get("plugin"):
                    names.add(str(a["plugin"]))
            for a in inp.get("context_annotations") or []:
                if isinstance(a, dict) and a.get("plugin"):
                    names.add(str(a["plugin"]))
            for m in inp.get("messages") or []:
                if isinstance(m, dict):
                    ann = m.get("annotation")
                    if isinstance(ann, dict) and ann.get("plugin"):
                        names.add(str(ann["plugin"]))
            for e in inp.get("extra_part_annotations") or []:
                if isinstance(e, dict) and e.get("source") and e["source"] not in ("core", "unknown"):
                    names.add(str(e["source"]))
            for e in inp.get("extra_parts") or []:
                if isinstance(e, dict) and e.get("source") and e["source"] not in ("core", "unknown"):
                    names.add(str(e["source"]))
            for c in inp.get("plugin_changes") or []:
                if isinstance(c, dict) and c.get("plugin"):
                    names.add(str(c["plugin"]))
        names.update(p for p in r.get("attribution_plugins") or [] if p)
        return sorted(names)

    def _migrate_to_v3_in_conn(self, conn: sqlite3.Connection) -> None:
        """将旧版臃肿的 search_text 与独立 FTS5 迁移为轻量索引（保留 payload_blob 100% 完整）。"""
        rows = conn.execute(
            "SELECT rowid, id, payload_blob, payload_compressed FROM records"
        ).fetchall()
        if not rows:
            return
        conn.execute("BEGIN")
        try:
            updates: list[tuple[str, int]] = []
            for row in rows:
                try:
                    rec = self._decode_payload(row)
                    slim_text = self._record_search_text(rec)
                except Exception:
                    slim_text = ""
                updates.append((slim_text, row["rowid"]))
            if updates:
                conn.executemany(
                    "UPDATE records SET search_text = ? WHERE rowid = ?",
                    updates,
                )
            if self._has_fts5:
                conn.execute("INSERT INTO records_fts(records_fts) VALUES('rebuild')")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _record_search_text(r: dict, max_chars: int = 8192) -> str:
        """构建轻量小写可搜索文本（索引用户输入、模型输出、推理、工具、插件、会话与模型；
        不再重复索引巨型 system_prompt 与长历史上下文，大幅降低 SQLite/FTS5 体积）。"""
        parts: list[str] = [str(r.get("event_id") or ""), str(r.get("id") or "")]
        sess = r.get("session") or {}
        if isinstance(sess, dict):
            for k in ("umo", "sender_name", "conversation_id", "platform"):
                if sess.get(k):
                    parts.append(str(sess[k]))
        prov = r.get("provider") or {}
        if isinstance(prov, dict):
            for k in ("model", "id"):
                if prov.get(k):
                    parts.append(str(prov[k]))

        inp = r.get("input") or {}
        if isinstance(inp, dict):
            if inp.get("prompt"):
                parts.append(str(inp["prompt"])[:2500])
            else:
                # 若 prompt 为空，取最后一条 user 消息作为输入检索摘要
                msgs = inp.get("messages") or []
                for m in reversed(msgs):
                    if isinstance(m, dict) and m.get("role") == "user" and m.get("content"):
                        parts.append(str(m["content"])[:2000])
                        break
            for c in inp.get("plugin_changes") or []:
                if isinstance(c, dict) and c.get("plugin"):
                    parts.append(str(c["plugin"]))

        out = r.get("output") or {}
        if isinstance(out, dict):
            if out.get("text"):
                parts.append(str(out["text"])[:3500])
            if out.get("reasoning"):
                parts.append(str(out["reasoning"])[:1500])

        for t in r.get("tool_turns") or []:
            if isinstance(t, dict):
                if t.get("tool"):
                    parts.append(str(t["tool"]))
                if t.get("result"):
                    parts.append(str(t["result"])[:400])

        joined = "\n".join(parts).lower()
        return joined[:max_chars]

    @staticmethod
    def _compute_metrics(r: dict) -> dict[str, Any]:
        ts = float(r.get("ts") or time.time())
        try:
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            day = datetime.now().strftime("%Y-%m-%d")

        sess = r.get("session") if isinstance(r.get("session"), dict) else {}
        prov = r.get("provider") if isinstance(r.get("provider"), dict) else {}
        inp = r.get("input") if isinstance(r.get("input"), dict) else None
        out = r.get("output") if isinstance(r.get("output"), dict) else None
        meta = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        tool_turns = r.get("tool_turns") if isinstance(r.get("tool_turns"), list) else []

        input_chars = 0
        msg_count = 0
        change_count = 0
        prompt_preview = ""
        if inp is not None:
            sp = inp.get("system_prompt")
            if isinstance(sp, dict):
                input_chars += len(str(sp.get("text") or ""))
            elif isinstance(sp, str):
                input_chars += len(sp)
            if inp.get("prompt"):
                p_str = str(inp["prompt"])
                input_chars += len(p_str)
                prompt_preview = p_str.strip().replace("\n", " ")[:200]
            msgs = inp.get("messages") or []
            msg_count = len(msgs)
            for m in msgs:
                if isinstance(m, dict):
                    c = str(m.get("content") or "")
                    input_chars += len(c)
                    if not prompt_preview and m.get("role") == "user" and c.strip():
                        prompt_preview = c.strip().replace("\n", " ")[:200]
            # 若 prompt 为空，优先取最后一条 user 消息作为输入预览
            if not inp.get("prompt"):
                for m in reversed(msgs):
                    if isinstance(m, dict) and m.get("role") == "user":
                        c = str(m.get("content") or "").strip().replace("\n", " ")
                        if c:
                            prompt_preview = c[:200]
                            break
            for ep in inp.get("extra_parts") or []:
                if isinstance(ep, dict):
                    input_chars += len(str(ep.get("text") or ""))
            change_count = len(inp.get("plugin_changes") or [])

        output_chars = 0
        output_preview = ""
        has_output = 0
        prompt_tokens = completion_tokens = total_tokens = None
        if out is not None:
            out_text = str(out.get("text") or "")
            reasoning = str(out.get("reasoning") or "")
            output_chars = len(out_text) + len(reasoning)
            has_output = 1 if (out_text or reasoning or out.get("tool_calls")) else 0
            if out_text.strip():
                output_preview = out_text.strip().replace("\n", " ")[:200]
            elif out.get("tool_calls"):
                tc_names = [str(c.get("name", "")) for c in out["tool_calls"] if isinstance(c, dict)]
                output_preview = f"[工具调用] {', '.join(n for n in tc_names if n)}"[:200]
            elif reasoning.strip():
                output_preview = f"[思考] {reasoning.strip().replace(chr(10), ' ')}"[:200]
            prompt_tokens, completion_tokens, total_tokens = _extract_token_stats(out.get("usage"))

        duration_ms = r.get("duration_ms")
        if duration_ms is None and meta:
            duration_ms = meta.get("duration_ms")
        if duration_ms is not None:
            try:
                duration_ms = int(duration_ms)
            except (TypeError, ValueError):
                duration_ms = None

        if (r.get("agent") or {}).get("usage"):
            prompt_tokens, completion_tokens, total_tokens, _, _ = insights.tokens(r)
        plugins = Storage._record_plugins(r)
        return {
            "id": str(r.get("id") or ""),
            "ts": ts,
            "day": day,
            "event_id": str(r.get("event_id") or ""),
            "umo": str(sess.get("umo") or ""),
            "conversation_id": str(sess.get("conversation_id") or ""),
            "sender_name": str(sess.get("sender_name") or ""),
            "platform": str(sess.get("platform") or ""),
            "provider_id": str(prov.get("id") or ""),
            "model": str(prov.get("model") or ""),
            "attribution_mode": str(meta.get("attribution_mode") or "trace"),
            "msg_count": msg_count,
            "tool_count": len(tool_turns),
            "change_count": change_count + len(r.get("output_changes") or []),
            "has_output": has_output,
            "truncated": 1 if r.get("truncated") else 0,
            "duration_ms": duration_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "input_chars": input_chars,
            "output_chars": output_chars,
            "plugins": plugins,
            "plugins_json": json.dumps(plugins, ensure_ascii=False),
            "prompt_preview": prompt_preview,
            "output_preview": output_preview,
            "search_text": Storage._record_search_text(r),
        }

    def _truncate_record(self, record: dict, max_bytes: int) -> dict:
        """按未压缩的 UTF-8 JSON 大小裁剪，尽量保留本轮输入、输出与用量。"""
        rec = copy.deepcopy(record)
        rec["truncated"] = True

        def fits() -> bool:
            return len(json.dumps(rec, ensure_ascii=False, default=_json_default).encode()) <= max_bytes

        def clip(obj, key, cap, annotations=None):
            if not isinstance(obj, dict) or not isinstance(obj.get(key), str):
                return
            text, changed = _truncate_str(obj[key], cap)
            if not changed:
                return
            obj[key] = text
            if not annotations or not obj.get(annotations):
                return
            # 高亮位置使用 Unicode 码点，截断提示本身不属于任何插件。
            end = len(text) - len(_TRUNCATED_SUFFIX)
            valid = []
            for ann in obj[annotations]:
                if not isinstance(ann, dict):
                    continue
                start, stop = ann.get("start"), ann.get("end")
                if (
                    isinstance(start, int)
                    and isinstance(stop, int)
                    and 0 <= start < stop
                    and start < end
                ):
                    stop = min(stop, end)
                    valid.append({**ann, "end": stop, "fragment": text[start:stop]})
            obj[annotations] = valid

        inp = rec.get("input") if isinstance(rec.get("input"), dict) else {}
        out = rec.get("output") if isinstance(rec.get("output"), dict) else {}
        if "raw_completion" in out:
            out["raw_completion"] = "[超出单条记录大小上限，已省略原始响应对象]"
            if fits():
                return rec

        # 标准模式优先省去和输入输出重复的阶段副本，保留当前消息、原始回复和来源。
        for duplicate in (
            "agent_final_messages",
            "agent_messages",
            "responses",
            "output_changes",
            "stages",
        ):
            if duplicate in rec:
                rec.pop(duplicate)
                if fits():
                    return rec
        for text_cap, msg_cap, tool_cap in (
            (16000, 6000, 4000),
            (6000, 2500, 1500),
            (2000, 800, 500),
            (600, 250, 200),
        ):
            clip(inp, "prompt", text_cap, "prompt_annotations")
            clip(inp, "prompt_before", text_cap)
            clip(inp, "system_prompt", text_cap, "system_prompt_annotations")
            clip(inp.get("system_prompt"), "text", text_cap, "annotations")
            clip(inp.get("system_prompt"), "before", text_cap)
            clip(out, "text", text_cap)
            clip(out, "reasoning", msg_cap)
            for msg in inp.get("messages") or []:
                clip(msg, "content", msg_cap)
                if isinstance(msg, dict):
                    clip(msg.get("annotation"), "before", msg_cap)
            for part in inp.get("extra_parts") or []:
                clip(part, "text", msg_cap)
            for change in inp.get("plugin_changes") or []:
                clip(change, "fragment", msg_cap)
                clip(change, "before", msg_cap)
            for turn in rec.get("tool_turns") or []:
                clip(turn, "result", tool_cap)
            if fits():
                return rec

        # 参数、工具定义或大量短消息也可能单独超过预算。
        inp.pop("available_tools", None)
        for group in (rec.get("tool_turns"), out.get("tool_calls")):
            for tool in group or []:
                if isinstance(tool, dict) and tool.get("args"):
                    tool["args"] = {"_truncated": True}
        if fits():
            return rec
        for field in (
            "messages",
            "plugin_changes",
            "extra_parts",
            "system_prompt",
            "system_prompt_annotations",
            "prompt_before",
            "prompt_annotations",
        ):
            if field in inp:
                del inp[field]
                if fits():
                    return rec
        rec["tool_turns"] = []
        out.pop("tool_calls", None)
        out.pop("raw_completion", None)
        for cap in (600, 120, 32):
            clip(inp, "prompt", cap)
            clip(out, "text", cap)
            clip(out, "reasoning", cap)
            if fits():
                return rec
        # 极小预算或异常大的元数据，仍保留可按原 ID 定位的有效记录。
        rec = {"id": record["id"], "ts": record.get("ts") or time.time(), "truncated": True}
        if out:
            pt, ct, tt = _extract_token_stats(out.get("usage"))
            rec["output"] = {
                "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}
            }
        return rec

    # ------------------------------------------------------------------ 写入

    def _insert_record_in_tx(
        self, conn: sqlite3.Connection, record: dict, *, ignore_existing: bool = False
    ) -> bool:
        profile = (record.get("meta") or {}).get(
            "capture_profile", self.config.get("capture_profile", "standard")
        )
        original_size = len(codec.as_bytes(record)) if profile == "lean" else None
        record = privacy.prepare(record, self.config) if not ignore_existing else record
        max_kb = (
            int(self.config.get("max_record_size_kb", 200))
            if profile == "standard" and not ignore_existing
            else 0
        )
        m = self._compute_metrics(record)
        before = len(
            json.dumps(record, ensure_ascii=False, default=_json_default).encode("utf-8", "replace")
        )
        size = before
        if original_size:
            before = max(before, original_size)
        if max_kb > 0 and before > max_kb * 1024:
            original = record
            budget = max_kb * 1024
            record = self._truncate_record(record, budget - min(384, budget // 4))
            fields = [k for k in original if record.get(k) != original.get(k)]
            for key in ("input", "output"):
                if isinstance(original.get(key), dict):
                    fields.extend(
                        f"{key}.{k}"
                        for k in original[key]
                        if (record.get(key) or {}).get(k) != original[key][k]
                    )
            record["truncation"] = {
                "reason": "标准模式大小限制",
                "original_bytes": before,
                "fields": fields,
            }
            size = len(json.dumps(record, ensure_ascii=False, default=_json_default).encode())
            if size > budget:
                record["truncation"] = {"original_bytes": before, "fields": fields[:3]}
                size = len(json.dumps(record, ensure_ascii=False, default=_json_default).encode())
            if size > budget:
                record.pop("truncation", None)
                size = len(json.dumps(record, ensure_ascii=False, default=_json_default).encode())
            m["truncated"] = 1
        compressed_flag = int(bool(self.config.get("compress", True)))
        blob, parts, catalog = codec.encode(record, bool(compressed_flag))
        mark = (
            None
            if ignore_existing
            else conn.execute(
                "SELECT pinned,note FROM trace_marks WHERE record_id=?", (m["id"],)
            ).fetchone()
        )
        if not ignore_existing and self._has_fts5:
            old_row = conn.execute(
                "SELECT rowid, search_text FROM records WHERE id = ?", (m["id"],)
            ).fetchone()
            if old_row is not None and old_row["search_text"]:
                conn.execute(
                    "INSERT INTO records_fts(records_fts, rowid, search_text) VALUES('delete', ?, ?)",
                    (old_row["rowid"], old_row["search_text"]),
                )
        verb = "INSERT OR IGNORE" if ignore_existing else "INSERT OR REPLACE"
        cur = conn.execute(
            f"""
            {verb} INTO records (
                id, ts, day, event_id, umo, conversation_id, sender_name, platform,
                provider_id, model, attribution_mode, msg_count, tool_count,
                change_count, has_output, truncated, duration_ms,
                prompt_tokens, completion_tokens, total_tokens,
                input_chars, output_chars, plugins_json,
                prompt_preview, output_preview, search_text,
                payload_blob, payload_compressed, raw_bytes
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                m["id"],
                m["ts"],
                m["day"],
                m["event_id"],
                m["umo"],
                m["conversation_id"],
                m["sender_name"],
                m["platform"],
                m["provider_id"],
                m["model"],
                m["attribution_mode"],
                m["msg_count"],
                m["tool_count"],
                m["change_count"],
                m["has_output"],
                m["truncated"],
                m["duration_ms"],
                m["prompt_tokens"],
                m["completion_tokens"],
                m["total_tokens"],
                m["input_chars"],
                m["output_chars"],
                m["plugins_json"],
                m["prompt_preview"],
                m["output_preview"],
                m["search_text"],
                sqlite3.Binary(blob),
                compressed_flag,
                size,
            ),
        )
        if ignore_existing and cur.rowcount == 0:
            return False

        codec.store_parts(conn, m["id"], parts)
        insights.save_aux(conn, record, before, catalog)
        if mark is not None:
            conn.execute(
                "INSERT OR REPLACE INTO trace_marks(record_id,pinned,note) VALUES(?,?,?)",
                (m["id"], *mark),
            )
        if not ignore_existing:
            conn.execute("DELETE FROM record_plugins WHERE record_id = ?", (m["id"],))

        if m["plugins"]:
            conn.executemany(
                "INSERT OR IGNORE INTO record_plugins(record_id, plugin_name, ts) VALUES (?, ?, ?)",
                [(m["id"], p, m["ts"]) for p in m["plugins"]],
            )
        if self._has_fts5 and m["search_text"]:
            rowid_row = conn.execute("SELECT rowid FROM records WHERE id = ?", (m["id"],)).fetchone()
            if rowid_row is not None:
                conn.execute(
                    "INSERT INTO records_fts(rowid, search_text) VALUES (?, ?)",
                    (rowid_row["rowid"], m["search_text"]),
                )
        return True

    def write(self, record: dict) -> None:
        self.write_many([(record, False)])

    def write_many(self, batch: list[tuple[dict, bool]]) -> None:
        if self._closed:
            raise RuntimeError("存储已关闭")
        with self._write_lock, self._connect(write=True) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous_parts = set()
            for record, update_only in batch:
                previous_parts.update(
                    row[0]
                    for row in conn.execute(
                        "SELECT digest FROM trace_refs WHERE record_id=?", (record.get("id"),)
                    )
                )
                if (
                    update_only
                    and not conn.execute("SELECT 1 FROM records WHERE id=?", (record["id"],)).fetchone()
                ):
                    continue  # 已由管理员删除，晚到的发送事件不能将其复活
                self._insert_record_in_tx(conn, record)
            conn.executemany(
                "DELETE FROM trace_parts WHERE digest=? AND NOT EXISTS "
                "(SELECT 1 FROM trace_refs WHERE digest=trace_parts.digest)",
                ((d,) for d in previous_parts),
            )
            conn.commit()
            self.revision += 1

    def backfill(self, batch_size=24) -> int:
        """只补充历史摘要，不改写存量记录或其搜索索引。"""
        if self._closed:
            return 0
        with self._connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT r.id,r.rowid,r.payload_blob,r.payload_compressed,r.raw_bytes FROM records r "
                "WHERE NOT EXISTS (SELECT 1 FROM trace_aux a WHERE a.record_id=r.id) "
                "ORDER BY r.ts DESC LIMIT ?",
                (batch_size,),
            ).fetchall()
            parsed = [(row, codec.decode(conn, row)) for row in rows]
        if not rows:
            return 0
        with self._write_lock, self._connect(write=True) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for row, rec in parsed:
                if conn.execute(
                    "SELECT 1 FROM records WHERE id=? AND rowid=? AND NOT EXISTS "
                    "(SELECT 1 FROM trace_aux WHERE record_id=?)",
                    (row["id"], row["rowid"], row["id"]),
                ).fetchone():
                    insights.save_aux(conn, rec, row["raw_bytes"], None, legacy=True)
            conn.commit()
            self.revision += 1
        return len(rows)

    def dashboard(self, window="7d", model=""):
        key = (
            window, model, str(self.config.get("price_table")),
            str(self.config.get("per_call_prices")), self.config.get("currency"),
        )
        rev = self.revision
        current = self._cache.get(key)
        if current and current[0] == rev and time.monotonic() - current[1] < 12:
            return dict(current[2])
        result = insights.dashboard(self, window, model)
        if len(self._cache) >= 20:
            self._cache.clear()
        self._cache[key] = (rev, time.monotonic(), result)
        return dict(result)

    def mark(self, rid: str, pinned: bool, note: str):
        with self._write_lock, self._connect(write=True) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM records WHERE id=?", (rid,)).fetchone():
                return False
            if note or pinned:
                conn.execute(
                    "INSERT OR REPLACE INTO trace_marks(record_id,pinned,note) VALUES(?,?,?)",
                    (
                        rid,
                        int(pinned),
                        privacy.scrub(note) if self.config.get("mask_secrets", True) else note,
                    ),
                )
            else:
                conn.execute("DELETE FROM trace_marks WHERE record_id=?", (rid,))
            conn.commit()
            self.revision += 1
            return True

    def get_detail(self, record_id: str):
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT r.payload_blob,r.payload_compressed,r.raw_bytes,r.plugins_json,a.bytes_before,m.pinned,m.note "
                "FROM records r LEFT JOIN trace_aux a ON a.record_id=r.id LEFT JOIN trace_marks m ON m.record_id=r.id "
                "WHERE r.id=?",
                (record_id,),
            ).fetchone()
            if row is None:
                return None
            rec = codec.decode(conn, row)
            info = insights.details(rec, self.config)
            info.update(
                raw_bytes=row["raw_bytes"],
                original_bytes=row["bytes_before"],
                plugins_all=sorted(
                    set(json.loads(row["plugins_json"])) | set(self._record_plugins(rec))
                ),
            )
            rec["analysis"] = info
            rec["mark"] = {"pinned": bool(row["pinned"]), "note": row["note"] or ""}
            return rec

    # ------------------------------------------------------------------ 查询与解码

    @staticmethod
    def _decode_payload(row: sqlite3.Row) -> dict:
        blob = row["payload_blob"]
        if isinstance(blob, memoryview):
            blob = blob.tobytes()
        if row["payload_compressed"]:
            raw = zlib.decompress(blob)
        else:
            raw = blob
        return json.loads(raw.decode("utf-8"))

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> dict:
        try:
            plugins = json.loads(row["plugins_json"] or "[]")
        except Exception:
            plugins = []
        aux = json.loads(row["v2stats"]) if row["v2stats"] else {}
        usage = None
        if (
            row["prompt_tokens"] is not None
            or row["completion_tokens"] is not None
            or row["total_tokens"] is not None
        ):
            usage = {
                "prompt_tokens": row["prompt_tokens"],
                "completion_tokens": row["completion_tokens"],
                "total_tokens": row["total_tokens"],
            }
        return {
            "id": row["id"],
            "ts": row["ts"],
            "day": row["day"],
            "event_id": row["event_id"],
            "session": {
                "umo": row["umo"],
                "conversation_id": row["conversation_id"],
                "sender_name": row["sender_name"],
                "platform": row["platform"],
            },
            "provider": {
                "id": row["provider_id"],
                "model": row["model"],
            },
            "duration_ms": row["duration_ms"],
            "usage": usage,
            "counts": {
                "messages": row["msg_count"],
                "tools": row["tool_count"],
                "changes": row["change_count"],
                "input_chars": row["input_chars"],
                "output_chars": row["output_chars"],
            },
            "plugins": plugins,
            "prompt_preview": row["prompt_preview"],
            "output_preview": row["output_preview"],
            "has_output": bool(row["has_output"]),
            "truncated": bool(row["truncated"]),
            "raw_bytes": row["raw_bytes"],
            "original_bytes": row["bytes_before"],
            "pinned": bool(row["pinned"]),
            "note": row["mark_note"] or "",
            "status": aux.get("status") or ("responded" if row["has_output"] else "unknown"),
            "tools": list(dict.fromkeys(d[0] for d in aux.get("t", []))),
            "flags": aux.get("flags") or [],
            "cached_tokens": aux.get("cache"),
            "first_ms": aux.get("first_ms"),
            "last_stage": aux.get("last") or "",
            "usage_source": aux.get("origin"),
            "delivered": aux.get("delivered"),
            "meta": {"attribution_mode": row["attribution_mode"]},
        }

    def _build_where(
        self,
        *,
        start_ts: float | None = None,
        end_ts: float | None = None,
        umo: str | None = None,
        plugin: str | None = None,
        model: str | None = None,
        keyword: str | None = None,
        has_output: bool | None = None,
        has_tools: bool | None = None,
        has_changes: bool | None = None,
        pinned: bool | None = None,
        truncated: bool | None = None,
        issues: bool | None = None,
        status: str | None = None,
        tool: str | None = None,
        flag: str | None = None,
        event_id: str | None = None,
        min_duration: int | None = None,
        day: str | None = None,
        umo_exact: str | None = None,
        exposed: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if umo_exact:
            clauses.append("r.umo=?")
            params.append("" if umo_exact == "(未标记)" else umo_exact)
        if exposed:
            clauses.append(
                "EXISTS(SELECT 1 FROM trace_aux a JOIN trace_parts p ON a.catalog=p.digest "
                "WHERE a.record_id=r.id AND INSTR(p.tools,?)>0)"
            )
            params.append("[" + json.dumps(exposed, ensure_ascii=False) + ",")
        if day:
            clauses.append("r.day=?")
            params.append(day)
        if pinned is not None:
            clauses.append(
                ("" if pinned else "NOT ")
                + "EXISTS(SELECT 1 FROM trace_marks m WHERE m.record_id=r.id AND pinned=1)"
            )
        if truncated is not None:
            clauses.append("r.truncated=?")
            params.append(int(truncated))
        if issues is not None:
            clauses.append(
                ("" if issues else "NOT ")
                + "EXISTS(SELECT 1 FROM trace_aux a WHERE a.record_id=r.id AND a.flags!='')"
            )
        if status:
            clauses.append("EXISTS(SELECT 1 FROM trace_aux a WHERE a.record_id=r.id AND a.status=?)")
            params.append(status)
        if flag:
            clauses.append(
                "EXISTS(SELECT 1 FROM trace_aux a WHERE a.record_id=r.id AND INSTR(','||a.flags||',',?)>0)"
            )
            params.append("," + flag + ",")
        if tool:
            clauses.append(
                "EXISTS(SELECT 1 FROM trace_aux a WHERE a.record_id=r.id AND INSTR(a.tools,?)>0)"
            )
            params.append(json.dumps(tool, ensure_ascii=False))
        if event_id:
            clauses.append("(r.event_id=? OR r.id=?)")
            params.extend([event_id, event_id])
        if min_duration is not None:
            clauses.append("r.duration_ms>=?")
            params.append(int(min_duration))
        if start_ts is not None:
            clauses.append("r.ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            clauses.append("r.ts <= ?")
            params.append(float(end_ts))
        if umo:
            clauses.append("(INSTR(LOWER(r.umo), ?) > 0 OR INSTR(LOWER(r.sender_name), ?) > 0)")
            u_low = umo.lower()
            params.extend([u_low, u_low])
        if model:
            clauses.append("r.model = ?")
            params.append("" if model == "(未识别模型)" else model)
        if plugin:
            clauses.append(
                "EXISTS (SELECT 1 FROM record_plugins rp WHERE rp.record_id = r.id AND rp.plugin_name = ?)"
            )
            params.append(plugin)
        if has_output is True:
            clauses.append("r.has_output = 1")
        elif has_output is False:
            clauses.append("r.has_output = 0")
        if has_tools is True:
            clauses.append("r.tool_count > 0")
        elif has_tools is False:
            clauses.append("r.tool_count = 0")
        if has_changes is True:
            clauses.append("r.change_count > 0")
        elif has_changes is False:
            clauses.append("r.change_count = 0")
        if keyword:
            kw = keyword.strip().lower()
            if kw:
                if self._has_fts5 and len(kw) >= 3:
                    escaped = '"' + kw.replace('"', '""') + '"'
                    clauses.append(
                        "r.rowid IN (SELECT rowid FROM records_fts WHERE records_fts MATCH ?)"
                    )
                    params.append(escaped)
                else:
                    clauses.append("INSTR(r.search_text, ?) > 0")
                    params.append(kw)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where_sql, params

    @staticmethod
    def _order_by(sort: str | None) -> str:
        mapping = {
            "ts_desc": "r.ts DESC",
            "ts_asc": "r.ts ASC",
            "duration_desc": "COALESCE(r.duration_ms, -1) DESC, r.ts DESC",
            "tokens_desc": "COALESCE(r.total_tokens, -1) DESC, r.ts DESC",
            "size_desc": "r.input_chars DESC, r.ts DESC",
        }
        return mapping.get(sort or "ts_desc", "r.ts DESC")

    def query(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        start_ts: float | None = None,
        end_ts: float | None = None,
        umo: str | None = None,
        plugin: str | None = None,
        model: str | None = None,
        keyword: str | None = None,
        has_output: bool | None = None,
        has_tools: bool | None = None,
        has_changes: bool | None = None,
        sort: str = "ts_desc",
        summary: bool = False,
        **additional,
    ) -> tuple[list[dict], int]:
        """分页查询。summary=True 时仅读取索引列（极速，供列表页使用）；False 返回完整记录。"""
        where_sql, params = self._build_where(
            start_ts=start_ts,
            end_ts=end_ts,
            umo=umo,
            plugin=plugin,
            model=model,
            keyword=keyword,
            has_output=has_output,
            has_tools=has_tools,
            has_changes=has_changes,
            **additional,
        )
        page = max(int(page), 1)
        page_size = max(int(page_size), 1)
        offset = (page - 1) * page_size
        order_sql = self._order_by(sort)

        if summary:
            cols = (
                "r.id, r.ts, r.day, r.event_id, r.umo, r.conversation_id, r.sender_name, "
                "r.platform, r.provider_id, r.model, r.attribution_mode, r.msg_count, "
                "r.tool_count, r.change_count, r.has_output, r.truncated, r.duration_ms, "
                "r.prompt_tokens, r.completion_tokens, r.total_tokens, r.input_chars, "
                "r.output_chars, r.plugins_json, r.prompt_preview, r.output_preview, r.raw_bytes,"
                "a.stats AS v2stats, a.bytes_before, m.pinned, m.note AS mark_note"
            )
        else:
            cols = "r.payload_blob, r.payload_compressed"

        with self._connect(write=False) as conn:
            conn.execute("BEGIN")
            total = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM records r {where_sql}", params
            ).fetchone()["cnt"]
            rows = conn.execute(
                f"SELECT {cols} FROM records r LEFT JOIN trace_aux a ON a.record_id=r.id "
                f"LEFT JOIN trace_marks m ON m.record_id=r.id {where_sql} ORDER BY {order_sql},r.id LIMIT ? OFFSET ?",
                [*params, page_size, offset],
            ).fetchall()

            cache = {}
            if summary:
                items = [self._row_to_summary(row) for row in rows]
            else:
                items = [codec.decode(conn, row, cache=cache) for row in rows]
            return items, int(total)

    def selection(self, *, sort="ts_desc", **filters):
        where, args = self._build_where(**filters)
        with self._connect() as conn:
            return [
                r[0]
                for r in conn.execute(
                    f"SELECT r.id FROM records r {where} ORDER BY {self._order_by(sort)},r.id", args
                )
            ]

    def export_batch(self, ids, redacted=False):
        with self._connect() as conn:
            conn.execute("BEGIN")
            slots = ",".join("?" for _ in ids)
            cache = {}
            data = {}
            for row in conn.execute(
                "SELECT r.id,r.payload_blob,r.payload_compressed,m.note,m.pinned FROM records r "
                "LEFT JOIN trace_marks m ON m.record_id=r.id "
                f"WHERE r.id IN ({slots})",
                ids,
            ):
                rec = codec.decode(conn, row, cache=cache)
                if redacted:
                    rec = privacy.prepare(rec, self.config, export=True)
                elif row["note"] or row["pinned"]:
                    rec["mark"] = {"note": row["note"], "pinned": bool(row["pinned"])}
                data[row["id"]] = rec
            return [data[i] for i in ids if i in data]

    def iter_export(
        self, *, limit: int, fmt: str, sort: str = "ts_desc", redacted: bool = False, **filters: Any
    ) -> Iterator[bytes]:
        """在同一读快照中逐条导出已序列化的 JSON，不在内存中拼接整库。"""
        where, params = self._build_where(**filters)
        order = self._order_by(sort)
        with self._connect() as conn:
            conn.execute("BEGIN")
            if fmt == "json":
                total = conn.execute(f"SELECT COUNT(*) FROM records r {where}", params).fetchone()[0]
                header = {"exported_at": time.time(), "count": min(limit, total), "total": total}
                yield json.dumps(header)[:-1].encode() + b', "items": ['
            cursor = conn.execute(
                f"SELECT payload_blob, payload_compressed FROM records r {where} "
                f"ORDER BY {order},r.id LIMIT ?",
                [*params, limit],
            )
            cache = {}
            for i, row in enumerate(cursor):
                data = codec.decode(conn, row, cache=cache)
                raw = codec.as_bytes(
                    privacy.prepare(data, self.config, export=True) if redacted else data
                )
                if fmt == "jsonl":
                    yield raw + b"\n"
                else:
                    yield (b"," if i else b"") + raw
            if fmt == "json":
                yield b"]}"

    def get_record(self, record_id: str) -> dict | None:
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT payload_blob,payload_compressed FROM records WHERE id=?", (record_id,)
            ).fetchone()
            return codec.decode(conn, row) if row else None

    def _storage_bytes(self) -> int:
        total = 0
        for p in (
            self.db_path,
            Path(str(self.db_path) + "-wal"),
            Path(str(self.db_path) + "-shm"),
        ):
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        if self.records_dir.exists():
            for p in self.records_dir.glob("*.jsonl*"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def stats(self, days: int = 30) -> dict:
        """毫秒级看板统计：总览 KPI、按日分布、插件分布、模型分布、活跃会话。"""
        today_str = datetime.now().strftime("%Y-%m-%d")

        with self._connect(write=False) as conn:
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN day = ? THEN 1 ELSE 0 END) AS today,
                    AVG(duration_ms) AS avg_duration_ms,
                    SUM(COALESCE(prompt_tokens, 0)) AS prompt_tokens,
                    SUM(COALESCE(completion_tokens, 0)) AS completion_tokens,
                    SUM(COALESCE(total_tokens, 0)) AS total_tokens,
                    SUM(CASE WHEN change_count > 0 THEN 1 ELSE 0 END) AS changed_records,
                    SUM(CASE WHEN tool_count > 0 THEN 1 ELSE 0 END) AS tool_records
                FROM records
                """,
                (today_str,),
            ).fetchone()

            daily_rows = conn.execute(
                """
                SELECT day AS date, COUNT(*) AS count, SUM(COALESCE(total_tokens, 0)) AS tokens
                FROM records
                GROUP BY day
                ORDER BY day DESC
                LIMIT ?
                """,
                (max(1, int(days)),),
            ).fetchall()

            plugin_rows = conn.execute(
                """
                SELECT plugin_name AS name, COUNT(*) AS count
                FROM record_plugins
                GROUP BY plugin_name
                ORDER BY count DESC, plugin_name ASC
                """
            ).fetchall()

            model_rows = conn.execute(
                """
                SELECT model AS name, COUNT(*) AS count, AVG(duration_ms) AS avg_ms
                FROM records
                WHERE model != ''
                GROUP BY model
                ORDER BY count DESC, model ASC
                LIMIT 30
                """
            ).fetchall()

            session_rows = conn.execute(
                """
                SELECT umo, MAX(sender_name) AS sender_name, COUNT(*) AS count, MAX(ts) AS last_ts
                FROM records
                WHERE umo != ''
                GROUP BY umo
                ORDER BY last_ts DESC
                LIMIT 30
                """
            ).fetchall()

        daily = [
            {"date": r["date"], "count": int(r["count"]), "tokens": int(r["tokens"] or 0)}
            for r in reversed(daily_rows)
        ]
        plugins = [{"name": r["name"], "count": int(r["count"])} for r in plugin_rows]
        models = [
            {
                "name": r["name"],
                "count": int(r["count"]),
                "avg_ms": round(r["avg_ms"]) if r["avg_ms"] is not None else None,
            }
            for r in model_rows
        ]
        sessions = [
            {
                "umo": r["umo"],
                "sender_name": r["sender_name"] or "",
                "count": int(r["count"]),
            }
            for r in session_rows
        ]

        return {
            "total": int(agg["total"] or 0),
            "today": int(agg["today"] or 0),
            "avg_duration_ms": round(agg["avg_duration_ms"])
            if agg["avg_duration_ms"] is not None
            else None,
            "prompt_tokens": int(agg["prompt_tokens"] or 0),
            "completion_tokens": int(agg["completion_tokens"] or 0),
            "total_tokens": int(agg["total_tokens"] or 0),
            "changed_records": int(agg["changed_records"] or 0),
            "tool_records": int(agg["tool_records"] or 0),
            "daily": daily,
            "plugins": plugins,
            "models": models,
            "sessions": sessions,
            "storage_bytes": self._storage_bytes(),
            "fts5_enabled": self._has_fts5,
        }

    def model_usage(self, window: str = "24h", model: str | None = None, limit: int = 50) -> dict:
        """按时间窗口统计模型调用明细与用量分析（支持 24h / 3d / 7d / 30d / all）。"""
        now = time.time()
        window_norm = str(window or "24h").strip().lower()
        window_seconds_map = {
            "24h": 86400,
            "1d": 86400,
            "3d": 3 * 86400,
            "7d": 7 * 86400,
            "30d": 30 * 86400,
            "all": 0,
        }
        secs = window_seconds_map.get(window_norm, 86400)
        if window_norm == "1d":
            window_norm = "24h"
        elif window_norm not in window_seconds_map:
            window_norm = "24h"
        start_ts = (now - secs) if secs > 0 else 0.0

        where_time = "WHERE ts >= ?" if secs > 0 else ""
        time_params: tuple[Any, ...] = (start_ts,) if secs > 0 else ()

        with self._connect(write=False) as conn:
            # 1. 窗口总览 KPI
            ov = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS calls,
                    SUM(CASE WHEN has_output = 1 THEN 1 ELSE 0 END) AS ok_calls,
                    SUM(CASE WHEN has_output = 0 THEN 1 ELSE 0 END) AS missing_output_calls,
                    SUM(COALESCE(prompt_tokens, 0)) AS prompt_tokens,
                    SUM(COALESCE(completion_tokens, 0)) AS completion_tokens,
                    SUM(COALESCE(total_tokens, 0)) AS total_tokens,
                    AVG(duration_ms) AS avg_duration_ms,
                    MAX(duration_ms) AS max_duration_ms,
                    SUM(tool_count) AS total_tools,
                    SUM(input_chars) AS total_input_chars,
                    SUM(output_chars) AS total_output_chars
                FROM records
                {where_time}
                """,
                time_params,
            ).fetchone()

            # 2. 按模型聚合明细
            model_rows = conn.execute(
                f"""
                SELECT
                    CASE WHEN model = '' THEN '(未识别模型)' ELSE model END AS model_name,
                    model AS raw_model,
                    MAX(provider_id) AS provider_id,
                    COUNT(*) AS calls,
                    SUM(CASE WHEN has_output = 1 THEN 1 ELSE 0 END) AS ok_calls,
                    SUM(CASE WHEN has_output = 0 THEN 1 ELSE 0 END) AS failed_calls,
                    SUM(COALESCE(prompt_tokens, 0)) AS prompt_tokens,
                    SUM(COALESCE(completion_tokens, 0)) AS completion_tokens,
                    SUM(COALESCE(total_tokens, 0)) AS total_tokens,
                    AVG(duration_ms) AS avg_duration_ms,
                    MAX(duration_ms) AS max_duration_ms,
                    MIN(duration_ms) AS min_duration_ms,
                    SUM(tool_count) AS tool_calls,
                    MAX(ts) AS last_ts
                FROM records
                {where_time}
                GROUP BY model
                ORDER BY calls DESC, total_tokens DESC
                """,
                time_params,
            ).fetchall()

            # 3. 时间序列（24h 按小时，3d 按 3 小时/小时，7d/30d/all 按天）
            if window_norm in ("24h", "3d"):
                bucket_expr = "strftime('%m-%d %H:00', ts, 'unixepoch', 'localtime')"
            else:
                bucket_expr = "day"

            series_where_clauses = []
            series_params: list[Any] = []
            if secs > 0:
                series_where_clauses.append("ts >= ?")
                series_params.append(start_ts)
            if model:
                if model == "(未识别模型)":
                    series_where_clauses.append("model = ''")
                else:
                    series_where_clauses.append("model = ?")
                    series_params.append(model)
            series_where = (
                ("WHERE " + " AND ".join(series_where_clauses)) if series_where_clauses else ""
            )

            series_rows = conn.execute(
                f"""
                SELECT
                    {bucket_expr} AS bucket,
                    COUNT(*) AS calls,
                    SUM(COALESCE(prompt_tokens, 0)) AS prompt_tokens,
                    SUM(COALESCE(completion_tokens, 0)) AS completion_tokens,
                    SUM(COALESCE(total_tokens, 0)) AS total_tokens,
                    AVG(duration_ms) AS avg_duration_ms
                FROM records
                {series_where}
                GROUP BY bucket
                ORDER BY MIN(ts) ASC
                """,
                series_params,
            ).fetchall()

            # 4. 最近调用明细列表（支持按单模型下钻）
            recent_rows = conn.execute(
                f"""
                SELECT
                    id, ts, day, umo, sender_name, platform, provider_id, model,
                    msg_count, tool_count, change_count, has_output, truncated,
                    duration_ms, prompt_tokens, completion_tokens, total_tokens,
                    input_chars, output_chars, prompt_preview, output_preview
                FROM records
                {series_where}
                ORDER BY ts DESC
                LIMIT ?
                """,
                (*series_params, max(1, min(int(limit), 200))),
            ).fetchall()

        total_calls = int(ov["calls"] or 0)
        total_tokens_all = int(ov["total_tokens"] or 0)

        models_list = []
        for r in model_rows:
            calls = int(r["calls"] or 0)
            toks = int(r["total_tokens"] or 0)
            models_list.append(
                {
                    "model": r["model_name"],
                    "raw_model": r["raw_model"] or "",
                    "provider_id": r["provider_id"] or "",
                    "calls": calls,
                    "call_share": round(calls * 100.0 / total_calls, 1) if total_calls else 0.0,
                    "ok_calls": int(r["ok_calls"] or 0),
                    "failed_calls": int(r["failed_calls"] or 0),
                    "prompt_tokens": int(r["prompt_tokens"] or 0),
                    "completion_tokens": int(r["completion_tokens"] or 0),
                    "total_tokens": toks,
                    "token_share": round(toks * 100.0 / total_tokens_all, 1)
                    if total_tokens_all
                    else 0.0,
                    "avg_tokens": round(toks / calls) if calls else 0,
                    "avg_duration_ms": round(r["avg_duration_ms"])
                    if r["avg_duration_ms"] is not None
                    else None,
                    "max_duration_ms": round(r["max_duration_ms"])
                    if r["max_duration_ms"] is not None
                    else None,
                    "min_duration_ms": round(r["min_duration_ms"])
                    if r["min_duration_ms"] is not None
                    else None,
                    "tool_calls": int(r["tool_calls"] or 0),
                    "last_ts": float(r["last_ts"]) if r["last_ts"] is not None else None,
                }
            )

        series = [
            {
                "bucket": r["bucket"],
                "calls": int(r["calls"] or 0),
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "total_tokens": int(r["total_tokens"] or 0),
                "avg_duration_ms": round(r["avg_duration_ms"])
                if r["avg_duration_ms"] is not None
                else None,
            }
            for r in series_rows
        ]

        recent = [
            {
                "id": r["id"],
                "ts": float(r["ts"]),
                "day": r["day"],
                "umo": r["umo"] or "",
                "sender_name": r["sender_name"] or "",
                "platform": r["platform"] or "",
                "provider_id": r["provider_id"] or "",
                "model": r["model"] or "(未识别模型)",
                "msg_count": int(r["msg_count"] or 0),
                "tool_count": int(r["tool_count"] or 0),
                "change_count": int(r["change_count"] or 0),
                "has_output": bool(r["has_output"]),
                "truncated": bool(r["truncated"]),
                "duration_ms": r["duration_ms"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["total_tokens"],
                "input_chars": int(r["input_chars"] or 0),
                "output_chars": int(r["output_chars"] or 0),
                "prompt_preview": r["prompt_preview"] or "",
                "output_preview": r["output_preview"] or "",
            }
            for r in recent_rows
        ]

        return {
            "window": window_norm,
            "model_filter": model or "",
            "generated_at": now,
            "overview": {
                "calls": total_calls,
                "ok_calls": int(ov["ok_calls"] or 0),
                "missing_output_calls": int(ov["missing_output_calls"] or 0),
                "prompt_tokens": int(ov["prompt_tokens"] or 0),
                "completion_tokens": int(ov["completion_tokens"] or 0),
                "total_tokens": total_tokens_all,
                "avg_tokens": round(total_tokens_all / total_calls) if total_calls else 0,
                "avg_duration_ms": round(ov["avg_duration_ms"])
                if ov["avg_duration_ms"] is not None
                else None,
                "max_duration_ms": round(ov["max_duration_ms"])
                if ov["max_duration_ms"] is not None
                else None,
                "total_tools": int(ov["total_tools"] or 0),
                "total_input_chars": int(ov["total_input_chars"] or 0),
                "total_output_chars": int(ov["total_output_chars"] or 0),
                "model_count": len(models_list),
            },
            "models": models_list,
            "series": series,
            "recent": recent,
        }

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._connect(write=False) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (str(key), str(value)),
            )
            conn.commit()

    # ------------------------------------------------------------------ 清理与维护

    def _delete_ids_in_tx(self, conn: sqlite3.Connection, ids: list[str]) -> int:
        """先按旧 rowid 和原文更新外部内容索引，再于同一事务删除主表记录。"""
        deleted = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            qmarks = ",".join("?" for _ in chunk)
            if self._has_fts5:
                conn.execute(
                    "INSERT INTO records_fts(records_fts, rowid, search_text) "
                    f"SELECT 'delete', rowid, search_text FROM records "
                    f"WHERE id IN ({qmarks}) AND search_text != ''",
                    chunk,
                )
            cur = conn.execute(f"DELETE FROM records WHERE id IN ({qmarks})", chunk)
            deleted += cur.rowcount
        return deleted

    def maintenance_info(self) -> dict:
        with self._connect() as conn:
            count, sz, used = conn.execute(
                "SELECT count(*),COALESCE(SUM(raw_bytes),0),COALESCE(SUM(length(payload_blob)),0) FROM records"
            ).fetchone()
            nshared, size, _ = conn.execute(
                "SELECT count(*),COALESCE(sum(length(data)),0),COALESCE(sum(size),0) FROM trace_parts"
            ).fetchone()
            # 历史工具清单仅用于分析，旧正文仍保留其原始副本，不虚报节省量。
            avoided = conn.execute(
                "SELECT COALESCE(SUM(size*(copies-1)),0) FROM trace_parts JOIN "
                "(SELECT digest,count(*) copies FROM trace_refs r JOIN trace_aux a ON a.record_id=r.record_id "
                "WHERE INSTR(a.stats, '\"legacy\":true')=0 GROUP BY digest) t USING(digest)"
            ).fetchone()[0]
            pinned = conn.execute("SELECT COUNT(*) FROM trace_marks WHERE pinned=1").fetchone()[0]
            free = (
                conn.execute("PRAGMA freelist_count").fetchone()[0]
                * conn.execute("PRAGMA page_size").fetchone()[0]
            )
            return {
                "records": count,
                "raw_bytes": sz,
                "stored_bytes": used + size,
                "part_count": nshared,
                "shared_bytes": size,
                "avoided_bytes": avoided,
                "storage_bytes": self._storage_bytes(),
                "free_bytes": free,
                "pinned": pinned,
            }

    def cleanup(self) -> dict[str, int]:
        """按当前策略清理。收藏记录始终跳过，按容量清理使用 SQLite 有效页数。"""
        if self._closed:
            return {"expired": 0, "trimmed": 0}
        retention = int(self.config.get("retention_days", 0))
        errors = int(self.config.get("error_retention_days", 0)) or retention
        max_records = int(self.config.get("max_records", 0))
        quota = int(self.config.get("max_disk_mb", 0)) * 1024 * 1024
        expired = trimmed = 0
        now = time.time()
        where = "NOT EXISTS(SELECT 1 FROM trace_marks m WHERE m.record_id=r.id AND m.pinned=1)"
        with self._write_lock, self._connect(write=True) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if retention or errors:
                ids = []
                for rid, ts, status, has_output in conn.execute(
                    f"SELECT r.id,r.ts,a.status,r.has_output FROM records r LEFT JOIN trace_aux a ON a.record_id=r.id WHERE {where}"
                ):
                    days = (
                        errors
                        if status in insights.ISSUES or (not status and not has_output)
                        else retention
                    )
                    if days > 0 and ts < now - days * 86400:
                        ids.append(rid)
                expired = self._delete_ids_in_tx(conn, ids)
            if max_records > 0:
                excess = conn.execute("SELECT count(*) FROM records").fetchone()[0] - max_records
                if excess > 0:
                    ids = [
                        r[0]
                        for r in conn.execute(
                            f"SELECT r.id FROM records r WHERE {where} ORDER BY r.ts LIMIT ?", (excess,)
                        )
                    ]
                    trimmed += self._delete_ids_in_tx(conn, ids)
            codec.prune(conn)
            if quota > 0:
                size = conn.execute("PRAGMA page_size").fetchone()[0]
                while True:
                    pages = (
                        conn.execute("PRAGMA page_count").fetchone()[0]
                        - conn.execute("PRAGMA freelist_count").fetchone()[0]
                    )
                    if pages * size <= quota:
                        break
                    count = max(1, min(100, (pages * size - quota) // 262144))
                    ids = [
                        r[0]
                        for r in conn.execute(
                            f"SELECT r.id FROM records r WHERE {where} ORDER BY r.ts LIMIT ?", (count,)
                        )
                    ]
                    if not ids:
                        break
                    trimmed += self._delete_ids_in_tx(conn, ids)
                    codec.prune(conn)
            conn.commit()
            self.revision += 1
        if retention > 0 and self.records_dir.exists():
            for path in self.records_dir.glob("*.jsonl*"):
                try:
                    if path.stat().st_mtime < now - max(retention, errors) * 86400:
                        path.unlink(missing_ok=True)
                except OSError:
                    continue
        return {"expired": expired, "trimmed": trimmed}

    def delete(
        self,
        record_ids: list[str] | None = None,
        filters: dict | None = None,
        *,
        clear_all: bool = False,
    ) -> int:
        """删除指定 ID、匹配过滤条件的记录或清空全部，返回删除条数。"""
        if self._closed:
            return 0
        count = 0
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute("BEGIN")
            try:
                if clear_all:
                    if self._has_fts5:
                        conn.execute("INSERT INTO records_fts(records_fts) VALUES('delete-all')")
                    cur = conn.execute("DELETE FROM records")
                    count = cur.rowcount or 0
                elif record_ids:
                    ids = [str(rid) for rid in record_ids if rid]
                    count = self._delete_ids_in_tx(conn, ids)
                elif filters:
                    where_sql, params = self._build_where(**filters)
                    if where_sql:
                        ids = [
                            r["id"]
                            for r in conn.execute(
                                f"SELECT r.id FROM records r {where_sql}", params
                            ).fetchall()
                        ]
                        count = self._delete_ids_in_tx(conn, ids)
                codec.prune(conn)
                conn.execute("COMMIT")
                self.revision += 1
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return count

    def vacuum(self) -> dict[str, int]:
        """整理数据库并回收磁盘空间。"""
        before = self._storage_bytes()
        with self._write_lock, self._connect(write=True) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("PRAGMA optimize")
        if self._has_fts5:
            self.verify_search_index(force=True)
        after = self._storage_bytes()
        return {"before_bytes": before, "after_bytes": after}
