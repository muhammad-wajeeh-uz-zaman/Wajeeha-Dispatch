"""Application log (rotating file + live feed for the GUI) and per-job logs."""
from __future__ import annotations

import logging
import logging.handlers
import os
import queue
import sys
import threading
import time

LOGGER_NAME = "wd"


class QueueHandler(logging.Handler):
    """Pushes formatted log lines into a queue the GUI drains."""

    def __init__(self, q: "queue.Queue"):
        super().__init__()
        self.q = q

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.q.qsize() < 5000:
                self.q.put_nowait((record.levelname, self.format(record)))
        except Exception:  # noqa: BLE001
            pass


def setup_logging(app_log_path: str, level: str = "INFO", feed: "queue.Queue | None" = None, console: bool = False) -> logging.Logger:
    os.makedirs(os.path.dirname(app_log_path), exist_ok=True)
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # noqa: BLE001
            pass
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.handlers.RotatingFileHandler(app_log_path, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)
    if feed is not None:
        qh = QueueHandler(feed)
        qh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        logger.addHandler(qh)
    if console and sys.stderr is not None:   # windowed Windows builds have no stderr
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


class JobLog:
    """Writes data/logs/jobs/<job_id>.log and mirrors every line to the application log."""

    _lock = threading.Lock()

    def __init__(self, job_logs_dir: str, job_id: str):
        self.job_id = job_id
        self.path = os.path.join(job_logs_dir, f"{job_id}.log")
        os.makedirs(job_logs_dir, exist_ok=True)

    def _write(self, level: str, msg: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level:<7} {msg}\n"
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass

    def info(self, msg: str) -> None:
        self._write("INFO", msg)
        get_logger().info("[%s] %s", self.job_id, msg)

    def warning(self, msg: str) -> None:
        self._write("WARNING", msg)
        get_logger().warning("[%s] %s", self.job_id, msg)

    def error(self, msg: str) -> None:
        self._write("ERROR", msg)
        get_logger().error("[%s] %s", self.job_id, msg)
