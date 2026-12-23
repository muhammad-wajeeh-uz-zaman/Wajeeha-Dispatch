"""Email -> job(s): parse, authenticate, clean the text, save attachments, unpack archives, write the job line."""
from __future__ import annotations

import email
import email.policy
import email.utils
import mimetypes
import os
import re
import shutil
from dataclasses import dataclass, field

from . import textclean
from .archives import ArchiveError, Limits, archive_kind, extract_archive
from .llm import LLMClient, LLMError
from .logsetup import JobLog, get_logger
from .util import new_job_id, safe_name, truncate, unique_path

_SIGNATURE_IMG = re.compile(r"^(image\d{3}|outlook-[\w\-]+|~wrd\d+|logo_?\d*|signature[\w\-]*)\.(png|jpe?g|gif)$", re.I)


@dataclass
class Attachment:
    name: str
    data: bytes
    ctype: str
    inline_cid: bool = False


@dataclass
class ParsedEmail:
    subject: str
    sender: str
    sender_name: str
    message_id: str
    references: list
    body: str
    attachments: list
    auth: str
    date: str = ""
    auto: bool = False


@dataclass
class IngestResult:
    status: str                      # job | rejected | duplicate | confirmation | empty
    reason: str = ""
    jobs: list = field(default_factory=list)


def sender_allowed(addr: str, rules: list[str]) -> bool:
    addr = (addr or "").lower().strip()
    if not addr or "@" not in addr:
        return False
    domain = addr.rsplit("@", 1)[1]
    for rule in rules:
        r = str(rule).strip().lower()
        if not r:
            continue
        if r == addr:
            return True
        if r.startswith("*@") and domain == r[2:]:
            return True
        if r.startswith("@") and domain == r[1:]:
            return True
        if "@" not in r and domain == r:
            return True
    return False


def auth_verdict(msg) -> str:
    """Read only the topmost Authentication-Results header (added by our own mail server; others can be forged)."""
    values = msg.get_all("Authentication-Results") or []
    if not values:
        return "none"
    text = str(values[0]).lower()
    if re.search(r"\bdmarc=fail\b", text):
        return "fail"
    if re.search(r"\b(dkim|spf|dmarc)=pass\b", text):
        return "pass"
    if re.search(r"\b(dkim|spf)=fail\b", text):
        return "fail"
    return "none"


def parse_email(raw: bytes) -> ParsedEmail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(str(msg.get("From", "")))
    body = ""
    for pref in ("plain", "html"):
        part = msg.get_body(preferencelist=(pref,))
        if part is None:
            continue
        try:
            content = part.get_content()
        except Exception:  # noqa: BLE001 - unknown charset etc.
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", "replace")
        if pref == "html":
            content = textclean.html_to_text(content)
        if content.strip():
            body = content
            break
    attachments: list[Attachment] = []
    counter = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = part.get_content_disposition()
        fname = part.get_filename()
        cid = part.get("Content-ID")
        if ctype in ("text/plain", "text/html") and disp != "attachment" and not fname:
            continue
        if ctype in ("message/delivery-status", "text/calendar") and not fname:
            continue
        if disp == "inline" and cid and ctype.startswith("image/"):
            continue  # embedded picture (signature logo etc.)
        if ctype == "message/rfc822":
            inner = part.get_payload()
            data = inner[0].as_bytes() if inner else b""
            fname = fname or "forwarded.eml"
        else:
            data = part.get_payload(decode=True) or b""
        if not data:
            continue
        counter += 1
        if not fname:
            fname = f"attachment_{counter}" + (mimetypes.guess_extension(ctype) or "")
        attachments.append(Attachment(name=str(fname), data=data, ctype=ctype, inline_cid=bool(cid)))
    refs = []
    for hdr in ("In-Reply-To", "References"):
        refs += re.findall(r"<[^>]+>", str(msg.get(hdr, "")))
    return ParsedEmail(
        subject=str(msg.get("Subject", "") or ""), sender=addr.lower(), sender_name=name,
        message_id=str(msg.get("Message-ID", "") or "").strip(), references=refs, body=body,
        attachments=attachments, auth=auth_verdict(msg), date=str(msg.get("Date", "") or ""),
        auto=bool(msg.get("X-Wajeeha-Job")) or str(msg.get("Auto-Submitted", "no")).strip().lower() not in ("", "no"),
    )


