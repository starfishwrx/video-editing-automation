"""One fresh, non-interactive Codex child per inspection turn. No editing session or tools."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID


def _object(**properties):
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


def _array(items):
    return {"type": "array", "items": items}


_TEXT = {"type": "string"}
_INT = {"type": "integer"}
ROW = _object(index=_INT, verdict={"type": "string", "enum": ["PASS", "FAIL", "UNCERTIFIED"]},
              frames=_array(_INT), observed=_TEXT, reason=_TEXT, rhythm=_TEXT,
              continuity=_TEXT, uncovered=_array(_TEXT), repair=_TEXT)
RESPONSE = _object(request=_TEXT, revisit=_array(_INT), sentences=_array(ROW))
_PHASE_RANGE = _object(start_cue=_INT, start_frame=_INT, end_cue=_INT, end_frame=_INT)
_PHASE = {"anyOf": [_PHASE_RANGE, {"type": "null"}]}
_EXPERIMENT = _object(indices=_array(_INT), same_experiment={"type": "boolean"},
                      tissue_outcome={"type": "string", "enum": ["clean", "stained", "uncertain"]},
                      phases=_object(pour=_PHASE, absorb=_PHASE, press=_PHASE, lift=_PHASE, result=_PHASE),
                      observation=_TEXT)
WEIPIN_RESPONSE = _object(request=_TEXT, revisit=_array(_INT), sentences=_array(ROW),
                          experiments=_array(_EXPERIMENT))
MODEL = "gpt-6.1-terra"
EFFORT = "medium"
OPTIONS = ("exec", "--model", MODEL, "-c", f'model_reasoning_effort="{EFFORT}"', "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
           "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "apps",
           "--disable", "plugins", "--disable", "multi_agent", "--json")


def executable() -> str:
    explicit = os.getenv("JY_QC_CODEX_BIN")
    binary = explicit or shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not explicit and os.name == "nt" and (not binary or "windowsapps" in str(binary).lower()):
        # npm's .cmd wrapper is unsafe for argument forwarding. Launch the native CLI.
        wrapper = shutil.which("codex.cmd")
        if wrapper:
            root = Path(wrapper).parent / "node_modules/@openai/codex/node_modules/@openai"
            binary = next(root.glob("codex-win32-*/vendor/*/bin/codex.exe"), binary)
    if (not binary or not Path(binary).is_absolute() or not Path(binary).is_file()
            or (os.name == "nt" and Path(binary).suffix.lower() != ".exe")):
        raise ValueError("QC_CODEX_BINARY_MISSING")
    return str(binary)


def run(prompt: str, images: list[Path], timeout: float, *, schema=RESPONSE) -> bytes:
    if timeout <= 0:
        raise TimeoutError("QC_AGENT_TIMEOUT")
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERPROFILE", "HOME", "APPDATA",
        "LOCALAPPDATA", "TEMP", "TMP", "CODEX_HOME", "LANG", "HTTPS_PROXY", "HTTP_PROXY",
        "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "COMSPEC", "PATHEXT", "PROGRAMDATA",
    }}
    with tempfile.TemporaryDirectory(prefix="cut-review-") as tmp:
        schema_file = Path(tmp) / "schema.json"
        schema_file.write_text(json.dumps(schema), encoding="utf8")
        cmd = [executable(), *OPTIONS, "--output-schema", str(schema_file)]
        for image in images:
            cmd.extend(["--image", str(image.resolve(strict=True))])
        result = subprocess.run([*cmd, "-"], cwd=tmp, env=env, input=prompt.encode(),
                                capture_output=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr + result.stdout).lower()
        for token, code in ((b"unauthorized", "AUTH"), (b"login", "AUTH"), (b"401", "AUTH"),
                            (b"rate limit", "LIMIT"), (b"quota", "LIMIT"),
                            (b"timed out", "TIMEOUT"), (b"unexpected argument", "CLI")):
            if token in detail:
                raise ValueError("QC_AGENT_" + code)
        raise ValueError(f"QC_AGENT_EXIT_{result.returncode}")
    return result.stdout


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("QC_AGENT_DUPLICATE_KEY")
    return dict(pairs)


_RECONNECT = re.compile(
    r"Reconnecting\.\.\. ([1-5])/5 \((?:request timed out|stream disconnected before completion: "
    r"websocket closed by server before response\.completed)\)"
)


def parse(raw: bytes) -> tuple[str, dict]:
    events = [json.loads(line, object_pairs_hook=_unique) for line in raw.splitlines() if line.strip()]
    types = [event["type"] for event in events]
    if types[:2] != ["thread.started", "turn.started"] or types[-1] != "turn.completed":
        raise ValueError("QC_AGENT_INCOMPLETE_TURN")
    items = []
    last_retry = 0
    for event in events[2:-1]:
        if event["type"] == "item.completed":
            items.append(event["item"])
            continue
        # Only the CLI's known transport notices before the answer can be recovered.
        # Keep the original evidence stream, including all retry events, for replay.
        if (event["type"] == "error" and set(event) == {"type", "message"}
                and isinstance(event["message"], str)
                and (match := _RECONNECT.fullmatch(event["message"]))
                and int(match[1]) > last_retry
                and not any(i["type"] == "agent_message" for i in items)):
            last_retry = int(match[1])
            continue
        raise ValueError("QC_AGENT_INCOMPLETE_TURN")
    if any(item["type"] not in ("agent_message", "reasoning") for item in items):
        raise ValueError("QC_AGENT_UNEXPECTED_TOOL")
    final = [i["text"] for i in items if i["type"] == "agent_message"
             and i.get("phase", "final_answer") == "final_answer"]
    if len(final) != 1:
        raise ValueError("QC_AGENT_FINAL_MISSING")
    thread = UUID(events[0]["thread_id"])
    if not thread.int:
        raise ValueError("QC_AGENT_THREAD_MISSING")
    return str(thread), json.loads(final[0], object_pairs_hook=_unique)
