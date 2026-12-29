"""有界批量写入，背压和重试均不丢弃等待中的请求。"""

from __future__ import annotations

import asyncio
import sqlite3
import time


class WriteQueue:
    def __init__(self, storage, log):
        self.storage = storage
        self.log = log
        self.queue = asyncio.Queue(maxsize=128)
        self.task = None
        self.closed = False
        self.retries = self.failures = self.committed = self.batches = 0
        self.last_error = None
        self.last_flush = None

    def start(self):
        if not self.closed and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self._run(), name="llm_trace.writer")

    @property
    def health(self):
        return {
            "queued": self.queue.qsize(),
            "capacity": self.queue.maxsize,
            "batches": self.batches,
            "writes": self.committed,
            "failures": self.failures,
            "retries": self.retries,
            "last_error": self.last_error,
            "last_flush_ms": self.last_flush,
        }

    async def save(self, rec, *, update_only=False):
        if self.closed:
            return False
        self.start()
        done = asyncio.get_running_loop().create_future()
        await self.queue.put((rec, update_only, done))
        return await asyncio.shield(done)

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.task and not self.task.done():
            await self.queue.join()
            await self.queue.put(None)
            await self.task
        self.task = None

    async def _flush(self, batch):
        start = time.monotonic()
        for attempt in range(3):
            try:
                await asyncio.to_thread(self.storage.write_many, [(r, u) for r, u, _ in batch])
                self.batches += 1
                self.committed += len(batch)
                self.last_flush = round((time.monotonic() - start) * 1000, 1)
                for _, _, done in batch:
                    if not done.done():
                        done.set_result(True)
                return
            except Exception as error:
                if attempt < 2 and isinstance(error, (sqlite3.OperationalError, OSError)):
                    self.retries += 1
                    await asyncio.sleep(0.07 * (attempt + 1))
                    continue
                if len(batch) > 1:
                    for item in batch:
                        await self._flush([item])
                    return
                self.failures += 1
                self.last_error = {"type": type(error).__name__, "ts": time.time()}
                self.log("llm_trace 记录写入失败")
                if not batch[0][2].done():
                    batch[0][2].set_result(False)
                return

    async def _run(self):
        while True:
            item = await self.queue.get()
            if item is None:
                self.queue.task_done()
                return
            batch = [item]
            await asyncio.sleep(0.004)
            while len(batch) < 16 and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            try:
                await self._flush(batch)
            finally:
                for _ in batch:
                    self.queue.task_done()
