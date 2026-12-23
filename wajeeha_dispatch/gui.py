"""Tkinter interface (ships with Python, works on Windows / macOS / Linux, packs cleanly with PyInstaller)."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk

from . import APP_NAME, __version__
from .mailio import PRESETS
from .util import truncate

ACCENT = "#2f6fed"
OK_GREEN = "#1f9d55"
IDLE_GREY = "#8a8f98"
ERR_RED = "#d64545"


def open_folder(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as exc:  # noqa: BLE001
        messagebox.showinfo(APP_NAME, f"Folder: {path}\n\n({exc})")


@dataclass
class Field:
    label: str
    key: str
    kind: str = "str"              # str int float bool choice secret lines json
    choices: list | None = None    # [(value, label), ...] for kind=choice
    secret: str = ""               # secret name for kind=secret
    hint: str = ""
    width: int = 34


class Form:
    """Settings form built from a list of Field specs; load() fills it, apply() writes it back."""

    def __init__(self, parent: ttk.Frame, settings, secrets, fields: list[Field]):
        self.settings, self.secrets, self.fields = settings, secrets, fields
        self.vars: dict[str, object] = {}
        self.widgets: dict[str, tk.Widget] = {}
        self.secret_labels: dict[str, ttk.Label] = {}
        parent.columnconfigure(1, weight=1)
        for row, f in enumerate(fields):
            ttk.Label(parent, text=f.label).grid(row=row, column=0, sticky="nw" if f.kind in ("lines", "json") else "w", padx=(0, 12), pady=3)
            if f.kind == "bool":
                var = tk.BooleanVar()
                w = ttk.Checkbutton(parent, variable=var)
            elif f.kind == "choice":
                var = tk.StringVar()
                w = ttk.Combobox(parent, textvariable=var, state="readonly", values=[lab for _v, lab in f.choices or []], width=f.width - 2)
            elif f.kind in ("lines", "json"):
                var = None
                w = tk.Text(parent, height=4 if f.kind == "lines" else 3, width=f.width, wrap="word", relief="solid", borderwidth=1)
            else:
                var = tk.StringVar()
                w = ttk.Entry(parent, textvariable=var, width=f.width, show="•" if f.kind == "secret" else "")
            w.grid(row=row, column=1, sticky="w" if f.kind in ("bool",) else "we", pady=3)
            self.vars[f.key] = var
            self.widgets[f.key] = w
            if f.kind == "secret":
                lab = ttk.Label(parent, text="", foreground="#666")
                lab.grid(row=row, column=2, sticky="w", padx=8)
                self.secret_labels[f.key] = lab
            elif f.hint:
                ttk.Label(parent, text=f.hint, foreground="#666").grid(row=row, column=2, sticky="w", padx=8)

    def load(self) -> None:
        for f in self.fields:
            value = self.settings.get(f.key)
            var, w = self.vars[f.key], self.widgets[f.key]
            if f.kind == "bool":
                var.set(bool(value))
            elif f.kind == "choice":
                label = next((lab for v, lab in f.choices or [] if v == value), (f.choices or [("", "")])[0][1])
                var.set(label)
            elif f.kind == "lines":
                w.delete("1.0", "end")
                w.insert("1.0", "\n".join(value or []))
            elif f.kind == "json":
                w.delete("1.0", "end")
                w.insert("1.0", json.dumps(value or {}, ensure_ascii=False))
            elif f.kind == "secret":
                var.set("")
                self.secret_labels[f.key].config(text="(saved)" if self.secrets.has(f.secret) else "(not set)")
            else:
                var.set("" if value is None else str(value))

    def apply(self) -> list[str]:
        errors: list[str] = []
        for f in self.fields:
            var, w = self.vars[f.key], self.widgets[f.key]
            try:
                if f.kind == "bool":
                    self.settings.set(f.key, bool(var.get()))
                elif f.kind == "choice":
                    label = var.get()
                    self.settings.set(f.key, next(v for v, lab in f.choices or [] if lab == label))
                elif f.kind == "int":
                    self.settings.set(f.key, int(float(var.get().strip() or 0)))
                elif f.kind == "float":
                    self.settings.set(f.key, float(var.get().strip() or 0))
                elif f.kind == "lines":
                    items = [l.strip() for l in w.get("1.0", "end").splitlines() if l.strip()]
                    self.settings.set(f.key, items)
                elif f.kind == "json":
                    text = w.get("1.0", "end").strip() or "{}"
                    obj = json.loads(text)
                    if not isinstance(obj, dict):
                        raise ValueError("must be a JSON object like {\"min_p\": 0.05}")
                    self.settings.set(f.key, obj)
                elif f.kind == "secret":
                    if var.get():
                        self.secrets.set(f.secret, var.get())
                        var.set("")
                        self.secret_labels[f.key].config(text="(saved)")
                else:
                    self.settings.set(f.key, var.get().strip())
            except (ValueError, StopIteration, json.JSONDecodeError) as exc:
                errors.append(f"{f.label}: {exc}")
        return errors


SLOT_MODES = [("off", "off"), ("fallback", "only when rules are unsure"), ("always", "always")]
SLOT_MODES_SIMPLE = [("off", "off"), ("always", "on")]


class App(tk.Tk):
    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.settings = engine.settings
        self.secrets = engine.secrets
        self.title(f"{APP_NAME} {__version__}")
        self.geometry("1080x760")
        self.minsize(900, 620)
        self.ui_q: queue.Queue = queue.Queue()
        self._try_files: list[str] = []
        self._style()
        self._header()
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        self.status_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.status_var, anchor="w", foreground="#555").pack(fill="x", padx=12, pady=(0, 6))
        self._tab_dashboard()
        self._tab_try()
        self._tab_tools()
        self._tab_email()
        self._tab_ai()
        self._tab_settings()
        self._tab_logs()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(100, self._pump)
        self.after(300, self._drain_feed)
        self.after(1500, self._refresh)
        self._refresh(schedule=False)
        if self.settings.get("mail.enabled") or os.environ.get("WD_AUTOSTART"):
            self.toggle_engine()

    # ---------------------------------------------------------------------------------------- scaffolding
    def _style(self) -> None:
        st = ttk.Style(self)
        if sys.platform.startswith("linux") and "clam" in st.theme_names():
            st.theme_use("clam")
        st.configure("Title.TLabel", font=("TkDefaultFont", 15, "bold"))
        st.configure("Accent.TButton", font=("TkDefaultFont", 10, "bold"))
        st.configure("Treeview", rowheight=24)
        st.configure("Treeview.Heading", font=("TkDefaultFont", 9, "bold"))
        st.configure("TNotebook.Tab", padding=(14, 6))

    def _header(self) -> None:
        bar = ttk.Frame(self, padding=(14, 10, 14, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(bar, text="  email → jobs → AI picks the tool → reply", foreground="#777").pack(side="left", pady=(4, 0))
        self.start_btn = ttk.Button(bar, text="Start", style="Accent.TButton", command=self.toggle_engine, width=10)
        self.start_btn.pack(side="right")
        self.state_label = ttk.Label(bar, text="Stopped")
        self.state_label.pack(side="right", padx=(0, 10))
        self.dot = tk.Canvas(bar, width=14, height=14, highlightthickness=0)
        self.dot.pack(side="right")
        self.dot_item = self.dot.create_oval(2, 2, 12, 12, fill=IDLE_GREY, outline="")

    def run_bg(self, fn, done=None) -> None:
        def work():
            try:
                res, err = fn(), None
            except Exception as exc:  # noqa: BLE001
                res, err = None, exc
            if done:
                self.ui_q.put(lambda: done(res, err))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self) -> None:
        try:
            while True:
                self.ui_q.get_nowait()()
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def flash(self, text: str) -> None:
        self.status_var.set(text)

    def toggle_engine(self) -> None:
        if self.engine.running:
            self.start_btn.config(state="disabled")
            self.run_bg(self.engine.stop, lambda *_: (self.start_btn.config(state="normal"), self._refresh(schedule=False)))
        else:
            self.engine.start()
            self._refresh(schedule=False)

    def _close(self) -> None:
        if self.engine.running:
            self.engine.stop(timeout=2)
        self.destroy()

    # ---------------------------------------------------------------------------------------- dashboard
    def _tab_dashboard(self) -> None:
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="Dashboard")
        info = ttk.Frame(f)
        info.pack(fill="x")
        self.stat_vars = {k: tk.StringVar(value="-") for k in ("queue", "mail", "decider", "tools")}
        for i, (key, title) in enumerate((("queue", "Queue"), ("mail", "Mailbox"), ("decider", "AI decider"), ("tools", "Tools"))):
            box = ttk.LabelFrame(info, text=title, padding=8)
            box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            info.columnconfigure(i, weight=1)
            ttk.Label(box, textvariable=self.stat_vars[key], wraplength=230, justify="left").pack(anchor="w")
        ttk.Label(f, text="Queue (jobs.txt)", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(12, 2))
        self.queue_tree = self._tree(f, ("status", "source", "from", "request", "files", "tries"), (125, 70, 190, 420, 55, 50), height=6, stretch="request")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=4)
        ttk.Button(row, text="Check mail now", command=self._poll_now).pack(side="left")
        ttk.Button(row, text="Remove selected job", command=self._remove_job).pack(side="left", padx=6)
        ttk.Button(row, text="Open job folder", command=self._open_job_folder).pack(side="left")
        ttk.Label(f, text="Recently finished", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(8, 2))
        self.hist_tree = self._tree(f, ("time", "tool", "result", "message"), (150, 130, 60, 520), height=6, stretch="message")
        ttk.Label(f, text="Live log", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(8, 2))
        self.live_log = tk.Text(f, height=8, wrap="word", state="disabled", relief="solid", borderwidth=1, font=("TkFixedFont", 9))
        self.live_log.pack(fill="both", expand=True)
        self.live_log.tag_config("ERROR", foreground=ERR_RED)
        self.live_log.tag_config("WARNING", foreground="#b7791f")

    def _tree(self, parent, cols, widths, height=6, stretch=None) -> ttk.Treeview:
        wrap = ttk.Frame(parent)
        wrap.pack(fill="x")
        tree = ttk.Treeview(wrap, columns=cols, show="headings", height=height, selectmode="browse")
        for c, w in zip(cols, widths):
            tree.heading(c, text=c.title())
            tree.column(c, width=w, anchor="w", stretch=(c == (stretch or cols[-1])))
        sb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="x", expand=True)
        sb.pack(side="right", fill="y")
        return tree

    def _poll_now(self) -> None:
        if not self.engine.running:
            messagebox.showinfo(APP_NAME, "Press Start first.")
            return
        self.engine.poll_now()
        self.flash("Checking the mailbox…")

    def _selected_job(self) -> str | None:
        sel = self.queue_tree.selection()
        return sel[0] if sel else None

    def _remove_job(self) -> None:
        jid = self._selected_job()
        if jid and messagebox.askyesno(APP_NAME, f"Remove job {jid} from the queue?"):
            self.engine.queue.remove(jid)
            self._refresh(schedule=False)

    def _open_job_folder(self) -> None:
        jid = self._selected_job()
        open_folder(self.engine.paths.job_dir(jid) if jid else self.engine.paths.files)

    def _drain_feed(self) -> None:
        lines = []
        try:
            while len(lines) < 200:
                lines.append(self.engine.feed.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.live_log.config(state="normal")
            for level, text in lines:
                self.live_log.insert("end", text + "\n", level)
            total = int(self.live_log.index("end-1c").split(".")[0])
            if total > 600:
                self.live_log.delete("1.0", f"{total - 500}.0")
            self.live_log.see("end")
            self.live_log.config(state="disabled")
        self.after(300, self._drain_feed)

    def _refresh(self, schedule: bool = True) -> None:
        eng = self.engine
        st = eng.status()
        running = st["running"]
        self.dot.itemconfig(self.dot_item, fill=OK_GREEN if running else IDLE_GREY)
        self.state_label.config(text="Running" if running else "Stopped")
        self.start_btn.config(text="Stop" if running else "Start")
        counts = st["queue"]
        self.stat_vars["queue"].set(", ".join(f"{n} {k}" for k, n in counts.items()) or "empty")
        if not st["mail_enabled"]:
            mail = "email is off (Email tab)"
        elif st["last_poll_error"]:
            mail = "problem: " + truncate(st["last_poll_error"], 120)
        else:
            mail = "last check " + (st["last_poll"].replace("T", " ") if st["last_poll"] else "not yet")
        self.stat_vars["mail"].set(mail)
        if not st["ai_enabled"]:
            self.stat_vars["decider"].set("SWITCHED OFF - tick Enable AI on the AI tab")
        else:
            self.stat_vars["decider"].set(f"{st['ai_model'] or 'first model of the server'}\n{truncate(st['ai_url'], 40)}")
        self.stat_vars["tools"].set(f"{st['tools']} loaded" + (f", {st['tool_errors']} with errors" if st["tool_errors"] else ""))
        try:
            jobs = eng.queue.all()
        except Exception:  # noqa: BLE001
            jobs = []
        keep = self._selected_job()
        self.queue_tree.delete(*self.queue_tree.get_children())
        for j in jobs:
            self.queue_tree.insert("", "end", iid=j["id"], values=(j["status"], j.get("source", ""), j.get("sender", ""),
                                                                    truncate(j.get("text", ""), 90), len(j.get("files", [])), j.get("attempts", 0)))
        if keep and self.queue_tree.exists(keep):
            self.queue_tree.selection_set(keep)
        self.hist_tree.delete(*self.hist_tree.get_children())
        for h in eng.read_history(30):
            self.hist_tree.insert("", "end", values=(h["finished"].replace("T", " "), h.get("tool", ""), "ok" if h.get("ok") else "failed",
                                                      truncate(h.get("message", ""), 110)))
        if schedule:
            self.after(2000, self._refresh)

    # ---------------------------------------------------------------------------------------- try it
    def _tab_try(self) -> None:
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Try it")
        ttk.Label(f, text="Type a request the way you would email it. Attach files if the tool needs them.").pack(anchor="w")
        self.try_text = tk.Text(f, height=4, wrap="word", relief="solid", borderwidth=1)
        self.try_text.pack(fill="x", pady=6)
        self.try_text.insert("1.0", "convert this image to icon")
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Add files…", command=self._try_add).pack(side="left")
        ttk.Button(row, text="Clear files", command=self._try_clear).pack(side="left", padx=6)
        self.try_files_label = ttk.Label(row, text="no files", foreground="#666")
        self.try_files_label.pack(side="left", padx=8)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=10)
        ttk.Button(row, text="Dry run (show the decision only)", command=self._try_dry).pack(side="left")
        ttk.Button(row, text="Add to queue and run", style="Accent.TButton", command=self._try_run).pack(side="left", padx=8)
        ttk.Label(f, text="Result", font=("TkDefaultFont", 10, "bold")).pack(anchor="w")
        self.try_out = tk.Text(f, height=16, wrap="word", state="disabled", relief="solid", borderwidth=1)
        self.try_out.pack(fill="both", expand=True, pady=4)
        ttk.Label(f, text="Run needs the engine to be started (top right). Results appear in data/files/<job id>/out/.",
                  foreground="#666").pack(anchor="w")

    def _try_add(self) -> None:
        for p in filedialog.askopenfilenames(title="Choose files"):
            if p not in self._try_files:
                self._try_files.append(p)
        self._try_files_update()

    def _try_clear(self) -> None:
        self._try_files = []
        self._try_files_update()

    def _try_files_update(self) -> None:
        names = [os.path.basename(p) for p in self._try_files]
        self.try_files_label.config(text=", ".join(names) if names else "no files")

    def _set_out(self, text: str) -> None:
        self.try_out.config(state="normal")
        self.try_out.delete("1.0", "end")
        self.try_out.insert("1.0", text)
        self.try_out.config(state="disabled")

    def _try_dry(self) -> None:
        text = self.try_text.get("1.0", "end").strip()
        names = [os.path.basename(p) for p in self._try_files]
        self._set_out("Asking the AI… (a slow PC can take a while)")

        def done(res, err):
            if err:
                self._set_out(f"Error: {err}")
                return
            lines = [f"Candidate tools: {', '.join(res['candidates']) or 'none'}", ""]
            if res["tool"]:
                lines += [f"Chosen: {res['tool']}  (by {res.get('decided_by')})", f"Arguments: {json.dumps(res['arguments'])}"]
                if res.get("confidence") is not None:
                    lines.append(f"Confidence: {res['confidence']:.2f}")
            else:
                lines.append("No tool chosen: " + (res["error"] or ""))
            lines += ["", "How it was decided:"] + ["  " + t for t in res["trace"]]
            self._set_out("\n".join(lines))
        self.run_bg(lambda: self.engine.decide(text, names), done)

    def _try_run(self) -> None:
        text = self.try_text.get("1.0", "end").strip()
        if not text:
            return
        if not self.engine.running:
            self.toggle_engine()
        job = self.engine.add_manual_job(text, list(self._try_files))
        self._set_out(f"Queued job {job['id']}. Watch the Dashboard; results land in\n{self.engine.paths.job_dir(job['id'])}")
        self._refresh(schedule=False)

    # ---------------------------------------------------------------------------------------- tools
    def _tab_tools(self) -> None:
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Tools")
        ttk.Label(f, text="Every .json file in the configs folder defines one or more tools. The AI reads each tool's description to choose. Drop a file in and press Reload.").pack(anchor="w")
        self.tools_tree = self._tree(f, ("name", "type", "files", "accepts", "enabled", "source"), (150, 70, 80, 330, 70, 200), height=9, stretch="accepts")
        self.tools_tree.bind("<<TreeviewSelect>>", self._tool_selected)
        self.tool_desc = tk.Text(f, height=6, wrap="word", state="disabled", relief="solid", borderwidth=1)
        self.tool_desc.pack(fill="x", pady=6)
        row = ttk.Frame(f)
        row.pack(fill="x")
        ttk.Button(row, text="Reload", command=self._tools_reload).pack(side="left")
        ttk.Button(row, text="Open configs folder", command=lambda: open_folder(self.engine.paths.configs)).pack(side="left", padx=6)
        ttk.Button(row, text="Open tools folder", command=lambda: open_folder(self.engine.paths.tools)).pack(side="left")
        ttk.Button(row, text="Check AI server", command=self._check_ai).pack(side="left", padx=6)
        self.check_label = ttk.Label(row, text="", foreground="#666")
        self.check_label.pack(side="left", padx=6)
        ttk.Label(f, text="Problems found in config files", font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(10, 2))
        self.tool_errors = tk.Text(f, height=6, wrap="word", state="disabled", relief="solid", borderwidth=1, foreground=ERR_RED)
        self.tool_errors.pack(fill="both", expand=True)
        self._tools_reload()

    def _tools_reload(self) -> None:
        self.engine.registry.load_all()
        self.engine.registry._signature = self.engine.registry._scan_signature()
        self.tools_tree.delete(*self.tools_tree.get_children())
        for t in self.engine.registry.tools.values():
            self.tools_tree.insert("", "end", iid=t.name, values=(t.name, t.type, t.files, " ".join(t.accepts), "yes" if t.enabled else "no", t.source))
        self.tool_errors.config(state="normal")
        self.tool_errors.delete("1.0", "end")
        self.tool_errors.insert("1.0", "\n".join(f"{fn}: {msg}" for fn, msg in self.engine.registry.errors) or "none")
        self.tool_errors.config(state="disabled")

    def _tool_selected(self, _e=None) -> None:
        sel = self.tools_tree.selection()
        tool = self.engine.registry.tools.get(sel[0]) if sel else None
        self.tool_desc.config(state="normal")
        self.tool_desc.delete("1.0", "end")
        if tool:
            self.tool_desc.insert("1.0", f"{tool.description}\n\nParameters: " + json.dumps(tool.schema()["parameters"].get("properties", {}), indent=1)[:900])
        self.tool_desc.config(state="disabled")

    def _check_ai(self) -> None:
        self.check_label.config(text="checking…", foreground="#666")

        def done(models, err):
            if err:
                self.check_label.config(text=truncate(str(err), 110), foreground=ERR_RED)
            else:
                self.check_label.config(text=f"AI server reachable - {len(models)} model(s): " + ", ".join(models[:3]), foreground=OK_GREEN)
        self.run_bg(self.engine.llm.list_models, done)

    # ---------------------------------------------------------------------------------------- email
    def _tab_email(self) -> None:
        outer = ttk.Frame(self.nb)
        self.nb.add(outer, text="Email")
        canvas = tk.Canvas(outer, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        f = ttk.Frame(canvas, padding=12)
        f.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=f, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._bind_wheel(canvas)

        top = ttk.Frame(f)
        top.pack(fill="x")
        ttk.Label(top, text="Provider").pack(side="left")
        self.provider_var = tk.StringVar()
        self.provider_box = ttk.Combobox(top, textvariable=self.provider_var, state="readonly", width=42,
                                         values=[p["label"] for p in PRESETS.values()])
        self.provider_box.pack(side="left", padx=8)
        self.provider_box.bind("<<ComboboxSelected>>", self._provider_changed)
        self.provider_note = ttk.Label(f, text="", foreground="#555", wraplength=900, justify="left")
        self.provider_note.pack(fill="x", pady=(4, 8))

        sec_choices = [("ssl", "SSL/TLS"), ("starttls", "STARTTLS"), ("none", "none (testing only)")]
        auth_choices = [("password", "password / app password"), ("oauth2", "OAuth2 (sign in)")]
        groups = [
            ("Receive jobs (IMAP)", [
                Field("Enable email", "mail.enabled", "bool", hint="check the mailbox while the engine is running"),
                Field("Server", "mail.imap.host"), Field("Port", "mail.imap.port", "int"),
                Field("Security", "mail.imap.security", "choice", sec_choices),
                Field("Login", "mail.imap.auth", "choice", auth_choices),
                Field("Username", "mail.imap.username"),
                Field("Password", "mail.imap.password", "secret", secret="imap_password"),
                Field("Check every (s)", "mail.poll_seconds", "int"),
                Field("Mailbox folder", "mail.mailbox"),
                Field("Only unread mail", "mail.only_unseen", "bool", hint="off = track by UID (works even if you read it on your phone first)"),
            ]),
            ("Send results (SMTP)", [
                Field("Server", "mail.smtp.host"), Field("Port", "mail.smtp.port", "int"),
                Field("Security", "mail.smtp.security", "choice", sec_choices),
                Field("Login", "mail.smtp.auth", "choice", auth_choices),
                Field("Username", "mail.smtp.username", hint="blank = same as IMAP"),
                Field("Password", "mail.smtp.password", "secret", secret="smtp_password", hint="blank = same account password"),
                Field("From address", "mail.smtp.from_addr", hint="blank = username"),
            ]),
            ("Microsoft sign-in (OAuth2: Outlook.com, Hotmail, Microsoft 365)", [
                Field("Client ID", "mail.oauth.client_id", hint="from your Entra app registration (see README)"),
                Field("Tenant", "mail.oauth.tenant", hint="consumers (personal) or organizations / tenant id"),
                Field("Scope", "mail.oauth.scope", width=60),
            ]),
            ("Who may send jobs", [
                Field("Allowed senders", "mail.allowed_senders", "lines", hint="one per line: name@x.com or @domain.com"),
                Field("Shared token", "mail.token", hint="optional word that must appear in subject or body"),
                Field("Sender check", "mail.auth_check", "choice", [("off", "off"), ("lenient", "reject only forged mail (SPF/DKIM fail)"), ("strict", "require SPF/DKIM pass")]),
            ]),
            ("Replies", [
                Field("Send replies", "mail.reply.enabled", "bool"),
                Field("Also report errors", "mail.reply.send_errors", "bool"),
                Field("Zip the results", "mail.reply.zip_mode", "choice", [("auto", "when several files / blocked type / large"), ("always", "always"), ("never", "never")]),
                Field("Max attachment (MB)", "mail.reply.max_mb", "int"),
            ]),
        ]
        self.email_forms = []
        for title, fields in groups:
            box = ttk.LabelFrame(f, text=title, padding=10)
            box.pack(fill="x", pady=6)
            form = Form(box, self.settings, self.secrets, fields)
            form.load()
            self.email_forms.append(form)
        self.email_warn = ttk.Label(f, text="", foreground=ERR_RED)
        self.email_warn.pack(anchor="w")
        row = ttk.Frame(f)
        row.pack(fill="x", pady=8)
        ttk.Button(row, text="Save", style="Accent.TButton", command=self._email_save).pack(side="left")
        ttk.Button(row, text="Test IMAP", command=lambda: self._mail_test("imap")).pack(side="left", padx=6)
        ttk.Button(row, text="Test SMTP", command=lambda: self._mail_test("smtp")).pack(side="left")
        ttk.Button(row, text="Sign in with Microsoft…", command=self._oauth).pack(side="left", padx=6)
        self.signin_label = ttk.Label(row, text="")
        self.signin_label.pack(side="left", padx=8)
        ttk.Label(f, text=f"Passwords are stored in: {self.secrets.backend}", foreground="#666").pack(anchor="w")
        cur = self.settings.get("mail.provider", "custom")
        self.provider_var.set(PRESETS.get(cur, PRESETS["custom"])["label"])
        self.provider_note.config(text=PRESETS.get(cur, PRESETS["custom"]).get("note", ""))
        self._update_signin()

    def _bind_wheel(self, canvas: tk.Canvas) -> None:
        def on_wheel(event):
            delta = -1 * (event.delta // 120) if event.delta else (1 if event.num == 5 else -1)
            canvas.yview_scroll(delta, "units")
        canvas.bind_all("<MouseWheel>", on_wheel, add="+")
        canvas.bind_all("<Button-4>", on_wheel, add="+")
        canvas.bind_all("<Button-5>", on_wheel, add="+")

    def _provider_changed(self, _e=None) -> None:
        label = self.provider_var.get()
        key = next((k for k, p in PRESETS.items() if p["label"] == label), "custom")
        preset = PRESETS[key]
        self.settings.set("mail.provider", key)
        self.provider_note.config(text=preset.get("note", ""))
        if "imap" in preset:
            h, p, s = preset["imap"]
            self.settings.set("mail.imap.host", h); self.settings.set("mail.imap.port", p); self.settings.set("mail.imap.security", s)
            self.settings.set("mail.imap.auth", preset["auth"])
            h, p, s = preset["smtp"]
            self.settings.set("mail.smtp.host", h); self.settings.set("mail.smtp.port", p); self.settings.set("mail.smtp.security", s)
            self.settings.set("mail.smtp.auth", preset["auth"])
            for k, v in (preset.get("oauth") or {}).items():
                self.settings.set(f"mail.oauth.{k}", v)
        for form in self.email_forms:
            form.load()

    def _email_save(self) -> bool:
        errors = []
        for form in self.email_forms:
            errors += form.apply()
        if errors:
            messagebox.showerror(APP_NAME, "\n".join(errors))
            return False
        self.settings.save()
        warn = ""
        if self.settings.get("mail.enabled") and not self.settings.get("mail.allowed_senders"):
            warn = "No allowed senders yet: every email will be ignored. Add your address above."
        self.email_warn.config(text=warn)
        self.flash("Email settings saved.")
        self._update_signin()
        return True

    def _update_signin(self) -> None:
        if self.settings.get("mail.imap.auth") == "oauth2":
            self.signin_label.config(text="signed in" if self.engine.tokens.signed_in() else "not signed in",
                                     foreground=OK_GREEN if self.engine.tokens.signed_in() else ERR_RED)
        else:
            self.signin_label.config(text="")

    def _mail_test(self, which: str) -> None:
        if not self._email_save():
            return
        self.flash(f"Testing {which.upper()}…")
        fn = self.engine.test_imap if which == "imap" else self.engine.test_smtp

        def done(res, err):
            if err:
                messagebox.showerror(APP_NAME, f"{which.upper()} test failed:\n\n{err}")
                self.flash(f"{which.upper()} test failed.")
            else:
                messagebox.showinfo(APP_NAME, res)
                self.flash(res)
        self.run_bg(fn, done)

    def _oauth(self) -> None:
        if not self._email_save():
            return
        self.flash("Starting Microsoft sign-in…")

        def on_code(message, start):
            def show():
                try:
                    self.clipboard_clear()
                    self.clipboard_append(start.get("user_code", ""))
                except tk.TclError:
                    pass
                webbrowser.open(start.get("verification_uri", ""))
                self.flash(message + "  (code copied to the clipboard)")
                messagebox.showinfo(APP_NAME, message + "\n\nThe code has been copied to your clipboard. Finish signing in in the browser, "
                                              "then click OK here (this window keeps waiting in the background).")
            self.ui_q.put(show)

        def done(res, err):
            if err:
                messagebox.showerror(APP_NAME, f"Sign-in failed:\n\n{err}")
            self.flash("Signed in." if not err else "Sign-in failed.")
            self._update_signin()
        self.run_bg(lambda: self.engine.oauth_sign_in(on_code), done)

    # ---------------------------------------------------------------------------------------- AI
    def _tab_ai(self) -> None:
        outer = ttk.Frame(self.nb)
        self.nb.add(outer, text="AI")
        canvas = tk.Canvas(outer, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        f = ttk.Frame(canvas, padding=12)
        f.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win = canvas.create_window((0, 0), window=f, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        ttk.Label(f, text="The AI chooses the tool for every job, so keep it enabled. Any OpenAI-compatible server works (LM Studio, llama.cpp, Ollama…).",
                  foreground="#555").pack(anchor="w")
        conn = ttk.LabelFrame(f, text="Connection", padding=10)
        conn.pack(fill="x", pady=6)
        samp = ttk.LabelFrame(f, text="Sampling", padding=10)
        samp.pack(fill="x", pady=6)
        slots = ttk.LabelFrame(f, text="Optional extras (each can be switched on separately)", padding=10)
        slots.pack(fill="x", pady=6)
        self.ai_forms = [
            Form(conn, self.settings, self.secrets, [
                Field("Enable AI", "ai.enabled", "bool"),
                Field("Base URL", "ai.base_url", width=44, hint="LM Studio default: http://localhost:1234/v1"),
                Field("API key", "ai.api_key", hint="LM Studio ignores it"),
                Field("Model", "ai.model", hint="blank = first model the server lists"),
                Field("Connect timeout (s)", "ai.connect_timeout", "int", hint="how long to wait for the server to answer at all"),
                Field("Read timeout (s)", "ai.timeout", "int", hint="7200 = 2 hours, for slow PCs"),
                Field("Stream reply", "ai.stream", "bool"),
            ]),
            Form(samp, self.settings, self.secrets, [
                Field("Temperature", "ai.temperature", "float"), Field("Top P", "ai.top_p", "float"),
                Field("Top K", "ai.top_k", "int"), Field("Max tokens", "ai.max_tokens", "int"),
                Field("JSON mode", "ai.json_mode", "choice", [("off", "off (prompt only; most compatible)"), ("json_object", "json_object"), ("json_schema", "json_schema (LM Studio)")]),
                Field("Extra parameters", "ai.extra", "json", hint='e.g. {"min_p": 0.05, "repeat_penalty": 1.1}', width=44),
            ]),
            Form(slots, self.settings, self.secrets, [
                Field("Clean the email text", "ai.slots.email_clean.mode", "choice", SLOT_MODES),
                Field("Split email into jobs", "ai.slots.job_structure.mode", "choice", SLOT_MODES),
                Field("Write the reply email", "ai.slots.reply_compose.mode", "choice", SLOT_MODES_SIMPLE),
                Field("Explain errors", "ai.slots.error_explain.mode", "choice", SLOT_MODES_SIMPLE),
            ]),
        ]
        for form in self.ai_forms:
            form.load()
        ttk.Label(f, text="The prompt that makes the decision is prompts/decide_tool.json (editable). The switches above are optional extras on top of the decision.",
                  foreground="#555", wraplength=900, justify="left").pack(anchor="w", pady=4)
        row = ttk.Frame(f)
        row.pack(fill="x", pady=6)
        ttk.Button(row, text="Save", style="Accent.TButton", command=self._ai_save).pack(side="left")
        ttk.Button(row, text="Test connection / list models", command=self._ai_test).pack(side="left", padx=6)
        ttk.Button(row, text="Open prompts folder", command=lambda: open_folder(self.engine.paths.prompts)).pack(side="left")
        self.ai_label = ttk.Label(row, text="", foreground="#666")
        self.ai_label.pack(side="left", padx=8)
        try_box = ttk.LabelFrame(f, text="Try the email cleaner", padding=10)
        try_box.pack(fill="x", pady=8)
        ttk.Label(try_box, text="Subject").grid(row=0, column=0, sticky="w")
        self.ai_subject = tk.StringVar(value="Fwd: logo")
        ttk.Entry(try_box, textvariable=self.ai_subject, width=60).grid(row=0, column=1, sticky="we", pady=2)
        ttk.Label(try_box, text="Body").grid(row=1, column=0, sticky="nw")
        self.ai_body = tk.Text(try_box, height=5, width=60, wrap="word", relief="solid", borderwidth=1)
        self.ai_body.grid(row=1, column=1, sticky="we", pady=2)
        self.ai_body.insert("1.0", "Hi team,\n\ncould you turn the attached logo into an icon? 64 and 128 px please.\n\nThanks!\nSent from my phone")
        try_box.columnconfigure(1, weight=1)
        ttk.Button(try_box, text="Clean with the AI", command=self._ai_try).grid(row=2, column=1, sticky="w", pady=4)
        self.ai_try_out = tk.Text(try_box, height=4, wrap="word", state="disabled", relief="solid", borderwidth=1)
        self.ai_try_out.grid(row=3, column=0, columnspan=2, sticky="we")

    def _ai_save(self) -> bool:
        errors = []
        for form in self.ai_forms:
            errors += form.apply()
        if errors:
            messagebox.showerror(APP_NAME, "\n".join(errors))
            return False
        self.engine.llm._model_cache = ""
        self.settings.save()
        self.flash("AI settings saved.")
        return True

    def _ai_test(self) -> None:
        if not self._ai_save():
            return
        self.ai_label.config(text="connecting…", foreground="#666")

        def done(models, err):
            if err:
                self.ai_label.config(text=str(err)[:160], foreground=ERR_RED)
            else:
                self.ai_label.config(text=f"connected - {len(models)} model(s): " + ", ".join(models[:4]), foreground=OK_GREEN)
        self.run_bg(self.engine.llm.list_models, done)

    def _ai_try(self) -> None:
        if not self._ai_save():
            return
        subject, body = self.ai_subject.get(), self.ai_body.get("1.0", "end")
        self._set_text(self.ai_try_out, "Waiting for the model…")
        slot = self.settings.get("ai.slots.email_clean", {})

        def work():
            data, _raw = self.engine.llm.run_task(slot.get("task", "clean_email"), {"subject": subject, "body": body, "files": "logo.png"},
                                                  slot.get("overrides"), expect_json=True)
            return data

        def done(res, err):
            self._set_text(self.ai_try_out, f"Error: {err}" if err else json.dumps(res, indent=2, ensure_ascii=False))
        self.run_bg(work, done)

    def _set_text(self, widget: tk.Text, text: str) -> None:
        widget.config(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.config(state="disabled")

    # ---------------------------------------------------------------------------------------- settings
    def _tab_settings(self) -> None:
        f = ttk.Frame(self.nb, padding=12)
        self.nb.add(f, text="Settings")
        a = ttk.LabelFrame(f, text="Decision making (the AI)", padding=10)
        a.pack(fill="x", pady=6)
        b = ttk.LabelFrame(f, text="Incoming mail & files", padding=10)
        b.pack(fill="x", pady=6)
        c = ttk.LabelFrame(f, text="Jobs", padding=10)
        c.pack(fill="x", pady=6)
        self.general_forms = [
            Form(a, self.settings, self.secrets, [
                Field("Retries on a bad answer", "decider.llm_repairs", "int", hint="a rejected answer is sent back to the AI to fix"),
                Field("AI server down: wait (s)", "general.ai_retry_seconds", "int", hint="the job waits, then tries again"),
                Field("AI server down: max waits", "general.ai_retry_limit", "int", hint="60 waits of 60 s = 1 hour, then the sender gets an error"),
            ]),
            Form(b, self.settings, self.secrets, [
                Field("Unpack archives automatically", "ingest.auto_extract", "bool"),
                Field("Ignore signature pictures", "ingest.ignore_signature_images", "bool"),
                Field("Max instruction length", "ingest.max_text_chars", "int"),
                Field("Max attachment (MB)", "ingest.max_attachment_mb", "int"),
                Field("Max total attachments (MB)", "ingest.max_total_mb", "int"),
                Field("Archive: max files", "ingest.archive.max_files", "int"),
                Field("Archive: max unpacked (MB)", "ingest.archive.max_total_mb", "int"),
                Field("Archive: nesting depth", "ingest.archive.max_depth", "int"),
            ]),
            Form(c, self.settings, self.secrets, [
                Field("Look for jobs every (s)", "general.dispatch_seconds", "int"),
                Field("Tool time limit (s)", "general.tool_timeout", "int"),
                Field("Retries after a crash", "general.max_attempts", "int"),
                Field("Keep job files (days)", "general.retention_days", "int"),
                Field("Confirmation timeout (h)", "general.confirm_timeout_hours", "int"),
            ]),
        ]
        for form in self.general_forms:
            form.load()
        row = ttk.Frame(f)
        row.pack(fill="x", pady=8)
        ttk.Button(row, text="Save", style="Accent.TButton", command=self._general_save).pack(side="left")
        ttk.Button(row, text="Open app folder", command=lambda: open_folder(self.engine.paths.home)).pack(side="left", padx=6)
        ttk.Label(f, text=f"App folder: {self.engine.paths.home}", foreground="#666").pack(anchor="w")

    def _general_save(self) -> None:
        errors = []
        for form in self.general_forms:
            errors += form.apply()
        if errors:
            messagebox.showerror(APP_NAME, "\n".join(errors))
            return
        self.settings.save()
        self.flash("Settings saved.")

    # ---------------------------------------------------------------------------------------- logs
    def _tab_logs(self) -> None:
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="Logs")
        left = ttk.Frame(f)
        left.pack(side="left", fill="y")
        ttk.Label(left, text="Job logs (newest first)").pack(anchor="w")
        self.job_logs_list = tk.Listbox(left, width=26, height=26, exportselection=False)
        self.job_logs_list.pack(fill="y", expand=True)
        self.job_logs_list.bind("<<ListboxSelect>>", self._show_job_log)
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=4)
        ttk.Button(btns, text="Refresh", command=self._load_logs).pack(side="left")
        ttk.Button(btns, text="Open folder", command=lambda: open_folder(self.engine.paths.logs)).pack(side="left", padx=4)
        right = ttk.Frame(f)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        ttk.Label(right, text="Log").pack(anchor="w")
        self.log_view = tk.Text(right, wrap="none", state="disabled", relief="solid", borderwidth=1, font=("TkFixedFont", 9))
        self.log_view.pack(fill="both", expand=True)
        self._load_logs()

    def _load_logs(self) -> None:
        folder = self.engine.paths.job_logs
        names = sorted((n for n in os.listdir(folder) if n.endswith(".log")), reverse=True)[:100] if os.path.isdir(folder) else []
        self.job_logs_list.delete(0, "end")
        self.job_logs_list.insert("end", "(application log)")
        for n in names:
            self.job_logs_list.insert("end", n[:-4])
        self.job_logs_list.selection_set(0)
        self._show_job_log()

    def _show_job_log(self, _e=None) -> None:
        sel = self.job_logs_list.curselection()
        if not sel:
            return
        name = self.job_logs_list.get(sel[0])
        path = self.engine.paths.app_log if sel[0] == 0 else os.path.join(self.engine.paths.job_logs, name + ".log")
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()[-60000:]
        except OSError as exc:
            text = f"(cannot read: {exc})"
        self._set_text(self.log_view, text)
        self.log_view.see("end")


def run_gui(engine) -> None:
    if sys.platform.startswith("win"):   # crisp text on high-DPI screens
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:  # noqa: BLE001
            pass
    app = App(engine)
    app.mainloop()
