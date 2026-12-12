#!/usr/bin/env python3
"""GitHub Actions sync: Wayback -> Google Drive for PhilReports volumes.

Env:
  DRIVE_REFRESH_TOKEN  OAuth refresh token (drive.file scope, gcloud client)
  SHARD / SHARDS       shard index and total (interleaved by size for balance)
  WORKERS              parallel downloads per job (default 3)
  LIMIT                max files this job handles (0 = all of its shard)
  FOLDER_ID            Drive folder (defaults to the app-created folder)
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import requests

CLIENT_ID = os.environ.get("DRIVE_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("DRIVE_CLIENT_SECRET", "")
REFRESH = os.environ["DRIVE_REFRESH_TOKEN"]
FOLDER_ID = os.environ.get("FOLDER_ID", "1Ev721ABOPaylQhhiOMvKCnWJNO4uJpYX")
SHARD = int(os.environ.get("SHARD", "0"))
SHARDS = max(1, int(os.environ.get("SHARDS", "1")))
WORKERS = max(1, int(os.environ.get("WORKERS", "3")))
LIMIT = int(os.environ.get("LIMIT", "0"))
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "19800"))  # 5.5 h
QUOTA = os.environ.get("QUOTA_PROJECT", "gen-lang-client-0553080427")

TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UP = "https://www.googleapis.com/upload/drive/v3"
CDX = "https://web.archive.org/cdx/search/cdx"
ORIGIN = "https://elibrary.judiciary.gov.ph/assets/pdf/philrep_ebooks/"
UA = "PhilReportsArchiver/1.0"
CHUNK = 32 << 20
TMP = "/tmp/elib"

_creds_lock = threading.Lock()
_tok: dict = {"value": None, "exp": 0.0}


def token() -> str:
    with _creds_lock:
        if _tok["value"] and time.time() < _tok["exp"] - 300:
            return _tok["value"]
        for attempt in range(5):
            r = requests.post(TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": REFRESH,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            }, timeout=30)
            if r.status_code == 200:
                d = r.json()
                _tok["value"] = d["access_token"]
                _tok["exp"] = time.time() + d.get("expires_in", 3600)
                return _tok["value"]
            if r.status_code in (400, 401):
                raise RuntimeError(f"token refresh {r.status_code}: {r.text[:200]}")
            time.sleep(2 ** attempt)
        raise RuntimeError("token refresh retries exhausted")


def force_refresh() -> None:
    with _creds_lock:
        _tok["value"] = None


def hdr() -> dict:
    return {"Authorization": "Bearer " + token(), "X-Goog-User-Project": QUOTA}


def _rate_limited(r: requests.Response) -> bool:
    try:
        err = r.json().get("error", {})
        reasons = {e.get("reason") for e in err.get("errors", [])} if err else set()
    except ValueError:
        return False
    return bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "backendError"})


def api(method: str, url: str, **kw) -> requests.Response:
    h = {**hdr(), **(kw.pop("headers", {}) or {})}
    last = None
    for attempt in range(7):
        try:
            r = requests.request(method, url, headers=h, timeout=kw.pop("timeout", (15, 180)), **kw)
        except requests.RequestException as exc:
            last = repr(exc)
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code < 300:
            return r
        if r.status_code == 401:
            force_refresh()
            h.update(hdr())
            continue
        if r.status_code == 429 or (r.status_code == 403 and _rate_limited(r)) or r.status_code >= 500:
            last = f"{r.status_code}: {r.text[:160]}"
            time.sleep(min(60, 2 ** attempt + 1))
            continue
        raise RuntimeError(f"{method} {url} -> {r.status_code}: {r.text[:300]}")
    raise RuntimeError(f"{method} {url} retries exhausted: {last}")


def list_existing() -> dict[str, int]:
    out: dict[str, int] = {}
    page = None
    while True:
        params = {"q": f"'{FOLDER_ID}' in parents and trashed = false",
                  "fields": "nextPageToken,files(id,name,size)", "pageSize": 1000}
        if page:
            params["pageToken"] = page
        d = api("GET", f"{DRIVE_API}/files", params=params).json()
        for f in d.get("files", []):
            if f["name"].lower().endswith(".pdf"):
                out[f["name"]] = int(f.get("size", -1))
        page = d.get("nextPageToken")
        if not page:
            return out


def cdx_timestamps(name: str) -> list[str]:
    try:
        r = requests.get(CDX, params={
            "url": ORIGIN + name, "output": "json", "fl": "timestamp,statuscode",
            "filter": "statuscode:200", "limit": 20, "matchType": "exact",
        }, timeout=60, headers={"User-Agent": UA})
        return [row[0] for row in r.json()[1:] if row[1] == "200"]
    except Exception:  # noqa: BLE001
        return []


def fetch(name: str, ts: str, want: int, dest: str) -> str:
    tried: list[str] = []
    queue = [ts]
    last_err = "no attempt"
    while queue:
        t = queue.pop(0)
        if t in tried:
            continue
        tried.append(t)
        url = f"https://web.archive.org/web/{t}id_/{ORIGIN}{name}"
        for attempt in range(3):
            try:
                md5 = hashlib.md5()
                size = 0
                head = b""
                with requests.get(url, stream=True, timeout=(20, 240),
                                  headers={"User-Agent": UA}) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    with open(dest, "wb") as out:
                        for block in resp.iter_content(1 << 20):
                            if not block:
                                continue
                            if size == 0:
                                head = block[:8]
                            size += len(block)
                            md5.update(block)
                            out.write(block)
                if not head.startswith(b"%PDF-"):
                    raise ValueError(f"not PDF: {head!r}")
                if size != want:
                    raise ValueError(f"size {size} != catalog {want}")
                with open(dest, "rb") as fh:
                    fh.seek(max(0, size - 2048))
                    if b"%%EOF" not in fh.read():
                        raise ValueError("no %%EOF")
                return md5.hexdigest()
            except Exception as exc:  # noqa: BLE001
                last_err = repr(exc)
                try:
                    os.unlink(dest)
                except OSError:
                    pass
                time.sleep(min(30, 3 * (2 ** attempt)) + random.uniform(0, 3))
        if len(tried) == 1:
            queue.extend(x for x in cdx_timestamps(name) if x not in tried)
        if len(tried) >= 5:
            break
    raise RuntimeError(f"{name}: {last_err}")


def upload(local: str, name: str, size: int, md5: str) -> None:
    r = api("POST", f"{DRIVE_UP}/files",
            params={"uploadType": "resumable", "fields": "id,name,size,md5Checksum"},
            json={"name": name, "parents": [FOLDER_ID]},
            headers={"X-Upload-Content-Type": "application/pdf",
                     "X-Upload-Content-Length": str(size)})
    session = r.headers.get("Location")
    if not session:
        raise RuntimeError("no resumable session")
    pos, final, stalls = 0, None, 0
    while pos < size and final is None:
        end = min(pos + CHUNK, size) - 1
        with open(local, "rb") as fh:
            fh.seek(pos)
            chunk = fh.read(end - pos + 1)
        progressed = False
        for attempt in range(6):
            r = None
            try:
                r = requests.put(session, data=chunk, timeout=(20, 600),
                                 headers={"Content-Range": f"bytes {pos}-{end}/{size}"})
            except requests.RequestException:
                pass
            if r is not None and r.status_code in (200, 201):
                final = r.json()
                break
            if r is not None and r.status_code == 308:
                rng = r.headers.get("Range")
                newpos = int(rng.rsplit("-", 1)[1]) + 1 if rng else pos
                progressed = newpos > pos
                pos = newpos
                break
            if r is not None and r.status_code == 401:
                force_refresh()
                continue
            if r is not None and r.status_code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"chunk -> {r.status_code}: {r.text[:200]}")
            time.sleep(min(30, 2 * (attempt + 1)))
        else:
            raise RuntimeError("chunk retries exhausted")
        if final is None:
            stalls = 0 if progressed or pos >= size else stalls + 1
            if stalls >= 4:
                raise RuntimeError("upload stalled")
    got_size = int(final.get("size", -1))
    got_md5 = (final.get("md5Checksum") or "").lower()
    if got_size != size or got_md5 != md5:
        raise RuntimeError(f"verify mismatch size={got_size}/{size} md5={got_md5[:8]}/{md5[:8]}")


def main() -> int:
    os.makedirs(TMP, exist_ok=True)

    root = os.path.dirname(os.path.abspath(__file__))
    work = json.load(open(os.path.join(root, "worklist.json")))["files"]
    names = sorted(work, key=lambda n: work[n][1])
    mine = names[SHARD::SHARDS]

    existing = list_existing()
    todo = [n for n in mine if int(existing.get(n, -1)) != work[n][1]]
    if LIMIT:
        todo = todo[:LIMIT]
    print(f"shard={SHARD}/{SHARDS} mine={len(mine)} existing={len(existing)} todo={len(todo)}",
          flush=True)

    started = time.time()
    deadline = started + MAX_SECONDS
    done, done_bytes = 0, 0
    failures: list[tuple[str, str]] = []
    lock = threading.Lock()

    def task(name: str) -> None:
        nonlocal done, done_bytes
        ts, size = work[name]
        dest = os.path.join(TMP, name)
        try:
            time.sleep(random.uniform(0.2, 0.8))
            md5 = fetch(name, ts, size, dest)
            upload(dest, name, size, md5)
            with lock:
                done += 1
                done_bytes += size
                el = max(time.time() - started, 0.001)
                print(f"[{done}/{len(todo)}] OK {name} {size/1e6:.1f}MB "
                      f"total={done_bytes/1e9:.2f}GB {done_bytes/1e6/el:.2f}MB/s", flush=True)
        except Exception as exc:  # noqa: BLE001
            with lock:
                failures.append((name, repr(exc)[:300]))
                print(f"[{done}/{len(todo)}] FAIL {name}: {exc}", flush=True)
        finally:
            try:
                os.unlink(dest)
            except OSError:
                pass

    pending = {}
    queue = list(todo)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while queue or pending:
            while queue and len(pending) < WORKERS and time.time() < deadline:
                pending[pool.submit(task, queue.pop(0))] = True
            if not pending:
                break
            wait(list(pending), timeout=20, return_when=FIRST_COMPLETED)
            pending = {p: v for p, v in pending.items() if not p.done()}

    print(json.dumps({"shard": SHARD, "uploaded": done, "bytes": done_bytes,
                      "remaining": len(queue), "failures": len(failures),
                      "fail_sample": failures[:5]}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
