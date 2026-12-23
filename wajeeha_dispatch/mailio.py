"""IMAP polling, SMTP sending, provider presets and OAuth2 (device-code flow, XOAUTH2).

Receiving needs IMAP (SMTP can only send), so the mailbox needs both. Passwords/tokens come from Secrets.
"""
from __future__ import annotations

import imaplib
import json
import re
import smtplib
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from typing import Callable

from .settings import OUTLOOK_SCOPE

IMAP_TIMEOUT = 60
SMTP_TIMEOUT = 60

PRESETS: dict[str, dict] = {
    "custom": {"label": "Custom / other", "note": "Enter your provider's IMAP and SMTP settings."},
    "gmail": {
        "label": "Gmail (app password)",
        "imap": ("imap.gmail.com", 993, "ssl"), "smtp": ("smtp.gmail.com", 465, "ssl"), "auth": "password",
        "note": "Turn on 2-Step Verification, then create an App Password and use it as the password.",
    },
    "outlook": {
        "label": "Outlook.com / Hotmail / Live (OAuth2)",
        "imap": ("outlook.office365.com", 993, "ssl"), "smtp": ("smtp-mail.outlook.com", 587, "starttls"), "auth": "oauth2",
        "oauth": {"tenant": "consumers", "scope": OUTLOOK_SCOPE},
        "note": "Microsoft no longer accepts passwords (or app passwords) for IMAP/SMTP on personal accounts. "
                "Register a free app in Microsoft Entra, paste its Client ID, then use 'Sign in'. See README.",
    },
    "microsoft365": {
        "label": "Microsoft 365 work/school (OAuth2)",
        "imap": ("outlook.office365.com", 993, "ssl"), "smtp": ("smtp.office365.com", 587, "starttls"), "auth": "oauth2",
        "oauth": {"tenant": "organizations",
                  "scope": "https://outlook.office365.com/IMAP.AccessAsUser.All https://outlook.office365.com/SMTP.Send offline_access"},
        "note": "Needs an app registration your admin allows. Replace the tenant with your tenant ID if sign-in fails.",
    },
    "yahoo": {
        "label": "Yahoo Mail (app password)",
        "imap": ("imap.mail.yahoo.com", 993, "ssl"), "smtp": ("smtp.mail.yahoo.com", 465, "ssl"), "auth": "password",
        "note": "Create an app password in Yahoo Account Security and use it as the password.",
    },
    "aol": {
        "label": "AOL Mail (app password)",
        "imap": ("imap.aol.com", 993, "ssl"), "smtp": ("smtp.aol.com", 465, "ssl"), "auth": "password",
        "note": "Create an app password in AOL Account Security and use it as the password.",
    },
    "icloud": {
        "label": "iCloud Mail (app-specific password)",
        "imap": ("imap.mail.me.com", 993, "ssl"), "smtp": ("smtp.mail.me.com", 587, "starttls"), "auth": "password",
        "note": "Use an app-specific password. Settings from memory - verify against Apple's documentation.",
    },
}


class MailError(Exception):
    pass


