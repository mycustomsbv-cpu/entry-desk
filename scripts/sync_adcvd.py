#!/usr/bin/env python3
"""Weekly update of the AD/CVD orders used by Entry Desk. Standard library only.

1. Reads the Federal Register for new orders and for notices that end an order.
2. Reads the US Commerce Department page of every order for its tariff codes.
3. Saves the result in Supabase in one step. If anything looks wrong, nothing is saved.

It updates the list of orders and their tariff codes. It does not update deposit rates.

Environment: SUPABASE_URL, SUPABASE_SECRET_KEY (never put this key in the web page).
Try it without saving:  python scripts/sync_adcvd.py --dry-run
"""
import concurrent.futures
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

FR = "https://www.federalregister.gov/api/v1/documents.json"
CASE_PAGE = "https://beta.trade.gov/adcvd?adcvdcase="
CASE = re.compile(r"\b[AC]-\d{3}-\d{3}\b")
OVERLAP_DAYS = 21       # read some older notices again, in case one was published late
MAX_UNREADABLE = 0.05   # more unreadable case pages than this stops the run

NEW_ORDER = re.compile(r"\bduty orders?\b", re.I)
ISSUED = re.compile(r"\b(imposition|issuance) of (an? )?(antidumping|countervailing) duty order", re.I)
NOT_NEW = re.compile(
    r"continuation|revocation|revoke|\breviews?\b|initiation|scope|circumvent|court|preliminary"
    r"|rescission|clarification|postpone|extension|opportunity|advance notification|request|changed"
    r"|suspended|covered merchandise|not in harmony|\btermination|agreement suspending|proposed|exclu", re.I)
ENDED = re.compile(r"\brevocation of\b", re.I)
NOT_ENDED = re.compile(
    r"in part|partial|intent|preliminary|initiation|consideration|request|not to revoke|court"
    r"|opportunity|advance notification|correction|continuation|exclu", re.I)


def fetch(url, data=None, headers=None, tries=4):
    for n in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "adcvd-weekly-check/1.0", **(headers or {})})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429 or n == tries - 1:
                raise RuntimeError(f"{url.split('?')[0]}: HTTP {e.code} {e.read()[:300].decode('utf-8', 'replace')}") from None
        except OSError:
            if n == tries - 1:
                raise
        time.sleep(3 * 2 ** n)


# ---------- official sources ----------

def notices(since):
    """Federal Register notices of the Commerce Department since a date."""
    found = {}
    for term in ('"duty order"', '"duty orders"', "revocation"):
        page = 1
        while True:
            q = [("conditions[term]", term), ("conditions[agencies][]", "international-trade-administration"),
                 ("conditions[publication_date][gte]", since), ("per_page", 500), ("page", page)]
            q += [("fields[]", f) for f in ("title", "docket_ids", "publication_date", "document_number", "html_url")]
            d = json.loads(fetch(FR + "?" + urllib.parse.urlencode(q)))
            if "count" not in d:
                raise RuntimeError("the Federal Register gave an unexpected answer")
            for r in d.get("results") or []:
                found[r["document_number"]] = r
            if page >= (d.get("total_pages") or 1):
                break
            page += 1
    return sorted(found.values(), key=lambda r: (r["publication_date"], r["document_number"]))


def cases_in(notice):
    return sorted(set(CASE.findall(" ".join(notice.get("docket_ids") or []))))


def is_new_order(title):
    return bool(ISSUED.search(title) or (NEW_ORDER.search(title) and not NOT_NEW.search(title)))


def is_ended(title):
    return bool(ENDED.search(title) and not NOT_ENDED.search(title))


def read_case_page(text, case):
    """Tariff codes on an official case page, digits only. None when it is not that page."""
    if not re.search(r"Case\s*#\s*" + re.escape(case), re.sub(r"<[^>]+>", "", text)) or 'id="hts"' not in text:
        return None
    codes = {re.sub(r"\D", "", html.unescape(c)) for c in re.findall(r'<div class="hts-item">([^<]*)</div>', text)}
    return sorted(c for c in codes if 4 <= len(c) <= 10)


def case_pages(cases):
    def one(case):
        try:
            got = read_case_page(fetch(CASE_PAGE + case), case)
        except (RuntimeError, OSError):
            got = None
        time.sleep(0.4)
        return case, got
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        return dict(pool.map(one, cases))


# ---------- comparison ----------

def covered(code, codes):
    return any(code.startswith(p) for p in codes)


def related(code, codes):
    return any(code.startswith(p) or p.startswith(code) for p in codes)


def tidy(codes):
    """Without codes already covered by a shorter one."""
    codes = set(codes)
    return sorted(c for c in codes if not any(c != p and c.startswith(p) for p in codes))


def name_of(notice, case, saved):
    """Product and country of a new order, from the notice title and the case number."""
    title = re.split(r":\s", notice["title"])[0]
    product, _, where = re.sub(r"\s+", " ", title).partition(" From ")
    product = re.sub(r"^Certain\s+", "", product).strip()
    for r in saved.values():                    # digits 3-5 of a case number name the country
        if r["case_no"][2:5] == case[2:5]:
            return product, r["iso"], r["country"]
    single = where and not re.search(r",| and ", where)
    return product, "", re.sub(r"^the ", "", where) if single else "Country to be confirmed"


