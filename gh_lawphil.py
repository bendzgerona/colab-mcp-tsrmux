#!/usr/bin/env python3
"""GitHub Actions: lawphil jurisprudence HTML -> zip shard -> Drive.

Env: SHARD, SHARDS, WORKERS, MAX_SECONDS, DRIVE_* (secrets), FOLDER_ID.
Reads worklist_lawphil.json: {"files": [[filename, url], ...]}
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import requests

CLIENT_ID = os.environ.get("DRIVE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("DRIVE_CLIENT_SECRET", "")
REFRESH = os.environ["DRIVE_REFRESH_TOKEN"]
FOLDER_ID = os.environ.get("FOLDER_ID", "1Ev721ABOPaylQhhiOMvKCnWJNO4uJpYX")
QUOTA = os.environ.get("QUOTA_PROJECT", "gen-lang-client-0553080427")
SHARD = int(os.environ.get("SHARD", "0"))
SHARDS = max(1, int(os.environ.get("SHARDS", "10")))
WORKERS = max(1, int(os.environ.get("WORKERS", "2")))
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "5400"))
DELAY = float(os.environ.get("DELAY", "0.3"))
JITTER = float(os.environ.get("JITTER", "0.2"))
TMP = Path("/tmp/lawphil")
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126 Mobile Safari/537.36",
      "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1"}

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UP = "https://www.googleapis.com/upload/drive/v3"
CHUNK = 32 << 20

_lock = threading.Lock()
_tok = {"v": None, "exp": 0.0}


def token() -> str:
    with _lock:
        if _tok["v"] and time.time() < _tok["exp"] - 300:
            return _tok["v"]
        r = requests.post(TOKEN_URL, data={
            "grant_type": "refresh_token", "refresh_token": REFRESH,
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}, timeout=30)
        r.raise_for_status()
        d = r.json()
        _tok["v"], _tok["exp"] = d["access_token"], time.time() + d.get("expires_in", 3600)
        return _tok["v"]


def hdr() -> dict:
    return {"Authorization": "Bearer " + token(), "X-Goog-User-Project": QUOTA}


def drive_find(name: str) -> list[dict]:
    q = f"name = '{name}' and '{FOLDER_ID}' in parents and trashed = false"
    r = requests.get(f"{DRIVE_API}/files", params={"q": q, "fields": "files(id,size)"},
                     headers=hdr(), timeout=30)
    r.raise_for_status()
    return r.json().get("files", [])


def upload(path: Path, name: str) -> None:
    size = path.stat().st_size
    for old in drive_find(name):
        requests.delete(f"{DRIVE_API}/files/{old['id']}", headers=hdr(), timeout=30)
    md5 = hashlib.md5(path.read_bytes()).hexdigest()
    r = requests.post(f"{DRIVE_UP}/files",
                      params={"uploadType": "resumable",
                              "fields": "id,name,size,md5Checksum"},
                      json={"name": name, "parents": [FOLDER_ID]},
                      headers={**hdr(), "X-Upload-Content-Type": "application/zip",
                               "X-Upload-Content-Length": str(size)}, timeout=60)
    r.raise_for_status()
    session = r.headers["Location"]
    pos, final = 0, None
    while final is None:
        end = min(pos + CHUNK, size) - 1
        with open(path, "rb") as fh:
            fh.seek(pos)
            data = fh.read(end - pos + 1)
        r = requests.put(session, data=data, timeout=(30, 900),
                         headers={"Content-Range": f"bytes {pos}-{end}/{size}"})
        if r.status_code in (200, 201):
            final = r.json()
        elif r.status_code == 308:
            rng = r.headers.get("Range")
            pos = int(rng.rsplit("-", 1)[1]) + 1 if rng else pos
        elif r.status_code in (403, 429, 500, 502, 503, 504):
            time.sleep(8)
        else:
            raise RuntimeError(f"upload {r.status_code}: {r.text[:200]}")
    if int(final.get("size", -1)) != size or (final.get("md5Checksum") or "").lower() != md5:
        raise RuntimeError("upload verify mismatch")
    print(f"uploaded {name} {size} bytes", flush=True)


def fetch(url: str) -> bytes:
    r = requests.get(url, headers=UA, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    ct = (r.headers.get("Content-Type") or "").lower()
    body = r.content
    if "html" not in ct or not body:
        raise RuntimeError(f"not html ({ct})")
    sample = body[:8192].lower()
    if b"captcha" in sample or b"just a moment" in sample:
        raise RuntimeError("challenge page")
    return body


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    queue = json.load(open("worklist_lawphil.json"))["files"]
    mine = queue[SHARD::SHARDS]
    print(f"shard={SHARD}/{SHARDS} mine={len(mine)}", flush=True)

    started = time.time()
    deadline = started + MAX_SECONDS
    done = errors = notfound = total_bytes = 0
    fails: list[str] = []

    def task(item: tuple[str, str]) -> None:
        nonlocal done, errors, notfound, total_bytes
        fname, url = item
        dest = TMP / fname
        if dest.exists() and dest.stat().st_size > 0:
            return
        try:
            time.sleep(DELAY + random.uniform(0, JITTER))
            body = fetch(url)
            dest.write_bytes(body)
            with _lock:
                done += 1
                total_bytes += len(body)
        except RuntimeError as exc:
            with _lock:
                if "HTTP 404" in str(exc):
                    notfound += 1
                else:
                    errors += 1
                    fails.append(f"{fname}: {exc}")
        except Exception as exc:  # noqa: BLE001
            with _lock:
                errors += 1
                fails.append(f"{fname}: {type(exc).__name__}")

    pending: set = set()
    it = iter(mine)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while True:
            while len(pending) < WORKERS and time.time() < deadline:
                try:
                    item = next(it)
                except StopIteration:
                    break
                pending.add(pool.submit(task, item))
            if not pending:
                break
            d, pending = wait(pending, timeout=20, return_when=FIRST_COMPLETED)
            pending = set(pending)

    print(f"done={done} 404={notfound} errors={errors} "
          f"bytes={total_bytes/1e6:.1f}MB", flush=True)

    if not any(TMP.iterdir()):
        print("nothing downloaded; no zip", flush=True)
        return 0
    zpath = Path(f"/tmp/lawphil_part_{SHARD:02d}.zip")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for f in sorted(TMP.iterdir()):
            if f.is_file() and not f.name.endswith(".tmp"):
                zf.write(f, arcname=f.name)
    print(f"zip {zpath} {zpath.stat().st_size/1e6:.1f}MB files="
          f"{sum(1 for f in TMP.iterdir() if f.is_file())}", flush=True)
    upload(zpath, zpath.name)
    print(json.dumps({"shard": SHARD, "ok": done, "notfound": notfound,
                      "errors": errors, "fail_sample": fails[:3]}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
