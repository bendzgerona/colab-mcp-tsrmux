#!/usr/bin/env python3
"""MCP stdio proxy for https://colaboratory.googleapis.com/mcp.

The Colab MCP endpoint accepts a plain Google OAuth bearer token, but it
publishes no OAuth authorization-server metadata and does not support dynamic
client registration, so `opencode mcp auth colab` can never complete.

This proxy speaks MCP over stdio to the client and forwards every JSON-RPC
message to the remote endpoint with an access token from Application Default
Credentials (ADC). ADC must have been created with the Colaboratory scope:

    gcloud auth application-default login \
        --scopes=https://www.googleapis.com/auth/colaboratory,\
https://www.googleapis.com/auth/cloud-platform,\
https://www.googleapis.com/auth/userinfo.email

On Termux without a browser, use adc_login.py from this repository to drive
that login over a pseudo-terminal.

No secret is stored here: the token is fetched from gcloud on demand and kept
only in memory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

REMOTE = os.environ.get("COLAB_MCP_URL", "https://colaboratory.googleapis.com/mcp")
GCLOUD = shutil.which("gcloud") or "/data/data/com.termux/files/usr/bin/gcloud"
ADC_PATH = os.environ.get(
    "GOOGLE_APPLICATION_CREDENTIALS",
    os.path.expanduser("~/.config/gcloud/application_default_credentials.json"),
)
TOKEN_TTL = 45 * 60  # access tokens live ~60 min

_token: str | None = None
_token_at = 0.0


def quota_project() -> str | None:
    """The Colab API refuses ADC calls without a quota project header."""
    project = os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT")
    if project:
        return project
    try:
        with open(ADC_PATH) as fh:
            return json.load(fh).get("quota_project_id")
    except (OSError, ValueError):
        return None


def access_token() -> str:
    """Return a cached access token, preferring ADC (which carries the Colab scope)."""
    global _token, _token_at
    if _token and time.time() - _token_at < TOKEN_TTL:
        return _token

    env = dict(os.environ)
    env.setdefault("CLOUDSDK_CORE_DISABLE_PROMPTS", "1")

    errors: list[str] = []
    for args in (["auth", "application-default", "print-access-token"],
                 ["auth", "print-access-token"]):
        try:
            out = subprocess.run(
                [GCLOUD, *args],
                capture_output=True,
                text=True,
                env=env,
                check=True,
                timeout=60,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            detail = getattr(exc, "stderr", "") or repr(exc)
            errors.append(f"{' '.join(args)}: {detail.strip()[:300]}")
            continue
        tok = out.stdout.strip()
        if tok:
            _token, _token_at = tok, time.time()
            return tok
        errors.append(f"{' '.join(args)}: empty output")

    raise RuntimeError(
        "no gcloud access token; run adc_login.py first. Tried: " + " | ".join(errors)
    )


def post(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    headers = {
        "Authorization": f"Bearer {access_token()}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    project = quota_project()
    if project:
        headers["x-goog-user-project"] = project
    req = urllib.request.Request(
        REMOTE,
        data=body,
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()


def messages(raw: bytes):
    """Decode either a JSON body or an SSE stream into JSON-RPC messages."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return
    if text.startswith("{"):
        yield json.loads(text)
        return
    data: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            chunk = "\n".join(data)
            data = []
            if chunk and chunk != "[DONE]":
                yield json.loads(chunk)
    if data:
        chunk = "\n".join(data)
        if chunk and chunk != "[DONE]":
            yield json.loads(chunk)


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        has_id = "id" in payload
        try:
            raw = post(payload)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            if has_id:
                emit({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"code": -32000, "message": f"HTTP {e.code}: {detail}"},
                })
            continue
        except Exception as e:  # noqa: BLE001 - proxy must never die on one message
            if has_id:
                emit({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"code": -32000, "message": repr(e)},
                })
            continue
        try:
            for msg in messages(raw):
                # Forward responses and server-initiated notifications alike.
                emit(msg)
        except Exception as e:  # noqa: BLE001
            if has_id:
                emit({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"code": -32000, "message": f"bad upstream response: {e!r}"},
                })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
