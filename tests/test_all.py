"""Run:  python -m unittest discover -s tests -v     (needs: pip install aiosmtpd Pillow)"""
from __future__ import annotations

import email
import email.policy
import io
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ["WD_NO_KEYRING"] = "1"

import fakes  # noqa: E402
from PIL import Image  # noqa: E402

from wajeeha_dispatch import archives, textclean  # noqa: E402
from wajeeha_dispatch.builtin_tools import BUILTINS, builtin_names  # noqa: E402
from wajeeha_dispatch.deciders import LLMDecider, choose_tool  # noqa: E402
from wajeeha_dispatch.engine import Engine  # noqa: E402
from wajeeha_dispatch.ingest import auth_verdict, parse_email, sender_allowed  # noqa: E402
from wajeeha_dispatch.jobqueue import JobQueue  # noqa: E402
from wajeeha_dispatch.llm import LLMClient, LLMError, parse_json_loose  # noqa: E402
from wajeeha_dispatch.mailio import TokenManager, device_code_poll, device_code_start  # noqa: E402
from wajeeha_dispatch.tools import ToolRegistry, check_extra_args, run_tool, validate_arguments, Tool  # noqa: E402


def png_bytes(size=(60, 40), color=(200, 30, 30, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def zip_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def make_email(subject, body, attachments=(), sender="alice@example.com", html=None, headers=None, cid_images=()) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"Alice <{sender}>"
    msg["To"] = "bot@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{abs(hash((subject, body, time.time())))}@example.com>"
    for k, v in (headers or {}).items():
        msg[k] = v
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, data in attachments:
        main, sub = ("application", "zip") if name.endswith(".zip") else (("image", "png") if name.endswith(".png") else ("application", "octet-stream"))
        msg.add_attachment(data, maintype=main, subtype=sub, filename=name)
    for name, data in cid_images:
        msg.add_attachment(data, maintype="image", subtype="png", filename=name, cid="<sig1@x>", disposition="inline")
    return msg.as_bytes()


def keyword_responder(messages, body):
    """Stands in for the AI decider: picks a tool by simple keywords, like a well-behaved model would."""
    system = messages[0]["content"]
    if "choose which tool" not in system:
        return json.dumps({"instruction": "ok"})
    request = ""
    for m in messages:
        if m["role"] == "user" and m["content"].startswith("Request:"):
            request = m["content"].split("\n")[0][len("Request:"):].strip().lower()
    repaired = any(m["role"] == "user" and m["content"].startswith("That answer was rejected") for m in messages)

    def answer(tool, **args):
        return json.dumps({"reasoning": "keyword match", "tool": tool, "arguments": args, "confidence": 0.9})
    if "icon" in request or " ico" in request:
        return answer("image_to_icon")
    if "jpg" in request:
        return answer("image_convert", format="jpg")
    if "png" in request:
        return answer("image_convert", format="png")
    if "zip" in request:
        return answer("create_zip", name="bundle")
    if "text" in request or "extract" in request:
        return answer("text_extract")
    if "danger" in request:
        return answer("dangerous_tool")
    if "weird" in request:
        return answer("image_convert", format="png" if repaired else "doc")
    if "garbage" in request and not repaired:
        return "I think you want an icon, definitely."
    if "garbage" in request:
        return answer("image_to_icon")
    return json.dumps({"reasoning": "nothing fits", "tool": None, "arguments": {}, "confidence": 0.1})


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wd_test_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


# --------------------------------------------------------------------------------------------- text cleaning
class TextCleanTests(unittest.TestCase):
    def test_strips_greeting_signature_quote(self):
        body = "Hi Ali,\n\nplease convert the attached logo to an icon.\n\nRegards,\nWajeeha\n\n> old text\n"
        text, info = textclean.build_instruction("Re: Convert image to icon", body)
        self.assertEqual(text, "Convert image to icon. please convert the attached logo to an icon.")
        self.assertFalse(info["needs_llm"])

    def test_cuts_at_reply_header_and_sent_from(self):
        body = "extract the text\n\nOn Tue, Dec 9, 2026 at 10:00 AM John <j@x.com>\nwrote:\n> hello"
        self.assertEqual(textclean.clean_body(body)[0], "extract the text")
        self.assertEqual(textclean.clean_body("make a zip\nSent from my iPhone\nblah")[0], "make a zip")

    def test_forwarded_and_empty_flag_llm(self):
        _t, info = textclean.build_instruction("Fwd: x", "---------- Forwarded message ---------\nFrom: a")
        self.assertTrue(info["needs_llm"])
        self.assertIn("forwarded", info["reasons"])
        _t, info = textclean.build_instruction("", "")
        self.assertIn("empty", info["reasons"])

    def test_long_text_truncated(self):
        text, info = textclean.build_instruction("", "word " * 300, max_chars=100)
        self.assertLessEqual(len(text), 101)
        self.assertTrue(info["truncated"])

    def test_html_to_text(self):
        self.assertEqual(textclean.html_to_text("<style>x{}</style><p>Convert <b>this</b></p><div>to png</div>"), "Convert this\n\nto png")


# --------------------------------------------------------------------------------------------- archives
class ArchiveTests(TempDirTest):
    def test_zip_slip_nested_and_flatten(self):
        z = os.path.join(self.tmp, "a.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("../../evil.txt", "x")
            zf.writestr("dir/logo.png", b"png")
            zf.writestr("inner.zip", zip_bytes({"deep.txt": "d"}))
        notes = []
        files = archives.extract_archive(z, os.path.join(self.tmp, "in"), archives.Limits(), notes)
        self.assertEqual(sorted(os.path.basename(f) for f in files), ["deep.txt", "evil.txt", "logo.png"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.txt")))
        self.assertTrue(notes)

    def test_bomb_and_filecount_limits(self):
        z = os.path.join(self.tmp, "b.zip")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.bin", b"\0" * (4 * 1024 * 1024))
        out = os.path.join(self.tmp, "o")
        with self.assertRaises(archives.ArchiveError):
            archives.extract_archive(z, out, archives.Limits(max_total_bytes=1024 * 1024))
        self.assertEqual(os.listdir(out), [])
        z2 = os.path.join(self.tmp, "c.zip")
        with zipfile.ZipFile(z2, "w") as zf:
            for i in range(10):
                zf.writestr(f"f{i}.txt", "x")
        with self.assertRaises(archives.ArchiveError):
            archives.extract_archive(z2, os.path.join(self.tmp, "o2"), archives.Limits(max_files=5))

    def test_depth_limit_keeps_deep_archive(self):
        z = os.path.join(self.tmp, "d.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("l1.zip", zip_bytes({"l2.zip": zip_bytes({"x.txt": "x"})}))
        files = archives.extract_archive(z, os.path.join(self.tmp, "o"), archives.Limits(max_depth=2))
        self.assertEqual([os.path.basename(f) for f in files], ["l2.zip"])  # not unpacked further

    def test_gz_and_tar(self):
        import gzip, tarfile
        g = os.path.join(self.tmp, "note.txt.gz")
        with gzip.open(g, "wb") as fh:
            fh.write(b"hello")
        self.assertEqual([os.path.basename(f) for f in archives.extract_archive(g, os.path.join(self.tmp, "g"))], ["note.txt"])
        t = os.path.join(self.tmp, "x.tar.gz")
        src = os.path.join(self.tmp, "s.txt")
        open(src, "w").write("data")
        with tarfile.open(t, "w:gz") as tf:
            tf.add(src, arcname="folder/s.txt")
        self.assertEqual([os.path.basename(f) for f in archives.extract_archive(t, os.path.join(self.tmp, "t"))], ["s.txt"])


# --------------------------------------------------------------------------------------------- queue
def _claimer(path, out_q):
    q = JobQueue(path)
    while True:
        job = q.claim_next()
        if job is None:
            break
        out_q.put(job["id"])
        q.remove(job["id"])


class QueueTests(TempDirTest):
    def test_basic_and_plain_text_lines(self):
        path = os.path.join(self.tmp, "jobs.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# comment\nconvert the thing to png\n\n" + json.dumps({"id": "J2", "text": "second"}) + "\nnot {json\n")
        q = JobQueue(path)
        jobs = q.all()
        self.assertEqual([j["text"] for j in jobs], ["convert the thing to png", "second", "not {json"])
        self.assertTrue(all(j["status"] == "pending" for j in jobs))
        first = q.claim_next()
        self.assertEqual(first["status"], "running")
        self.assertEqual(q.get(first["id"])["status"], "running")
        self.assertEqual(q.recover(), 1)
        self.assertEqual(q.get(first["id"])["status"], "pending")
        self.assertTrue(q.remove(first["id"]))
        self.assertEqual(len(q.all()), 2)

    def test_not_before_and_reply_phase(self):
        q = JobQueue(os.path.join(self.tmp, "jobs.txt"))
        j = q.add({"text": "x", "not_before": time.time() + 3600})
        self.assertIsNone(q.claim_next())
        q.update(j["id"], status="reply_pending", not_before=0)
        c = q.claim_next()
        self.assertEqual((c["_phase"], c["status"]), ("reply_pending", "replying"))

    def test_concurrent_processes_claim_each_job_once(self):
        path = os.path.join(self.tmp, "jobs.txt")
        q = JobQueue(path)
        for i in range(30):
            q.add({"text": f"job {i}"})
        out = multiprocessing.Queue()
        procs = [multiprocessing.Process(target=_claimer, args=(path, out)) for _ in range(4)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        got = []
        while not out.empty():
            got.append(out.get())
        self.assertEqual(len(got), 30)
        self.assertEqual(len(set(got)), 30)
        self.assertEqual(q.all(), [])


# --------------------------------------------------------------------------------------------- tools
class ToolTests(TempDirTest):
    def registry(self):
        r = ToolRegistry(os.path.join(ROOT, "configs"), os.path.join(self.tmp, "tools"), builtin_names)
        r.load_all()
        return r

    def test_registry_and_candidates(self):
        r = self.registry()
        self.assertEqual(r.errors, [])
        self.assertEqual({t.name for t in r.candidates(["a.png"])}, {"image_convert", "image_to_icon", "create_zip"})
        self.assertEqual(r.candidates([]), [])
        self.assertIn("text_extract", {t.name for t in r.candidates(["a.pdf"])})
        self.assertIn("extract_archive", {t.name for t in r.candidates(["a.zip"])})

    def test_bad_configs_reported_not_fatal(self):
        cfg = os.path.join(self.tmp, "configs")
        os.makedirs(cfg)
        json.dump({"name": "bad name", "description": "x"}, open(os.path.join(cfg, "a.json"), "w"))
        json.dump({"name": "legacy", "description": "x", "command": "rm -rf {x}", "parameters": {"type": "object", "properties": {}}}, open(os.path.join(cfg, "b.json"), "w"))
        json.dump({"name": "ok_tool", "description": "fine", "type": "builtin", "builtin": "create_zip", "accepts": ["*"]}, open(os.path.join(cfg, "c.json"), "w"))
        open(os.path.join(cfg, "d.json"), "w").write("{broken")
        r = ToolRegistry(cfg, self.tmp, builtin_names)
        r.load_all()
        self.assertEqual(list(r.tools), ["ok_tool"])
        self.assertEqual(len(r.errors), 3)
        self.assertTrue(any("legacy" in msg or "shell" in msg for _f, msg in r.errors))

    def test_hot_reload(self):
        cfg = os.path.join(self.tmp, "configs")
        os.makedirs(cfg)
        r = ToolRegistry(cfg, self.tmp, builtin_names)
        self.assertTrue(r.reload_if_changed())
        self.assertFalse(r.reload_if_changed())
        json.dump({"name": "t1", "description": "d", "type": "builtin", "builtin": "create_zip"}, open(os.path.join(cfg, "t.json"), "w"))
        self.assertTrue(r.reload_if_changed())
        self.assertIn("t1", r.tools)

    def test_validation(self):
        t = self.registry().tools["image_convert"]
        self.assertEqual(validate_arguments(t, {"format": "JPG"})[0]["format"], "jpg")
        self.assertEqual(validate_arguments(t, {"format": "png", "quality": "80", "bogus": 1})[0], {"format": "png", "quality": 80})
        self.assertTrue(validate_arguments(t, {"format": "doc"})[1])
        self.assertTrue(validate_arguments(t, {"format": "png", "quality": 500})[1])
        self.assertEqual(validate_arguments(t, {})[0]["format"], "png")  # default

    def test_extra_args_allowlist(self):
        t = Tool(name="x", description="d", parameters={"type": "object", "properties": {}}, allowed_flags=["--sharpen", "--level"])
        self.assertEqual(check_extra_args(t, "--sharpen --level=3"), ["--sharpen", "--level=3"])
        for bad in ("--delete", "--level=../../etc", "--sharpen /etc/passwd", "~/x"):
            with self.assertRaises(ValueError):
                check_extra_args(t, bad)

    def test_external_tool_runs_without_shell(self):
        tools = os.path.join(self.tmp, "tools")
        os.makedirs(tools)
        script = os.path.join(tools, "echo_tool.py")
        open(script, "w").write(
            "import sys, json, os\nout = sys.argv[sys.argv.index('--out')+1]\nmsg = sys.argv[sys.argv.index('--msg')+1]\n"
            "src = sys.argv[sys.argv.index('--in')+1]\n"
            "open(os.path.join(out, os.path.basename(src)+'.txt'),'w').write(msg)\nprint(json.dumps({'ok': True, 'message': 'wrote it'}))\n")
        tool = Tool(name="echo_tool", description="d", parameters={"type": "object", "properties": {"msg": {"type": "string"}}},
                    accepts=["*"], files="per_file", type="exe", exec=[sys.executable, script],
                    args=["--in", "{input}", "--out", "{output_dir}", "--msg", "{msg}"])
        src = os.path.join(self.tmp, "in.bin")
        open(src, "wb").write(b"x")
        out = os.path.join(self.tmp, "out")

        class L:
            info = warning = error = staticmethod(lambda m: None)
        evil = "; touch pwned && echo $(whoami) `id`"
        res = run_tool(tool, {"msg": evil}, [{"abs": src, "name": "in.bin"}], out, "J", tools, 30, L(), BUILTINS)
        self.assertTrue(res.ok, res)
        self.assertEqual(open(res.outputs[0]).read(), evil)          # arrived as ONE literal argument
        self.assertFalse(os.path.exists(os.path.join(out, "pwned")))  # nothing was executed by a shell
        self.assertEqual(res.message, "wrote it")

    def test_external_tool_failure_and_timeout(self):
        tool = Tool(name="fail", description="d", parameters={"type": "object", "properties": {}}, accepts=["*"], files="per_file",
                    exec=[sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"], args=[])
        src = os.path.join(self.tmp, "in.bin")
        open(src, "wb").write(b"x")

        class L:
            info = warning = error = staticmethod(lambda m: None)
        res = run_tool(tool, {}, [{"abs": src, "name": "in.bin"}], os.path.join(self.tmp, "o"), "J", self.tmp, 30, L(), BUILTINS)
        self.assertFalse(res.ok)
        self.assertIn("exit code 3", res.message)
        slow = Tool(name="slow", description="d", parameters={"type": "object", "properties": {}}, accepts=["*"], files="per_file",
                    exec=[sys.executable, "-c", "import time; time.sleep(5)"], args=[], timeout=1)
        res = run_tool(slow, {}, [{"abs": src, "name": "in.bin"}], os.path.join(self.tmp, "o2"), "J", self.tmp, 30, L(), BUILTINS)
        self.assertFalse(res.ok)
        self.assertIn("timed out", res.message)

    def test_builtins(self):
        src = os.path.join(self.tmp, "logo.png")
        open(src, "wb").write(png_bytes((120, 80)))
        out = os.path.join(self.tmp, "out")
        reg = self.registry()

        class L:
            info = warning = error = staticmethod(lambda m: None)
        res = run_tool(reg.tools["image_to_icon"], {"sizes": "32,64"}, [{"abs": src, "name": "logo.png"}], out, "J", self.tmp, 30, L(), BUILTINS)
        self.assertTrue(res.ok, res)
        with Image.open(res.outputs[0]) as ico:
            self.assertEqual(ico.format, "ICO")
            self.assertEqual(sorted(ico.info.get("sizes", [])), [(32, 32), (64, 64)])
        res = run_tool(reg.tools["create_zip"], {"name": "pics"}, [{"abs": src, "name": "logo.png"}, {"abs": res.outputs[0], "name": "logo.ico"}],
                       out, "J", self.tmp, 30, L(), BUILTINS)
        self.assertTrue(res.ok)
        self.assertEqual(sorted(zipfile.ZipFile(res.outputs[0]).namelist()), ["logo.ico", "logo.png"])
        docx = os.path.join(self.tmp, "d.docx")
        with zipfile.ZipFile(docx, "w") as zf:
            zf.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Hello &amp; welcome</w:t></w:r></w:p><w:p><w:r><w:t>Second</w:t></w:r></w:p></w:body></w:document>")
        res = run_tool(reg.tools["text_extract"], {"format": "md"}, [{"abs": docx, "name": "d.docx"}], out, "J", self.tmp, 30, L(), BUILTINS)
        self.assertEqual(open(res.outputs[0]).read().strip(), "Hello & welcome\n\nSecond")


# --------------------------------------------------------------------------------------------- llm
class LLMTests(unittest.TestCase):
    def client(self, srv, **cfg):
        base = {"enabled": True, "base_url": srv.url, "api_key": "x", "model": "", "connect_timeout": 2, "timeout": 30,
                "stream": True, "temperature": 0.2, "top_p": 0.9, "top_k": 40, "max_tokens": 200, "json_mode": "off", "extra": {"min_p": 0.05}}
        base.update(cfg)
        return LLMClient(lambda: base, os.path.join(ROOT, "prompts_nonexistent"))

    def test_stream_and_non_stream_and_reasoning(self):
        for stream in (True, False):
            srv = fakes.FakeLLM(lambda m, b: "<think>hmm {x}</think>```json\n{\"instruction\": \"make icon\"}\n```", stream=stream)
            try:
                c = self.client(srv, stream=stream)
                data, raw = c.run_task("clean_email", {"subject": "s", "body": "b", "files": "a.png"}, expect_json=True)
                self.assertEqual(data, {"instruction": "make icon"})
                body = srv.requests[-1]
                self.assertEqual(body["model"], "qwen-test")                      # auto-detected from /models
                self.assertEqual((body["temperature"], body["top_p"], body["top_k"], body["min_p"]), (0.1, 0.9, 40, 0.05))  # task temp wins
                self.assertIn("Subject: s", body["messages"][-1]["content"])
            finally:
                srv.stop()

    def test_unreachable_server_fails_fast(self):
        c = LLMClient(lambda: {"enabled": True, "base_url": "http://127.0.0.1:1/v1", "connect_timeout": 1, "timeout": 7200}, "x")
        t = time.time()
        with self.assertRaises(LLMError) as cm:
            c.chat([{"role": "user", "content": "hi"}])
        self.assertLess(time.time() - t, 5)
        self.assertIn("cannot reach", str(cm.exception))

    def test_retry_without_unsupported_params(self):
        srv = fakes.FakeLLM(lambda m, b: "plain answer", reject_top_k=True)
        try:
            c = self.client(srv)
            self.assertEqual(c.chat([{"role": "user", "content": "hi"}]), "plain answer")
            self.assertNotIn("top_k", srv.requests[-1])
        finally:
            srv.stop()

    def test_json_parse_helpers(self):
        self.assertEqual(parse_json_loose("Sure! {\"a\": [1, 2]} bye"), {"a": [1, 2]})
        with self.assertRaises(LLMError):
            parse_json_loose("no json here")

    def test_serialised_requests(self):
        active, peak = [0], [0]
        lock = threading.Lock()

        def responder(m, b):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.15)
            with lock:
                active[0] -= 1
            return "ok"
        srv = fakes.FakeLLM(responder)
        try:
            c = self.client(srv)
            ts = [threading.Thread(target=c.chat, args=([{"role": "user", "content": "x"}],)) for _ in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(peak[0], 1)
        finally:
            srv.stop()


# --------------------------------------------------------------------------------------------- decider
class DeciderTests(TempDirTest):
    def setUp(self):
        super().setUp()
        reg = ToolRegistry(os.path.join(ROOT, "configs"), self.tmp, builtin_names)
        reg.load_all()
        self.cands = reg.candidates(["a.png"])

    def decider(self, srv, enabled=True, url=None):
        cfg = {"enabled": enabled, "base_url": url or srv.url, "api_key": "", "connect_timeout": 2, "timeout": 30,
               "stream": False, "json_mode": "off"}
        return LLMDecider(LLMClient(lambda: cfg, os.path.join(self.tmp, "p")))

    def test_chooses_tool_and_arguments(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv), "make it a jpg please", self.cands, ["a.png"])
            self.assertEqual((res.tool.name, res.arguments["format"]), ("image_convert", "jpg"))
            system = srv.requests[0]["messages"][0]["content"]
            self.assertIn("image_to_icon", system)                       # the tool list reaches the model
            self.assertIn("convert this picture to jpg", system)          # ...with the examples from the config
            self.assertEqual(len(srv.requests), 1)
        finally:
            srv.stop()

    def test_no_match(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv), "what is the weather like", self.cands, ["a.png"])
            self.assertIsNone(res.tool)
            self.assertFalse(res.unavailable or res.disabled)
            self.assertIn("no match", res.trace[0])
        finally:
            srv.stop()

    def test_invalid_arguments_are_sent_back_and_fixed(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv), "a weird request", self.cands, ["a.png"], repairs=2)
            self.assertEqual(res.arguments["format"], "png")
            self.assertEqual(len(srv.requests), 2)
            self.assertIn("rejected", srv.requests[1]["messages"][-1]["content"])
            self.assertTrue(any("rejected answer" in t for t in res.trace))
        finally:
            srv.stop()

    def test_unknown_tool_and_repair_limit(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv), "danger", self.cands, ["a.png"], repairs=1)
            self.assertIsNone(res.tool)
            self.assertEqual(len(srv.requests), 2)                       # first answer + one repair, then stop
            self.assertIn("does not exist", srv.requests[1]["messages"][-1]["content"])
        finally:
            srv.stop()

    def test_not_json_is_sent_back(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv), "garbage answer", self.cands, ["a.png"], repairs=2)
            self.assertEqual(res.tool.name, "image_to_icon")
            self.assertIn("not valid JSON", srv.requests[1]["messages"][-1]["content"])
        finally:
            srv.stop()

    def test_switched_off_and_unreachable(self):
        srv = fakes.FakeLLM(keyword_responder)
        try:
            res = choose_tool(self.decider(srv, enabled=False), "icon", self.cands, ["a.png"])
            self.assertTrue(res.disabled)
            self.assertEqual(srv.requests, [])
        finally:
            srv.stop()
        res = choose_tool(self.decider(None, url="http://127.0.0.1:1/v1"), "icon", self.cands, ["a.png"])
        self.assertTrue(res.unavailable)
        self.assertIsNone(res.tool)


# --------------------------------------------------------------------------------------------- ingest
class IngestTests(TempDirTest):
    def engine(self, **mail):
        eng = Engine(home=self.tmp)
        eng.settings.set("mail.allowed_senders", ["alice@example.com"])
        for k, v in mail.items():
            eng.settings.set("mail." + k, v)
        return eng

    def test_parse_and_attachments(self):
        raw = make_email("Convert", "convert to icon", [("logo.png", png_bytes())], html="<p>convert to icon</p>",
                         cid_images=[("image001.png", png_bytes((8, 8)))])
        p = parse_email(raw)
        self.assertEqual((p.sender, p.subject), ("alice@example.com", "Convert"))
        self.assertEqual([a.name for a in p.attachments], ["logo.png"])  # inline signature picture is not an attachment

    def test_full_ingest_with_zip_and_signature_image(self):
        eng = self.engine()
        raw = make_email("Re: convert this image to icon", "Hi,\n\nplease do it.\n\nThanks,\nAlice\n-- \nAlice Inc. confidential",
                         [("photos.zip", zip_bytes({"folder/logo.png": png_bytes(), "readme.txt": b"hi"})),
                          ("image001.png", png_bytes((8, 8)))])
        res = eng.ingestor.ingest(raw)
        self.assertEqual(res.status, "job")
        job = res.jobs[0]
        self.assertEqual(job["text"], "convert this image to icon. please do it.")
        names = sorted(f["name"] for f in job["files"])
        self.assertEqual(names, ["image001.png", "logo.png", "readme.txt"])  # unpacked; non-inline image001 attachment is kept (no Content-ID)
        by = {f["name"]: f for f in job["files"]}
        self.assertEqual(by["logo.png"]["origin"], "photos.zip")
        self.assertTrue(os.path.exists(eng.paths.abs(by["logo.png"]["path"])))
        self.assertTrue(os.path.exists(os.path.join(eng.paths.abs(job["dir"]), "in", "_original", "photos.zip")))
        self.assertTrue(os.path.exists(os.path.join(eng.paths.abs(job["dir"]), "email.txt")))
        self.assertEqual(len(eng.queue.all()), 1)
        self.assertEqual(eng.ingestor.ingest(raw).status, "duplicate")

    def test_rejections(self):
        eng = self.engine(token="s3cret")
        self.assertEqual(eng.ingestor.ingest(make_email("x", "convert to png s3cret", sender="mallory@evil.com")).reason, "sender not allowed")
        self.assertEqual(eng.ingestor.ingest(make_email("x", "convert to png")).reason, "missing token")
        self.assertEqual(eng.ingestor.ingest(make_email("x", "hi", headers={"Auto-Submitted": "auto-replied"})).reason, "automatic message")
        ok = eng.ingestor.ingest(make_email("convert s3cret to png", "now"))
        self.assertEqual(ok.status, "job")
        self.assertNotIn("s3cret", ok.jobs[0]["text"])
        self.assertEqual(eng.queue.all()[0]["id"], ok.jobs[0]["id"])

    def test_authentication_results(self):
        eng = self.engine()
        bad = make_email("a", "convert to png", headers={"Authentication-Results": "mx.example.com; dkim=fail; spf=fail"})
        self.assertEqual(eng.ingestor.ingest(bad).reason, "authentication failed")
        eng.settings.set("mail.auth_check", "strict")
        none = make_email("b", "convert to png")
        self.assertEqual(eng.ingestor.ingest(none).reason, "authentication failed")
        good = make_email("c", "convert to png", headers={"Authentication-Results": "mx.example.com; dkim=pass; spf=pass"})
        self.assertEqual(eng.ingestor.ingest(good).status, "job")
        forged = email.message_from_bytes(make_email("d", "x", headers={"Authentication-Results": "dkim=fail"}), policy=email.policy.default)
        self.assertEqual(auth_verdict(forged), "fail")

    def test_sender_rules(self):
        self.assertTrue(sender_allowed("A@B.com", ["a@b.com"]))
        self.assertTrue(sender_allowed("x@b.com", ["@b.com"]))
        self.assertFalse(sender_allowed("x@sub.b.com", ["b.com"]))
        self.assertFalse(sender_allowed("x@b.com", []))

    def test_bad_archive_kept_with_note(self):
        eng = self.engine()
        res = eng.ingestor.ingest(make_email("make a zip", "please", [("broken.zip", b"this is not a zip")]))
        job = res.jobs[0]
        self.assertEqual([f["name"] for f in job["files"]], ["broken.zip"])
        self.assertTrue(any("could not be unpacked" in n for n in job["notes"]))

    def test_attachment_size_limit(self):
        eng = self.engine()
        eng.settings.set("ingest.max_attachment_mb", 0)
        res = eng.ingestor.ingest(make_email("make a zip", "please", [("a.png", png_bytes())]))
        self.assertEqual(res.jobs[0]["files"], [])
        self.assertTrue(any("larger than" in n for n in res.jobs[0]["notes"]))

    def test_ai_fallback_and_job_split(self):
        def responder(messages, body):
            system = messages[0]["content"]
            if "jobs" in system and "independent" in system:
                return json.dumps({"jobs": [{"instruction": "convert logo.png to an icon", "files": ["logo.png"]},
                                            {"instruction": "extract text from doc.txt", "files": ["doc.txt"]}]})
            return json.dumps({"instruction": "convert the image to an icon"})
        srv = fakes.FakeLLM(responder)
        try:
            eng = self.engine()
            eng.settings.set("ai.enabled", True)
            eng.settings.set("ai.base_url", srv.url)
            eng.settings.set("ai.stream", False)
            eng.settings.set("ai.slots.email_clean.mode", "fallback")
            # confident rules -> AI must NOT be called
            res = eng.ingestor.ingest(make_email("convert to icon", "ok", [("a.png", png_bytes())]))
            self.assertEqual(srv.requests, [])
            # forwarded mail -> rules unsure -> AI cleans
            res = eng.ingestor.ingest(make_email("Fwd: x", "---------- Forwarded message ---------\nFrom: bob\nconvert this", [("a.png", png_bytes())]))
            self.assertEqual(res.jobs[0]["text"], "convert the image to an icon")
            # always-on structuring splits one mail into two jobs with their own files
            eng.settings.set("ai.slots.job_structure.mode", "always")
            res = eng.ingestor.ingest(make_email("two things", "convert logo to icon and extract doc text",
                                                 [("logo.png", png_bytes()), ("doc.txt", b"text")]))
            self.assertEqual(len(res.jobs), 2)
            self.assertEqual([[f["name"] for f in j["files"]] for j in res.jobs], [["logo.png"], ["doc.txt"]])
            self.assertTrue(all(os.path.exists(eng.paths.abs(f["path"])) for j in res.jobs for f in j["files"]))
        finally:
            srv.stop()

    def test_ai_failure_keeps_rule_text(self):
        eng = self.engine()
        eng.settings.set("ai.enabled", True)
        eng.settings.set("ai.base_url", "http://127.0.0.1:1/v1")
        eng.settings.set("ai.connect_timeout", 1)
        eng.settings.set("ai.slots.email_clean.mode", "always")
        res = eng.ingestor.ingest(make_email("convert to icon", "please", [("a.png", png_bytes())]))
        self.assertEqual(res.jobs[0]["text"], "convert to icon. please")


# --------------------------------------------------------------------------------------------- mail + engine end to end
class EndToEndTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.imap = fakes.FakeImap()
        self.smtp = fakes.SmtpCapture()
        self.addCleanup(self.imap.stop)
        self.addCleanup(self.smtp.stop)
        self.eng = Engine(home=self.tmp)
        s = self.eng.settings
        s.set("mail.enabled", True)
        s.set("mail.imap", {"host": "127.0.0.1", "port": self.imap.port, "security": "none", "username": "bot@example.com", "auth": "password"})
        s.set("mail.smtp", {"host": "127.0.0.1", "port": self.smtp.port, "security": "none", "username": "bot@example.com",
                            "from_addr": "bot@example.com", "auth": "password"})
        s.set("mail.allowed_senders", ["alice@example.com"])
        self.eng.secrets.set("imap_password", "secret")
        self.eng.secrets.set("smtp_password", "secret")
        self.llm = fakes.FakeLLM(keyword_responder)
        self.addCleanup(self.llm.stop)
        s.set("ai.enabled", True)
        s.set("ai.base_url", self.llm.url)
        s.set("ai.connect_timeout", 2)

    def drain(self):
        n = 0
        while self.eng.dispatch_once():
            n += 1
            self.assertLess(n, 50)
        return n

    def replies(self):
        return [email.message_from_bytes(m, policy=email.policy.default) for m in self.smtp.messages]

    def test_connection_tests(self):
        self.assertIn("IMAP login OK", self.eng.test_imap())
        self.assertEqual(self.eng.test_smtp(), "SMTP login OK")
        self.eng.secrets.set("imap_password", "wrong")
        with self.assertRaises(Exception) as cm:
            self.eng.test_imap()
        self.assertIn("login failed", str(cm.exception))

    def test_email_to_reply_with_icon(self):
        self.imap.add(make_email("Re: convert this image to icon", "Hi,\n\nplease.\n\nBest regards,\nAlice",
                                 [("pics.zip", zip_bytes({"logo.png": png_bytes((100, 100))}))]))
        self.imap.add(make_email("buy cheap stuff", "convert this to icon", sender="spam@evil.com"))
        self.assertEqual(self.eng.poll_mail_once(), 2)
        self.assertTrue(all("\\Seen" in m["flags"] for m in self.imap.messages.values()))
        self.assertEqual(len(self.eng.queue.all()), 1)
        self.assertEqual(self.drain(), 2)                    # process + reply
        self.assertEqual(self.eng.queue.all(), [])           # job removed when done
        (reply,) = self.replies()
        self.assertEqual((reply["To"], reply["In-Reply-To"] is not None, reply["Auto-Submitted"]), ("alice@example.com", True, "auto-generated"))
        atts = list(reply.iter_attachments())
        self.assertEqual([a.get_filename() for a in atts], ["logo.ico"])
        self.assertIn("Your request is done", reply.get_body().get_content())
        hist = self.eng.read_history()
        self.assertEqual((hist[0]["tool"], hist[0]["ok"]), ("image_to_icon", True))
        log = open(os.path.join(self.eng.paths.job_logs, hist[0]["id"] + ".log")).read()
        self.assertIn("decider> ai: chose image_to_icon", log)
        self.assertIn("reply sent", log)

    def test_multiple_outputs_are_zipped_and_replies_do_not_loop(self):
        self.imap.add(make_email("convert to icon", "please",
                                 [("a.png", png_bytes()), ("b.png", png_bytes((30, 30)))]))
        self.eng.poll_mail_once()
        self.drain()
        (reply,) = self.replies()
        (att,) = list(reply.iter_attachments())
        self.assertTrue(att.get_filename().startswith("results_"))
        names = zipfile.ZipFile(io.BytesIO(att.get_content())).namelist()
        self.assertEqual(sorted(names), ["a.ico", "b.ico"])
        # our own reply arriving in the inbox must be ignored
        self.imap.add(self.smtp.messages[0])
        self.eng.poll_mail_once()
        self.assertEqual(self.eng.queue.all(), [])

    def test_unknown_request_gets_polite_error(self):
        self.imap.add(make_email("hello", "what is the weather like", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.drain()
        (reply,) = self.replies()
        body = reply.get_body().get_content()
        self.assertIn("could not complete", body)
        self.assertIn("I can currently do", body)
        self.assertFalse(self.eng.read_history()[0]["ok"])

    def test_no_instruction_reply(self):
        self.imap.add(make_email("", "", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.assertEqual(self.eng.queue.all(), [])
        (reply,) = self.replies()
        self.assertIn("could not find an instruction", reply.get_body().get_content())

    def test_unseen_vs_uid_tracking(self):
        self.imap.add(make_email("old one convert to icon", "x", [("a.png", png_bytes())]), seen=True)
        self.eng.settings.set("mail.only_unseen", False)
        self.assertEqual(self.eng.poll_mail_once(), 0)       # baseline: existing mail is not processed
        self.imap.add(make_email("new convert to icon", "x", [("a.png", png_bytes())]), seen=True)  # already read on a phone
        self.assertEqual(self.eng.poll_mail_once(), 1)
        self.assertEqual(self.eng.poll_mail_once(), 0)       # not processed twice
        self.assertEqual(len(self.eng.queue.all()), 1)

    def test_reply_retry_when_smtp_down_then_recovers(self):
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        good_port = self.eng.settings.get("mail.smtp.port")
        self.eng.settings.set("mail.smtp.port", 1)           # nothing listens there
        self.eng.dispatch_once()                             # processes the job
        self.eng.dispatch_once()                             # reply fails
        job = self.eng.queue.all()[0]
        self.assertEqual(job["status"], "reply_pending")
        self.assertGreater(job["not_before"], time.time())
        self.assertFalse(self.eng.dispatch_once())           # backoff respected
        self.eng.settings.set("mail.smtp.port", good_port)
        self.eng.queue.update(job["id"], not_before=0)
        self.assertTrue(self.eng.dispatch_once())
        self.assertEqual(self.eng.queue.all(), [])
        self.assertEqual(len(self.replies()), 1)

    def test_confirmation_flow(self):
        cfg = os.path.join(self.eng.paths.configs, "confirm.json")
        json.dump({"name": "image_convert2", "description": "Convert image (needs confirmation)", "type": "builtin", "builtin": "image_convert",
                   "accepts": [".png"], "needs_confirmation": True, "parameters": {"type": "object", "properties": {"format": {"type": "string", "default": "jpg"}}}},
                  open(cfg, "w"))
        for name in ("image_convert.json", "image_to_icon.json", "archive_tools.json", "image_conversion.json"):
            os.remove(os.path.join(self.eng.paths.configs, name)) if os.path.exists(os.path.join(self.eng.paths.configs, name)) else None
        import wajeeha_dispatch.deciders as d
        # make the fake AI pick the new tool
        self.llm.responder = lambda m, b: json.dumps({"tool": "image_convert2", "arguments": {"format": "jpg"}, "confidence": 0.9})
        self.imap.add(make_email("change it", "please convert", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.drain()
        job = self.eng.queue.all()[0]
        self.assertEqual(job["status"], "awaiting_confirm")
        (question,) = self.replies()
        self.assertIn("Reply YES", question.get_body().get_content())
        # sender answers
        answer = EmailMessage()
        answer["From"] = "alice@example.com"; answer["To"] = "bot@example.com"; answer["Subject"] = "Re: change it"
        answer["Message-ID"] = "<ans1@example.com>"; answer["In-Reply-To"] = question["Message-ID"]
        answer.set_content("Yes, go ahead!\n\n> Reply YES to go ahead")
        self.imap.add(answer.as_bytes())
        self.eng.poll_mail_once()
        self.assertEqual(self.eng.queue.all()[0]["status"], "pending")
        self.drain()
        self.assertEqual(self.eng.queue.all(), [])
        final = self.replies()[-1]
        self.assertEqual([a.get_filename() for a in final.iter_attachments()], ["a.jpg"])

    def test_confirmation_no_and_wrong_sender(self):
        cfg = os.path.join(self.eng.paths.configs, "confirm.json")
        json.dump({"name": "image_convert2", "description": "Convert image", "type": "builtin", "builtin": "image_convert", "accepts": [".png"],
                   "needs_confirmation": True, "parameters": {"type": "object", "properties": {"format": {"type": "string", "default": "jpg"}}}}, open(cfg, "w"))
        self.llm.responder = lambda m, b: json.dumps({"tool": "image_convert2", "arguments": {}, "confidence": 0.9})
        self.eng.settings.set("mail.allowed_senders", ["alice@example.com", "bob@example.com"])
        self.imap.add(make_email("go", "convert", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.drain()
        question = self.replies()[0]
        def answer(sender, text, mid):
            m = EmailMessage(); m["From"] = sender; m["To"] = "bot@example.com"; m["Subject"] = "Re"; m["Message-ID"] = mid
            m["In-Reply-To"] = question["Message-ID"]; m.set_content(text); return m.as_bytes()
        self.imap.add(answer("bob@example.com", "yes", "<b1@x>"))      # another sender cannot confirm Alice's job
        self.eng.poll_mail_once()
        self.drain()                                                # (Bob's "yes" is just a new, unclear request -> polite error to Bob)
        waiting = [j for j in self.eng.queue.all() if j["status"] == "awaiting_confirm"]
        self.assertEqual(len(waiting), 1)
        replies_before = len(self.replies())
        self.imap.add(answer("alice@example.com", "No thanks", "<a1@x>"))
        self.eng.poll_mail_once()
        self.drain()
        self.assertEqual(self.eng.queue.all(), [])
        self.assertEqual(len(self.replies()), replies_before)       # cancelled silently: no further mail
        self.assertIn("cancelled at your request", [h["message"] for h in self.eng.read_history()])

    def test_ai_server_down_job_waits_then_recovers(self):
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        good = self.eng.settings.get("ai.base_url")
        self.eng.settings.set("ai.base_url", "http://127.0.0.1:1/v1")
        self.assertTrue(self.eng.dispatch_once())
        job = self.eng.queue.all()[0]
        self.assertEqual((job["status"], job["ai_waits"], job["attempts"]), ("pending", 1, 0))
        self.assertGreater(job["not_before"], time.time())
        self.assertEqual(self.replies(), [])                  # the sender hears nothing; the job simply waits
        self.assertFalse(self.eng.dispatch_once())            # waiting period respected
        self.eng.settings.set("ai.base_url", good)
        self.eng.queue.update(job["id"], not_before=0)
        self.drain()
        self.assertEqual(self.eng.queue.all(), [])
        (reply,) = self.replies()
        self.assertEqual([a.get_filename() for a in reply.iter_attachments()], ["a.ico"])

    def test_ai_server_down_too_long_reports_error(self):
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.eng.settings.set("ai.base_url", "http://127.0.0.1:1/v1")
        self.eng.settings.set("general.ai_retry_limit", 1)
        self.eng.dispatch_once()                              # wait 1
        self.eng.queue.update(self.eng.queue.all()[0]["id"], not_before=0)
        self.drain()                                          # over the limit: failure result + reply
        self.assertEqual(self.eng.queue.all(), [])
        (reply,) = self.replies()
        self.assertIn("could not be reached for too long", reply.get_body().get_content())

    def test_ai_switched_off_gives_clear_error(self):
        self.eng.settings.set("ai.enabled", False)
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        self.drain()
        (reply,) = self.replies()
        self.assertIn("switched off", reply.get_body().get_content())
        self.assertEqual(self.llm.requests, [])

    def test_crash_retry_then_report(self):
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.poll_mail_once()
        BUILTINS_orig = BUILTINS["image_to_icon"]
        def boom(ctx): raise RuntimeError("kaput")
        BUILTINS["image_to_icon"] = boom
        self.addCleanup(BUILTINS.__setitem__, "image_to_icon", BUILTINS_orig)
        self.eng.dispatch_once()
        job = self.eng.queue.all()[0]
        self.assertEqual(job["status"], "reply_pending")      # a failing tool is reported, not retried forever
        self.assertFalse(job["result"]["ok"])
        self.drain()
        self.assertIn("internal error", self.eng.read_history()[0]["message"])

    def test_threads_start_stop_and_pick_up_work(self):
        self.eng.settings.set("general.dispatch_seconds", 1)
        self.eng.settings.set("mail.poll_seconds", 5)
        self.imap.add(make_email("convert to icon", "x", [("a.png", png_bytes())]))
        self.eng.start()
        try:
            deadline = time.time() + 25
            while time.time() < deadline and not self.smtp.messages:
                time.sleep(0.3)
            self.assertEqual(len(self.smtp.messages), 1)
            self.assertTrue(self.eng.status()["running"])
        finally:
            self.eng.stop()
        self.assertFalse(self.eng.running)

    def test_cleanup_old_job_folders(self):
        old = os.path.join(self.eng.paths.files, "old-job")
        os.makedirs(old)
        t = time.time() - 30 * 86400
        os.utime(old, (t, t))
        self.eng.cleanup_old()
        self.assertFalse(os.path.exists(old))


class TextJobAndStartupTests(TempDirTest):
    def test_text_line_job_runs_without_mail(self):
        llm = fakes.FakeLLM(keyword_responder)
        self.addCleanup(llm.stop)
        eng = Engine(home=self.tmp)
        eng.settings.set("ai.base_url", llm.url)
        src = os.path.join(self.tmp, "pic.png")
        open(src, "wb").write(png_bytes())
        job = eng.add_manual_job("convert to jpg", [src])
        while eng.dispatch_once():
            pass
        hist = eng.read_history()
        self.assertTrue(hist[0]["ok"], hist[0])
        self.assertTrue(os.path.exists(eng.paths.abs(hist[0]["outputs"][0])))
        # a plain line appended by another module to jobs.txt
        with open(eng.paths.jobs, "a") as fh:
            fh.write("what is the meaning of life\n")
        while eng.dispatch_once():
            pass
        self.assertFalse(eng.read_history()[0]["ok"])

    def test_dry_run_and_ai_states(self):
        llm = fakes.FakeLLM(keyword_responder)
        self.addCleanup(llm.stop)
        eng = Engine(home=self.tmp)
        eng.settings.set("ai.base_url", llm.url)
        r = eng.decide("convert this image to icon", ["a.png"])
        self.assertEqual((r["tool"], r["decided_by"]), ("image_to_icon", "ai"))
        self.assertIn("no enabled tool", eng.decide("hello", [])["error"])
        eng.settings.set("ai.base_url", "http://127.0.0.1:1/v1")
        eng.settings.set("ai.connect_timeout", 1)
        r = eng.decide("convert to icon", ["a.png"])
        self.assertIsNone(r["tool"])
        self.assertIn("could not be reached", r["error"])
        eng.settings.set("ai.enabled", False)
        self.assertIn("switched off", eng.decide("convert to icon", ["a.png"])["error"])

    def test_old_settings_file_with_needle_keys_still_loads(self):
        os.makedirs(os.path.join(self.tmp, "data"), exist_ok=True)
        json.dump({"decider": {"order": ["needle"], "needle": {"enabled": True}}, "ai": {"enabled": True}},
                  open(os.path.join(self.tmp, "data", "settings.json"), "w"))
        eng = Engine(home=self.tmp)
        self.assertTrue(eng.settings.get("ai.enabled"))
        self.assertEqual(eng.settings.get("decider.llm_repairs"), 2)

    def test_seeding_into_new_home(self):
        eng = Engine(home=self.tmp)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "configs", "image_to_icon.json")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "prompts", "decide_tool.json")))
        self.assertEqual(eng.registry.errors, [])


# --------------------------------------------------------------------------------------------- oauth
class OAuthTests(TempDirTest):
    def test_device_flow_refresh_and_xoauth2_login(self):
        oauth = fakes.FakeOAuth()
        imap = fakes.FakeImap(token="ACCESS2")
        self.addCleanup(oauth.stop)
        self.addCleanup(imap.stop)
        eng = Engine(home=self.tmp)
        eng.settings.set("mail.oauth", {"authority": oauth.url, "tenant": "consumers", "client_id": "CID", "scope": "scope1 offline_access"})
        eng.settings.set("mail.imap", {"host": "127.0.0.1", "port": imap.port, "security": "none", "username": "bot@example.com", "auth": "oauth2"})
        codes = []
        self.assertEqual(eng.oauth_sign_in(lambda msg, start: codes.append(start["user_code"])), "signed in")
        self.assertEqual(codes, ["ABCD-1234"])
        self.assertEqual(eng.secrets.get("oauth_refresh_token"), "REFRESH1")
        eng.tokens._access = ""                                # force a refresh -> ACCESS2 (what the fake IMAP accepts)
        self.assertIn("IMAP login OK", eng.test_imap())
        self.assertEqual(eng.secrets.get("oauth_refresh_token"), "REFRESH2")

    def test_not_signed_in(self):
        eng = Engine(home=self.tmp)
        with self.assertRaises(Exception) as cm:
            eng.tokens.access_token()
        self.assertIn("not signed in", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
