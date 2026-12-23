"""Rule-based cleaning of email text: strip greetings, signatures, quoted replies, disclaimers, HTML."""
from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser

_CLOSINGS = re.compile(
    r"^(best regards|kind regards|warm regards|many thanks|thanks and regards|thanks & regards|with regards|"
    r"yours sincerely|yours faithfully|best wishes|regards|thanks|thank you|sincerely|cheers|respectfully|best|"
    r"jazakallah|jazak allah)\s*[,.!:\-]*\s*$",
    re.I,
)
_SENT_FROM = re.compile(
    r"^(sent from my .{2,40}|sent from (mail|outlook|yahoo mail|aol mail|proton ?mail).*|get outlook for .*|"
    r"sent with .*|sent using .*)$",
    re.I,
)
_DISCLAIMER = re.compile(r"(this (e-?mail|message)|the information|this communication).{0,120}(confidential|intended (only )?for|privileged)", re.I)
_FORWARD = re.compile(r"^\s*(-{3,}\s*forwarded message\s*-{3,}|begin forwarded message:?|-{3,}\s*original message\s*-{3,})", re.I)
_OUTLOOK_SEP = re.compile(r"^\s*_{10,}\s*$")
_GREETING = re.compile(
    r"^\s*(hi|hello|hey|dear|salam|assalam[\w\-]*|good (morning|afternoon|evening))\b\s*(?:[\w.'-]+\s*){0,2}[,!:]\s*$", re.I
)
_ON_WROTE = re.compile(r"^\s*on\b.{3,200}$", re.I)
_PLACEHOLDERS = re.compile(r"\[(cid|image):[^\]]*\]", re.I)
_GENERIC_SUBJECTS = {"", "(no subject)", "no subject", "job", "request", "task", "hi", "hello"}


class _HTMLText(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed HTML: fall back to tag stripping
        return _html.unescape(re.sub(r"<[^>]+>", " ", markup))
    text = "".join(parser.parts).replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def strip_subject(subject: str) -> str:
    subject = (subject or "").strip()
    while True:
        new = re.sub(r"^\s*((re|fwd?|aw|wg|sv)\s*:\s*)+", "", subject, flags=re.I)
        if new == subject:
            break
        subject = new
    return re.sub(r"\s+", " ", subject).strip()


def clean_body(body: str) -> tuple[str, dict]:
    """Return (cleaned text, flags). Flags: forwarded, had_quoted."""
    flags = {"forwarded": False, "had_quoted": False}
    text = _PLACEHOLDERS.sub("", (body or "").replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith(">"):
            flags["had_quoted"] = True
            i += 1
            continue
        if _FORWARD.match(line):
            flags["forwarded"] = True
            break
        if _OUTLOOK_SEP.match(line):
            nxt = " ".join(lines[i + 1:i + 6]).lower()
            if "from:" in nxt or "sent:" in nxt:
                flags["had_quoted"] = True
                break
        if _ON_WROTE.match(line) and "wrote:" in " ".join(lines[i:i + 3]).lower():
            flags["had_quoted"] = True
            break
        if stripped.lower().startswith("from:") and any(
            lines[j].strip().lower().startswith(("sent:", "date:", "to:", "subject:")) for j in range(i + 1, min(i + 5, len(lines)))
        ):
            flags["had_quoted"] = True
            break
        if re.fullmatch(r"--\s?", line) or stripped == "--":
            break
        if _SENT_FROM.match(stripped) or _CLOSINGS.match(stripped):
            break
        if _DISCLAIMER.search(stripped):
            break
        out.append(stripped)
        i += 1
    while out and not out[0]:
        out.pop(0)
    if out and _GREETING.match(out[0]) and len([l for l in out if l]) > 1:
        out.pop(0)
    joined = ""
    for line in out:
        if not line:
            continue
        if not joined:
            joined = line
        elif joined[-1] in ".!?:;,":
            joined += " " + line
        else:
            joined += ". " + line
    return re.sub(r"\s+", " ", joined).strip(), flags


def build_instruction(subject: str, body: str, max_chars: int = 500) -> tuple[str, dict]:
    """Combine subject + body into one short instruction. info['needs_llm'] says the rules are not confident."""
    subj = strip_subject(subject)
    if subj.lower() in _GENERIC_SUBJECTS:
        subj = ""
    cleaned, flags = clean_body(body)
    if subj and cleaned:
        text = cleaned if subj.lower() in cleaned.lower() else f"{subj}. {cleaned}"
    else:
        text = subj or cleaned
    text = text.strip()
    reasons = []
    truncated = False
    if len(text) > max_chars:
        cut = text[:max_chars]
        space = cut.rfind(" ")
        text = (cut[:space] if space > max_chars // 2 else cut).rstrip(" ,;:") + "…"
        truncated = True
        reasons.append("long")
    if not text:
        reasons.append("empty")
    if flags["forwarded"]:
        reasons.append("forwarded")
    if cleaned.count(". ") > 8:
        reasons.append("many_sentences")
    return text, {"needs_llm": bool(reasons), "reasons": reasons, "truncated": truncated, **flags}
