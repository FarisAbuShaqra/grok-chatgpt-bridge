"""Local MCP bridge that delegates coding tasks to the Grok Build CLI.

ChatGPT, Codex, Claude Code, or any other MCP client is the planner.
This process is the executor: it runs ``grok`` on the machine where the
user's files and shell already live.

Stdio is the default transport. ``--http`` serves Streamable HTTP so the
same tools can be reached through a tunnel.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal, Sequence

from mcp.server import MCPServer

SERVER_NAME = "grok-chatgpt-bridge"
SERVER_VERSION = "0.1.0"
DEFAULT_TIMEOUT_SECONDS = 600
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 7200
MAX_OUTPUT_CHARS = 80_000
STDERR_LIMIT = 12_000
PROMPT_ARG_LIMIT = 24_000
OUTPUT_FORMATS = ("json", "plain")
PERMISSION_MODES = (
    "default",
    "acceptEdits",
    "auto",
    "dontAsk",
    "bypassPermissions",
    "plan",
)

INSTRUCTIONS = """
This server runs the local Grok Build CLI (`grok`) on the user's machine.
You plan and review. Grok edits files, runs commands, and reports back.

Call grok_doctor once if a run fails because the CLI is missing.
Delegate implementation to grok_run. Pass cwd as an absolute project path.
Leave always_approve false unless the user explicitly asked for unattended
execution. Headless Grok cannot show approval dialogs. If a run stops because
it needs permission, ask the user, then retry with permission_mode set to
acceptEdits, or with always_approve true.
Continue a task by passing resume with the session_id from the previous
result, or call grok_list_sessions to find that id.
Prefer several focused prompts over one unbounded task. Raise timeout_seconds
for long work. Do not put secrets in the prompt.
""".strip()

log = logging.getLogger(SERVER_NAME)

mcp = MCPServer(
    SERVER_NAME,
    version=SERVER_VERSION,
    instructions=INSTRUCTIONS,
)


class CommandTimeout(Exception):
    """The CLI was stopped because it ran longer than the requested limit."""

    def __init__(self, stdout: str, stderr: str) -> None:
        super().__init__("command timed out")
        self.stdout = stdout
        self.stderr = stderr


def grok_executable() -> str | None:
    """Return the absolute path of ``grok``, or None when it is not on PATH."""
    return shutil.which("grok")


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep the start of ``text`` and say how many characters were removed."""
    if limit < 1:
        raise ValueError("limit must be positive")
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    while True:
        note = f"\n\n[truncated {omitted} characters]"
        if len(note) >= limit:
            return text[:limit]
        keep = limit - len(note)
        actual = len(text) - keep
        if actual == omitted:
            return text[:keep] + note
        omitted = actual


def parse_json_object(stdout: str) -> dict | None:
    """Parse a JSON object from CLI stdout.

    Grok's ``json`` format is one object. If a warning landed ahead of it,
    the first top-level object is used instead.
    """
    text = stdout.strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    if isinstance(value, dict):
        return value
    return None


def _reject(message: str) -> str:
    return f"error: {message}"


def _check_timeout(timeout_seconds: int) -> str | None:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        return "timeout_seconds must be an integer number of seconds."
    if not MIN_TIMEOUT_SECONDS <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        return (
            f"timeout_seconds must be between {MIN_TIMEOUT_SECONDS} and "
            f"{MAX_TIMEOUT_SECONDS}."
        )
    return None


def _check_cwd(cwd: str | None) -> tuple[str | None, str | None]:
    """Return ``(absolute_cwd, error)``. ``cwd`` None means the server's cwd."""
    if cwd is None or cwd.strip() == "":
        return None, None
    path = Path(cwd).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.is_dir():
        return None, f"cwd does not exist or is not a directory: {path}"
    return str(path), None


