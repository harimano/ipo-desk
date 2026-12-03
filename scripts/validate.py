#!/usr/bin/env python3
"""Gate for data/latest.json. Exits non-zero -> CI must NOT commit or deploy.

  python3 scripts/validate.py                              # full check of data/latest.json
  python3 scripts/validate.py --prev <path to previous>    # + delta sanity against what is live
  python3 scripts/validate.py --max-age-hours 6            # freshness

Ported from the db-era validate.py (claude/scripts/validate.py) on 17 Sep 2026, with the one
hardening that day taught: a --prev that resolves to nothing is an ERROR, never a silent skip.
In CI, --prev is the committed latest.json from HEAD and the candidate is the working copy.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

TOP_LEVEL = ["meta", "mainboard", "sme", "recent", "expected", "offers", "lot", "comps", "listedPerf",
             "priceHistory", "flows", "news", "integrity", "investors", "anchors", "quota", "current", "sheets", "calendar"]
STATUSES = {"Open", "Upcoming", "Closed", "Listed"}
BUCKETS = {"approved", "awaited", "done", "drhp", "dropped"}
ISO_FIELDS = {"close", "date", "disclosedDate", "listDate", "listedDate", "listing", "listingDate", "open",
              "recordDate", "stageDate"}
FREE_TEXT = {"dates", "when"}
MAX_DOC_BYTES = 6 * 1024 * 1024      # what the page fetches at boot (compact JSON, the lazy parts left out); generous, but a
                                     # runaway is still a bug. 1 Oct 2026: the file on disk is written with indent=1 (4.9 MB)
                                     # while the parts the page fetches are compact (3.3 MB) — the cap had been counting
                                     # whitespace nobody downloads. 29 Oct 2026: the on-demand books part (anchor books and
                                     # track records, still backfilling 1,300 IPOs) is left out too — boot.js never fetches
                                     # it, so it was the only thing that would have hit the cap this year — and gets its own.
MAX_LAZY_BYTES = 16 * 1024 * 1024    # the on-demand parts together (records.js fetches books.json when a reader opens that card)
LAZY_KEYS = ("anchorBooks", "trackRecords")   # = the keys of collector/layout.py's LAZY groups; tests/test_validate_cap.py keeps them equal
MAX_ITEM_LOSS = 0.30
MIN_CENSUS = 8
MIN_CENSUS_NESTED = 24     # a list summed across rows (facts.recs, anchors[].investors) must be this big before a loss counts:
                           # 23 Sep 2026, three board rows losing their broker-view list read as "9 -> 6, 33% loss" and blocked a run

errors: list[str] = []
warnings: list[str] = []


def err(m):
    errors.append(m)


def warn(m):
    warnings.append(m)


def iso(s):
    try:
        dt.date.fromisoformat(s)
        return True
    except Exception:
        return False


def walk_dates(o, where):
    if isinstance(o, dict):
        for k, v in o.items():
            if k in FREE_TEXT:
                continue
            if k in ISO_FIELDS and isinstance(v, str) and v.strip():
                if not iso(v[:10]):
                    err(f"{where}: {k}={v!r} is not YYYY-MM-DD")
            else:
                walk_dates(v, where)
    elif isinstance(o, list):
        for x in o:
            walk_dates(x, where)


LISTED_GRACE_DAYS = 1      # collector/modules/calendar.py: a Listed row leaves the board this many days after its listing date
RECENT_DAYS = 28           # collector/schema.py CAPS["recent.days"]: assemble.enforce_caps drops a recent listing after this


def retire_due(prev: dict, new: dict) -> dict:
    """`prev` without the board rows the calendar is SUPPOSED to retire by the new document's date.

    Six mainboard issues listed on 17 Sep 2026 and all left the board on the 19th: 19 -> 13 rows, "32% loss", and a good
    run was refused. A row ageing out on schedule is not a loss; a row vanishing before its time still is, and still counts.

    `recent` ages the same way, 28 days after listing: on 16 Oct 2026 the nine 17 Sep listings left together carrying 30 of
    the list's 64 source tags — the rows were a 30% loss (allowed), their summed `sources` 47% (refused), and every run
    that day was blocked. The cutoff mirrors assemble.enforce_caps, which uses the IST date like `meta.asOf`."""
    day = str((new.get("meta") or {}).get("asOf") or "")[:10]
    try:
        cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=LISTED_GRACE_DAYS)).isoformat()
    except ValueError:
        return prev
    out = dict(prev)
    gone: set[str] = set()
    for k in ("mainboard", "sme"):
        keep = []
        for r in prev.get(k) or []:
            if isinstance(r, dict) and r.get("listing") and str(r["listing"])[:10] < cutoff:
                if r.get("igId") is not None:
                    gone.add(str(r["igId"]))
            else:
                keep.append(r)
        out[k] = keep
    if isinstance(prev.get("recent"), list):
        recent_cut = (dt.date.fromisoformat(day) - dt.timedelta(days=RECENT_DAYS)).isoformat()
        out["recent"] = [r for r in prev["recent"]
                         if not (isinstance(r, dict) and str(r.get("listingDate") or "9999")[:10] < recent_cut)]
    # the Research record behind a retired row leaves with it (details keeps records only for rows on the board):
    # four listings retiring together on 22 Sep 2026 read as 34 "100% loss" errors and blocked every full run
    if gone and isinstance(prev.get("records"), dict):
        out["records"] = {i: v for i, v in prev["records"].items() if str(i) not in gone}
    return out


def census(o, path="", acc=None, in_row=False):
    """Count every collection so a loss anywhere in the tree is visible.

    Top level: a list's length, a dict's key count (lot, priceHistory, sheets… are dicts keyed by name). Inside the
    rows of a list the measure changes: a nested list is SUMMED across all rows (`anchors[]/investors` = every
    investor on file), and a row's own nested objects are not counted at all. They used to be — overwritten row by
    row, so the figure was whichever row came last, and a board whose last listing had 7 KPI fields instead of 15
    read as a 53% loss (18 Sep 2026). How many keys one listing's `facts.kpis` has is not a collection."""
    acc = {} if acc is None else acc
    key = path or "/"
    if isinstance(o, dict):
        if not in_row:
            acc[key] = len(o)
        for k, v in o.items():
            census(v, f"{path}/{k}", acc, in_row)
    elif isinstance(o, list):
        acc[key] = acc.get(key, 0) + len(o) if in_row else len(o)
        for v in o:
            if isinstance(v, (dict, list)):
                census(v, f"{path}[]", acc, True)
    return acc