# ----------------------------------------------------------------------------------------------------
# OAuth2 (Microsoft identity platform device-code flow; public client, no client secret)
# ----------------------------------------------------------------------------------------------------
def _post_form(url: str, fields: dict, timeout: int = 30) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            raise MailError(f"HTTP {exc.code} from {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise MailError(f"cannot reach {url}: {exc}") from exc


def _oauth_urls(cfg: dict) -> tuple[str, str]:
    base = cfg.get("authority", "https://login.microsoftonline.com").rstrip("/")
    tenant = cfg.get("tenant") or "consumers"
    return f"{base}/{tenant}/oauth2/v2.0/devicecode", f"{base}/{tenant}/oauth2/v2.0/token"


def device_code_start(oauth_cfg: dict) -> dict:
    if not oauth_cfg.get("client_id"):
        raise MailError("Client ID is empty - register an app first (see README)")
    dc_url, _ = _oauth_urls(oauth_cfg)
    res = _post_form(dc_url, {"client_id": oauth_cfg["client_id"], "scope": oauth_cfg.get("scope") or OUTLOOK_SCOPE})
    if "device_code" not in res:
        raise MailError(res.get("error_description") or res.get("error") or "device code request failed")
    return res


def device_code_poll(oauth_cfg: dict, start: dict, stop: threading.Event | None = None) -> dict:
    _, token_url = _oauth_urls(oauth_cfg)
    interval = int(start.get("interval", 5))
    deadline = time.time() + int(start.get("expires_in", 900))
    while time.time() < deadline:
        if stop is not None and stop.wait(interval):
            raise MailError("sign-in cancelled")
        elif stop is None:
            time.sleep(interval)
        res = _post_form(token_url, {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": oauth_cfg["client_id"], "device_code": start["device_code"],
        })
        if "access_token" in res:
            return res
        err = res.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise MailError(res.get("error_description") or err or "sign-in failed")
    raise MailError("sign-in timed out")


class TokenManager:
    """Keeps an access token fresh using the stored refresh token."""

    def __init__(self, get_oauth_cfg: Callable[[], dict], secrets):
        self._get_cfg = get_oauth_cfg
        self.secrets = secrets
        self._lock = threading.Lock()
        self._access = ""
        self._expires = 0.0

    def store(self, token_response: dict) -> None:
        if token_response.get("refresh_token"):
            self.secrets.set("oauth_refresh_token", token_response["refresh_token"])
        self._access = token_response.get("access_token", "")
        self._expires = time.time() + int(token_response.get("expires_in", 3600)) - 120

    def signed_in(self) -> bool:
        return self.secrets.has("oauth_refresh_token")

    def access_token(self) -> str:
        with self._lock:
            if self._access and time.time() < self._expires:
                return self._access
            cfg = self._get_cfg()
            refresh = self.secrets.get("oauth_refresh_token")
            if not refresh:
                raise MailError("not signed in - use 'Sign in' on the Email tab")
            _, token_url = _oauth_urls(cfg)
            res = _post_form(token_url, {
                "grant_type": "refresh_token", "client_id": cfg.get("client_id", ""),
                "refresh_token": refresh, "scope": cfg.get("scope") or OUTLOOK_SCOPE,
            })
            if "access_token" not in res:
                raise MailError(res.get("error_description") or res.get("error") or "token refresh failed")
            self.store(res)
            return self._access


def xoauth2_string(user: str, token: str) -> str:
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


# ----------------------------------------------------------------------------------------------------
# IMAP
# ----------------------------------------------------------------------------------------------------
def _ssl_ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def connect_imap(imap_cfg: dict, secrets, tokens: TokenManager | None) -> imaplib.IMAP4:
    host, port, sec = imap_cfg.get("host", ""), int(imap_cfg.get("port", 993)), imap_cfg.get("security", "ssl")
    if not host:
        raise MailError("IMAP host is empty")
    try:
        if sec == "ssl":
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=_ssl_ctx(), timeout=IMAP_TIMEOUT)
        else:
            conn = imaplib.IMAP4(host, port, timeout=IMAP_TIMEOUT)
            if sec == "starttls":
                conn.starttls(ssl_context=_ssl_ctx())
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailError(f"cannot connect to IMAP {host}:{port}: {exc}") from exc
    user = imap_cfg.get("username", "")
    try:
        if imap_cfg.get("auth") == "oauth2":
            if tokens is None:
                raise MailError("OAuth2 selected but no token manager")
            auth = xoauth2_string(user, tokens.access_token()).encode()
            conn.authenticate("XOAUTH2", lambda _challenge: auth)
        else:
            conn.login(user, secrets.get("imap_password"))
    except imaplib.IMAP4.error as exc:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
        raise MailError(f"IMAP login failed: {exc}") from exc
    return conn


def _uid_list(data) -> list[int]:
    if not data or not data[0]:
        return []
    return sorted(int(x) for x in data[0].split())


