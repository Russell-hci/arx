"""`arx-codex`: run the Codex CLI behind the same command line and stream-json that arx uses
for `claude -p`, so every arx agent (workers, judges, btw, intake) can run on Codex unchanged.

Understood claude flags: -p PROMPT, --output-format json|stream-json, --model, --effort,
--resume ID, --permission-mode, --allowedTools/--tools (read-only when no edit/bash tool is
allowed), --append-system-prompt / --system-prompt (prepended to the prompt), --add-dir,
--json-schema (-> --output-schema). Everything else is accepted and ignored.

The provider comes from the environment arx sets (providers.env): ARX_CODEX_BASE_URL,
ARX_PROVIDER_KEY (read by Codex through `env_key`, never written to disk) and
ARX_CODEX_MODELS (arx alias -> Codex model).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time

HELP = ("arx-codex: claude-compatible front end for `codex exec`.\n"
        "  -p --output-format --model --effort --resume --permission-mode --allowedTools --tools\n"
        "  --append-system-prompt --system-prompt --add-dir --json-schema --max-turns\n")
VALUE_FLAGS = {"-p", "--print", "--output-format", "--model", "--effort", "--resume", "--permission-mode",
               "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools", "--tools",
               "--append-system-prompt", "--system-prompt", "--add-dir", "--json-schema", "--max-turns",
               "--max-budget-usd", "--fallback-model", "--settings", "--setting-sources", "--plugin-dir",
               "--advisor", "--mcp-config", "--agents", "--input-format"}
EFFORTS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}
WRITE_TOOLS = {"bash", "edit", "write", "multiedit", "notebookedit"}
# Codex features arx agents never use. Each adds tool definitions or instructions to every
# request (a bare "say OK" cost ~60K input tokens with them on).
LEAN_OFF = ("apps", "browser_use", "browser_use_external", "computer_use", "image_generation", "in_app_browser",
            "plugins", "plugin_sharing", "multi_agent", "goals", "hooks", "personality", "tool_suggest",
            "skill_mcp_dependency_install", "tool_call_mcp_elicitation", "fast_mode", "guardian_approval")
CODEX_HOME = os.path.expanduser("~/.arx/codex-home")   # no global AGENTS.md, skills or plugins


def parse(argv: list[str]) -> dict:
    o: dict = {"add_dirs": [], "system": []}
    i = 0
    while i < len(argv):
        a = argv[i]
        if "=" in a and a.startswith("--") and a.split("=", 1)[0] in VALUE_FLAGS:
            a, v = a.split("=", 1)
            argv = argv[:i] + [a, v] + argv[i + 1:]
        if a in VALUE_FLAGS:
            v = argv[i + 1] if i + 1 < len(argv) else ""
            i += 2
            if a in ("-p", "--print"):
                o["prompt"] = v
            elif a == "--add-dir":
                o["add_dirs"].append(v)
            elif a in ("--append-system-prompt", "--system-prompt"):
                o["system"].append(v)
            else:
                o[a.lstrip("-").replace("-", "_").lower()] = v
            continue
        if a in ("-h", "--help"):
            o["help"] = True
        elif not a.startswith("-") and "prompt" not in o:
            o["prompt"] = a
        i += 1
    return o


def read_only(o: dict) -> bool:
    tools = o.get("tools")
    if tools is not None:
        names = {t.strip().lower() for t in tools.replace(" ", ",").split(",") if t.strip()}
        return not (names & WRITE_TOOLS)
    allowed = o.get("allowedtools")
    if allowed:
        names = {t.strip().split("(")[0].lower() for t in allowed.split(",") if t.strip()}
        return not (names & WRITE_TOOLS)
    return False


def codex_cmd(o: dict, schema_file: str | None) -> list[str]:
    base = os.environ.get("ARX_CODEX_BASE_URL", "")
    models = json.loads(os.environ.get("ARX_CODEX_MODELS") or "{}")
    alias = (o.get("model") or "").strip()
    model = models.get(alias) or (alias if alias and alias not in ("opus", "sonnet", "haiku", "fable") else
                                  models.get("", ""))
    cmd = ["codex", "exec"]
    if o.get("resume"):
        cmd += ["resume", o["resume"]]
    cmd += ["--json", "--skip-git-repo-check", "--ignore-user-config"]
    for feat in LEAN_OFF:
        cmd += ["--disable", feat]
    if base:
        cmd += ["-c", 'model_provider="arx"', "-c", 'model_providers.arx.name="arx relay"',
                "-c", f"model_providers.arx.base_url={json.dumps(base)}",
                "-c", 'model_providers.arx.wire_api="responses"',
                "-c", 'model_providers.arx.env_key="ARX_PROVIDER_KEY"',
                "-c", "model_providers.arx.requires_openai_auth=false",
                # settings that keep relays working: no websockets (otherwise Codex hangs after
                # turn.started), and no server-side response storage
                "-c", "model_providers.arx.supports_websockets=false",
                "-c", f"model_providers.arx.model_catalog_url={json.dumps(base.rstrip('/') + '/models')}",
                "-c", "features.api_key_model_discovery=true",
                "-c", "disable_response_storage=true"]
    if model:
        cmd += ["-m", model]
    if o.get("effort") in EFFORTS:
        cmd += ["-c", f'model_reasoning_effort="{EFFORTS[o["effort"]]}"']
    if not o.get("resume"):   # resume keeps the session's sandbox and directory
        if read_only(o):
            cmd += ["-s", "read-only"]
        elif o.get("permission_mode") == "bypassPermissions":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            cmd += ["-s", "workspace-write", "-c", "sandbox_workspace_write.network_access=true"]
        for d in o["add_dirs"]:
            cmd += ["--add-dir", d]
    if schema_file:
        cmd += ["--output-schema", schema_file]
    prompt = o.get("prompt", "")
    if o["system"] and not o.get("resume"):
        prompt = "\n\n".join(o["system"]) + "\n\n---\n\n" + prompt
    return cmd + [prompt]


class Translator:
    """Codex JSONL events -> claude stream-json events."""

    def __init__(self, model: str, stream: bool):
        self.model, self.stream = model or "codex", stream
        self.session, self.turns, self.text = "", 0, ""
        self.usage = {"input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
        self.error = ""
        self.t0 = time.time()

    def out(self, ev: dict) -> None:
        if self.stream:
            sys.stdout.write(json.dumps(ev) + "\n")
            sys.stdout.flush()

    def assistant(self, content: list) -> None:
        self.turns += 1
        u = {"input_tokens": self.usage["input_tokens"], "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0, "output_tokens": 0}
        self.out({"type": "assistant", "session_id": self.session,
                  "message": {"id": f"codex-{self.turns}", "role": "assistant", "model": self.model,
                              "content": content, "usage": u}})

    def feed(self, ev: dict) -> None:
        t = ev.get("type", "")
        if t == "thread.started":
            self.session = ev.get("thread_id", "")
            self.out({"type": "system", "subtype": "init", "session_id": self.session, "model": self.model})
        elif t == "item.completed":
            it = ev.get("item") or {}
            kind = it.get("type") or it.get("item_type")
            if kind in ("agent_message", "assistant_message"):
                self.text = it.get("text", "")
                self.assistant([{"type": "text", "text": self.text}])
            elif kind == "command_execution":
                self.assistant([{"type": "tool_use", "id": it.get("id", ""), "name": "Bash",
                                 "input": {"command": it.get("command", "")}}])
                self.out({"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": it.get("id", ""),
                     "is_error": it.get("exit_code") not in (0, None),     # for arx's error-loop detector
                     "content": str(it.get("aggregated_output", ""))[-2000:]}]}})
            elif kind == "file_change":
                for ch in it.get("changes") or [{}]:
                    self.assistant([{"type": "tool_use", "id": it.get("id", ""), "name": "Edit",
                                     "input": {"file_path": ch.get("path", "")}}])
            elif kind == "web_search":
                self.assistant([{"type": "tool_use", "id": it.get("id", ""), "name": "WebSearch",
                                 "input": {"query": it.get("query", "")}}])
        elif t == "turn.completed":
            u = ev.get("usage") or {}
            self.usage["input_tokens"] += int(u.get("input_tokens") or 0)
            self.usage["cache_read_input_tokens"] += int(u.get("cached_input_tokens") or 0)
            self.usage["output_tokens"] += int(u.get("output_tokens") or 0)
        elif t in ("turn.failed", "error"):
            err = ev.get("error") or {}
            self.error = (err.get("message") if isinstance(err, dict) else str(err)) or ev.get("message", "error")

    def result(self, returncode: int) -> dict:
        u = self.usage
        fresh = max(0, u["input_tokens"] - u["cache_read_input_tokens"])
        is_err = bool(self.error) or (returncode != 0 and not self.text)
        return {"type": "result", "subtype": "error_during_execution" if is_err else "success",
                "is_error": is_err, "result": self.error if is_err else self.text,
                "session_id": self.session, "num_turns": self.turns, "total_cost_usd": 0.0,
                "duration_ms": int((time.time() - self.t0) * 1000),
                "usage": {"input_tokens": fresh, "cache_read_input_tokens": u["cache_read_input_tokens"],
                          "cache_creation_input_tokens": 0, "output_tokens": u["output_tokens"]},
                "modelUsage": {self.model: {"inputTokens": fresh, "cacheReadInputTokens": u["cache_read_input_tokens"],
                                            "cacheCreationInputTokens": 0, "outputTokens": u["output_tokens"]}}}


def main(argv: list[str] | None = None) -> int:
    o = parse(list(sys.argv[1:] if argv is None else argv))
    if o.get("help"):
        sys.stdout.write(HELP)
        return 0
    stream = o.get("output_format") == "stream-json"
    prompt = o.get("prompt", "")
    if prompt.lstrip().startswith("/compact"):
        # Codex compacts its own context; tell arx the compaction "ran" so it carries on.
        t = Translator(o.get("model", ""), stream)
        t.session, t.text = o.get("resume", ""), "Compaction is handled by Codex."
        res = t.result(0)
        sys.stdout.write(json.dumps(res) + "\n")
        return 0
    schema_file = None
    if o.get("json_schema"):
        fd, schema_file = tempfile.mkstemp(prefix="arx-schema-", suffix=".json")
        os.write(fd, o["json_schema"].encode())
        os.close(fd)
    cmd = codex_cmd(o, schema_file)
    model = next((cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "-m"), "codex")
    t = Translator(model, stream)
    try:
        os.makedirs(CODEX_HOME, exist_ok=True)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                text=True, env={**os.environ, "CODEX_HOME": CODEX_HOME})
    except FileNotFoundError:
        t.error = "the Codex CLI (`codex`) is not installed"
        sys.stdout.write(json.dumps(t.result(127)) + "\n")
        return 1
    for line in proc.stdout:
        try:
            t.feed(json.loads(line))
        except ValueError:
            continue
    rc = proc.wait()
    if rc != 0 and not t.error and not t.text:
        t.error = (proc.stderr.read() if proc.stderr else "")[-400:].strip() or f"codex exited {rc}"
    if schema_file:
        os.unlink(schema_file)
    out = t.result(rc)
    if o.get("json_schema") and not out["is_error"]:
        try:   # claude -p --json-schema puts the parsed answer here; arx reads it from there
            out["structured_output"] = json.loads(t.text)
        except ValueError:
            pass
    sys.stdout.write(json.dumps(out) + "\n")
    return 0 if not t.error else 1


if __name__ == "__main__":
    raise SystemExit(main())
