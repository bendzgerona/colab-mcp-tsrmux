#!/usr/bin/env python3
"""Headless `gcloud auth application-default login` driver.

gcloud refuses to prompt for the verification code unless stdin is a TTY.
This driver runs gcloud on a pseudo-terminal, writes the consent URL to a
file, and types the verification code read from another file. It works on
Termux, in CI, and over SSH - anywhere there is no browser to bounce to
localhost.

Typical use on a phone:

    python3 adc_login.py --url-file /tmp/adc.url --code-file /tmp/adc.code &

    # open the URL printed below on any device signed in as the same account,
    # approve the Colaboratory scope, copy the code, then:
    printf '%s\\n' '<code>' > /tmp/adc.code

On success gcloud writes ~/.config/gcloud/application_default_credentials.json.
The URL file appears within a few seconds; the code file is polled until it
holds a non-empty line.
"""

from __future__ import annotations

import argparse
import os
import pty
import re
import select
import subprocess
import sys
import time

DEFAULT_SCOPES = ",".join(
    [
        "https://www.googleapis.com/auth/colaboratory",
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/userinfo.email",
    ]
)

URL_RE = re.compile(rb"https://accounts\.google\.com/\S+")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scopes", default=DEFAULT_SCOPES)
    parser.add_argument("--url-file", required=True)
    parser.add_argument("--code-file", required=True)
    parser.add_argument("--log-file")
    parser.add_argument("--timeout", type=int, default=900,
                        help="seconds to wait for the browser step (default 900)")
    args = parser.parse_args()

    for path in (args.url_file, args.code_file):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    cmd = [
        "gcloud", "auth", "application-default", "login",
        f"--scopes={args.scopes}", "--no-launch-browser",
    ]
    master, slave = pty.openpty()
    # OAUTHLIB_RELAX_TOKEN_SCOPE: Google may return the granted scopes in a
    # different order and add `openid`; oauthlib treats that as a fatal scope
    # change unless this is set, which makes gcloud crash after the code is
    # redeemed. The granted scope set is exactly what we asked for.
    proc = subprocess.Popen(
        cmd, stdin=slave, stdout=slave, stderr=slave, close_fds=True,
        env={
            **os.environ,
            "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
            "OAUTHLIB_RELAX_TOKEN_SCOPE": "1",
        },
    )
    os.close(slave)

    log = open(args.log_file, "a", buffering=1) if args.log_file else None

    def write_log(text: str) -> None:
        if log:
            log.write(text)

    buf = bytearray()
    url_written = False
    code_sent = False
    deadline = time.time() + args.timeout
    exit_code = 1

    try:
        while True:
            if proc.poll() is not None:
                # Drain whatever is still buffered in the pty.
                while True:
                    r, _, _ = select.select([master], [], [], 0.2)
                    if not r:
                        break
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", "replace")
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    write_log(text)
                    buf.extend(chunk)
                exit_code = proc.returncode
                break

            if time.time() > deadline:
                proc.terminate()
                print("\n[adc_login] timed out waiting for the browser step", file=sys.stderr)
                break

            r, _, _ = select.select([master], [], [], 0.5)
            if r:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    chunk = b""
                if chunk:
                    text = chunk.decode("utf-8", "replace")
                    sys.stdout.write(text)
                    sys.stdout.flush()
                    write_log(text)
                    buf.extend(chunk)
                    if not url_written:
                        match = URL_RE.search(bytes(buf))
                        if match:
                            with open(args.url_file, "w") as fh:
                                fh.write(match.group(0).decode() + "\n")
                            url_written = True
                            print(f"\n[adc_login] URL written to {args.url_file}")

            if url_written and not code_sent and os.path.exists(args.code_file):
                code = open(args.code_file).read().strip()
                if code:
                    os.write(master, (code + "\n").encode())
                    code_sent = True
                    print("[adc_login] verification code sent")
                    write_log("\n[adc_login] verification code sent\n")

        if exit_code == 0:
            print("[adc_login] success: ADC written")
        else:
            print(f"[adc_login] gcloud exited {exit_code}", file=sys.stderr)
    finally:
        if proc.poll() is None:
            proc.terminate()
        if log:
            log.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
