"""Tool configs (configs/*.json), argument validation and safe execution.

A config file may hold one tool object, a list of tools, or {"system": "...", "tools": [...]}.
Tool fields:
  name, description, parameters (JSON schema), accepts [".png", ...] or ["*"], files: none|per_file|all_files,
  type: "exe" (default) | "builtin", builtin: <name>, exec: "prog" or {"windows":..,"darwin":..,"linux":..},
  args: ["--in", "{input}", ...], timeout, enabled, needs_confirmation, allowed_flags, examples, allow_path.
Commands are always run as an argument list with shell=False, so text from an email can never become a command.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field

from .util import ext_of


class ToolConfigError(Exception):
    pass


class ToolError(Exception):
    """A tool ran but failed (message is safe to show to the sender)."""


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    accepts: list = field(default_factory=list)
    files: str = "per_file"
    type: str = "exe"
    builtin: str = ""
    exec: object = ""
    args: list = field(default_factory=list)
    timeout: int = 0
    enabled: bool = True
    needs_confirmation: bool = False
    allowed_flags: list = field(default_factory=list)
    examples: list = field(default_factory=list)
    allow_path: bool = False
    source: str = ""

    def accepts_ext(self, ext: str) -> bool:
        if not self.accepts:
            return False
        return "*" in self.accepts or ext.lower() in {a.lower() for a in self.accepts}

    def schema(self) -> dict:
        params = json.loads(json.dumps(self.parameters))
        if self.allowed_flags:
            params.setdefault("properties", {})["extra_args"] = {
                "type": "string", "description": "optional extra flags, allowed: " + " ".join(self.allowed_flags)}
        return {"name": self.name, "description": self.description, "parameters": params}


@dataclass
class ToolResult:
    ok: bool
    message: str = ""
    outputs: list = field(default_factory=list)   # absolute paths
    skipped: list = field(default_factory=list)   # file names that could not be handled
    errors: list = field(default_factory=list)


_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _platform_key() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


class ToolRegistry:
    def __init__(self, configs_dir: str, tools_dir: str, builtin_names=lambda: set()):
        self.configs_dir = configs_dir
        self.tools_dir = tools_dir
        self._builtin_names = builtin_names
        self.tools: dict[str, Tool] = {}
        self.errors: list[tuple[str, str]] = []
        self.system_note = ""
        self._signature = None

    # -- loading -------------------------------------------------------------------------------------
    def _scan_signature(self):
        sig = []
        for path in sorted(glob.glob(os.path.join(self.configs_dir, "*.json"))):
            try:
                st = os.stat(path)
                sig.append((path, st.st_mtime_ns, st.st_size))
            except OSError:
                pass
        return tuple(sig)

    def reload_if_changed(self) -> bool:
        sig = self._scan_signature()
        if sig == self._signature:
            return False
        self.load_all()
        self._signature = sig
        return True

    def load_all(self) -> None:
        tools: dict[str, Tool] = {}
        errors: list[tuple[str, str]] = []
        system = ""
        for path in sorted(glob.glob(os.path.join(self.configs_dir, "*.json"))):
            fname = os.path.basename(path)
            if fname.startswith("_"):
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                errors.append((fname, f"cannot read: {exc}"))
                continue
            if isinstance(data, dict) and "tools" in data:
                entries = data["tools"]
                if isinstance(data.get("system"), str) and data["system"].strip():
                    system = data["system"].strip()
            elif isinstance(data, list):
                entries = data
            elif isinstance(data, dict) and "name" in data:
                entries = [data]
            else:
                errors.append((fname, "expected a tool object, a list of tools, or {\"tools\": [...]}"))
                continue
            if not isinstance(entries, list):
                errors.append((fname, "'tools' must be a list"))
                continue
            for entry in entries:
                try:
                    tool = self._parse(entry, fname)
                except ToolConfigError as exc:
                    label = entry.get("name", "?") if isinstance(entry, dict) else "?"
                    errors.append((fname, f"tool '{label}': {exc}"))
                    continue
                if tool.name in tools:
                    errors.append((fname, f"tool '{tool.name}' is already defined in {tools[tool.name].source}; skipped"))
                    continue
                tools[tool.name] = tool
        self.tools, self.errors, self.system_note = tools, errors, system

    def _parse(self, entry, fname: str) -> Tool:
        if not isinstance(entry, dict):
            raise ToolConfigError("entry is not an object")
        name = entry.get("name", "")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ToolConfigError("'name' must be letters, digits and underscores")
        desc = str(entry.get("description", "")).strip()
        if not desc:
            raise ToolConfigError("'description' is required (it is what the AI reads to choose the tool)")
        params = entry.get("parameters") or {"type": "object", "properties": {}}
        if not isinstance(params, dict) or params.get("type", "object") != "object":
            raise ToolConfigError("'parameters' must be a JSON-schema object")
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        ttype = entry.get("type", "builtin" if entry.get("builtin") else "exe")
        if ttype not in ("exe", "builtin"):
            raise ToolConfigError("'type' must be 'exe' or 'builtin'")
        if "command" in entry and "exec" not in entry:
            raise ToolConfigError("legacy 'command' strings are not supported (they would run through a shell); use 'exec' and 'args'")
        if ttype == "builtin":
            if entry.get("builtin") not in self._builtin_names():
                raise ToolConfigError(f"unknown builtin '{entry.get('builtin')}'")
        else:
            if not entry.get("exec"):
                raise ToolConfigError("'exec' is required for external tools")
        files = entry.get("files")
        accepts = [str(a).lower() for a in entry.get("accepts", [])]
        if files is None:
            files = "per_file" if accepts else "none"
        if files not in ("none", "per_file", "all_files"):
            raise ToolConfigError("'files' must be none, per_file or all_files")
        if files != "none" and not accepts:
            accepts = ["*"]
        args = entry.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise ToolConfigError("'args' must be a list of strings")
        return Tool(
            name=name, description=desc, parameters=params, accepts=accepts, files=files, type=ttype,
            builtin=entry.get("builtin", ""), exec=entry.get("exec", ""), args=args,
            timeout=int(entry.get("timeout", 0) or 0), enabled=bool(entry.get("enabled", True)),
            needs_confirmation=bool(entry.get("needs_confirmation", False)),
            allowed_flags=[str(f) for f in entry.get("allowed_flags", [])],
            examples=entry.get("examples", []) if isinstance(entry.get("examples", []), list) else [],
            allow_path=bool(entry.get("allow_path", False)), source=fname,
        )

    # -- selection -----------------------------------------------------------------------------------
    def candidates(self, file_names: list[str]) -> list[Tool]:
        """Enabled tools that make sense for this job: file tools need a matching file; text-only tools need no files."""
        exts = {ext_of(n) for n in file_names}
        out = []
        for tool in self.tools.values():
            if not tool.enabled:
                continue
            if not file_names:
                if tool.files == "none":
                    out.append(tool)
            elif tool.files != "none" and any(tool.accepts_ext(e) for e in exts):
                out.append(tool)
        return out


# -------------------------------------------------------------------------------------------------------
# argument validation (small JSON-schema subset)
# -------------------------------------------------------------------------------------------------------
def _coerce(value, spec: dict):
    typ = spec.get("type")
    if typ == "integer":
        if isinstance(value, bool):
            raise ValueError("expected an integer")
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            return int(value)
        if isinstance(value, int):
            return value
        raise ValueError("expected an integer")
    if typ == "number":
        if isinstance(value, bool):
            raise ValueError("expected a number")
        if isinstance(value, (int, float)):
            return value
        return float(value)
    if typ == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in ("true", "yes", "1", "on"):
            return True
        if isinstance(value, str) and value.strip().lower() in ("false", "no", "0", "off"):
            return False
        raise ValueError("expected true or false")
    if typ == "string" or typ is None:
        if isinstance(value, (dict, list)):
            raise ValueError("expected text")
        return str(value)
    return value


def validate_arguments(tool: Tool, args: dict) -> tuple[dict, list[str]]:
    props = tool.schema()["parameters"].get("properties", {})
    required = tool.parameters.get("required", [])
    errors: list[str] = []
    clean: dict = {}
    args = args if isinstance(args, dict) else {}
    for key, value in args.items():
        if key not in props:
            continue  # ignore parameters the tool does not define
        spec = props[key]
        try:
            value = _coerce(value, spec)
        except (ValueError, TypeError) as exc:
            errors.append(f"'{key}': {exc}")
            continue
        if "enum" in spec:
            match = [e for e in spec["enum"] if str(e).lower() == str(value).lower()]
            if not match:
                errors.append(f"'{key}': must be one of {spec['enum']}")
                continue
            value = match[0]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in spec and value < spec["minimum"]:
                errors.append(f"'{key}': must be >= {spec['minimum']}")
                continue
            if "maximum" in spec and value > spec["maximum"]:
                errors.append(f"'{key}': must be <= {spec['maximum']}")
                continue
        if isinstance(value, str):
            if "maxLength" in spec and len(value) > spec["maxLength"]:
                errors.append(f"'{key}': too long")
                continue
            if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
                errors.append(f"'{key}': does not match the required pattern")
                continue
        clean[key] = value
    for key, spec in props.items():
        if key not in clean and "default" in spec:
            clean[key] = spec["default"]
    for key in required:
        if key not in clean:
            errors.append(f"'{key}' is required")
    if "extra_args" in clean:
        try:
            clean["extra_args"] = check_extra_args(tool, str(clean["extra_args"]))
        except ValueError as exc:
            errors.append(f"'extra_args': {exc}")
            clean.pop("extra_args", None)
    return clean, errors


def check_extra_args(tool: Tool, text: str) -> list[str]:
    """Validate free-form flags against the tool's allowlist. Returns the tokens."""
    if not text.strip():
        return []
    if not tool.allowed_flags:
        raise ValueError("this tool takes no extra flags")
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError(str(exc))
    allowed = set(tool.allowed_flags)
    for tok in tokens:
        if tok.startswith("-"):
            if tok.split("=", 1)[0] not in allowed:
                raise ValueError(f"flag {tok.split('=', 1)[0]} is not allowed")
            value = tok.split("=", 1)[1] if "=" in tok else ""
        else:
            value = tok
        if value and (("/" in value) or ("\\" in value) or value.startswith("~") or ".." in value):
            raise ValueError("values may not look like file paths")
    return tokens