class Ingestor:
    def __init__(self, paths, settings, queue, state, llm: LLMClient, send_reply, confirm_handler=None):
        self.paths = paths
        self.settings = settings
        self.queue = queue
        self.state = state
        self.llm = llm
        self.send_reply = send_reply            # (to, subject, body, message_id) -> None, best effort
        self.confirm_handler = confirm_handler  # (refs, sender, body) -> bool
        self.log = get_logger()

    # ------------------------------------------------------------------------------------------------
    def _slot(self, name: str) -> tuple[str, dict]:
        slot = self.settings.get(f"ai.slots.{name}", {}) or {}
        mode = slot.get("mode", "off") if self.settings.get("ai.enabled") else "off"
        return mode, slot

    def _limits(self) -> Limits:
        a = self.settings.get("ingest.archive", {})
        return Limits(max_files=int(a.get("max_files", 500)), max_total_bytes=int(a.get("max_total_mb", 300)) * 1024 * 1024,
                      max_depth=int(a.get("max_depth", 2)))

    def ingest(self, raw: bytes) -> IngestResult:
        mail = self.settings.get("mail", {})
        parsed = parse_email(raw)
        who = parsed.sender or "?"
        if parsed.message_id and self.state.seen(parsed.message_id):
            return IngestResult("duplicate", "already processed")
        if parsed.auto:  # our own replies / auto-responders must never become jobs (mail loops)
            self.state.mark_seen(parsed.message_id)
            return IngestResult("rejected", "automatic message")
        # 1. who is allowed?
        if not sender_allowed(parsed.sender, mail.get("allowed_senders", [])):
            self.log.info("mail from %s ignored (not in the allowed senders list)", who)
            self.state.mark_seen(parsed.message_id)
            return IngestResult("rejected", "sender not allowed")
        check = mail.get("auth_check", "lenient")
        if check == "strict" and parsed.auth != "pass" or check == "lenient" and parsed.auth == "fail":
            self.log.warning("mail from %s ignored: failed sender authentication (SPF/DKIM/DMARC = %s)", who, parsed.auth)
            self.state.mark_seen(parsed.message_id)
            return IngestResult("rejected", "authentication failed")
        # 2. shared token
        subject, body = parsed.subject, parsed.body
        token = (mail.get("token") or "").strip()
        if token:
            if token not in subject and token not in body:
                self.log.warning("mail from %s ignored: missing the shared token", who)
                self.state.mark_seen(parsed.message_id)
                return IngestResult("rejected", "missing token")
            subject, body = subject.replace(token, " "), body.replace(token, " ")
        # 3. is it an answer to a confirmation question?
        if self.confirm_handler and parsed.references and self.confirm_handler(parsed.references, parsed.sender, body):
            self.state.mark_seen(parsed.message_id)
            return IngestResult("confirmation", "confirmation processed")

        # 4. attachments -> files/<id>/in
        job_id = new_job_id()
        job_dir = self.paths.job_dir(job_id)
        in_dir = os.path.join(job_dir, "in")
        os.makedirs(in_dir, exist_ok=True)
        os.makedirs(os.path.join(job_dir, "out"), exist_ok=True)
        jl = JobLog(self.paths.job_logs, job_id)
        jl.info(f"email from {who}, subject {truncate(parsed.subject, 120)!r}, {len(parsed.attachments)} attachment(s)")
        notes: list[str] = []
        files = self._save_attachments(parsed, in_dir, jl, notes)
        if self.settings.get("ingest.auto_extract", True):
            files = self._unpack(files, in_dir, jl, notes)

        # 5. instruction text: rules first, optional AI for the hard cases
        max_chars = int(self.settings.get("ingest.max_text_chars", 500))
        text, info = textclean.build_instruction(subject, body, max_chars)
        jl.info(f"cleaned text: {text!r} (rules: {info['reasons'] or 'confident'})")
        names = [f["name"] for f in files]
        llm_body = "\n".join(l for l in body.splitlines() if not l.strip().startswith(">"))[:4000]
        variables = {"subject": textclean.strip_subject(subject), "body": llm_body, "files": ", ".join(names) or "none"}
        specs = [{"text": text, "files": names}]
        mode, slot = self._slot("email_clean")
        if mode == "always" or (mode == "fallback" and info["needs_llm"]):
            try:
                data, _ = self.llm.run_task(slot.get("task", "clean_email"), variables, slot.get("overrides"), expect_json=True)
                cleaned = str(data.get("instruction", "")).strip() if isinstance(data, dict) else ""
                if cleaned:
                    text = truncate(cleaned, max_chars)
                    specs = [{"text": text, "files": names}]
                    jl.info(f"AI cleaned text: {text!r}")
            except LLMError as exc:
                jl.warning(f"AI email_clean failed, keeping the rule-cleaned text: {exc}")
        mode, slot = self._slot("job_structure")
        if mode == "always" or (mode == "fallback" and info["needs_llm"]):
            try:
                data, _ = self.llm.run_task(slot.get("task", "structure_job"), variables, slot.get("overrides"), expect_json=True)
                jobs = data.get("jobs") if isinstance(data, dict) else None
                parsed_specs = []
                for item in jobs or []:
                    instr = str(item.get("instruction", "")).strip() if isinstance(item, dict) else ""
                    if not instr:
                        continue
                    chosen = [n for n in (item.get("files") or []) if n in names] or names
                    parsed_specs.append({"text": truncate(instr, max_chars), "files": chosen})
                if parsed_specs:
                    specs = parsed_specs[:5]
                    jl.info(f"AI structured the email into {len(specs)} job(s)")
            except LLMError as exc:
                jl.warning(f"AI job_structure failed, using a single job: {exc}")

        # 6. debugging record of what arrived
        try:
            with open(os.path.join(job_dir, "email.txt"), "w", encoding="utf-8") as fh:
                fh.write(f"From: {parsed.sender_name} <{parsed.sender}>\nSubject: {parsed.subject}\nDate: {parsed.date}\n"
                         f"Message-ID: {parsed.message_id}\nAuth: {parsed.auth}\n\n--- cleaned ---\n{text}\n\n"
                         f"--- notes ---\n" + "\n".join(notes) + f"\n\n--- body ---\n{body[:20000]}\n")
        except OSError:
            pass

        if not any(s["text"].strip() for s in specs):
            self.state.mark_seen(parsed.message_id)
            reason = "I could not find an instruction in your email." + (
                " Your attachments were received, but please tell me what to do with them." if files else "")
            jl.warning("no instruction found; replying to the sender")
            self.send_reply(parsed.sender, textclean.strip_subject(parsed.subject), reason, parsed.message_id)
            self._cleanup(job_dir)
            return IngestResult("empty", "no instruction")

        created = []
        for i, spec in enumerate(specs):
            sub_id = job_id if i == 0 else new_job_id()
            sub_dir = self.paths.job_dir(sub_id)
            sub_files = []
            if i == 0:
                subset = [f for f in files if f["name"] in spec["files"]]
                # files of job 0 that belong only to other jobs stay in the shared dir but are not listed
            else:
                os.makedirs(os.path.join(sub_dir, "in"), exist_ok=True)
                os.makedirs(os.path.join(sub_dir, "out"), exist_ok=True)
                subset = []
                for f in files:
                    if f["name"] in spec["files"]:
                        dst = unique_path(os.path.join(sub_dir, "in"), f["name"])
                        shutil.copy2(self.paths.abs(f["path"]), dst)
                        subset.append(dict(f, path=self.paths.rel(dst)))
            sub_files = subset
            job = {
                "id": sub_id, "source": "email", "status": "pending", "text": spec["text"],
                "subject": textclean.strip_subject(parsed.subject), "sender": parsed.sender, "message_id": parsed.message_id,
                "files": sub_files, "notes": notes, "dir": self.paths.rel(sub_dir), "reply": bool(mail.get("reply", {}).get("enabled", True)),
            }
            created.append(self.queue.add(job))
            JobLog(self.paths.job_logs, sub_id).info(f"queued: {spec['text']!r} with {len(sub_files)} file(s)")
        self.state.mark_seen(parsed.message_id)
        return IngestResult("job", jobs=created)

    # ------------------------------------------------------------------------------------------------
    def _save_attachments(self, parsed: ParsedEmail, in_dir: str, jl: JobLog, notes: list[str]) -> list[dict]:
        cfg = self.settings.get("ingest", {})
        max_one = int(cfg.get("max_attachment_mb", 50)) * 1024 * 1024
        max_all = int(cfg.get("max_total_mb", 200)) * 1024 * 1024
        total = 0
        files = []
        for att in parsed.attachments:
            name = safe_name(att.name, default="attachment")
            if cfg.get("ignore_signature_images", True) and att.inline_cid and _SIGNATURE_IMG.match(name) and len(att.data) < 60_000:
                jl.info(f"ignored signature image {name}")
                continue
            if len(att.data) > max_one:
                notes.append(f"{name} was skipped: larger than {max_one // (1024 * 1024)} MB")
                jl.warning(notes[-1])
                continue
            if total + len(att.data) > max_all:
                notes.append(f"{name} was skipped: total attachment size limit reached")
                jl.warning(notes[-1])
                continue
            target = unique_path(in_dir, name)
            with open(target, "wb") as fh:
                fh.write(att.data)
            total += len(att.data)
            files.append({"path": self.paths.rel(target), "name": os.path.basename(target), "origin": "", "size": len(att.data)})
            jl.info(f"saved attachment {os.path.basename(target)} ({len(att.data)} bytes)")
        return files

    def _unpack(self, files: list[dict], in_dir: str, jl: JobLog, notes: list[str]) -> list[dict]:
        out: list[dict] = []
        original_dir = os.path.join(in_dir, "_original")
        for f in files:
            abs_path = self.paths.abs(f["path"])
            if not archive_kind(f["name"]):
                out.append(f)
                continue
            problems: list[str] = []
            try:
                extracted = extract_archive(abs_path, in_dir, self._limits(), problems)
            except ArchiveError as exc:
                notes.append(f"{f['name']} could not be unpacked: {exc}")
                jl.warning(notes[-1])
                out.append(f)  # keep the archive itself so a tool (or you) can still deal with it
                continue
            for p in problems:
                jl.warning(f"{f['name']}: {p}")
            os.makedirs(original_dir, exist_ok=True)
            try:
                shutil.move(abs_path, unique_path(original_dir, f["name"]))
            except OSError:
                pass
            jl.info(f"unpacked {f['name']} -> {len(extracted)} file(s)")
            for p in extracted:
                out.append({"path": self.paths.rel(p), "name": os.path.basename(p), "origin": f["name"],
                            "size": os.path.getsize(p)})
        return out

    @staticmethod
    def _cleanup(job_dir: str) -> None:
        shutil.rmtree(job_dir, ignore_errors=True)