def _check_token(value: str | None, flag: str) -> str | None:
    """Reject values that would be parsed as extra CLI flags."""
    if value is None:
        return None
    if not isinstance(value, str) or value.strip() == "":
        return f"{flag} must be a non-empty string."
    if value != value.strip() or any(char.isspace() for char in value) or value.startswith("-"):
        return f"{flag} must be a single token and must not start with '-'."
    return None


def build_grok_command(
    executable: str,
    prompt: str | None,
    prompt_file: str | None,
    *,
    cwd: str | None = None,
    model: str | None = None,
    always_approve: bool = False,
    output_format: str = "json",
    resume: str | None = None,
    continue_session: bool = False,
    max_turns: int | None = None,
    permission_mode: str | None = None,
) -> list[str]:
    """Build the argv used to run one headless Grok turn.

    ``prompt`` and ``prompt_file`` are mutually exclusive. A prompt file is
    used for very long prompts and for prompts that start with ``-``, because
    those break or overflow the process command line.
    """
    if (prompt is None) == (prompt_file is None):
        raise ValueError("pass exactly one of prompt or prompt_file")
    cmd = [executable, "--no-auto-update", "--output-format", output_format]
    if model:
        cmd.extend(["-m", model])
    if always_approve:
        cmd.append("--always-approve")
    if permission_mode:
        cmd.extend(["--permission-mode", permission_mode])
    if cwd:
        cmd.extend(["--cwd", cwd])
    if resume:
        cmd.extend(["--resume", resume])
    if continue_session:
        cmd.append("--continue")
    if max_turns is not None:
        cmd.extend(["--max-turns", str(max_turns)])
    if prompt_file is not None:
        cmd.extend(["--prompt-file", prompt_file])
    else:
        assert prompt is not None
        cmd.extend(["-p", prompt])
    return cmd


def format_run_output(
    exit_code: int | None,
    stdout: str,
    stderr: str,
    output_format: str,
) -> str:
    """Turn CLI streams into one text result an MCP client can read."""
    stderr = stderr.strip()
    if output_format == "json":
        payload = parse_json_object(stdout)
        if payload is not None:
            return _format_json_payload(exit_code, payload, stderr)
    lines = [_status_line(exit_code)]
    if output_format == "json":
        lines.append("note: stdout was not a JSON object. Raw output follows.")
    lines.append("")
    body = stdout.strip() or "(no stdout)"
    lines.append(body)
    if stderr:
        lines.extend(["", "--- stderr ---", stderr])
    return truncate("\n".join(lines))


def _status_line(exit_code: int | None) -> str:
    if exit_code == 0:
        return "status: ok"
    if exit_code is None:
        return "status: error"
    return f"status: error (exit {exit_code})"