# -------------------------------------------------------------------------------------------------------
# running external tools
# -------------------------------------------------------------------------------------------------------
def resolve_program(tool: Tool, tools_dir: str) -> list[str]:
    spec = tool.exec
    if isinstance(spec, dict):
        spec = spec.get(_platform_key()) or spec.get("any") or spec.get("default")
        if not spec:
            raise ToolError(f"tool '{tool.name}' has no program for {_platform_key()}")
    parts = list(spec) if isinstance(spec, list) else [spec]
    prog, extra = parts[0], parts[1:]
    candidates = [prog] if os.path.isabs(prog) else [os.path.join(tools_dir, prog)]
    if sys.platform.startswith("win") and not prog.lower().endswith((".exe", ".bat", ".cmd")):
        candidates += [c + ".exe" for c in list(candidates)]
    for cand in candidates:
        if os.path.isfile(cand):
            if not os.path.isabs(prog):
                real, root = os.path.realpath(cand), os.path.realpath(tools_dir)
                if not (real == root or real.startswith(root + os.sep)):
                    raise ToolError(f"program for '{tool.name}' is outside the tools folder")
            return [os.path.abspath(cand)] + extra
    if tool.allow_path:
        found = shutil.which(prog)
        if found:
            return [found] + extra
    raise ToolError(f"program '{prog}' for tool '{tool.name}' was not found in the tools folder")


