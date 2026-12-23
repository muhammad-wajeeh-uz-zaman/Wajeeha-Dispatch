"""jobs.txt - the job queue. One job per line.

Each line is a JSON object (the app writes these), but a plain text line is also accepted: it becomes a job
with that text as its description. So any other module (WhatsApp, a script, you with `echo`) can drop jobs in.
Lines starting with # are ignored. Access is guarded by a lock file so several processes can share the queue.
"""
from __future__ import annotations

import json
import os
import threading
import time

from .util import atomic_write_text, new_job_id, now_iso


class FileLock:
    """Cross-process exclusive lock (flock on POSIX, msvcrt on Windows)."""

    def __init__(self, path: str, timeout: float = 30.0):
        self.path = path
        self.timeout = timeout
        self._fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self._fh = open(self.path, "a+b")
        if os.name == "nt":
            self._fh.seek(0, os.SEEK_END)
            if self._fh.tell() == 0:
                self._fh.write(b"0")
                self._fh.flush()
        deadline = time.time() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > deadline:
                    self._fh.close()
                    raise TimeoutError(f"could not lock {self.path}")
                time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
        return False


JOB_DEFAULTS = {
    "status": "pending",   # pending -> running -> reply_pending -> replying -> (removed); awaiting_confirm
    "source": "text",
    "attempts": 0,
    "reply_attempts": 0,
    "text": "",
    "files": [],
}

CLAIMABLE = {"pending": "running", "reply_pending": "replying"}


class JobQueue:
    def __init__(self, path: str):
        self.path = path
        self._tlock = threading.RLock()
        self._flock_path = path + ".lock"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    # -- low level ---------------------------------------------------------------------------------
    def _read(self) -> tuple[list[dict], bool]:
        jobs: list[dict] = []
        changed = False
        if not os.path.exists(self.path):
            return jobs, False
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                job = None
                if line.startswith("{"):
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            job = parsed
                    except json.JSONDecodeError:
                        job = None
                if job is None:  # plain text line -> job
                    job = {"text": line, "source": "text"}
                    changed = True
                for key, default in JOB_DEFAULTS.items():
                    if key not in job:
                        job[key] = list(default) if isinstance(default, list) else default
                        changed = True
                if not job.get("id"):
                    job["id"] = new_job_id()
                    changed = True
                if not job.get("created"):
                    job["created"] = now_iso()
                    changed = True
                jobs.append(job)
        return jobs, changed

    def _write(self, jobs: list[dict]) -> None:
        body = "".join(json.dumps(j, ensure_ascii=False, separators=(",", ":")) + "\n" for j in jobs)
        atomic_write_text(self.path, body)

    def _locked(self):
        return FileLock(self._flock_path)

    # -- public API ----------------------------------------------------------------------------------
    def all(self) -> list[dict]:
        with self._tlock, self._locked():
            jobs, changed = self._read()
            if changed:
                self._write(jobs)
            return jobs

    def get(self, job_id: str) -> dict | None:
        for job in self.all():
            if job["id"] == job_id:
                return job
        return None

    def add(self, job: dict) -> dict:
        with self._tlock, self._locked():
            jobs, _ = self._read()
            job = dict(job)
            for key, default in JOB_DEFAULTS.items():
                job.setdefault(key, list(default) if isinstance(default, list) else default)
            job.setdefault("id", new_job_id())
            job.setdefault("created", now_iso())
            if any(j["id"] == job["id"] for j in jobs):
                job["id"] = new_job_id()
            jobs.append(job)
            self._write(jobs)
            return job

    def update(self, job_id: str, **fields) -> dict | None:
        with self._tlock, self._locked():
            jobs, _ = self._read()
            found = None
            for job in jobs:
                if job["id"] == job_id:
                    job.update(fields)
                    found = job
                    break
            if found is not None:
                self._write(jobs)
            return found

    def remove(self, job_id: str) -> bool:
        with self._tlock, self._locked():
            jobs, _ = self._read()
            kept = [j for j in jobs if j["id"] != job_id]
            if len(kept) == len(jobs):
                return False
            self._write(kept)
            return True

    def claim_next(self, now: float | None = None) -> dict | None:
        """Take the oldest job that is ready (pending, or waiting to send its reply) and mark it in progress."""
        now = time.time() if now is None else now
        with self._tlock, self._locked():
            jobs, changed = self._read()
            chosen = None
            for job in jobs:
                if job["status"] in CLAIMABLE and float(job.get("not_before", 0) or 0) <= now:
                    chosen = job
                    break
            if chosen is None:
                if changed:
                    self._write(jobs)
                return None
            phase = chosen["status"]
            chosen["status"] = CLAIMABLE[phase]
            if phase == "pending":
                chosen["attempts"] = int(chosen.get("attempts", 0)) + 1
            else:
                chosen["reply_attempts"] = int(chosen.get("reply_attempts", 0)) + 1
            chosen["claimed_at"] = now_iso()
            self._write(jobs)
            return dict(chosen, _phase=phase)

    def recover(self) -> int:
        """After a crash: jobs that were running/replying go back to pending/reply_pending."""
        with self._tlock, self._locked():
            jobs, _ = self._read()
            count = 0
            for job in jobs:
                if job["status"] == "running":
                    job["status"] = "pending"
                    count += 1
                elif job["status"] == "replying":
                    job["status"] = "reply_pending"
                    count += 1
            if count:
                self._write(jobs)
            return count

    def counts(self) -> dict:
        out: dict = {}
        for job in self.all():
            out[job["status"]] = out.get(job["status"], 0) + 1
        return out