def compare(saved, log, news, pages):
    """saved: case -> row; log: earlier changes; news: notices; pages: case -> codes or None.
    Returns new rows, changes to record and ids of changes to cancel."""
    rows = {k: dict(v) for k, v in saved.items()}
    waiting = {(c["case_no"], c["kind"]): c for c in log if c["status"] == "open"}
    changes, cancel = [], []

    def note(row, kind, codes=(), detail=""):
        changes.append({"case": row["case_no"], "kind": kind, "product": row["product"],
                        "country": row["country"], "codes": list(codes), "detail": detail})

    for n in news:
        if is_new_order(n["title"]):
            for case in cases_in(n):
                if case in saved:
                    # after the order date only an ended suspension agreement can bring a new order notice
                    if rows[case]["suspended"] and ISSUED.search(n["title"]) and n["publication_date"] > rows[case]["order_date"]:
                        rows[case].update(suspended=False, order_date=n["publication_date"])
                        note(rows[case], "status", detail="Now a duty order. The suspension agreement has ended.")
                    continue
                over = [c for c in log if c["case_no"] == case and c["kind"] == "order_gone" and c["status"] == "confirmed"]
                if case in rows or any(c["found"] >= n["publication_date"] for c in over):
                    continue
                product, iso, country = name_of(n, case, saved)
                codes = pages.get(case) or []
                rows[case] = {"case_no": case, "iso": iso, "country": country, "product": product,
                              "order_date": n["publication_date"], "codes": " ".join(tidy(codes)),
                              "suspended": False, "official": " ".join(codes)}
                note(rows[case], "new_order", tidy(codes))
        elif is_ended(n["title"]):
            for case in cases_in(n):
                told = any(c["case_no"] == case and c["kind"] == "order_gone" and
                           c["found"] >= n["publication_date"] for c in log)
                if case in saved and not told and (case, "order_gone") not in waiting and \
                        not any(c["case"] == case and c["kind"] == "order_gone" for c in changes):
                    note(rows[case], "order_gone", rows[case]["codes"].split())

    for case, r in saved.items():
        now, before, have = pages.get(case), r["official"].split(), r["codes"].split()
        if not now:                             # page not readable, or it lists no codes: keep what we have
            continue
        new = tidy(c for c in now if c not in before and not covered(c, have))
        gone = [c for c in have if related(c, before) and not related(c, now)]
        told = waiting.get((case, "codes_gone"))
        if told and not any(c in have and not related(c, now) for c in told["codes"]):
            cancel.append(told["id"])           # the codes are listed again
        # codes already waiting for confirmation are in "official" no longer, so they are not repeated
        if new:
            note(r, "new_codes", new)
            rows[case]["codes"] = " ".join(tidy(have + new))
        if gone:
            note(r, "codes_gone", gone)
        rows[case]["official"] = " ".join(now)
    return list(rows.values()), changes, cancel


# ---------- Supabase ----------

class Supabase:
    def __init__(self):
        self.url = (os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
        key = (os.environ.get("SUPABASE_SECRET_KEY") or "").strip()
        if not self.url or not key:
            raise SystemExit("SUPABASE_URL or SUPABASE_SECRET_KEY is missing. Add the secret in GitHub: "
                             "Settings > Secrets and variables > Actions.")
        if key.startswith("sb_publishable_"):
            raise SystemExit("SUPABASE_SECRET_KEY holds the publishable key. Use the secret key.")
        self.headers = {"apikey": key, "Content-Type": "application/json"}
        if key.startswith("eyJ"):               # older service_role key
            self.headers["Authorization"] = "Bearer " + key

    def rows(self, table, order):
        out = []
        while True:                             # Supabase returns at most 1000 rows at a time
            part = json.loads(fetch(f"{self.url}/rest/v1/{table}?select=*&order={order}&limit=500&offset={len(out)}",
                                    headers=self.headers))
            out += part
            if len(part) < 500:
                return out

    def apply(self, payload):
        return json.loads(fetch(f"{self.url}/rest/v1/rpc/adcvd_apply", json.dumps({"p": payload}).encode(),
                                self.headers))


def main():
    db, start = Supabase(), dt.datetime.now(dt.timezone.utc)
    saved = {r["case_no"]: r for r in db.rows("adcvd_orders", "case_no")}
    state = db.rows("adcvd_state", "only_row")
    if not saved or not state:
        raise SystemExit("The AD/CVD tables are empty. Run supabase/adcvd_setup.sql in the Supabase SQL Editor first.")
    last = dt.datetime.fromisoformat(state[0]["checked_at"].replace("Z", "+00:00"))
    since = (last - dt.timedelta(days=OVERLAP_DAYS)).date().isoformat()
    news = notices(since)
    if not news and (start - last).days >= 0:
        raise SystemExit(f"Stopped, nothing saved: no Commerce Department notices found since {since}.")
    cases = set(saved) | {c for n in news if is_new_order(n["title"]) for c in cases_in(n)}
    print(f"{len(saved)} saved orders, {len(news)} notices since {since}, reading {len(cases)} case pages")
    pages = case_pages(sorted(cases))
    unreadable = [c for c in saved if pages[c] is None]
    if len(unreadable) > MAX_UNREADABLE * len(saved):
        raise SystemExit(f"Stopped, nothing saved: {len(unreadable)} of {len(saved)} official case pages could not be read.")
    if unreadable:
        print("Not readable this time, kept as saved:", ", ".join(unreadable))
    rows, changes, cancel = compare(saved, db.rows("adcvd_changes", "id"), news, pages)
    for c in changes:
        print(f"{c['kind']:<11} {c['case']}  {c['product']}, {c['country']}  {' '.join(c['codes'][:6])}")
    print(f"{len(changes)} changes, {len(rows)} orders")
    if "--dry-run" in sys.argv:
        print("Dry run: nothing saved.")
        return
    n = db.apply({"checked": start.isoformat(), "cancel": cancel, "changes": changes,
                  "cases": [[r["case_no"], r["iso"], r["country"], r["product"], r["order_date"], r["codes"],
                             int(r["suspended"]), r["official"]] for r in rows]})
    print(f"Saved {n} orders.")


if __name__ == "__main__":
    main()
