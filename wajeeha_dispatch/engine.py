"""The engine: mail poller thread + job iterator thread, reply sending, history, cleanup."""
from __future__ import annotations

import email.utils
import json
import mimetypes
import os
import queue as _queue
import shutil
import threading
import time
from email.message import EmailMessage

from . import APP_NAME, __version__
from .archives import Limits, create_zip
from .builtin_tools import BUILTINS, builtin_names
from .deciders import LLMDecider, choose_tool
from .ingest import Ingestor
from .jobqueue import JobQueue
from .llm import LLMClient, LLMError, ensure_prompt_files
from .logsetup import JobLog, get_logger, setup_logging
from .mailio import (ImapPoller, MailError, TokenManager, connect_imap, connect_smtp, device_code_poll,
                     device_code_start, send_message)
from .paths import Paths
from .settings import Secrets, Settings
from .state import State
from .tools import ToolRegistry, run_tool
from .util import atomic_write_text, ext_of, human_size, new_job_id, now_iso, read_json, safe_name, truncate, unique_path

BLOCKED_EXTS = {".exe", ".bat", ".cmd", ".com", ".scr", ".js", ".jse", ".vbs", ".vbe", ".msi", ".jar", ".dll",
                ".ps1", ".lnk", ".reg", ".cpl", ".hta", ".wsf"}
YES = {"yes", "y", "ok", "okay", "confirm", "confirmed", "proceed", "go", "sure", "approve", "approved"}
NO = {"no", "n", "cancel", "stop", "abort", "deny", "denied", "reject"}


class DeciderUnavailable(Exception):
    """The AI server could not be reached; the job waits and is tried again later."""