def published_bytes(data: dict) -> tuple[int, int]:
    """(bytes the page fetches at boot, bytes of the on-demand parts), both compact — what a reader downloads."""
    compact = lambda obj: len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf8"))
    lazy = sum(compact(data[k]) for k in LAZY_KEYS if k in data)
    boot = compact({k: v for k, v in data.items() if k not in LAZY_KEYS})
    return boot, lazy


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default="data/latest.json")
    ap.add_argument("--prev", help="previous latest.json to delta-check against")
    ap.add_argument("--max-age-hours", type=float, default=168)
    a = ap.parse_args()
    p = pathlib.Path(a.path)

    # 1. presence + parse + size
    if not p.exists():
        err(f"{p} does not exist")
        return report()
    try:
        data = json.loads(p.read_text(encoding="utf8"))
    except Exception as e:
        err(f"{p}: does not parse — {e}")
        return report()
    sz, lazy = published_bytes(data)
    if sz > MAX_DOC_BYTES:
        err(f"{p}: {sz:,} B published at boot (compact, on-demand parts left out) exceeds the {MAX_DOC_BYTES:,} B cap")
    elif sz > 0.8 * MAX_DOC_BYTES:
        warn(f"{p}: {sz:,} B published at boot (compact) is over 80% of the {MAX_DOC_BYTES:,} B cap")
    if lazy > MAX_LAZY_BYTES:
        err(f"{p}: {lazy:,} B of on-demand parts ({', '.join(LAZY_KEYS)}) exceeds the {MAX_LAZY_BYTES:,} B cap")
    elif lazy > 0.8 * MAX_LAZY_BYTES:
        warn(f"{p}: {lazy:,} B of on-demand parts is over 80% of the {MAX_LAZY_BYTES:,} B cap")
    for k in TOP_LEVEL:
        if k not in data:
            err(f"missing top-level key {k!r}")
    if errors:
        return report()

    # 2. required content
    meta = data.get("meta") or {}
    for k in ("asOf", "label"):
        if not meta.get(k):
            err(f"meta.{k} is missing or empty")
    # An empty board is a lull, not a loss, when the calendar module itself answered ok: it already raises
    # SourceChanged when BOTH lists come back empty, so one empty beside a live other is attested. 7 Nov 2026:
    # the only mainboard row retired on schedule, "mainboard is missing or empty" refused the 01:13 full run,
    # and every run would have refused until the next mainboard issue was announced.
    cal_ok = any(c.get("area") == "calendar" and c.get("status") == "ok"
                 for c in ((data.get("integrity") or {}).get("checks") or []) if isinstance(c, dict))
    if not data.get("mainboard") and not data.get("sme"):
        err("mainboard and sme are both empty — no board at all is never a lull")
    for k in ("mainboard", "sme"):
        if not isinstance(data.get(k), list):
            err(f"{k} is missing")
        elif not data[k] and cal_ok:
            warn(f"{k} is empty: no {k} issue on the calendar today (the calendar check is ok)")
        elif not data[k]:
            err(f"{k} is empty and the calendar check is not ok — a source failure, not a lull")

    # 3. enums + row keys
    for k in ("mainboard", "sme", "recent"):
        seen = set()
        for r in data.get(k, []):
            name = r.get("name")
            if not name:
                err(f"{k}: row without a name")
            elif name in seen:
                err(f"{k}: duplicate row name {name!r}")
            seen.add(name)
            if k != "recent" and r.get("status") not in STATUSES:
                err(f"{k} '{name}': status {r.get('status')!r} not in {sorted(STATUSES)}")
    for r in data.get("quota", []):
        if r.get("bucket") not in BUCKETS:
            err(f"quota '{r.get('name', '?')}': bucket {r.get('bucket')!r} not in {sorted(BUCKETS)}")

    # 4. dates
    walk_dates(data, "latest")

    # 5. freshness
    if meta.get("asOf"):
        try:
            ts = dt.datetime.fromisoformat(meta["asOf"])
            now = dt.datetime.now(ts.tzinfo)
            age = (now - ts).total_seconds() / 3600
            if age < -0.5:
                err(f"meta.asOf {meta['asOf']} is in the future")
            elif age > a.max_age_hours:
                err(f"meta.asOf is {age:.1f}h old, limit {a.max_age_hours}h")
        except Exception as e:
            err(f"meta.asOf {meta['asOf']!r} does not parse — {e}")

    # 6. integrity must say something about this run
    checks = (data.get("integrity") or {}).get("checks") or []
    if not checks:
        err("integrity.checks is empty — the run did not record what it did")
    stale = [c["area"] for c in checks if c.get("status") in ("stale", "blocked")]
    if stale:
        warn(f"sections kept from a previous run: {', '.join(stale)}")

    # 7. delta sanity against what is live — and it must actually run
    if a.prev:
        pp = pathlib.Path(a.prev)
        if not pp.exists():
            err(f"--prev {a.prev!r} does not exist. The delta check DID NOT RUN. Fix the path; do not write unchecked data.")
        else:
            try:
                prev = json.loads(pp.read_text(encoding="utf8"))
            except Exception as e:
                err(f"--prev {a.prev!r} does not parse ({e}). The delta check DID NOT RUN.")
                prev = None
            if prev is not None:
                old_c, new_c = census(retire_due(prev, data)), census(data)
                compared = 0
                for path, old in old_c.items():
                    # /meta/unresolved is a to-do list the collector rebuilds each run; it shrinking is the goal
                    # /records/<id>/… is one listing's fetched sheet: its tables shrink when the source re-cuts them
                    # (a reservation table goes from 8 rows to 3 once the issue closes — 23 Sep 2026, 9 errors, run refused);
                    # the number of records is still checked at /records.
                    # /players/books/<id> is one UNLISTED issue's anchor line-up: it leaves the day the issue
                    # lists (NSE, 24 Sep 2026: "18 -> 0, 100% loss" refused three full runs in a row).
                    # /players/covered and /players/names are keyed by unlisted issue the same way: thirteen issues
                    # listing over 5-6 Oct 2026 read as "30 -> 18, 40% loss" and refused the first good run after a
                    # dependency break. Each one moved into /players/frozen, which is still gated and only ever grows.
                    # /calendar is a rolling -7/+45 day window rebuilt from scratch every run: a quiet fortnight after a
                    # crowded one is fewer events, not a loss.
                    # /flows/trend/nsdl/days is THIS month's days on NSDL's page: it starts again on the 1st (1 Dec 2026:
                    # "19 -> 3, 84% loss" refused every full run for two days; the calendar never ran and board rows sat
                    # at Upcoming past their opening day). An empty or reshaped page already raises in sources/nsdl.py.
                    if (old < MIN_CENSUS or path.startswith(("/integrity", "/news", "/records/", "/players/books/", "/calendar",
                                                             "/flows/trend/nsdl/days"))
                            or path == "/meta/unresolved"
                            or path in ("/players/covered", "/players/names")
                            or ("[]" in path and old < MIN_CENSUS_NESTED)):
                        continue
                    compared += 1
                    new = new_c.get(path, 0)
                    if (old - new) / old > MAX_ITEM_LOSS:
                        err(f"latest{path}: {old} -> {new} items ({100 * (old - new) / old:.0f}% loss, limit {100 * MAX_ITEM_LOSS:.0f}%)")
                if compared == 0:
                    err("--prev had no collection large enough to compare. The delta check DID NOT RUN.")
    return report()


def report() -> int:
    for w in warnings:
        print(f"WARN  {w}")
    if errors:
        print(f"\nFAIL — {len(errors)} error(s); do not write:")
        for e in errors[:25]:
            print(f"  · {e}")
        if len(errors) > 25:
            print(f"  · ... and {len(errors) - 25} more")
        return 1
    print("PASS — data is safe to write")
    return 0


if __name__ == "__main__":
    sys.exit(main())