def _format_json_payload(exit_code: int | None, payload: dict, stderr: str) -> str:
    session = payload.get("sessionId") or payload.get("session_id")
    stop = payload.get("stopReason") or payload.get("stop_reason")
    kind = payload.get("type")
    failed = exit_code not in (None, 0) or kind == "error" or payload.get("is_error") is True
    lines = ["status: error" if failed else "status: ok"]
    if exit_code not in (None, 0):
        lines[0] = f"status: error (exit {exit_code})"
    if kind:
        lines.append(f"type: {kind}")
    if "subtype" in payload:
        lines.append(f"subtype: {payload['subtype']}")
    if "is_error" in payload:
        lines.append(f"is_error: {str(payload['is_error']).lower()}")
    if session:
        lines.append(f"session_id: {session}")
    if stop:
        lines.append(f"stop_reason: {stop}")
    if payload.get("requestId") or payload.get("request_id"):
        lines.append(f"request_id: {payload.get('requestId') or payload.get('request_id')}")
    if payload.get("duration_ms") is not None:
        lines.append(f"duration_ms: {payload['duration_ms']}")
    if payload.get("num_turns") is not None:
        lines.append(f"num_turns: {payload['num_turns']}")
    if payload.get("cwd"):
        lines.append(f"cwd: {payload['cwd']}")

    message = payload.get("message")
    text = payload.get("result")
    if text is None:
        text = payload.get("text")
    lines.append("")
    if kind == "error" and message:
        lines.append(str(message))
        if text:
            lines.extend(["", "--- partial text ---", str(text)])
    elif text is not None:
        lines.append(str(text))
    else:
        lines.append(json.dumps(payload, indent=2, ensure_ascii=False))
    if stderr:
        lines.extend(["", "--- stderr ---", stderr])
    return truncate("\n".join(lines))


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Stop ``proc`` and the children Grok may have spawned."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    try:
        os.killpg(proc.pid, 9)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def run_command(
    cmd: Sequence[str],
    *,
    cwd: str | None,
    timeout_seconds: int,
) -> tuple[int, str, str]:
    """Run ``cmd`` and capture both streams. Raise CommandTimeout on expiry."""
    popen_kwargs: dict = {
        "args": list(cmd),
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    # On POSIX the new session makes the pid a process-group leader so a
    # timeout can signal the whole tree. Windows uses taskkill /T instead.
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(**popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate()
        raise CommandTimeout(stdout or "", stderr or "") from None
    return proc.returncode if proc.returncode is not None else 1, stdout or "", stderr or ""


def _write_prompt_file(prompt: str) -> str:
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        suffix=".txt",
        prefix="grok-prompt-",
        delete=False,
    )
    try:
        handle.write(prompt)
    finally:
        handle.close()
    return handle.name


def _validate_run_args(
    prompt: str,
    cwd: str | None,
    model: str | None,
    always_approve: bool,
    timeout_seconds: int,
    output_format: str,
    resume: str | None,
    continue_session: bool,
    max_turns: int | None,
    permission_mode: str | None,
) -> tuple[dict | None, str | None]:
    if not isinstance(prompt, str) or prompt.strip() == "":
        return None, _reject("prompt must be a non-empty string.")
    cwd_error = None
    resolved_cwd, cwd_error = _check_cwd(cwd)
    if cwd_error:
        return None, _reject(cwd_error)
    for label, value in (("model", model), ("resume", resume)):
        token_error = _check_token(value, label)
        if token_error:
            return None, _reject(token_error)
    if not isinstance(always_approve, bool):
        return None, _reject("always_approve must be a boolean.")
    if not isinstance(continue_session, bool):
        return None, _reject("continue_session must be a boolean.")
    timeout_error = _check_timeout(timeout_seconds)
    if timeout_error:
        return None, _reject(timeout_error)
    if output_format not in OUTPUT_FORMATS:
        allowed = ", ".join(OUTPUT_FORMATS)
        return None, _reject(f"output_format must be one of: {allowed}.")
    if resume and continue_session:
        return None, _reject("pass resume or continue_session, not both.")
    if max_turns is not None and (
        isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1
    ):
        return None, _reject("max_turns must be an integer greater than or equal to 1.")
    if permission_mode is not None and permission_mode not in PERMISSION_MODES:
        allowed = ", ".join(PERMISSION_MODES)
        return None, _reject(f"permission_mode must be one of: {allowed}.")
    if always_approve and permission_mode:
        return None, _reject("pass always_approve or permission_mode, not both.")
    return {
        "cwd": resolved_cwd,
        "model": model,
        "resume": resume,
        "permission_mode": permission_mode,
        "max_turns": max_turns,
    }, None


@mcp.tool()
def grok_doctor() -> str:
    """Check that the local ``grok`` CLI is on PATH and can print its version.

    Use this before the first ``grok_run`` in a session, and again when a run
    reports that ``grok`` is missing. The check does not send a prompt and does
    not change any files.
    """
    executable = grok_executable()
    if not executable:
        return _reject(
            "grok is not on PATH. Install Grok Build, then launch this MCP server "
            "from an environment where `grok --version` works. A desktop app often "
            "does not inherit a shell-only PATH."
        )
    try:
        code, stdout, stderr = run_command(
            [executable, "--version"],
            cwd=None,
            timeout_seconds=30,
        )
    except CommandTimeout:
        return _reject(f"found grok at {executable}, but `grok --version` timed out.")
    except OSError as exc:
        return _reject(f"found grok at {executable}, but it could not be started: {exc}")

    version = stdout.strip() or stderr.strip() or "(no version output)"
    lines = [
        "status: ok" if code == 0 else f"status: error (exit {code})",
        f"path: {executable}",
        f"version: {version}",
    ]
    if code != 0 and stderr.strip() and stderr.strip() != version:
        lines.extend(["", "--- stderr ---", stderr.strip()])
    return truncate("\n".join(lines), STDERR_LIMIT)


@mcp.tool()
def grok_run(
    prompt: str,
    cwd: str | None = None,
    model: str | None = None,
    always_approve: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    output_format: Literal["json", "plain"] = "json",
    resume: str | None = None,
    continue_session: bool = False,
    max_turns: int | None = None,
    permission_mode: Literal[
        "default",
        "acceptEdits",
        "auto",
        "dontAsk",
        "bypassPermissions",
        "plan",
    ]
    | None = None,
) -> str:
    """Run one prompt with local Grok Build and return the result.

    Grok has this machine's files, shell, and tools. Pass an absolute ``cwd``
    for any project work. ``always_approve`` defaults to false and is forwarded
    only when the caller sets it. Headless Grok cannot ask the user to approve
    a tool, so a run that needs permission may stop until you retry with
    ``permission_mode`` of ``acceptEdits`` or with ``always_approve`` true.

    The result includes ``session_id`` when Grok reported one. Pass that value
    back as ``resume`` to continue the same conversation.

    Args:
        prompt: Full task, including paths, constraints, and what done means.
        cwd: Directory Grok should work in. Relative paths resolve from the
            server process. Omit to use the server's working directory.
        model: Optional model id, forwarded as ``grok -m``.
        always_approve: Forward ``--always-approve``. Leave false unless the
            user explicitly asked for unattended writes and commands.
        timeout_seconds: Stop the process after this many seconds
            (1–7200, default 600). The MCP client may time out sooner.
        output_format: ``json`` (default) or ``plain``.
        resume: Session id from an earlier result or from ``grok_list_sessions``.
        continue_session: Continue the latest session in ``cwd`` (``grok -c``).
        max_turns: Optional cap on agent turns.
        permission_mode: One of default, acceptEdits, auto, dontAsk,
            bypassPermissions, plan. Cannot be combined with always_approve.
    """
    checked, error = _validate_run_args(
        prompt,
        cwd,
        model,
        always_approve,
        timeout_seconds,
        output_format,
        resume,
        continue_session,
        max_turns,
        permission_mode,
    )
    if error or checked is None:
        return error or _reject("invalid arguments.")

    executable = grok_executable()
    if not executable:
        return _reject(
            "grok is not on PATH. Call grok_doctor for the install check. "
            "The process that launched this server needs `grok` on PATH."
        )

    prompt_file: str | None = None
    inline_prompt: str | None = prompt
    if prompt.startswith("-") or len(prompt) > PROMPT_ARG_LIMIT:
        prompt_file = _write_prompt_file(prompt)
        inline_prompt = None
    try:
        cmd = build_grok_command(
            executable,
            inline_prompt,
            prompt_file,
            cwd=checked["cwd"],
            model=checked["model"],
            always_approve=always_approve,
            output_format=output_format,
            resume=checked["resume"],
            continue_session=continue_session,
            max_turns=checked["max_turns"],
            permission_mode=checked["permission_mode"],
        )
        log.info(
            "grok_run cwd=%s model=%s always_approve=%s permission_mode=%s timeout=%s format=%s",
            checked["cwd"] or os.getcwd(),
            checked["model"] or "(default)",
            always_approve,
            checked["permission_mode"] or "(default)",
            timeout_seconds,
            output_format,
        )
        try:
            code, stdout, stderr = run_command(
                cmd,
                cwd=checked["cwd"],
                timeout_seconds=timeout_seconds,
            )
        except CommandTimeout as exc:
            log.warning("grok_run timed out after %s seconds", timeout_seconds)
            detail = format_run_output(None, exc.stdout, exc.stderr, output_format)
            return truncate(
                "status: error\n"
                f"error: grok timed out after {timeout_seconds} seconds and was stopped.\n"
                "A session may still exist. Call grok_list_sessions and pass its id "
                "as resume if you want to continue.\n\n"
                + detail
            )
        except OSError as exc:
            return _reject(f"failed to start grok: {exc}")
    finally:
        if prompt_file is not None:
            try:
                os.remove(prompt_file)
            except OSError:
                log.warning("could not remove temporary prompt file %s", prompt_file)

    log.info("grok_run exit=%s stdout_chars=%s", code, len(stdout))
    return format_run_output(code, stdout, stderr, output_format)


@mcp.tool()
def grok_list_sessions(
    limit: int = 20,
    cwd: str | None = None,
    all_folders: bool = False,
) -> str:
    """List recent local Grok sessions so a later grok_run can resume one.

    Session ids come from ``grok sessions list``. Pass one of them as
    ``resume`` on ``grok_run`` to continue that conversation. This tool does
    not send a prompt.

    Args:
        limit: How many sessions to show (1–100, default 20).
        cwd: List sessions for this directory. Omit for the server's cwd.
        all_folders: Include sessions from every folder, not only ``cwd``.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        return _reject("limit must be an integer from 1 to 100.")
    if not isinstance(all_folders, bool):
        return _reject("all_folders must be a boolean.")
    resolved_cwd, cwd_error = _check_cwd(cwd)
    if cwd_error:
        return _reject(cwd_error)
    executable = grok_executable()
    if not executable:
        return _reject("grok is not on PATH. Call grok_doctor for the install check.")

    cmd = [executable, "--no-auto-update", "sessions", "list", "-n", str(limit)]
    if all_folders:
        cmd.append("--all")
    try:
        code, stdout, stderr = run_command(cmd, cwd=resolved_cwd, timeout_seconds=30)
    except CommandTimeout:
        return _reject("`grok sessions list` timed out after 30 seconds.")
    except OSError as exc:
        return _reject(f"failed to start grok: {exc}")

    lines = ["status: ok" if code == 0 else f"status: error (exit {code})"]
    if resolved_cwd:
        lines.append(f"cwd: {resolved_cwd}")
    lines.append("")
    lines.append(stdout.strip() or "(no sessions)")
    if stderr.strip():
        lines.extend(["", "--- stderr ---", stderr.strip()])
    return truncate("\n".join(lines))


def main(argv: list[str] | None = None) -> None:
    """Serve the MCP tools over stdio, or over Streamable HTTP with ``--http``."""
    parser = argparse.ArgumentParser(
        prog="grok-chatgpt-bridge",
        description=(
            "MCP server that lets ChatGPT, Codex, and Claude Code delegate "
            "coding tasks to the local Grok Build CLI."
        ),
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="Serve Streamable HTTP instead of stdio (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind address (default: 127.0.0.1). Used only with --http.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="HTTP port (default: 8000). Used only with --http.",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        help="Do not track HTTP sessions. Useful behind some tunnels.",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="Answer each HTTP POST with one JSON body instead of an SSE stream.",
    )
    args = parser.parse_args(argv)
    if args.http:
        if not 1 <= args.port <= 65535:
            parser.error("--port must be between 1 and 65535")
        log.info("serving streamable-http on http://%s:%s/mcp", args.host, args.port)
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=args.stateless,
            json_response=args.json_response,
        )
        return
    mcp.run()


if __name__ == "__main__":
    main()
