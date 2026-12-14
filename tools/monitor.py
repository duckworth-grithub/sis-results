#!/usr/bin/env python3
"""Daily health check for the results reports. Standard library only; reads public files, never survey data.

Usage (from the repo root):
    python3 tools/monitor.py                  # check the live site
    python3 tools/monitor.py --site http://localhost:8000 --no-sync

What it checks:
  1. The live page, script, stylesheet and data file all load.
  2. The live script is the one in this repo (the last push was published).
  3. The live data file parses, is recent (MAX_AGE_HOURS) and is the one in this repo (the last refresh was
     published; a failed Pages deploy leaves the site on old numbers).
  4. Every audience has responses and no question has gone empty (a renamed or removed survey question).
  5. The export met no answer codes missing from its codebooks (someone edited answer choices in Qualtrics).
  6. Every saved test link in tools/test-links.txt is still read correctly by the page (check_results_url.py).

Prints one line per check and a summary. Exit status 1 if anything failed. With --summary FILE it also writes
the failures as Markdown, for the alert issue.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AUDIENCES = ["student", "educator", "elementary", "librarian"]
MAX_AGE_HOURS = 48     # the refresh runs daily but GitHub starts it hours late; two days means a missed run
SYNC_GRACE_MIN = 45    # a refresh this recent may still be publishing
SMALL_N = 50           # below this an empty question is plausible; above it something broke

results = []  # (ok, name, detail)


def record(ok, name, detail=""):
    results.append((ok, name, detail))
    print(("ok    " if ok else "FAIL  ") + name + (": " + detail if detail else ""))


def fetch(url):
    """(status, bytes). Cache-busted so a CDN copy can't hide a change."""
    req = urllib.request.Request(url + "?monitor=" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
                                 headers={"User-Agent": "results-monitor", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:  # DNS, TLS, timeout
        return 0, str(e).encode()


def local(path):
    with open(os.path.join(ROOT, path), "rb") as fh:
        return fh.read()


def parse_time(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def check_site(site, sync):
    live = {}
    for path in ["index.html", "app.js", "styles.css", "results/results-data.json"]:
        status, body = fetch(site + "/" + path)
        ok = status == 200 and len(body) > 0
        record(ok, f"loads: {path}", "" if ok else f"HTTP {status or 'no reply'} {body[:80].decode(errors='replace') if not status else ''}".strip())
        if ok:
            live[path] = body
    if "index.html" in live and b"app.js" not in live["index.html"]:
        record(False, "page includes app.js", "index.html no longer loads the report script")
    if sync and "app.js" in live:
        same = live["app.js"] == local("app.js")
        record(same, "live script matches the repo", "" if same else "the site is serving a different app.js than main; the last push may not have deployed")
    return live.get("results/results-data.json")


def check_data(raw, sync):
    try:
        data = json.loads(raw)
        made = parse_time(data["generated_at"])
    except Exception as e:
        record(False, "data file parses", f"{type(e).__name__}: {e}. The page is showing sample numbers.")
        return
    record(True, "data file parses")
    now = datetime.now(timezone.utc)
    age = (now - made).total_seconds() / 3600
    record(age <= MAX_AGE_HOURS, "data is recent",
           f"as of {data['generated_at']} ({age:.0f} h old)" + ("" if age <= MAX_AGE_HOURS else "; the daily refresh has not run or not published"))

    if sync:
        try:
            repo_made = parse_time(json.loads(local("results/results-data.json"))["generated_at"])
            behind = repo_made > made
            fresh = (now - repo_made).total_seconds() / 60 < SYNC_GRACE_MIN
            record(not behind or fresh, "live data matches the repo",
                   "" if not behind else f"the repo has {repo_made:%Y-%m-%d %H:%M}Z but the site still serves {made:%Y-%m-%d %H:%M}Z"
                   + ("; still publishing" if fresh else "; the Pages deploy failed, re-run it from the Actions tab"))
        except Exception as e:
            record(False, "live data matches the repo", f"could not read the repo copy: {e}")

    auds = data.get("audiences") or {}
    for aud in AUDIENCES:
        a = auds.get(aud)
        if not a:
            record(False, f"{aud}: present", "missing from the data file")
            continue
        n = a.get("n") or 0
        qs = a.get("questions") or {}
        empty = [k for k, q in qs.items() if q is None or (isinstance(q, dict) and q.get("n") == 0)]
        ok = n > 0 and bool(qs) and not (empty and n >= SMALL_N)
        detail = f"{n:,} responses, {len(qs)} questions"
        if n == 0:
            detail += "; no responses counted (survey id, completion filter or routing question changed?)"
        if empty:
            detail += f"; no answers for: {', '.join(empty)}" + (" (question renamed or removed in Qualtrics?)" if n >= SMALL_N else " (small sample)")
        record(ok, f"{aud}: has data", detail)

    unmapped = data.get("unmapped")
    if unmapped is None:
        record(True, "answer codes match the codebooks", "not reported by this data file yet (export predates the monitor)")
    else:
        record(not unmapped, "answer codes match the codebooks",
               "" if not unmapped else "values the export does not know (answer choices edited in Qualtrics?): "
               + ", ".join(f"{k} ×{v}" for k, v in sorted(unmapped.items())))


def check_links():
    path = os.path.join(HERE, "test-links.txt")
    links = [l.strip() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")]
    seen = set()
    for url in links:
        p = subprocess.run([sys.executable, os.path.join(HERE, "check_results_url.py"), url],
                           capture_output=True, text=True, cwd=ROOT)
        label = url.split("#", 1)[-1].split("&when")[0].split("&access")[0][:40]
        seen.add(label)
        bad = [" ".join(l.split()) for l in p.stdout.splitlines()
               if any(w in l for w in ("NOT RECOGNIZED", "PROBLEM", "NOT PIPED", "Verdict:"))]
        record(p.returncode == 0, f"test link reads correctly: {label}",
               "" if p.returncode == 0 else ("; ".join(bad) or (p.stdout + p.stderr).strip()[-300:]))
    if len(links) < 5:
        record(False, "test links cover every report version", f"only {len(links)} links in tools/test-links.txt; expected 5")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--site", default="https://results.screensinschools.org")
    ap.add_argument("--no-sync", action="store_true", help="skip comparing the live site with this checkout")
    ap.add_argument("--summary", help="write failures as Markdown to this file")
    args = ap.parse_args()
    site = args.site.rstrip("/")

    raw = check_site(site, not args.no_sync)
    if raw is not None:
        check_data(raw, not args.no_sync)
    check_links()

    failed = [(n, d) for ok, n, d in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    if args.summary:
        with open(args.summary, "w", encoding="utf-8") as fh:
            if failed:
                fh.write(f"The daily check of {site} found {len(failed)} problem{'s' if len(failed) != 1 else ''} "
                         f"({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC):\n\n")
                fh.writelines(f"- **{n}**: {d}\n" for n, d in failed)
            else:
                fh.write("All checks pass.\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
