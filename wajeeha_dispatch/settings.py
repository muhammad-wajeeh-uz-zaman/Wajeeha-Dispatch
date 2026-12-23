"""Settings (data/settings.json) and secret storage (OS keyring when available)."""
from __future__ import annotations

import copy
import json
import os
import threading

from .util import atomic_write_text, deep_merge, read_json

OUTLOOK_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send offline_access"

DEFAULTS: dict = {
    "general": {
        "dispatch_seconds": 5,       # how often the job iterator looks at jobs.txt
        "retention_days": 7,         # keep files/<job_id>/ this long after a job finished
        "max_attempts": 2,           # retries for unexpected crashes while processing a job
        "tool_timeout": 600,         # default seconds a tool may run
        "confirm_timeout_hours": 24,
        "ai_retry_seconds": 60,      # AI server unreachable: wait this long before trying the job again
        "ai_retry_limit": 60,        # ... and give up after this many waits (60 x 60 s = 1 hour)
        "log_level": "INFO",
    },
    "mail": {
        "enabled": False,
        "provider": "custom",
        "poll_seconds": 60,
        "mailbox": "INBOX",
        "only_unseen": True,          # False = track by IMAP UID (works even if you read the mail on your phone first)
        "max_mail_mb": 60,
        "imap": {"host": "", "port": 993, "security": "ssl", "username": "", "auth": "password"},
        "smtp": {"host": "", "port": 465, "security": "ssl", "username": "", "from_addr": "", "auth": "password"},
        "oauth": {
            "authority": "https://login.microsoftonline.com",
            "tenant": "consumers",
            "client_id": "",
            "scope": OUTLOOK_SCOPE,
        },
        "allowed_senders": [],        # exact addresses, "@domain.com" or "*@domain.com"
        "token": "",                  # optional shared secret that must appear in subject/body
        "auth_check": "lenient",      # off | lenient | strict (looks at the provider's Authentication-Results header)
        "reply": {
            "enabled": True,
            "send_errors": True,
            "zip_mode": "auto",       # auto | always | never
            "max_mb": 20,
        },
    },
    "ingest": {
        "auto_extract": True,
        "ignore_signature_images": True,
        "max_text_chars": 500,
        "max_attachment_mb": 50,
        "max_total_mb": 200,
        "archive": {"max_files": 500, "max_total_mb": 300, "max_depth": 2},
    },
    "decider": {
        "llm_repairs": 2,             # how often a rejected answer is sent back to the AI to fix
    },
    "ai": {
        "enabled": True,              # the AI chooses the tool for every job, so it is on by default
        "base_url": "http://localhost:1234/v1",
        "api_key": "lm-studio",
        "model": "",
        "connect_timeout": 5,
        "timeout": 7200,
        "stream": True,
        "temperature": 0.2,
        "top_p": 0.9,
        "top_k": 40,
        "max_tokens": 1024,
        "json_mode": "off",           # off | json_object | json_schema
        "extra": {},                  # any extra request fields, e.g. {"min_p": 0.05, "repeat_penalty": 1.1}
        "slots": {
            "email_clean": {"mode": "off", "task": "clean_email", "overrides": {}},      # off | fallback | always
            "job_structure": {"mode": "off", "task": "structure_job", "overrides": {}},  # off | fallback | always
            "reply_compose": {"mode": "off", "task": "compose_reply", "overrides": {}},  # off | always
            "error_explain": {"mode": "off", "task": "explain_error", "overrides": {}},  # off | always
        },
    },
}


class Settings:
    def __init__(self, path: str):
        self.path = path
        self.data: dict = copy.deepcopy(DEFAULTS)
        self._lock = threading.RLock()
        self.load()

    def load(self) -> None:
        with self._lock:
            loaded = read_json(self.path, {}) or {}
            self.data = deep_merge(copy.deepcopy(DEFAULTS), loaded if isinstance(loaded, dict) else {})

    def save(self) -> None:
        with self._lock:
            atomic_write_text(self.path, json.dumps(self.data, indent=2, ensure_ascii=False))

    def get(self, dotted: str, default=None):
        cur = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value) -> None:
        with self._lock:
            parts = dotted.split(".")
            cur = self.data
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = value


class Secrets:
    """Passwords and refresh tokens. OS keyring if it works, otherwise data/secrets.json (chmod 600).

    Environment variables win: WD_IMAP_PASSWORD, WD_SMTP_PASSWORD, WD_OAUTH_REFRESH_TOKEN.
    Set WD_NO_KEYRING=1 to force the file store.
    """

    SERVICE = "WajeehaDispatch"

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._keyring = None
        if not os.environ.get("WD_NO_KEYRING"):
            try:
                import keyring  # type: ignore

                backend = keyring.get_keyring()
                if "fail" not in type(backend).__module__.lower() and "null" not in type(backend).__name__.lower():
                    self._keyring = keyring
            except Exception:  # noqa: BLE001 - keyring is optional
                self._keyring = None

    @property
    def backend(self) -> str:
        return "OS keyring" if self._keyring else "file (data/secrets.json)"

    def _env(self, name: str):
        return os.environ.get("WD_" + name.upper())

    def get(self, name: str) -> str:
        env = self._env(name)
        if env:
            return env
        if self._keyring:
            try:
                value = self._keyring.get_password(self.SERVICE, name)
                if value:
                    return value
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            return (read_json(self.path, {}) or {}).get(name, "")

    def set(self, name: str, value: str) -> None:
        if self._keyring:
            try:
                if value:
                    self._keyring.set_password(self.SERVICE, name, value)
                else:
                    try:
                        self._keyring.delete_password(self.SERVICE, name)
                    except Exception:  # noqa: BLE001
                        pass
                return
            except Exception:  # noqa: BLE001 - fall through to the file store
                pass
        with self._lock:
            data = read_json(self.path, {}) or {}
            if value:
                data[name] = value
            else:
                data.pop(name, None)
            atomic_write_text(self.path, json.dumps(data, indent=2))
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def has(self, name: str) -> bool:
        return bool(self.get(name))