def expand_args(tool: Tool, values: dict, multi: dict) -> list[str]:
    """Fill {placeholders}. An element that is exactly {inputs} or {extra_args} expands to several arguments."""
    out: list[str] = []
    for template in tool.args:
        if template == "{inputs}":
            out.extend(multi.get("inputs", []))
            continue
        if template == "{extra_args}":
            out.extend(multi.get("extra_args", []))
            continue

        def repl(m):
            key = m.group(1)
            if key not in values:
                raise ToolError(f"tool '{tool.name}' uses unknown placeholder {{{key}}}")
            val = values[key]
            return ("true" if val else "false") if isinstance(val, bool) else str(val)

        out.append(re.sub(r"\{(\w+)\}", repl, template))
    return out


def snapshot(folder: str) -> dict:
    snap = {}
    for root, _dirs, files in os.walk(folder):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.stat(p)
                snap[p] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    return snap


def run_external(tool: Tool, tools_dir: str, args: dict, input_files: list[str], out_dir: str, job_id: str,
                 default_timeout: int, log) -> tuple[bool, str]:
    program = resolve_program(tool, tools_dir)
    timeout = tool.timeout or default_timeout
    values = {k: v for k, v in args.items() if k != "extra_args"}
    values.update(output_dir=out_dir, job_id=job_id, tools_dir=tools_dir)
    if input_files:
        first = input_files[0]
        values.update(input=first, input_dir=os.path.dirname(first), name=os.path.basename(first),
                      stem=os.path.splitext(os.path.basename(first))[0], ext=ext_of(first).lstrip("."))
    multi = {"inputs": list(input_files), "extra_args": args.get("extra_args", [])}
    argv = program + expand_args(tool, values, multi)
    log.info("run: " + " ".join(shlex.quote(a) for a in argv))
    kwargs = {}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(argv, cwd=out_dir, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout} s"
    except OSError as exc:
        return False, f"could not start: {exc}"
    stdout = proc.stdout.decode("utf-8", "replace").strip()
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if stdout:
        log.info("stdout: " + stdout[-1500:])
    if stderr:
        log.info("stderr: " + stderr[-1500:])
    if proc.returncode != 0:
        tail = (stderr or stdout or "no output")[-300:]
        return False, f"exit code {proc.returncode}: {tail}"
    last = stdout.splitlines()[-1] if stdout else "done"
    try:  # tools may print a JSON status line: {"ok": true, "message": "..."}
        obj = json.loads(last)
        if isinstance(obj, dict):
            if obj.get("ok") is False:
                return False, str(obj.get("message") or obj.get("error") or "tool reported failure")
            last = str(obj.get("message") or "done")
    except json.JSONDecodeError:
        pass
    return True, last[:300]


