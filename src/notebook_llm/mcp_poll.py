"""
Direct CLI polling for notebook readiness, content creation, and downloads.

Uses `nlm` CLI subprocess calls for reliability.
The CLI handles authentication internally via stored cookies (with 3-layer
auto-recovery: CSRF refresh → token reload → headless auth).

Correct CLI syntax per NLM CLI v0.2.20 guide:
  Research:
    nlm research start "query" --notebook-id <id> --mode deep
    nlm research status <notebook-id> --task-id <tid> --max-wait 300
    nlm research import <notebook-id> <task-id>
  Content creation:
    nlm report create <id> --format "Blog Post" --confirm
    nlm slides create <id> --confirm
    nlm infographic create <id> --confirm
  Studio status:
    nlm studio status <id> --json
  Downloads:
    nlm download report <id> --output path.md
    nlm download slide-deck <id> --output path.txt
    nlm download infographic <id> --output path.png
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path


# ---------------------------------------------------------------------------
# Low-level CLI runner
# ---------------------------------------------------------------------------

def _safe_print(msg: str) -> None:
    """Print with Unicode fallback for Windows cp1252 consoles."""
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode("ascii", errors="replace").decode("ascii"))


def _is_auth_error(stdout: str, stderr: str) -> bool:
    """Check if the output indicates an authentication error."""
    combined = (stdout + stderr).lower()
    return (
        "authentication expired" in combined
        or "rpc error 16" in combined
        or "authenticationerror" in combined
        or "cookies have expired" in combined
        or "authentication may have expired" in combined
    )


def _try_refresh_auth() -> bool:
    """Attempt to refresh auth by running `nlm login` (opens Chrome).
    Returns True if auth seems okay after refresh."""
    print("\n    AUTH EXPIRED — attempting nlm login (browser will open)...")
    try:
        result = subprocess.run(
            ["nlm", "login"],
            capture_output=True,
            text=True,
            timeout=120,
            encoding="utf-8",
            errors="replace",
        )
        # The login command crashes on Windows with Unicode checkmark but auth still works
        combined = (result.stdout + result.stderr).lower()
        if "closing chrome" in combined or "authenticated" in combined:
            print("    Auth refreshed (ignore any Unicode crash).")
            return True
        if result.returncode == 0:
            print("    Auth refreshed.")
            return True
        print("    Auth refresh may have failed. Try running: nlm login")
        return False
    except Exception as e:
        print(f"    Auth refresh error: {e}")
        print("    Please run manually: nlm login")
        return False


def _nlm_env() -> dict[str, str]:
    """Build environment for nlm subprocess with UTF-8 encoding.
    Prevents Rich library crashes on Windows (cp1252 can't encode Unicode
    spinner/checkmark characters)."""
    import os
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONLEGACYWINDOWSSTDIO"] = "utf-8"
    # NO_COLOR disables Rich color codes but not spinners;
    # TERM=dumb makes Rich fall back to plain-text rendering
    env["TERM"] = "dumb"
    env["NO_COLOR"] = "1"
    return env


def _run_nlm(*args: str, timeout: int = 120, auto_reauth: bool = True) -> tuple[int, str, str]:
    """
    Run an `nlm` CLI command and return (returncode, stdout, stderr).
    If auth expired and auto_reauth=True, attempts re-login and retries once.
    """
    cmd = ["nlm", *args]
    env = _nlm_env()
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        # Check for auth error and auto-retry
        if auto_reauth and _is_auth_error(result.stdout, result.stderr):
            if _try_refresh_auth():
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError:
        return -1, "", "nlm command not found. Install: pip install notebooklm-mcp-cli"
    except Exception as e:
        return -1, "", str(e)


def _parse_source_count(text: str) -> int:
    """Extract source_count from CLI output text (fallback parser)."""
    # Try explicit source_count field
    sc_match = re.search(r'"?source_count"?\s*[:=]\s*(\d+)', text, re.IGNORECASE)
    if sc_match:
        return int(sc_match.group(1))

    # Try JSON parse
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            if "source_count" in data:
                return int(data["source_count"])
            if "sources" in data and isinstance(data["sources"], list):
                return len(data["sources"])
            # Raw RPC format: {"value": [[name, [sources...], id, ...]]}
            if "value" in data and isinstance(data["value"], list):
                for notebook in data["value"]:
                    if isinstance(notebook, list) and len(notebook) >= 2:
                        sources = notebook[1]
                        if isinstance(sources, list):
                            return len(sources)
        # If it's a list (e.g. source list output)
        if isinstance(data, list):
            return len(data)
    except (json.JSONDecodeError, ValueError):
        pass

    # "N sources" pattern
    n_match = re.search(r'(\d+)\s+source', text, re.IGNORECASE)
    if n_match:
        return int(n_match.group(1))

    return 0


def _extract_task_id(text: str) -> str:
    """Try to extract a task_id (UUID) from CLI output."""
    # Look for task_id field
    tid_match = re.search(r'"?task_id"?\s*[:=]\s*"?([a-f0-9-]{20,})', text, re.IGNORECASE)
    if tid_match:
        return tid_match.group(1)
    # Look for "Task ID: <uuid>" pattern
    tid_match = re.search(r'task\s*id\s*[:=]\s*([a-f0-9-]{20,})', text, re.IGNORECASE)
    if tid_match:
        return tid_match.group(1)
    return ""


# ---------------------------------------------------------------------------
# Notebook source operations
# ---------------------------------------------------------------------------

def check_notebook_sources(notebook_id: str) -> int:
    """
    Check source_count via `nlm source list --quiet`.
    Returns count of source IDs, or -1 on error.

    Uses `source list --quiet` instead of `notebook get` because
    notebook get returns raw RPC arrays without a source_count field.
    """
    rc, stdout, stderr = _run_nlm("source", "list", notebook_id, "--quiet")
    combined = stdout + stderr

    if rc != 0:
        # Fallback: try notebook get with raw parsing
        rc2, stdout2, stderr2 = _run_nlm("notebook", "get", notebook_id)
        if rc2 == 0:
            return _parse_source_count(stdout2 + stderr2)
        print(f"    source list error (rc={rc}): {stderr[:200]}")
        return -1

    # Count non-empty lines (each line is a source UUID)
    lines = [line.strip() for line in stdout.strip().split("\n") if line.strip()]
    return len(lines)


def try_research_status(notebook_id: str, task_id: str = "") -> tuple[str, str]:
    """
    Check research status via `nlm research status`.

    Correct syntax:
      nlm research status <notebook-id>                         # any research
      nlm research status <notebook-id> --task-id <tid>         # specific task
      nlm research status <notebook-id> --max-wait 300          # wait up to 5min

    Returns (status, task_id) where status is:
      'completed', 'in_progress', 'failed', or 'error'
    """
    args = ["research", "status", notebook_id]
    if task_id:
        args.extend(["--task-id", task_id])
    # Let the CLI itself wait up to 5 minutes for completion
    args.extend(["--max-wait", "300"])

    rc, stdout, stderr = _run_nlm(*args, timeout=360)
    combined = stdout + stderr
    lower = combined.lower()

    # Try to extract task_id from output (useful when we didn't provide one)
    found_task_id = _extract_task_id(combined) or task_id

    if "completed" in lower or "complete" in lower:
        return "completed", found_task_id
    elif "in_progress" in lower or "progress" in lower or "running" in lower:
        return "in_progress", found_task_id
    elif "failed" in lower:
        if "auth" in lower or "login" in lower:
            print(f"\n    WARNING: Auth issue detected. Run: nlm login")
            return "error", found_task_id
        return "failed", found_task_id
    elif "no research" in lower or "not found" in lower:
        return "no_research", found_task_id
    return "unknown", found_task_id


def try_research_import(notebook_id: str, task_id: str) -> bool:
    """
    Import discovered sources via `nlm research import`.

    Correct syntax:
      nlm research import <notebook-id> <task-id>
      nlm research import <notebook-id> <task-id> --indices 0,2,5

    task_id is REQUIRED (positional argument).
    Returns True on success.
    """
    if not task_id:
        print("    research import: no task_id provided, cannot import")
        return False

    args = ["research", "import", notebook_id, task_id]

    rc, stdout, stderr = _run_nlm(*args, timeout=120)
    combined = stdout + stderr
    lower = combined.lower()

    if rc == 0 and "error" not in lower and "failed" not in lower:
        print(f"    nlm research import: OK")
        if combined.strip():
            for line in combined.strip().split("\n")[:3]:
                _safe_print(f"    -> {line[:150]}")
        return True

    _safe_print(f"    nlm research import (rc={rc}): {combined[:400]}")
    # Check if it partially worked
    if "imported" in lower or "added" in lower or "source" in lower:
        print("    (may have partially succeeded, will check sources)")
        return True
    return False


# ---------------------------------------------------------------------------
# Content creation via CLI (direct, no CrewAI/MCP)
# ---------------------------------------------------------------------------

def create_artifact(notebook_id: str, artifact_type: str) -> bool:
    """
    Create a studio artifact via `nlm` CLI.

    Correct syntax:
      nlm report create <id> --format "Blog Post" --confirm
      nlm slides create <id> --confirm
      nlm infographic create <id> --confirm

    Returns True if creation was initiated successfully.
    """
    if artifact_type == "report":
        args = ["report", "create", notebook_id, "--format", "Blog Post", "--confirm"]
    elif artifact_type == "slide_deck":
        args = ["slides", "create", notebook_id, "--confirm"]
    elif artifact_type == "infographic":
        args = ["infographic", "create", notebook_id, "--confirm"]
    else:
        print(f"    Unknown artifact type: {artifact_type}")
        return False

    label = artifact_type.replace("_", " ").title()
    print(f"    Creating {label} via CLI: nlm {' '.join(args)}")

    rc, stdout, stderr = _run_nlm(*args, timeout=120)
    combined = stdout + stderr
    lower = combined.lower()

    if rc == 0 and "error" not in lower:
        print(f"    {label} creation initiated.")
        if combined.strip():
            for line in combined.strip().split("\n")[:3]:
                _safe_print(f"    -> {line[:150]}")
        return True

    _safe_print(f"    {label} creation issue (rc={rc}): {combined[:400]}")
    # May still have been initiated
    if "creating" in lower or "started" in lower or "generating" in lower:
        print("    (creation may still be in progress)")
        return True
    return False


# ---------------------------------------------------------------------------
# Studio artifact status + download
# ---------------------------------------------------------------------------

def check_studio_status(notebook_id: str, artifact_type: str) -> dict:
    """
    Check studio status via `nlm studio status <id> --json`.
    Parses the JSON output and finds the artifact matching artifact_type.

    Returns dict with 'status', 'artifact_id', 'raw'.
    """
    rc, stdout, stderr = _run_nlm("studio", "status", notebook_id, "--json", timeout=60)
    combined = stdout + stderr

    # Map our internal types to what NLM returns
    type_names = {
        "report": ["report", "blog"],
        "infographic": ["infographic"],
        "slide_deck": ["slide_deck", "slide-deck", "slides"],
    }
    match_names = type_names.get(artifact_type, [artifact_type])

    # Try JSON parse — studio status --json may return a list of artifacts
    try:
        data = json.loads(stdout.strip())

        # If it's a list of artifacts, find the matching one
        if isinstance(data, list):
            for item in data:
                item_type = str(item.get("type", "") or item.get("artifact_type", "")).lower()
                if any(name in item_type for name in match_names):
                    status = str(item.get("status", "unknown")).lower()
                    artifact_id = str(item.get("id", "") or item.get("artifact_id", ""))
                    return {
                        "status": _normalize_status(status),
                        "artifact_id": artifact_id,
                        "raw": json.dumps(item)[:300],
                    }
            # No matching artifact found
            return {"status": "not_started", "artifact_id": "", "raw": stdout[:300]}

        # Single dict
        if isinstance(data, dict):
            status = str(data.get("status", "unknown")).lower()
            artifact_id = str(data.get("id", "") or data.get("artifact_id", ""))
            return {
                "status": _normalize_status(status),
                "artifact_id": artifact_id,
                "raw": stdout[:300],
            }
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback: text-level parsing
    lower = combined.lower()
    artifact_id = ""
    aid_match = re.search(r'"?(?:artifact_)?id"?\s*[:=]\s*"?([a-f0-9-]{20,})', combined, re.IGNORECASE)
    if aid_match:
        artifact_id = aid_match.group(1)

    return {
        "status": _normalize_status(lower),
        "artifact_id": artifact_id,
        "raw": combined[:300],
    }


def _normalize_status(text: str) -> str:
    """Normalize a status string to one of our standard statuses."""
    text = text.lower()
    if "completed" in text or "complete" in text or "ready" in text:
        return "completed"
    elif "in_progress" in text or "progress" in text or "generating" in text:
        return "in_progress"
    elif "failed" in text or "error" in text:
        return "failed"
    elif "not found" in text or "no artifact" in text or "none" in text or "not_started" in text:
        return "not_started"
    return "unknown"


def download_artifact(notebook_id: str, artifact_type: str, output_path: str) -> bool:
    """
    Download a generated artifact via CLI.

    Correct syntax:
      nlm download report <notebook-id> --output report.md
      nlm download slide-deck <notebook-id> --output slides.txt
      nlm download infographic <notebook-id> --output infographic.png

    Uses --output (not -o).
    """
    type_map = {
        "report": "report",
        "infographic": "infographic",
        "slide_deck": "slide-deck",
    }
    cli_type = type_map.get(artifact_type, artifact_type.replace("_", "-"))

    # Ensure output directory exists
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rc, stdout, stderr = _run_nlm(
        "download", cli_type, notebook_id,
        "--output", str(out_path),
        timeout=120,
    )
    combined = stdout + stderr
    lower = combined.lower()

    if rc == 0 and "error" not in lower:
        print(f"    Download OK: {output_path}")
        if combined.strip():
            first_line = combined.strip().split("\n")[0]
            _safe_print(f"    -> {first_line[:150]}")
        return True

    _safe_print(f"    Download issue (rc={rc}): {combined[:300]}")
    return False


# ---------------------------------------------------------------------------
# Studio artifact: create → poll → download
# ---------------------------------------------------------------------------

def poll_studio_artifact(
    notebook_id: str,
    artifact_type: str,
    output_path: str = "",
    max_wait: int = 300,
    interval: int = 20,
) -> dict:
    """
    Poll studio_status until artifact is completed, then download.

    If artifact is not_started, creates it via CLI first.
    Returns dict with status, artifact_id, downloaded (bool).
    """
    label = artifact_type.replace("_", " ").title()
    deadline = time.time() + max_wait
    attempt = 0
    created = False

    while time.time() < deadline:
        attempt += 1
        remaining = max(0, int(deadline - time.time()))
        print(f"    [{label} Poll #{attempt}] studio status... ", end="")

        result = check_studio_status(notebook_id, artifact_type)
        status = result["status"]
        artifact_id = result["artifact_id"]

        if status == "completed":
            print(f"DONE!")
            downloaded = False
            if output_path:
                print(f"    Downloading {label}...")
                downloaded = download_artifact(notebook_id, artifact_type, output_path)
            return {
                "status": "completed",
                "artifact_id": artifact_id,
                "downloaded": downloaded,
            }

        if status == "failed":
            print(f"FAILED.")
            return {"status": "failed", "artifact_id": artifact_id, "downloaded": False}

        # If not started yet, create it via CLI as fallback
        if status in ("not_started", "unknown") and not created:
            print(f"[{status}] — creating via CLI...")
            if create_artifact(notebook_id, artifact_type):
                created = True
                time.sleep(5)  # Give it a moment to start
                continue
            else:
                print(f"    CLI creation failed.")

        print(f"[{status}] Waiting {interval}s... ({remaining}s left)")
        time.sleep(interval)

    print(f"    {label}: Timeout after {max_wait}s.")
    return {"status": "timeout", "artifact_id": "", "downloaded": False}


# ---------------------------------------------------------------------------
# Source readiness polling
# ---------------------------------------------------------------------------

def poll_until_ready(
    notebook_id: str,
    task_id: str | None = None,
    max_wait: int = 600,
    interval: int = 30,
) -> dict:
    """
    Poll notebook until source_count > 0 or timeout.

    Flow:
      1. Check notebook sources via `nlm notebook get`
      2. If 0 and task_id given:
         - `nlm research status <id> --task-id <tid> --max-wait 300`
         (built-in 5-minute wait inside the CLI)
      3. If research completed:
         - `nlm research import <id> <tid>` to load sources
      4. Re-check notebook and repeat

    No LLM calls — pure Python + CLI subprocess.
    """
    deadline = time.time() + max_wait
    attempt = 0
    imported = False

    while time.time() < deadline:
        attempt += 1
        remaining = max(0, int(deadline - time.time()))

        # ── Step 1: Check source count ────────────────────────────────
        print(f"\n    [Poll #{attempt}] notebook get... ", end="")
        source_count = check_notebook_sources(notebook_id)

        if source_count > 0:
            print(f"{source_count} sources found!")
            return {
                "notebook_id": notebook_id,
                "source_count": source_count,
                "status": "ready",
            }

        if source_count == 0:
            print(f"0 sources.", end="")
        else:
            print(f"error.", end="")

        # ── Step 2: Check research status & import ────────────────────
        if not imported:
            print(f" Checking research... ", end="")
            # research status uses --max-wait 300 internally (waits up to 5 min)
            status, found_task_id = try_research_status(notebook_id, task_id or "")

            # Update task_id if we discovered one
            if found_task_id and not task_id:
                task_id = found_task_id
                print(f"[discovered task_id: {task_id[:12]}...] ", end="")

            print(f"[{status}]", end="")

            if status == "completed":
                effective_task_id = task_id or found_task_id
                if effective_task_id:
                    print(f"\n    Research completed! Importing sources...")
                    success = try_research_import(notebook_id, effective_task_id)
                    if success:
                        imported = True
                        # Check sources immediately after import
                        print(f"    Re-checking sources after import... ", end="")
                        source_count = check_notebook_sources(notebook_id)
                        if source_count > 0:
                            print(f"{source_count} sources found!")
                            return {
                                "notebook_id": notebook_id,
                                "source_count": source_count,
                                "status": "ready",
                            }
                        print(f"still 0, sources may take a moment to appear.")
                else:
                    print(f"\n    Research completed but no task_id to import with!")

            elif status == "no_research":
                print(f" No pending research found.", end="")

        print(f" Waiting {interval}s... ({remaining}s left)")
        time.sleep(interval)

    print(f"\n    Timeout after {max_wait}s.")
    return {
        "notebook_id": notebook_id,
        "source_count": 0,
        "status": "timeout",
    }
