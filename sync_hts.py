#!/usr/bin/env python3
"""
Entry Desk: keep the Supabase tariff schedule current from USITC.

Official source only: USITC HTS REST exportList (https://hts.usitc.gov/reststop/exportList).
Standard library only, so it runs on GitHub Actions with no pip install.

What it does, every run:
  1. Hashes the canary chapters (99, 72, 61) live from USITC and compares them
     with the hashes stored for the current snapshot.
  2. Same hashes -> records "no_change" and stops. The page shows the schedule
     as checked today.
  3. Different (or --force) -> downloads all 99 chapters, writes a NEW snapshot,
     then asks the database to promote it. The database refuses (and the live
     data stays untouched) if chapters are missing, chapter 99 is empty, or the
     line count moved more than 2%.

Environment:
  SUPABASE_URL          https://<project-ref>.supabase.co
  SUPABASE_SECRET_KEY   sb_secret_...   (never put this in the web page)

Usage:
  python sync_hts.py                 daily check, full sync only if USITC changed
  python sync_hts.py --force         full sync now
  python sync_hts.py --allow-big-change   full sync, accept a >2% line-count change
  python sync_hts.py --from-hts-data-js site/hts-data.js
                                     one-time seed from the existing static file
                                     (offline fallback; the next daily run replaces it)
Exit codes: 0 ok / no change, 1 failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

EXPORT_URL = "https://hts.usitc.gov/reststop/exportList"
CANARY = [99, 72, 61]
ALL_CHAPTERS = list(range(1, 100))
EMPTY_OK = {77}                 # chapter 77 is reserved in the HTS
BATCH = 1000
UA = "EntryDesk-sync/1.0 (tariff reference tool)"

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s{2,}")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def clean_text(value) -> str:
    """Strip the HTML USITC embeds in description and unit fields."""
    if not value:
        return ""
    out = _TAG_RE.sub("", str(value))
    out = (out.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
              .replace("&nbsp;", " ").replace("&quot;", '"').replace("&#39;", "'"))
    return _WS_RE.sub(" ", out).strip()


def digits(s: str) -> str:
    return "".join(c for c in str(s or "") if c.isdigit())


# ---------------------------------------------------------------------------
# Supabase REST (PostgREST). New-style keys go in the apikey header only.
# ---------------------------------------------------------------------------
class Supabase:
    def __init__(self, url: str, key: str):
        self.base = url.rstrip("/") + "/rest/v1"
        self.key = key

    def _req(self, method: str, path: str, body=None, prefer: str | None = None):
        headers = {"apikey": self.key, "Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": UA}
        if prefer:
            headers["Prefer"] = prefer
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:600]
            raise RuntimeError(f"Supabase {method} {path.split('?')[0]} -> HTTP {e.code}: {detail}") from None

    def select(self, table: str, query: str = ""):
        return self._req("GET", f"/{table}?{query}")

    def insert(self, table: str, rows, returning: bool = False):
        return self._req("POST", f"/{table}", rows,
                         "return=representation" if returning else "return=minimal")

    def update(self, table: str, match: str, values: dict):
        return self._req("PATCH", f"/{table}?{match}", values, "return=minimal")

    def rpc(self, fn: str, args: dict):
        return self._req("POST", f"/rpc/{fn}", args)


# ---------------------------------------------------------------------------
# USITC
# ---------------------------------------------------------------------------
def fetch_chapter(ch: int) -> list[dict]:
    qs = urllib.parse.urlencode({"from": f"{ch:02d}00", "to": f"{ch:02d}99",
                                 "format": "JSON", "styles": "true"})
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(f"{EXPORT_URL}?{qs}",
                                         headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read().decode("utf-8", errors="replace").strip()
            data = json.loads(body) if body else []
            if isinstance(data, dict):
                data = data.get("results") or data.get("hts") or []
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"USITC chapter {ch:02d} failed after 4 tries: {last}")


def normalize(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    htsno = str(item.get("htsno") or item.get("htsCode") or "").strip()
    if not htsno:
        return None
    fn = item.get("footnotes")
    if isinstance(fn, (list, dict)):
        fn = json.dumps(fn, ensure_ascii=False)
    units = item.get("units")
    return {
        "htsno": htsno,
        "indent": int(item.get("indent") or 0),
        "description": str(item.get("description") or "").strip(),
        "units": ", ".join(units) if isinstance(units, list) else str(units or ""),
        "general": str(item.get("general") or ""),
        "special": str(item.get("special") or ""),
        "other": str(item.get("other") or ""),
        "footnotes": str(fn or ""),
        "quota_qty": str(item.get("quotaQuantity") or ""),
        "additional": str(item.get("additionalDuties") or ""),
    }


def fingerprint(lines: list[dict]) -> tuple[str, int]:
    """Same hash as us_customs_hub.py: rate-bearing fields, order-independent."""
    parts = sorted(f"{l['htsno']}|{l['general']}|{l['special']}|{l['other']}" for l in lines)
    return hashlib.sha1("\n".join(parts).encode("utf-8", "replace")).hexdigest(), len(parts)


def resolve_rates(lines: list[dict]) -> None:
    """10-digit statistical lines usually have blank rate cells and inherit
    from their parent. Resolve that here so the page never has to."""
    with_rate = [(digits(l["htsno"]), l) for l in lines if l["general"] or l["special"]]
    exact = {}
    for d, l in with_rate:
        exact.setdefault(d, l)
    for l in lines:
        l["rate_general"], l["rate_special"] = l["general"], l["special"]
        if l["general"] or l["special"]:
            continue
        d = digits(l["htsno"])
        for cut in (8, 6, 4):
            if len(d) <= cut:
                continue
            parent = exact.get(d[:cut])
            if parent is None:
                cands = [(len(pd), pl) for pd, pl in with_rate if pd.startswith(d[:cut])]
                parent = max(cands, key=lambda t: t[0])[1] if cands else None
            if parent is not None:
                l["rate_general"], l["rate_special"] = parent["general"], parent["special"]
                break


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
def write_snapshot(sb: Supabase, label: str, source: str, by_chapter: dict[int, list[dict]],
                   allow_big_change: bool) -> dict:
    total = sum(len(v) for v in by_chapter.values())
    snap = sb.insert("hts_snapshots", {"revision_label": label, "source": source,
                                       "line_count": total, "status": "loading"}, returning=True)[0]
    sid = snap["id"]
    log(f"snapshot {sid}: writing {total:,} lines")
    try:
        rows, hashes = [], []
        for ch, lines in sorted(by_chapter.items()):
            sha, n = fingerprint(lines)
            hashes.append({"snapshot_id": sid, "chapter": f"{ch:02d}", "sha1": sha, "lines": n})
            for l in lines:
                rows.append({**l, "snapshot_id": sid, "chapter": f"{ch:02d}"})
        for i in range(0, len(rows), BATCH):
            sb.insert("hts_lines", rows[i:i + BATCH])
            if (i // BATCH) % 5 == 0:
                log(f"  {min(i + BATCH, len(rows)):,} / {len(rows):,}")
        sb.insert("chapter_hashes", hashes)
        sb.update("hts_snapshots", f"id=eq.{sid}", {"status": "validated"})
        result = sb.rpc("promote_snapshot", {"p_id": sid, "p_allow_big_change": allow_big_change})
        log(f"promoted: {result}")
        return result
    except Exception:
        # Remove the half-written snapshot; the live one was never touched.
        # The error itself is kept in sync_runs.
        sb._req("DELETE", f"/hts_snapshots?id=eq.{sid}", prefer="return=minimal")
        raise


def full_sync(sb: Supabase, allow_big_change: bool) -> dict:
    by_chapter: dict[int, list[dict]] = {}
    for ch in ALL_CHAPTERS:
        raw = fetch_chapter(ch)
        lines = [l for l in (normalize(i) for i in raw) if l]
        for l in lines:
            l["description"] = clean_text(l["description"])
            l["units"] = clean_text(l["units"])
            l["other"] = clean_text(l["other"])
        lines = [l for l in lines if l["description"]]
        if not lines and ch not in EMPTY_OK:
            raise RuntimeError(f"USITC returned no lines for chapter {ch:02d}; not syncing a partial schedule")
        if lines:
            # de-duplicate on htsno within the chapter (primary key)
            seen, uniq = set(), []
            for l in lines:
                if l["htsno"] not in seen:
                    seen.add(l["htsno"])
                    uniq.append(l)
            resolve_rates(uniq)
            by_chapter[ch] = uniq
        log(f"chapter {ch:02d}: {len(lines)} lines")
        time.sleep(0.35)          # be polite to USITC
    label = f"USITC sync {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC"
    return write_snapshot(sb, label, "USITC HTS REST exportList", by_chapter, allow_big_change)


def check_canaries(sb: Supabase) -> tuple[bool, str]:
    cur = sb.select("hts_snapshots", "is_current=eq.true&select=id")
    if not cur:
        return True, "no current snapshot"
    have = {r["chapter"]: r["sha1"] for r in
            sb.select("chapter_hashes", f"snapshot_id=eq.{cur[0]['id']}&select=chapter,sha1")}
    changed = []
    for ch in CANARY:
        lines = [l for l in (normalize(i) for i in fetch_chapter(ch)) if l]
        sha, _ = fingerprint(lines)
        if have.get(f"{ch:02d}") != sha:
            changed.append(f"{ch:02d}")
    return bool(changed), ("changed chapters: " + ", ".join(changed)) if changed else "canaries unchanged"


def seed_from_file(sb: Supabase, path: str) -> dict:
    s = open(path, encoding="utf-8").read()
    i = s.index("window.HUB.lines=") + len("window.HUB.lines=")
    lines, _ = json.JSONDecoder().raw_decode(s[i:])
    m = re.search(r'"revision":\s*"([^"]+)"', s)
    by_chapter: dict[int, list[dict]] = {}
    for hts, desc, gen, spec, other, units in lines:
        d = digits(hts)
        by_chapter.setdefault(int(d[:2]), []).append({
            "htsno": hts, "indent": None, "description": desc, "units": units,
            "general": gen, "special": spec, "other": other, "footnotes": "",
            "quota_qty": "", "additional": "", "rate_general": gen, "rate_special": spec})
    label = f"seed from hts-data.js ({m.group(1) if m else 'unknown revision'})"
    return write_snapshot(sb, label, "hts-data.js (USITC snapshot, offline seed)", by_chapter, True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-big-change", action="store_true")
    ap.add_argument("--from-hts-data-js")
    a = ap.parse_args()

    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SECRET_KEY")
    if not url or not key:
        print("Set SUPABASE_URL and SUPABASE_SECRET_KEY.", file=sys.stderr)
        return 1
    sb = Supabase(url, key)
    run = sb.insert("sync_runs", {"job": "hts"}, returning=True)[0]

    def finish(status: str, detail: str, rows: int | None = None):
        sb.update("sync_runs", f"id=eq.{run['id']}",
                  {"status": status, "detail": detail[:2000], "rows_changed": rows,
                   "finished_at": datetime.now(timezone.utc).isoformat()})

    try:
        if a.from_hts_data_js:
            res = seed_from_file(sb, a.from_hts_data_js)
            finish("ok", f"seeded from file: {res}", res.get("lines"))
            return 0
        if a.force or a.allow_big_change:
            changed, why = True, "forced"
        else:
            changed, why = check_canaries(sb)
        log(why)
        if not changed:
            finish("no_change", why)
            return 0
        res = full_sync(sb, a.allow_big_change)
        finish("ok", f"{why}; {res}", res.get("lines"))
        return 0
    except Exception as exc:  # noqa: BLE001
        log(f"FAILED: {exc}")
        finish("failed", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