class ImapPoller:
    """One poll = connect, find new messages, hand each raw message to a callback, mark handled ones as seen."""

    def __init__(self, mail_cfg: dict, secrets, tokens, state, log, max_mail_bytes: int):
        self.cfg = mail_cfg
        self.secrets = secrets
        self.tokens = tokens
        self.state = state
        self.log = log
        self.max_bytes = max_mail_bytes
        self._fails: dict[tuple, int] = {}

    def poll(self, handler: Callable[[bytes], str]) -> int:
        """handler(raw) -> 'ok' (mark seen) or 'retry'. Returns number of messages handed to the handler."""
        mailbox = self.cfg.get("mailbox") or "INBOX"
        conn = connect_imap(self.cfg["imap"], self.secrets, self.tokens)
        handled = 0
        try:
            typ, _ = conn.select(mailbox)
            if typ != "OK":
                raise MailError(f"cannot open mailbox {mailbox!r}")
            validity = ""
            try:
                validity = (conn.response("UIDVALIDITY")[1] or [b""])[0].decode()
            except Exception:  # noqa: BLE001
                pass
            only_unseen = bool(self.cfg.get("only_unseen", True))
            if only_unseen:
                typ, data = conn.uid("SEARCH", None, "UNSEEN")
                uids = _uid_list(data) if typ == "OK" else []
            else:
                saved = self.state.get_imap(mailbox)
                typ, data = conn.uid("SEARCH", None, "ALL")
                all_uids = _uid_list(data) if typ == "OK" else []
                if saved.get("uidvalidity") != validity or "last_uid" not in saved:
                    baseline = max(all_uids) if all_uids else 0
                    self.state.set_imap(mailbox, uidvalidity=validity, last_uid=baseline)
                    self.log(f"IMAP: tracking new mail from now on (baseline UID {baseline})")
                    return 0
                uids = [u for u in all_uids if u > int(saved["last_uid"])]
            for uid in uids:
                key = (mailbox, validity, uid)
                try:
                    size = self._size(conn, uid)
                    if size and size > self.max_bytes:
                        self.log(f"IMAP: message UID {uid} is {size // (1024 * 1024)} MB (over the limit) - skipped")
                        outcome = "ok"
                    else:
                        raw = self._fetch(conn, uid)
                        outcome = handler(raw) if raw else "ok"
                        handled += 1
                except MailError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._fails[key] = self._fails.get(key, 0) + 1
                    self.log(f"IMAP: error handling UID {uid} (attempt {self._fails[key]}): {exc}")
                    outcome = "ok" if self._fails[key] >= 3 else "retry"
                if outcome == "ok":
                    conn.uid("STORE", str(uid), "+FLAGS", "(\\Seen)")
                    if not only_unseen:
                        self.state.set_imap(mailbox, uidvalidity=validity, last_uid=uid)
                elif not only_unseen:
                    break  # keep order: retry this one next time
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
        return handled

    @staticmethod
    def _size(conn, uid: int) -> int:
        typ, data = conn.uid("FETCH", str(uid), "(RFC822.SIZE)")
        if typ != "OK" or not data:
            return 0
        blob = b" ".join(x if isinstance(x, bytes) else x[0] for x in data if x)
        m = re.search(rb"RFC822\.SIZE (\d+)", blob)
        return int(m.group(1)) if m else 0

    @staticmethod
    def _fetch(conn, uid: int) -> bytes:
        typ, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK" or not data:
            raise MailError(f"fetch of UID {uid} failed")
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2:
                return bytes(item[1])
        return b""


# ----------------------------------------------------------------------------------------------------
# SMTP
# ----------------------------------------------------------------------------------------------------
def connect_smtp(smtp_cfg: dict, secrets, tokens: TokenManager | None) -> smtplib.SMTP:
    host, port, sec = smtp_cfg.get("host", ""), int(smtp_cfg.get("port", 465)), smtp_cfg.get("security", "ssl")
    if not host:
        raise MailError("SMTP host is empty")
    try:
        if sec == "ssl":
            conn = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT, context=_ssl_ctx())
            conn.ehlo()
        else:
            conn = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
            conn.ehlo()
            if sec == "starttls":
                conn.starttls(context=_ssl_ctx())
                conn.ehlo()
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"cannot connect to SMTP {host}:{port}: {exc}") from exc
    user = smtp_cfg.get("username", "")
    try:
        if smtp_cfg.get("auth") == "oauth2":
            if tokens is None:
                raise MailError("OAuth2 selected but no token manager")
            auth = xoauth2_string(user, tokens.access_token())
            conn.auth("XOAUTH2", lambda challenge=None: auth)
        elif user:
            conn.login(user, secrets.get("smtp_password"))
    except smtplib.SMTPException as exc:
        try:
            conn.quit()
        except Exception:  # noqa: BLE001
            pass
        raise MailError(f"SMTP login failed: {exc}") from exc
    return conn


def send_message(smtp_cfg: dict, secrets, tokens, msg: EmailMessage) -> None:
    conn = connect_smtp(smtp_cfg, secrets, tokens)
    try:
        conn.send_message(msg)
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"sending failed: {exc}") from exc
    finally:
        try:
            conn.quit()
        except Exception:  # noqa: BLE001
            pass
