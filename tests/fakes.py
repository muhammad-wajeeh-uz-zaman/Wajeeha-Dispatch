"""Test doubles: a tiny IMAP server, an SMTP capture server, an OpenAI-style server, an OAuth server."""
from __future__ import annotations

import base64
import json
import re
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# ------------------------------------------------------------------------------------------- IMAP
class FakeImap:
    def __init__(self, user="bot@example.com", password="secret", token=None):
        self.user, self.password, self.token = user, password, token
        self.messages: dict[int, dict] = {}
        self.next_uid = 1
        self.validity = 777
        self.log: list[str] = []
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                w = lambda s: (self.wfile.write(s if isinstance(s, bytes) else s.encode()), self.wfile.flush())
                w("* OK IMAP4rev1 fake ready\r\n")
                authed = False
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return
                    text = line.decode().rstrip("\r\n")
                    outer.log.append(text)
                    tag, _, rest = text.partition(" ")
                    cmd = rest.split(" ", 1)[0].upper()
                    args = rest[len(cmd):].strip()
                    if cmd == "CAPABILITY":
                        w("* CAPABILITY IMAP4rev1 AUTH=XOAUTH2\r\n"); w(f"{tag} OK done\r\n")
                    elif cmd == "LOGIN":
                        parts = [a or b for a, b in re.findall(r'"((?:[^"\\]|\\.)*)"|(\S+)', args)]
                        if len(parts) == 2 and parts[0] == outer.user and parts[1] == outer.password:
                            authed = True; w(f"{tag} OK logged in\r\n")
                        else:
                            w(f"{tag} NO [AUTHENTICATIONFAILED] bad credentials\r\n")
                    elif cmd == "AUTHENTICATE":
                        w("+ \r\n")
                        resp = base64.b64decode(self.rfile.readline().strip()).decode()
                        good = outer.token and f"user={outer.user}\x01auth=Bearer {outer.token}\x01\x01" == resp
                        if good:
                            authed = True; w(f"{tag} OK authenticated\r\n")
                        else:
                            w(f"{tag} NO authentication failed\r\n")
                    elif not authed:
                        w(f"{tag} BAD login first\r\n")
                    elif cmd in ("SELECT", "EXAMINE"):
                        w(f"* {len(outer.messages)} EXISTS\r\n"); w(f"* OK [UIDVALIDITY {outer.validity}] ok\r\n")
                        w(f"{tag} OK [READ-WRITE] SELECT completed\r\n")
                    elif cmd == "UID":
                        sub, _, subargs = args.partition(" ")
                        sub = sub.upper()
                        if sub == "SEARCH":
                            crit = subargs.upper()
                            uids = [u for u, m in sorted(outer.messages.items()) if (crit != "UNSEEN" or "\\Seen" not in m["flags"])]
                            w("* SEARCH " + " ".join(map(str, uids)) + "\r\n"); w(f"{tag} OK SEARCH completed\r\n")
                        elif sub == "FETCH":
                            uid_s, _, what = subargs.partition(" ")
                            m = outer.messages.get(int(uid_s))
                            if m is None:
                                w(f"{tag} OK FETCH completed\r\n"); continue
                            if "RFC822.SIZE" in what:
                                w(f"* 1 FETCH (UID {uid_s} RFC822.SIZE {len(m['raw'])})\r\n")
                            else:
                                w(f"* 1 FETCH (UID {uid_s} BODY[] {{{len(m['raw'])}}}\r\n"); w(m["raw"]); w(")\r\n")
                            w(f"{tag} OK FETCH completed\r\n")
                        elif sub == "STORE":
                            uid_s = subargs.split(" ")[0]
                            if "\\Seen" in subargs and int(uid_s) in outer.messages:
                                outer.messages[int(uid_s)]["flags"].add("\\Seen")
                            w(f"* 1 FETCH (UID {uid_s} FLAGS (\\Seen))\r\n"); w(f"{tag} OK STORE completed\r\n")
                        else:
                            w(f"{tag} BAD unsupported\r\n")
                    elif cmd in ("CLOSE", "NOOP"):
                        w(f"{tag} OK done\r\n")
                    elif cmd == "LOGOUT":
                        w("* BYE bye\r\n"); w(f"{tag} OK logout\r\n"); return
                    else:
                        w(f"{tag} BAD unknown\r\n")

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def add(self, raw: bytes, seen: bool = False) -> int:
        uid = self.next_uid
        self.next_uid += 1
        self.messages[uid] = {"raw": raw, "flags": {"\\Seen"} if seen else set()}
        return uid

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ------------------------------------------------------------------------------------------- SMTP
class SmtpCapture:
    def __init__(self, user="bot@example.com", password="secret"):
        from aiosmtpd.controller import Controller
        from aiosmtpd.smtp import AuthResult, LoginPassword

        self.messages: list = []
        outer = self

        class Handler:
            async def handle_DATA(self, server, session, envelope):
                outer.messages.append(envelope.content)
                return "250 OK"

        def authenticator(server, session, envelope, mechanism, auth_data):
            if isinstance(auth_data, LoginPassword) and auth_data.login.decode() == user and auth_data.password.decode() == password:
                return AuthResult(success=True)
            return AuthResult(success=False, handled=False)

        import socket
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.controller = Controller(Handler(), hostname="127.0.0.1", port=self.port, authenticator=authenticator,
                                     auth_required=True, auth_require_tls=False)
        self.controller.start()

    def stop(self):
        self.controller.stop()


