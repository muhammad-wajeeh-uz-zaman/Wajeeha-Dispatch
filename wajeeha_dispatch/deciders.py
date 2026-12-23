"""The decider: the AI chooses a tool + arguments for a job.

The answer is never executed directly: the tool must exist (and fit the attached files) and the arguments are
validated against the tool's schema. A rejected answer is sent back to the AI to fix, up to decider.llm_repairs times.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from .llm import LLMClient, LLMError, LLMUnavailable, parse_json_loose
from .tools import Tool, validate_arguments


@dataclass
class Decision:
    tool: str | None
    arguments: dict = field(default_factory=dict)
    confidence: float | None = None
    reasoning: str = ""
    source: str = "ai"
    note: str = ""
    raw: object = None


@dataclass
class ChainResult:
    decision: Decision | None
    tool: Tool | None
    arguments: dict
    trace: list
    unavailable: str = ""     # set when the AI server could not be reached (the job should wait and retry)
    disabled: bool = False    # set when the AI component is switched off


class BadAnswer(Exception):
    """The model answered, but not with usable JSON."""

    def __init__(self, raw: str, message: str):
        super().__init__(message)
        self.raw = raw
        self.message = message


class LLMDecider:
    name = "ai"

    def __init__(self, client: LLMClient):
        self.client = client

    def available(self) -> tuple[bool, str]:
        if not self.client.enabled():
            return False, "the AI component is switched off (AI tab -> Enable AI)"
        return True, ""

    @staticmethod
    def tools_json(tools: list[Tool]) -> str:
        entries = []
        for t in tools:
            entry = t.schema()
            if t.examples:
                entry["examples"] = t.examples[:4]
            entries.append(entry)
        return json.dumps(entries, ensure_ascii=False, indent=1)

    def decide(self, text: str, tools: list[Tool], files: list[str], repair: tuple[str, list[str]] | None = None) -> Decision:
        variables = {"tools": self.tools_json(tools), "text": text, "files": ", ".join(files) or "none"}
        extra = None
        if repair:
            prev, errors = repair
            extra = [
                {"role": "assistant", "content": prev},
                {"role": "user", "content": "That answer was rejected: " + "; ".join(errors) +
                 ". Answer again with ONLY the corrected JSON object."},
            ]
        reply = self.client.run_task("decide_tool", variables, extra_messages=extra)
        try:
            data = parse_json_loose(reply)
        except LLMError:
            raise BadAnswer(reply, "the answer was not valid JSON")
        if not isinstance(data, dict):
            raise BadAnswer(reply, "the answer must be a JSON object")
        tool = data.get("tool")
        if isinstance(tool, str) and tool.strip().lower() in ("", "null", "none"):
            tool = None
        args = data.get("arguments") or {}
        conf = data.get("confidence")
        try:
            conf = float(conf) if conf is not None else None
        except (TypeError, ValueError):
            conf = None
        return Decision(tool=tool, arguments=args if isinstance(args, dict) else {}, confidence=conf,
                        reasoning=str(data.get("reasoning") or ""), source="ai", raw=reply,
                        note="" if tool else "the AI found no matching tool")


def choose_tool(decider: LLMDecider, text: str, candidates: list[Tool], files: list[str], repairs: int = 2) -> ChainResult:
    by_name = {t.name: t for t in candidates}
    trace: list[str] = []
    ok, why = decider.available()
    if not ok:
        return ChainResult(None, None, {}, [f"ai: unavailable ({why})"], disabled=True)
    repair = None
    for attempt in range(1 + max(0, repairs)):
        try:
            dec = decider.decide(text, candidates, files, repair)
        except LLMUnavailable as exc:
            trace.append(f"ai: server not reachable - {exc}")
            return ChainResult(None, None, {}, trace, unavailable=str(exc))
        except BadAnswer as exc:
            trace.append(f"ai: rejected answer ({exc.message})")
            repair = (exc.raw, [exc.message + "; reply with ONLY one JSON object"])
            continue
        except LLMError as exc:
            trace.append(f"ai: error - {exc}")
            break
        if dec.tool is None:
            trace.append(f"ai: no match ({dec.note})" + (f" - {dec.reasoning}" if dec.reasoning else ""))
            break
        tool = by_name.get(dec.tool)
        if tool is None:
            errs = [f"tool '{dec.tool}' does not exist or cannot handle the attached files; choose one of {sorted(by_name)}"]
        else:
            clean, errs = validate_arguments(tool, dec.arguments)
            if not errs:
                conf = f", confidence {dec.confidence:.2f}" if dec.confidence is not None else ""
                trace.append(f"ai: chose {tool.name}{conf}" + (f" - {dec.reasoning}" if dec.reasoning else ""))
                return ChainResult(dec, tool, clean, trace)
        trace.append(f"ai: rejected answer ({'; '.join(errs)})")
        repair = (dec.raw if isinstance(dec.raw, str) else json.dumps({"tool": dec.tool, "arguments": dec.arguments}), errs)
    return ChainResult(None, None, {}, trace)
