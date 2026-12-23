"""The AI component: any OpenAI-compatible chat endpoint (LM Studio, llama.cpp server, Ollama /v1, ...).

It chooses the tool for every job and, optionally, cleans emails / writes replies (the "slots").
All requests are serialised (one at a time) so a slow local model is never hit twice at once.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import urllib.parse
from typing import Callable

from .util import read_json


class LLMError(Exception):
    pass


class LLMUnavailable(LLMError):
    """The AI server cannot be reached, dropped the connection or timed out (worth retrying later)."""


# ---------------------------------------------------------------------------------------------------
# Built-in task prompts. They are written to prompts/<task>.json on first run so you can edit them.
# Placeholders like {subject} are replaced verbatim (braces in the rest of the text are safe).
# ---------------------------------------------------------------------------------------------------
DEFAULT_TASKS: dict[str, dict] = {
    "clean_email": {
        "description": "Turn a messy email into one short instruction for the assistant.",
        "system": (
            "You clean up emails that contain a request for a file-processing assistant.\n"
            "Reply with ONLY a JSON object: {\"instruction\": \"<what the sender wants done, 1-2 short sentences>\"}.\n"
            "Remove greetings, signatures, disclaimers, quoted replies, forwarded headers and pleasantries.\n"
            "Keep file formats, sizes and options the sender mentions. Do not invent anything. "
            "Keep the sender's language. If there is no request, use an empty string."
        ),
        "user": "Subject: {subject}\n\nBody:\n{body}\n\nAttachments: {files}",
        "temperature": 0.1,
        "max_tokens": 300,
    },
    "structure_job": {
        "description": "Split an email into one or more jobs, each with its own instruction and files.",
        "system": (
            "You turn an email into jobs for a file-processing assistant.\n"
            "Reply with ONLY a JSON object: {\"jobs\": [{\"instruction\": \"...\", \"files\": [\"name.ext\", ...]}]}.\n"
            "Create one job per independent request (e.g. 'convert the logo to an icon and extract text from the pdf' = 2 jobs).\n"
            "'files' lists the attachment names (exactly as given) the job applies to; use all attachments if the sender "
            "does not say otherwise. Ignore greetings, signatures, disclaimers and quoted replies. Never invent requests. "
            "If there is no request, return {\"jobs\": []}."
        ),
        "user": "Subject: {subject}\n\nBody:\n{body}\n\nAttachments: {files}",
        "temperature": 0.1,
        "max_tokens": 600,
    },
    "decide_tool": {
        "description": "Choose a tool and its arguments (this is the main decision step: the AI picks the tool for every job).",
        "system": (
            "You choose which tool should handle a request and fill in its arguments.\n"
            "Available tools (JSON):\n{tools}\n\n"
            "Rules:\n"
            "- Pick exactly one tool, or null if none of the tools fits the request.\n"
            "- 'arguments' must only use parameter names from that tool's schema, with the right types.\n"
            "- Never put file paths in arguments; files are supplied separately.\n"
            "- Think briefly, then answer with ONLY a JSON object:\n"
            "{\"reasoning\": \"<one sentence>\", \"tool\": \"<name or null>\", \"arguments\": {}, \"confidence\": <0.0-1.0>}"
        ),
        "user": "Request: {text}\nAttached files: {files}",
        "temperature": 0.1,
        "max_tokens": 700,
    },
    "compose_reply": {
        "description": "Write the body of the result email (plain text).",
        "system": (
            "You write short, friendly, plain-text emails that report the result of a file-processing job. "
            "3-6 short lines, no markdown, no greeting beyond 'Hello,', no sign-off (it is added automatically). "
            "State only the facts you are given."
        ),
        "user": "Request: {text}\nTool: {tool}\nStatus: {status}\nMessage: {message}\nOutput files: {outputs}\nSkipped: {skipped}",
        "temperature": 0.4,
        "max_tokens": 250,
    },
    "explain_error": {
        "description": "Explain a failure in plain words.",
        "system": (
            "Explain in one to three plain sentences why a file-processing job failed and what the sender can try next. "
            "No jargon, no markdown. Only use the facts given."
        ),
        "user": "Request: {text}\nError: {error}\nAttached files: {files}",
        "temperature": 0.3,
        "max_tokens": 200,
    },
}


def ensure_prompt_files(prompts_dir: str) -> None:
    os.makedirs(prompts_dir, exist_ok=True)
    for name, task in DEFAULT_TASKS.items():
        path = os.path.join(prompts_dir, f"{name}.json")
        if not os.path.exists(path):
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(task, fh, indent=2, ensure_ascii=False)
            except OSError:
                pass


def render(template: str, variables: dict) -> str:
    out = template
    for key, value in variables.items():
        out = out.replace("{" + key + "}", str(value))
    return out


def strip_reasoning(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    if "</think>" in text:  # template opened <think> for the model; only the closing tag appears
        text = text.split("</think>")[-1]
    if "<think>" in text:  # cut off mid-thought
        text = text.split("<think>")[0]
    return text.strip()


def parse_json_loose(text: str):
    """Pull the first JSON object out of a model reply (handles ```json fences and chatter around it)."""
    text = strip_reasoning(text)
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        text = fence.group(1)
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for m in re.finditer(r"[{\[]", text):
        try:
            obj, _ = decoder.raw_decode(text[m.start():])
            return obj
        except json.JSONDecodeError:
            continue
    raise LLMError("the model did not return valid JSON")


class LLMClient:
    def __init__(self, get_ai_cfg: Callable[[], dict], prompts_dir: str, log: Callable[[str], None] = lambda m: None):
        self._cfg = get_ai_cfg
        self.prompts_dir = prompts_dir
        self.log = log
        self._lock = threading.Lock()
        self._model_cache = ""

    # -- config helpers ------------------------------------------------------------------------------
    @property
    def cfg(self) -> dict:
        return self._cfg()

    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    def _target(self) -> tuple[str, str, int, str, bool]:
        base = (self.cfg.get("base_url") or "").strip() or "http://localhost:1234/v1"
        if "://" not in base:
            base = "http://" + base
        u = urllib.parse.urlparse(base)
        https = u.scheme == "https"
        path = u.path.rstrip("/")
        if not path:
            path = "/v1"
        return (u.hostname or "localhost", u.scheme, u.port or (443 if https else 80), path, https)

    def _connect(self, timeout_read: float) -> tuple[http.client.HTTPConnection, str]:
        host, _scheme, port, path, https = self._target()
        ctor = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = ctor(host, port, timeout=float(self.cfg.get("connect_timeout", 5)))
        try:
            conn.connect()
        except OSError as exc:
            raise LLMUnavailable(f"cannot reach the AI server at {host}:{port} ({exc}). Is LM Studio's server running?") from exc
        if conn.sock is not None:
            conn.sock.settimeout(timeout_read)
        return conn, path

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        key = self.cfg.get("api_key") or ""
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    # -- API calls -----------------------------------------------------------------------------------
    def list_models(self) -> list[str]:
        conn, path = self._connect(30)
        try:
            conn.request("GET", path + "/models", headers=self._headers())
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            if resp.status != 200:
                raise LLMError(f"HTTP {resp.status}: {body[:300]}")
            data = json.loads(body)
            return [m.get("id", "") for m in data.get("data", []) if m.get("id")]
        except OSError as exc:
            raise LLMUnavailable(f"model list failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"model list failed: {exc}") from exc
        finally:
            conn.close()

    def _model(self) -> str:
        name = (self.cfg.get("model") or "").strip()
        if name:
            return name
        if self._model_cache:
            return self._model_cache
        try:
            models = self.list_models()
            if models:
                self._model_cache = models[0]
                return self._model_cache
        except LLMError:
            pass
        return ""

    def chat(self, messages: list[dict], overrides: dict | None = None,
             on_progress: Callable[[int], None] | None = None) -> str:
        cfg = dict(self.cfg)
        cfg.update({k: v for k, v in (overrides or {}).items() if v is not None})
        body: dict = {"messages": messages, "stream": bool(cfg.get("stream", True))}
        model = (overrides or {}).get("model") or self._model()
        if model:
            body["model"] = model
        for key in ("temperature", "top_p", "top_k", "max_tokens"):
            if cfg.get(key) not in (None, ""):
                body[key] = cfg[key]
        mode = cfg.get("json_mode", "off")
        if mode == "json_object":
            body["response_format"] = {"type": "json_object"}
        elif mode == "json_schema":
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "answer", "strict": False, "schema": {"type": "object"}}}
        extra = cfg.get("extra") or {}
        if isinstance(extra, dict):
            body.update(extra)
        timeout = float(cfg.get("timeout", 7200))
        with self._lock:  # one request at a time
            try:
                return self._do_chat(body, timeout, on_progress)
            except LLMError as exc:
                if "HTTP 400" in str(exc) and any(k in body for k in ("response_format", "top_k")) :
                    self.log("AI: server rejected optional parameters - retrying without them")
                    slim = {k: v for k, v in body.items() if k not in ("response_format", "top_k")}
                    return self._do_chat(slim, timeout, on_progress)
                raise

    def _do_chat(self, body: dict, timeout: float, on_progress) -> str:
        conn, path = self._connect(timeout)
        try:
            try:
                conn.request("POST", path + "/chat/completions", body=json.dumps(body).encode("utf-8"),
                             headers=self._headers())
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                raise LLMUnavailable(f"AI request failed: {exc}") from exc
            if resp.status != 200:
                detail = resp.read(4000).decode("utf-8", "replace")
                raise LLMError(f"HTTP {resp.status}: {detail[:500]}")
            ctype = (resp.getheader("Content-Type") or "").lower()
            parts: list[str] = []
            try:
                if "text/event-stream" in ctype:
                    count = 0
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        line = line.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            chunk = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("error"):
                            raise LLMError(f"AI error: {chunk['error']}")
                        for choice in chunk.get("choices", []):
                            piece = (choice.get("delta") or {}).get("content") or choice.get("text") or ""
                            if piece:
                                parts.append(piece)
                                count += len(piece)
                                if on_progress:
                                    on_progress(count)
                else:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                    if data.get("error"):
                        raise LLMError(f"AI error: {data['error']}")
                    choice = (data.get("choices") or [{}])[0]
                    parts.append((choice.get("message") or {}).get("content") or choice.get("text") or "")
            except (OSError, http.client.HTTPException) as exc:
                raise LLMUnavailable(f"AI response failed: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise LLMError(f"AI response failed: {exc}") from exc
        finally:
            conn.close()
        text = strip_reasoning("".join(parts))
        if not text:
            raise LLMError("the model returned no text (only reasoning? try a larger max_tokens)")
        return text

    # -- tasks ---------------------------------------------------------------------------------------
    def load_task(self, name: str) -> dict:
        task = read_json(os.path.join(self.prompts_dir, f"{name}.json"), None)
        if not isinstance(task, dict):
            task = DEFAULT_TASKS.get(name)
        if not task:
            raise LLMError(f"unknown AI task '{name}'")
        return task

    def build_messages(self, task_name: str, variables: dict) -> tuple[list[dict], dict]:
        task = self.load_task(task_name)
        messages = []
        if task.get("system"):
            messages.append({"role": "system", "content": render(task["system"], variables)})
        messages.append({"role": "user", "content": render(task.get("user", "{text}"), variables)})
        overrides = {k: task[k] for k in ("temperature", "top_p", "top_k", "max_tokens", "timeout", "model", "json_mode") if k in task}
        return messages, overrides

    def run_task(self, task_name: str, variables: dict, slot_overrides: dict | None = None,
                 expect_json: bool = False, extra_messages: list[dict] | None = None):
        messages, overrides = self.build_messages(task_name, variables)
        overrides.update(slot_overrides or {})
        if extra_messages:
            messages = messages + extra_messages
        reply = self.chat(messages, overrides)
        return (parse_json_loose(reply), reply) if expect_json else reply