class Engine:
    def __init__(self, home: str | None = None, console: bool = False):
        self.paths = Paths(home)
        self.paths.ensure()
        self.feed: _queue.Queue = _queue.Queue()
        self.settings = Settings(self.paths.settings)
        self.logger = setup_logging(self.paths.app_log, self.settings.get("general.log_level", "INFO"), self.feed, console)
        self.log = get_logger()
        self.secrets = Secrets(self.paths.secrets)
        self.queue = JobQueue(self.paths.jobs)
        self.state = State(self.paths.state)
        ensure_prompt_files(self.paths.prompts)
        self.registry = ToolRegistry(self.paths.configs, self.paths.tools, builtin_names)
        self.registry.load_all()
        self.llm = LLMClient(lambda: self.settings.data["ai"], self.paths.prompts, self.log.info)
        self.tokens = TokenManager(lambda: self.settings.data["mail"]["oauth"], self.secrets)
        self.decider = LLMDecider(self.llm)
        self.ingestor = Ingestor(self.paths, self.settings, self.queue, self.state, self.llm,
                                 self._reply_text, self.handle_confirmation)
        self._stop = threading.Event()
        self._poll_now = threading.Event()
        self._threads: list[threading.Thread] = []
        self._mail_lock = threading.Lock()
        self.last_poll = ""
        self.last_poll_error = ""
        self.last_cleanup = 0.0
        self.started_at = 0.0

    # ----------------------------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        recovered = self.queue.recover()
        if recovered:
            self.log.info("recovered %d job(s) that were in progress when the app last stopped", recovered)
        self.started_at = time.time()
        self._threads = [
            threading.Thread(target=self._dispatch_loop, name="wd-dispatch", daemon=True),
            threading.Thread(target=self._mail_loop, name="wd-mail", daemon=True),
        ]
        for t in self._threads:
            t.start()
        self.log.info("%s %s started", APP_NAME, __version__)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._poll_now.set()
        for t in self._threads:
            t.join(timeout)
        self.log.info("stopped")

    # ----------------------------------------------------------------------------------------------
    # mail side
    # ----------------------------------------------------------------------------------------------
    def _mail_ready(self) -> bool:
        mail = self.settings.data["mail"]
        return bool(mail.get("enabled") and mail["imap"].get("host") and mail["imap"].get("username"))

    def _mail_loop(self) -> None:
        streak = 0
        while not self._stop.is_set():
            wait = max(5, int(self.settings.get("mail.poll_seconds", 60)))
            if self._mail_ready():
                try:
                    self.poll_mail_once()
                    streak = 0
                except Exception as exc:  # noqa: BLE001
                    streak += 1
                    self.last_poll_error = str(exc)
                    if streak <= 3 or streak % 10 == 0:
                        self.log.error("mail check failed: %s", exc)
                    wait = min(600, wait * (2 ** min(streak, 4)))
            self._poll_now.wait(wait)
            self._poll_now.clear()

    def poll_now(self) -> None:
        self._poll_now.set()

    def poll_mail_once(self) -> int:
        with self._mail_lock:  # never two polls at once (an AI call can take hours on a slow PC)
            mail = self.settings.data["mail"]
            poller = ImapPoller(mail, self.secrets, self.tokens, self.state, self.log.info,
                                int(mail.get("max_mail_mb", 60)) * 1024 * 1024)

            def handle(raw: bytes) -> str:
                result = self.ingestor.ingest(raw)
                if result.status == "job":
                    for j in result.jobs:
                        self.log.info("new job %s: %s", j["id"], truncate(j["text"], 100))
                return "ok"

            count = poller.poll(handle)
            self.last_poll = now_iso()
            self.last_poll_error = ""
            return count

    def _smtp_cfg(self) -> dict:
        cfg = dict(self.settings.data["mail"]["smtp"])
        imap = self.settings.data["mail"]["imap"]
        cfg.setdefault("username", imap.get("username", ""))
        if not cfg.get("username"):
            cfg["username"] = imap.get("username", "")
        return cfg

    def _from_addr(self) -> str:
        cfg = self._smtp_cfg()
        return cfg.get("from_addr") or cfg.get("username") or self.settings.data["mail"]["imap"].get("username", "")

    def send_mail(self, to: str, subject: str, body: str, attachments: list[str] | None = None,
                  in_reply_to: str = "", message_id: str = "", job_id: str = "") -> None:
        msg = EmailMessage()
        msg["From"] = self._from_addr()
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = message_id or email.utils.make_msgid(domain=(self._from_addr().split("@")[-1] or "localhost"))
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Wajeeha-Job"] = job_id or "-"
        msg.set_content(body)
        for path in attachments or []:
            ctype, _ = mimetypes.guess_type(path)
            main, sub = (ctype or "application/octet-stream").split("/", 1)
            with open(path, "rb") as fh:
                msg.add_attachment(fh.read(), maintype=main, subtype=sub, filename=os.path.basename(path))
        send_message(self._smtp_cfg(), self.secrets, self.tokens, msg)

    def _reply_text(self, to: str, subject: str, body: str, in_reply_to: str = "") -> None:
        """Best-effort one-off reply (used for rejections found during ingest)."""
        if not self.settings.get("mail.reply.enabled", True) or not self.settings.get("mail.reply.send_errors", True):
            return
        try:
            self.send_mail(to, "Re: " + (subject or "your request"), f"Hello,\n\n{body}\n\n-- {APP_NAME}", in_reply_to=in_reply_to)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("could not send a reply to %s: %s", to, exc)

    # ----------------------------------------------------------------------------------------------
    # job side
    # ----------------------------------------------------------------------------------------------
    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            did = False
            try:
                did = self.dispatch_once()
            except Exception as exc:  # noqa: BLE001
                self.log.exception("dispatcher error: %s", exc)
            if time.time() - self.last_cleanup > 3600:
                self.last_cleanup = time.time()
                try:
                    self.cleanup_old()
                    self.expire_confirmations()
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("cleanup error: %s", exc)
            if not did:
                self._stop.wait(max(1, int(self.settings.get("general.dispatch_seconds", 5))))

    def dispatch_once(self) -> bool:
        """Handle at most one ready job. Returns True if a job was processed."""
        job = self.queue.claim_next()
        if job is None:
            return False
        phase = job.pop("_phase")
        if phase == "pending":
            self._run_job(job)
        else:
            self._reply_phase(job)
        return True

    def _job_dir(self, job: dict) -> str:
        return self.paths.abs(job.get("dir") or self.paths.rel(self.paths.job_dir(job["id"])))

    def _run_job(self, job: dict) -> None:
        jl = JobLog(self.paths.job_logs, job["id"])
        started = time.time()
        try:
            result = self._process(job, jl)
            if result is None:      # waiting for a confirmation email
                return
        except DeciderUnavailable as exc:
            waits = int(job.get("ai_waits", 0)) + 1
            limit = int(self.settings.get("general.ai_retry_limit", 60))
            delay = int(self.settings.get("general.ai_retry_seconds", 60))
            if waits <= limit:
                if waits == 1 or waits % 10 == 0:
                    jl.warning(f"AI server not reachable ({exc}); the job waits and is tried again every {delay} s")
                self.queue.update(job["id"], status="pending", not_before=time.time() + delay, ai_waits=waits,
                                  attempts=max(0, int(job.get("attempts", 1)) - 1))
                return
            result = self._fail(job, jl, "the AI server could not be reached for too long, so the request could not be handled")
        except Exception as exc:  # noqa: BLE001 - unexpected crash: retry a couple of times, then report
            jl.error(f"unexpected error: {exc!r}")
            get_logger().exception("job %s crashed", job["id"])
            if int(job.get("attempts", 1)) < int(self.settings.get("general.max_attempts", 2)):
                delay = 30 * int(job.get("attempts", 1))
                self.queue.update(job["id"], status="pending", not_before=time.time() + delay)
                jl.info(f"will retry in {delay} s")
                return
            result = {"ok": False, "message": "an internal error occurred while processing your request", "tool": "",
                      "outputs": [], "skipped": [], "errors": [str(exc)], "trace": []}
        result["seconds"] = round(time.time() - started, 1)
        self.queue.update(job["id"], status="reply_pending", result=result, not_before=0)

    def _fail(self, job: dict, jl: JobLog, message: str, trace: list | None = None, tool: str = "") -> dict:
        jl.warning(f"failed: {message}")
        result = {"ok": False, "message": message, "tool": tool, "outputs": [], "skipped": [], "errors": [], "trace": trace or []}
        mode = self.settings.get("ai.slots.error_explain.mode", "off") if self.settings.get("ai.enabled") else "off"
        if mode == "always":
            try:
                slot = self.settings.get("ai.slots.error_explain", {})
                result["explanation"] = self.llm.run_task(slot.get("task", "explain_error"), {
                    "text": job.get("text", ""), "error": message,
                    "files": ", ".join(f["name"] for f in job.get("files", [])) or "none"}, slot.get("overrides"))
            except LLMError as exc:
                jl.warning(f"AI error_explain failed: {exc}")
        return result

    def decide(self, text: str, file_names: list[str]) -> dict:
        """Dry run: which tool would handle this? Nothing is executed."""
        self.registry.reload_if_changed()
        candidates = self.registry.candidates(file_names)
        out = {"candidates": [t.name for t in candidates], "tool": None, "arguments": {}, "trace": [], "error": ""}
        if not candidates:
            out["error"] = "no enabled tool accepts these files" if file_names else "no enabled tool works without files"
            return out
        res = choose_tool(self.decider, text, candidates, file_names, int(self.settings.get("decider.llm_repairs", 2)))
        out["trace"] = res.trace
        if res.tool:
            out.update(tool=res.tool.name, arguments=res.arguments, decided_by="ai",
                       confidence=res.decision.confidence, reasoning=res.decision.reasoning)
        elif res.disabled:
            out["error"] = "the AI component is switched off: open the AI tab and tick Enable AI"
        elif res.unavailable:
            out["error"] = "the AI server could not be reached: " + res.unavailable
        else:
            out["error"] = "no tool could be chosen"
        return out

    def _process(self, job: dict, jl: JobLog) -> dict | None:
        self.registry.reload_if_changed()
        files = job.get("files", [])
        present = [{"abs": self.paths.abs(f["path"]), "name": f["name"]} for f in files
                   if os.path.exists(self.paths.abs(f["path"]))]
        names = [f["name"] for f in present]
        text = (job.get("text") or "").strip()
        jl.info(f"processing: {text!r}; files: {names or 'none'}")
        if not text:
            return self._fail(job, jl, "the request has no instruction text")
        stored = job.get("decision")
        if stored and stored.get("tool") in self.registry.tools:
            tool = self.registry.tools[stored["tool"]]
            args, trace, decided_by = stored.get("arguments", {}), ["(decision confirmed by sender)"], "confirmed"
        else:
            candidates = self.registry.candidates(names)
            if not candidates:
                kinds = ", ".join(sorted({ext_of(n) or "no extension" for n in names})) or "no files"
                return self._fail(job, jl, f"no tool is available for this kind of request ({kinds})")
            res = choose_tool(self.decider, text, candidates, names, int(self.settings.get("decider.llm_repairs", 2)))
            for line in res.trace:
                jl.info("decider> " + line)
            if res.unavailable:
                raise DeciderUnavailable(res.unavailable)
            if res.disabled:
                return self._fail(job, jl, "the assistant is switched off at the moment (its AI component is disabled)", trace=res.trace)
            if res.tool is None:
                hint = "; ".join(sorted(t.description for t in candidates))[:300]
                return self._fail(job, jl, "I could not work out which tool to use for your request. I can currently do: " + hint,
                                  trace=res.trace)
            tool, args, trace, decided_by = res.tool, res.arguments, res.trace, "ai"
        jl.info(f"tool: {tool.name} arguments: {json.dumps(args, ensure_ascii=False)}")
        if tool.needs_confirmation and not job.get("confirmed") and job.get("source") == "email":
            self._ask_confirmation(job, tool, args, jl)
            return None
        out_dir = os.path.join(self._job_dir(job), "out")
        limits = Limits(**{
            "max_files": int(self.settings.get("ingest.archive.max_files", 500)),
            "max_total_bytes": int(self.settings.get("ingest.archive.max_total_mb", 300)) * 1024 * 1024,
            "max_depth": int(self.settings.get("ingest.archive.max_depth", 2))})
        res = run_tool(tool, args, present, out_dir, job["id"], self.paths.tools,
                       int(self.settings.get("general.tool_timeout", 600)), jl, BUILTINS, limits)
        jl.info(f"result: ok={res.ok} message={res.message!r} outputs={[os.path.basename(o) for o in res.outputs]}")
        return {"ok": res.ok, "message": res.message, "tool": tool.name, "arguments": args, "decided_by": decided_by,
                "outputs": [self.paths.rel(o) for o in res.outputs], "skipped": res.skipped, "errors": res.errors,
                "trace": trace}

    # -- confirmation -----------------------------------------------------------------------------
    def _ask_confirmation(self, job: dict, tool, args: dict, jl: JobLog) -> None:
        mid = email.utils.make_msgid(domain=(self._from_addr().split("@")[-1] or "localhost"))
        shown = ", ".join(f"{k}={v}" for k, v in args.items()) or "default settings"
        body = (f"Hello,\n\nBefore I run this I need your OK.\n\nRequest: {job['text']}\nTool: {tool.name} ({shown})\n"
                f"Files: {', '.join(f['name'] for f in job.get('files', [])) or 'none'}\n\n"
                f"Reply YES to go ahead or NO to cancel.\n\n-- {APP_NAME}")
        try:
            self.send_mail(job["sender"], "Re: " + (job.get("subject") or "your request"), body,
                           in_reply_to=job.get("message_id", ""), message_id=mid, job_id=job["id"])
        except Exception as exc:  # noqa: BLE001
            jl.error(f"could not send the confirmation question: {exc}")
            raise
        self.queue.update(job["id"], status="awaiting_confirm", decision={"tool": tool.name, "arguments": args},
                          confirm={"message_id": mid, "asked": time.time()})
        jl.info("waiting for the sender to confirm by email")

    def handle_confirmation(self, refs: list[str], sender: str, body: str) -> bool:
        for job in self.queue.all():
            conf = job.get("confirm") or {}
            if job["status"] != "awaiting_confirm" or conf.get("message_id") not in refs:
                continue
            if sender != job.get("sender"):
                continue
            first = ""
            for line in body.splitlines():
                line = line.strip()
                if line and not line.startswith(">"):
                    first = line.lower().split()[0].strip(".,!:;") if line.split() else ""
                    break
            jl = JobLog(self.paths.job_logs, job["id"])
            if first in YES:
                jl.info("confirmed by the sender")
                self.queue.update(job["id"], status="pending", confirmed=True, not_before=0)
            elif first in NO:
                jl.info("cancelled by the sender")
                result = {"ok": False, "message": "cancelled at your request", "tool": "", "outputs": [], "skipped": [],
                          "errors": [], "trace": [], "silent": True}
                self.queue.update(job["id"], status="reply_pending", result=result, not_before=0)
            else:
                self._reply_text(sender, job.get("subject", ""), "Please answer with YES or NO.", job.get("message_id", ""))
            return True
        return False

    def expire_confirmations(self) -> None:
        limit = float(self.settings.get("general.confirm_timeout_hours", 24)) * 3600
        for job in self.queue.all():
            asked = (job.get("confirm") or {}).get("asked", 0)
            if job["status"] == "awaiting_confirm" and asked and time.time() - asked > limit:
                JobLog(self.paths.job_logs, job["id"]).warning("no confirmation received in time; job dropped")
                self._finish(job, {"ok": False, "message": "no confirmation received", "tool": "", "outputs": []})

    # -- replies ----------------------------------------------------------------------------------
    def build_reply(self, job: dict, result: dict) -> tuple[str, str, list[str]]:
        outputs = [self.paths.abs(p) for p in result.get("outputs", []) if os.path.exists(self.paths.abs(p))]
        rcfg = self.settings.get("mail.reply", {})
        attach: list[str] = list(outputs)
        notes: list[str] = []
        if outputs and result.get("ok"):
            mode = rcfg.get("zip_mode", "auto")
            blocked = any(ext_of(p) in BLOCKED_EXTS for p in outputs)
            total = sum(os.path.getsize(p) for p in outputs)
            limit = int(rcfg.get("max_mb", 20)) * 1024 * 1024
            if mode == "always" or (mode == "auto" and (len(outputs) > 1 or blocked or total > limit)):
                reply_dir = os.path.join(self._job_dir(job), "_reply")
                os.makedirs(reply_dir, exist_ok=True)
                zpath = unique_path(reply_dir, f"results_{job['id']}.zip")
                create_zip(outputs, zpath)
                attach = [zpath]
            if sum(os.path.getsize(p) for p in attach) > limit:
                notes.append(f"The result is too large to attach ({human_size(sum(os.path.getsize(p) for p in attach))}); "
                             f"it is saved on the computer running {APP_NAME}.")
                attach = []
        subject = "Re: " + (job.get("subject") or "your request")
        lines = []
        if result.get("ok"):
            lines.append(f"Your request is done: {result.get('message', '')}".rstrip(": "))
        else:
            lines.append("Sorry, I could not complete your request.")
            lines.append(str(result.get("message", "")))
            if result.get("explanation"):
                lines.append(str(result["explanation"]))
        if result.get("ok") and result.get("errors"):
            lines.append("Some files had problems: " + "; ".join(result["errors"][:5]))
        if result.get("skipped"):
            lines.append("Skipped (not supported by this tool): " + ", ".join(result["skipped"][:10]))
        for n in job.get("notes", [])[:5]:
            lines.append("Note: " + n)
        lines += notes
        if attach:
            lines.append("Attached: " + ", ".join(os.path.basename(p) for p in attach))
        facts = "\n".join(l for l in lines if l.strip())
        body = f"Hello,\n\nRequest: {job.get('text', '')}\n\n{facts}\n\n-- {APP_NAME} (job {job['id']})"
        if self.settings.get("ai.enabled") and self.settings.get("ai.slots.reply_compose.mode") == "always":
            try:
                slot = self.settings.get("ai.slots.reply_compose", {})
                text = self.llm.run_task(slot.get("task", "compose_reply"), {
                    "text": job.get("text", ""), "tool": result.get("tool", ""), "status": "done" if result.get("ok") else "failed",
                    "message": result.get("message", ""), "outputs": ", ".join(os.path.basename(p) for p in attach) or "none",
                    "skipped": ", ".join(result.get("skipped", [])) or "none"}, slot.get("overrides"))
                body = f"{text.strip()}\n\n-- {APP_NAME} (job {job['id']})"
            except LLMError as exc:
                get_logger().warning("AI reply_compose failed, using the standard text: %s", exc)
        return subject, body, attach

    def _reply_phase(self, job: dict) -> None:
        jl = JobLog(self.paths.job_logs, job["id"])
        result = job.get("result") or {"ok": False, "message": "no result recorded"}
        rcfg = self.settings.get("mail.reply", {})
        wants_reply = (job.get("source") == "email" and job.get("reply", True) and rcfg.get("enabled", True)
                       and (result.get("ok") or rcfg.get("send_errors", True)) and not result.get("silent"))
        if wants_reply:
            try:
                subject, body, attach = self.build_reply(job, result)
                self.send_mail(job["sender"], subject, body, attach, in_reply_to=job.get("message_id", ""), job_id=job["id"])
                jl.info(f"reply sent to {job['sender']} with {len(attach)} attachment(s)")
            except Exception as exc:  # noqa: BLE001
                n = int(job.get("reply_attempts", 1))
                jl.error(f"sending the reply failed (attempt {n}): {exc}")
                if n < 5:
                    delay = 60 * (2 ** (n - 1))
                    self.queue.update(job["id"], status="reply_pending", not_before=time.time() + delay)
                    jl.info(f"will try again in {delay} s")
                    return
                jl.error("giving up on the reply; results stay in " + self.paths.rel(os.path.join(self._job_dir(job), "out")))
        self._finish(job, result)

    def _finish(self, job: dict, result: dict) -> None:
        self.queue.remove(job["id"])
        entry = {"id": job["id"], "finished": now_iso(), "source": job.get("source"), "sender": job.get("sender", ""),
                 "text": job.get("text", ""), "tool": result.get("tool", ""), "ok": bool(result.get("ok")),
                 "message": result.get("message", ""), "outputs": result.get("outputs", []), "seconds": result.get("seconds", 0)}
        try:
            with open(self.paths.history, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass
        JobLog(self.paths.job_logs, job["id"]).info("job finished and removed from the queue")
        self.log.info("job %s %s: %s", job["id"], "done" if result.get("ok") else "failed", truncate(str(result.get("message", "")), 120))

    # -- manual jobs / helpers ----------------------------------------------------------------------
    def add_manual_job(self, text: str, file_paths: list[str] | None = None) -> dict:
        job_id = new_job_id()
        job_dir = self.paths.job_dir(job_id)
        in_dir = os.path.join(job_dir, "in")
        os.makedirs(in_dir, exist_ok=True)
        os.makedirs(os.path.join(job_dir, "out"), exist_ok=True)
        files = []
        for src in file_paths or []:
            dst = unique_path(in_dir, safe_name(os.path.basename(src)))
            shutil.copy2(src, dst)
            files.append({"path": self.paths.rel(dst), "name": os.path.basename(dst), "origin": "", "size": os.path.getsize(dst)})
        job = self.queue.add({"id": job_id, "source": "manual", "text": text.strip(), "files": files,
                              "dir": self.paths.rel(job_dir), "reply": False})
        JobLog(self.paths.job_logs, job_id).info(f"manual job queued: {text!r} with {len(files)} file(s)")
        return job

    def read_history(self, limit: int = 200) -> list[dict]:
        out = []
        try:
            with open(self.paths.history, "r", encoding="utf-8") as fh:
                for line in fh.readlines()[-limit:]:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
        return list(reversed(out))

    def cleanup_old(self) -> None:
        days = float(self.settings.get("general.retention_days", 7))
        active = {j["id"] for j in self.queue.all()}
        cutoff = time.time() - days * 86400
        removed = 0
        if os.path.isdir(self.paths.files):
            for name in os.listdir(self.paths.files):
                p = os.path.join(self.paths.files, name)
                if name in active or not os.path.isdir(p):
                    continue
                try:
                    if os.path.getmtime(p) < cutoff:
                        shutil.rmtree(p, ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
        log_cutoff = time.time() - max(days * 4, 30) * 86400
        if os.path.isdir(self.paths.job_logs):
            for name in os.listdir(self.paths.job_logs):
                p = os.path.join(self.paths.job_logs, name)
                try:
                    if os.path.getmtime(p) < log_cutoff:
                        os.remove(p)
                except OSError:
                    pass
        if removed:
            self.log.info("cleanup: removed %d old job folder(s)", removed)

    def status(self) -> dict:
        return {
            "running": self.running, "queue": self.queue.counts(), "last_poll": self.last_poll,
            "last_poll_error": self.last_poll_error, "mail_enabled": bool(self.settings.get("mail.enabled")),
            "tools": len(self.registry.tools), "tool_errors": len(self.registry.errors),
            "ai_enabled": bool(self.settings.get("ai.enabled")), "ai_url": self.settings.get("ai.base_url", ""),
            "ai_model": self.settings.get("ai.model", ""),
        }

    # -- connection tests / sign-in (used by the GUI) --------------------------------------------------
    def test_imap(self) -> str:
        conn = connect_imap(self.settings.data["mail"]["imap"], self.secrets, self.tokens)
        try:
            typ, data = conn.select(self.settings.get("mail.mailbox", "INBOX"), readonly=True)
            return f"IMAP login OK - mailbox has {data[0].decode() if data and data[0] else '?'} message(s)"
        finally:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass

    def test_smtp(self) -> str:
        conn = connect_smtp(self._smtp_cfg(), self.secrets, self.tokens)
        try:
            conn.noop()
        finally:
            try:
                conn.quit()
            except Exception:  # noqa: BLE001
                pass
        return "SMTP login OK"

    def oauth_sign_in(self, on_code, stop: threading.Event | None = None) -> str:
        cfg = self.settings.data["mail"]["oauth"]
        start = device_code_start(cfg)
        on_code(start.get("message") or f"Open {start.get('verification_uri')} and enter the code {start.get('user_code')}", start)
        token = device_code_poll(cfg, start, stop)
        self.tokens.store(token)
        return "signed in"
