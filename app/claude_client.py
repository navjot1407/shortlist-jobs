"""Claude access: uses ANTHROPIC_API_KEY if set, otherwise shells out to the
`claude` CLI so Fetch/Enrich/Regenerate ride your existing Claude Code login
instead of separate API billing. Either path returns the same shape so the
rest of the app doesn't need to know which one ran.
"""

import json
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass

from app import secret_store

CLAUDE_MODEL = "claude-sonnet-5"

JSON_INSTRUCTION = (
    "Respond with ONLY a single valid JSON object matching the schema below — "
    "no markdown fences, no commentary outside the JSON.\n\n"
)


@dataclass
class ClaudeResult:
    ok: bool
    data: dict | None
    raw_text: str
    reasoning: str
    model: str
    mode: str  # "api" or "cli"
    duration_ms: int
    tokens_in: int
    tokens_out: int
    error: str | None = None
    prompt: str = ""


def current_mode() -> str:
    return "api" if secret_store.get("ANTHROPIC_API_KEY") else "cli"


def _estimate_tokens(text: str) -> int:
    return max(1, round(len(text) / 4))


def _run_via_api(prompt: str, allow_web_search: bool) -> tuple[str, int, int]:
    import anthropic

    client = anthropic.Anthropic(api_key=secret_store.get("ANTHROPIC_API_KEY"))
    tools = [{"type": "web_search_20250305", "name": "web_search"}] if allow_web_search else None
    kwargs = {
        "model": CLAUDE_MODEL,
        "max_tokens": 2000,
        "messages": [{"role": "user", "content": prompt}],
    }
    if tools:
        kwargs["tools"] = tools
    resp = client.messages.create(**kwargs)
    text = "".join(block.text for block in resp.content if getattr(block, "type", "") == "text")
    return text, resp.usage.input_tokens, resp.usage.output_tokens


CLI_TIMEOUT_SECONDS = 900  # web-search-backed prompts (Fetch, Enrich) can take a while


def _run_via_cli(prompt: str, allow_web_search: bool) -> tuple[str, int, int]:
    # Web pages are untrusted: one could try to talk Claude into reading a
    # local file (data/ holds the Gmail sign-in) and leaking it through a URL.
    # So the web tools are the only tools it has at all - no file or shell
    # access, no MCP servers or plugins - and it runs in an empty folder.
    web_tools = "WebSearch,WebFetch" if allow_web_search else ""
    cmd = ["claude", "-p", "--output-format", "json", "--no-session-persistence",
           "--tools", web_tools, "--strict-mcp-config", "--safe-mode"]
    if allow_web_search:
        cmd += ["--allowedTools", web_tools]
    try:
        # The prompt goes in on stdin: Windows limits command lines to 32,767
        # characters, and other programs can read them. It also means the
        # child never inherits uvicorn's own stdin, a live terminal.
        with tempfile.TemporaryDirectory(prefix="shortlist-", ignore_cleanup_errors=True) as empty_dir:
            proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=CLI_TIMEOUT_SECONDS,
                                  input=prompt, cwd=empty_dir)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"claude CLI timed out after {CLI_TIMEOUT_SECONDS}s. If you just installed it, open a "
            "terminal and run `claude` once interactively to finish login/setup "
            "(first run can prompt for theme/trust confirmation), then try again."
        )
    if proc.returncode != 0:
        detail = proc.stderr.strip()
        if not detail and proc.stdout.strip():
            try:
                detail = json.loads(proc.stdout).get("result", "")
            except json.JSONDecodeError:
                pass
        raise RuntimeError(detail or "claude CLI exited non-zero")
    payload = json.loads(proc.stdout)
    text = payload.get("result", "")
    usage = payload.get("usage") or {}
    tokens_in = usage.get("input_tokens") or _estimate_tokens(prompt)
    tokens_out = usage.get("output_tokens") or _estimate_tokens(text)
    if not text.strip():
        # The CLI reported success (exit 0, is_error usually false) but produced
        # no final text — happens when the agentic loop ends mid-tool-call
        # (e.g. ran out of turns doing web searches) instead of on a text turn.
        # Surface whatever the CLI itself recorded about why, instead of just
        # failing later on an unhelpfully empty string.
        diag = {
            "is_error": payload.get("is_error"),
            "subtype": payload.get("subtype"),
            "num_turns": payload.get("num_turns"),
            "stop_reason": payload.get("stop_reason"),
            "terminal_reason": payload.get("terminal_reason"),
            "permission_denials": payload.get("permission_denials"),
            "api_error_status": payload.get("api_error_status"),
        }
        raise RuntimeError(f"claude CLI returned no result text. Diagnostics: {diag}")
    return text, tokens_in, tokens_out