# ------------------------------------------------------------------------------------------- OpenAI-style
class FakeLLM:
    """responder(messages, body) -> str. Set reject_top_k to emulate a server that dislikes unknown parameters."""

    def __init__(self, responder=None, reject_top_k=False, stream=True, delay_models=None):
        self.responder = responder or (lambda messages, body: '{"instruction": "ok"}')
        self.reject_top_k = reject_top_k
        self.stream = stream
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/models"):
                    self._json(200, {"data": [{"id": "qwen-test"}, {"id": "other"}]})
                else:
                    self._json(404, {})

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append(body)
                if outer.reject_top_k and "top_k" in body:
                    return self._json(400, {"error": "unknown field top_k"})
                text = outer.responder(body["messages"], body)
                if body.get("stream") and outer.stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    pieces = [text[i:i + 7] for i in range(0, len(text), 7)]
                    for p in pieces:
                        payload = ("data: " + json.dumps({"choices": [{"delta": {"content": p}}]}) + "\n\n").encode()
                        self.wfile.write(f"{len(payload):x}\r\n".encode() + payload + b"\r\n")
                    done = b"data: [DONE]\n\n"
                    self.wfile.write(f"{len(done):x}\r\n".encode() + done + b"\r\n0\r\n\r\n")
                else:
                    self._json(200, {"choices": [{"message": {"content": text}}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ------------------------------------------------------------------------------------------- OAuth
class FakeOAuth:
    def __init__(self):
        self.polls = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                form = dict(x.split("=", 1) for x in self.rfile.read(n).decode().split("&"))
                if self.path.endswith("/devicecode"):
                    self._json({"device_code": "DEV", "user_code": "ABCD-1234", "verification_uri": "https://example.com/device",
                                "expires_in": 60, "interval": 0, "message": "Go to https://example.com/device and enter ABCD-1234"})
                elif form.get("grant_type", "").endswith("device_code"):
                    outer.polls += 1
                    if outer.polls < 3:
                        self._json({"error": "authorization_pending"})
                    else:
                        self._json({"access_token": "ACCESS1", "refresh_token": "REFRESH1", "expires_in": 3600})
                elif form.get("grant_type") == "refresh_token":
                    self._json({"access_token": "ACCESS2", "refresh_token": "REFRESH2", "expires_in": 3600})
                else:
                    self._json({"error": "bad_request"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