@dataclass
class BuiltinContext:
    job_id: str
    args: dict
    inputs: list
    out_dir: str
    log: object
    limits: object = None

    @property
    def input(self) -> str:
        return self.inputs[0] if self.inputs else ""


def run_tool(tool: Tool, args: dict, job_files: list[dict], out_dir: str, job_id: str, paths_tools_dir: str,
             default_timeout: int, log, builtins: dict, limits=None) -> ToolResult:
    """job_files: [{'abs': path, 'name': name}, ...]"""
    os.makedirs(out_dir, exist_ok=True)
    before = snapshot(out_dir)
    result = ToolResult(ok=True)
    messages: list[str] = []
    if tool.files == "none":
        work = [[]]
    else:
        matching = [f for f in job_files if tool.accepts_ext(ext_of(f["name"]))]
        result.skipped = [f["name"] for f in job_files if not tool.accepts_ext(ext_of(f["name"]))]
        if not matching:
            return ToolResult(ok=False, message="none of the attached files can be handled by this tool", skipped=result.skipped)
        work = [[f["abs"]] for f in matching] if tool.files == "per_file" else [[f["abs"] for f in matching]]
    failures = 0
    for group in work:
        label = os.path.basename(group[0]) if len(group) == 1 else f"{len(group)} files"
        try:
            if tool.type == "builtin":
                fn = builtins[tool.builtin]
                msg = fn(BuiltinContext(job_id=job_id, args=args, inputs=group, out_dir=out_dir, log=log, limits=limits))
                ok = True
            else:
                ok, msg = run_external(tool, paths_tools_dir, args, group, out_dir, job_id, default_timeout, log)
        except ToolError as exc:
            ok, msg = False, str(exc)
        except Exception as exc:  # noqa: BLE001 - a crashing builtin must not kill the app
            log.error(f"{tool.name} crashed on {label}: {exc!r}")
            ok, msg = False, f"internal error: {exc}"
        if ok:
            messages.append(f"{label}: {msg}" if label and len(work) > 1 else str(msg))
        else:
            failures += 1
            result.errors.append(f"{label}: {msg}" if label else str(msg))
            log.warning(f"{tool.name} failed on {label}: {msg}")
    after = snapshot(out_dir)
    result.outputs = sorted(p for p, sig in after.items() if before.get(p) != sig)
    result.ok = failures < len(work) and bool(result.outputs or tool.files == "none")
    if failures and failures < len(work):
        result.message = f"{len(work) - failures} of {len(work)} done; {failures} failed"
    elif failures:
        result.message = result.errors[0] if len(result.errors) == 1 else f"all {failures} failed"
    else:
        result.message = messages[0] if len(messages) == 1 else f"{len(messages)} done"
    if result.ok is False and not failures:
        result.message = "the tool finished but produced no output files"
    return result