def _extract_json(text: str) -> str:
    """Claude is told to respond with ONLY JSON, but in practice sometimes
    adds a sentence of commentary before it and/or wraps the answer in a
    markdown code fence anyway. Try increasingly permissive strategies to
    pull the actual JSON object out rather than failing on the first one."""
    cleaned = text.strip()

    # A ```json ... ``` (or bare ``` ... ```) fence anywhere in the text —
    # not just at the very start, since Claude sometimes prefaces it with
    # a line of prose first.
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S | re.I)
    if fence_match:
        return fence_match.group(1).strip()

    # A fence with nothing else around it (the common case, kept as a cheap
    # fast path even though the regex above would also catch it).
    if cleaned.startswith("```"):
        stripped = cleaned.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
        return stripped.strip()

    # No fence at all — fall back to the first '{' through the last '}', in
    # case there's unfenced prose around raw JSON.
    first, last = cleaned.find("{"), cleaned.rfind("}")
    if first != -1 and last > first:
        return cleaned[first:last + 1]

    return cleaned


def _heartbeat(label: str, started: float, stop_event: threading.Event) -> None:
    while not stop_event.wait(10):
        print(f"[{label}] … still waiting on Claude ({time.monotonic() - started:.0f}s elapsed)", flush=True)


def ask_json(prompt: str, schema_hint: str, allow_web_search: bool = False, label: str = "Claude call") -> ClaudeResult:
    """Ask Claude for a JSON-shaped answer. `schema_hint` is a short English
    description of the fields expected, folded into the prompt so this stays
    a plain-text call (works identically over the API or the CLI) rather than
    depending on an API-only structured-output feature. `label` is only for
    the terminal progress lines below (e.g. "Fetch: My search") — it doesn't
    affect the request itself.
    """
    full_prompt = (
        JSON_INSTRUCTION + schema_hint + "\n\nAlways include a \"reasoning\" field: "
        "1-3 sentences on how you approached this, written for an activity log.\n\n" + prompt
    )
    mode = current_mode()
    started = time.monotonic()
    print(f"[{label}] → calling Claude ({mode} mode, web search {'on' if allow_web_search else 'off'})…", flush=True)
    stop_event = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat, args=(label, started, stop_event), daemon=True)
    heartbeat.start()
    try:
        if mode == "api":
            text, tokens_in, tokens_out = _run_via_api(full_prompt, allow_web_search)
        else:
            text, tokens_in, tokens_out = _run_via_cli(full_prompt, allow_web_search)
        duration_ms = int((time.monotonic() - started) * 1000)
        print(f"[{label}] ✓ Claude responded in {duration_ms / 1000:.1f}s ({tokens_in} in / {tokens_out} out tokens)", flush=True)

        if not text.strip():
            raise RuntimeError(
                "Claude returned an empty response — no result text to parse. This can "
                "happen if the model only made tool calls (e.g. web searches) without "
                "producing a final answer, or hit an internal limit mid-response. Try again."
            )
        cleaned = _extract_json(text)
        try:
            # strict=False: Claude sometimes writes a literal newline inside a
            # multi-line string value (e.g. an email body) instead of
            # escaping it as \n - strict JSON rejects raw control characters
            # in strings, but the content itself is still perfectly usable.
            data = json.loads(cleaned, strict=False)
        except json.JSONDecodeError as exc:
            snippet = cleaned[:200] + ("…" if len(cleaned) > 200 else "")
            raise RuntimeError(f"Claude's response wasn't valid JSON ({exc}): {snippet!r}")
        reasoning = data.pop("reasoning", "")
        return ClaudeResult(
            ok=True, data=data, raw_text=text, reasoning=reasoning,
            model=CLAUDE_MODEL, mode=mode, duration_ms=duration_ms,
            tokens_in=tokens_in, tokens_out=tokens_out, prompt=full_prompt,
        )
    except Exception as exc:  # noqa: BLE001 — surfaced to caller as a failed run, not raised
        duration_ms = int((time.monotonic() - started) * 1000)
        print(f"[{label}] ✗ Claude call failed after {duration_ms / 1000:.1f}s: {exc}", flush=True)
        return ClaudeResult(
            ok=False, data=None, raw_text="", reasoning="",
            model=CLAUDE_MODEL, mode=mode, duration_ms=duration_ms,
            tokens_in=_estimate_tokens(full_prompt), tokens_out=0,
            error=str(exc), prompt=full_prompt,
        )
    finally:
        stop_event.set()
