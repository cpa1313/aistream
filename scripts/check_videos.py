#!/usr/bin/env python3
"""Daily video health checker for fulldrama.stream — Popular pages 1-5 scope.

Replicates exactly what the site shows on fulldrama.stream/?sort=popular
pages 1-5 (itemsPerPage = 20 -> top 100 titles):

  1. Parse catalog from data-part-1.js / -2 / -3 (window.DB_DRAMAS_P*.push(...))
  2. Apply the site's base order: dateAdded || releaseDate, newest first
     (same comparator as data.js)
  3. Stable-sort by view count descending (same as byViews; ties keep the
     base order, like the site's stable sort)
  4. Take the top 100 = popular pages 1-5; page = floor(idx / 20) + 1
  5. Probe EVERY episode URL of those titles the way the site plays them:
     streamable.com/<id> -> api.streamable.com JSON; *.mp4 -> ranged GET;
     other page URLs -> plain GET.

View counts come from the site's Firebase DB (public read); falls back to the
local views.json copy, then to plain catalog order.

Writes health-report.html (self-contained, REPLACED on every run) and prints
a summary line for the workflow commit message.
"""
import html
import json
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

SITE = "https://fulldrama.stream"
PAGE_URL = "watch.html"          # fulldrama's video page
ITEMS_PER_PAGE = 20              # index.html: const itemsPerPage = 20
PAGES = 5                        # scope: popular pages 1-5
TOP_N = ITEMS_PER_PAGE * PAGES   # 100 titles
DATA_FILES = ["data-part-1.js", "data-part-2.js", "data-part-3.js"]
DB = "https://fulldrama-views-default-rtdb.firebaseio.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TIMEOUT = 12
SLEEP = 0.45          # sequential + polite: parallel bursts trigger 429s (proven)
RETRY_TRANSIENT = 1


def http_get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.status, r.read()


# ---------- catalog ----------
def parse_push_file(path):
    """Extract the JSON array pushed by `window.DB_DRAMAS_P*.push(...)`."""
    text = open(path, encoding="utf-8").read()
    m = re.search(r"\.push\((.*)\)\s*;?\s*$", text, re.S)
    if not m:
        raise ValueError(f"{path}: no push(...) block found")
    return json.loads("[" + m.group(1) + "]")


def load_catalog():
    dramas = []
    for f in DATA_FILES:
        dramas.extend(parse_push_file(f))
    # replicate data.js: newest first by explicit dateAdded, then releaseDate
    dramas.sort(key=lambda d: str(d.get("dateAdded") or d.get("releaseDate") or ""), reverse=True)
    return dramas


# ---------- view counts (site's Popular sort) ----------
def load_views():
    try:
        _, body = http_get(f"{DB}/views.json")
        v = json.loads(body.decode("utf-8", "replace"))
        if isinstance(v, dict):
            return v, f"Firebase ({DB.split('//')[1].split('.')[0]})"
    except Exception as e:
        print(f"views: Firebase unavailable ({type(e).__name__}) — trying local views.json", flush=True)
    try:
        v = json.load(open("views.json", encoding="utf-8"))
        if isinstance(v, dict):
            return v, "local views.json"
    except Exception:
        pass
    return {}, "no view counts (catalog order)"


# ---------- probing (same resolution paths the player uses) ----------
def probe(url):
    m = re.match(r"(?:https?://)?(?:www\.)?streamable\.com/([\w]+)", url)
    if m:
        try:
            _, body = http_get(f"https://api.streamable.com/videos/{m.group(1)}",
                               headers={"Accept": "application/json"})
            data = json.loads(body.decode("utf-8", "replace"))
            mp4 = ((data.get("files") or {}).get("mp4")) or {}
            if mp4.get("url"):
                return "ALIVE", "streamable file ready"
            if data.get("status") == 1:
                return "BLOCKED", "streamable: still processing"
            return "DEAD", f"streamable: no mp4"
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return "DEAD", f"streamable HTTP {e.code}"
            if e.code in (403, 429):
                return "BLOCKED", f"streamable HTTP {e.code} (rate limit?)"
            return "TIMEOUT", f"HTTP {e.code}"
        except Exception as e:
            return "TIMEOUT", type(e).__name__

    if re.search(r"\.m3u8($|\?)", url):
        # HLS playlist titles. Some hosts (e.g. v.73920583.xyz) answer
        # datacenter IPs with an instant 403 block page — those episodes may
        # still play fine in real browsers, hence BLOCKED, never DEAD on 403.
        try:
            code, body = http_get(url, headers={"Accept": "*/*"})
            if "#EXTM3U" in body[:200].decode("utf-8", "replace"):
                return "ALIVE", "m3u8 playlist ok"
            return "BLOCKED", f"HTTP {code} (not a playlist)"
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return "DEAD", f"m3u8 HTTP {e.code}"
            return "BLOCKED", f"m3u8 HTTP {e.code} (host refuses datacenter checks)"
        except Exception as e:
            return "TIMEOUT", type(e).__name__

    if re.search(r"\.mp4($|\?)", url):
        try:
            code, _ = http_get(url, headers={"Range": "bytes=0-0", "Accept": "*/*"})
            return "ALIVE", f"HTTP {code}"
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return "DEAD", f"HTTP {e.code}"
            if e.code in (403, 429):
                return "BLOCKED", f"HTTP {e.code} (anti-bot/rate limit?)"
            return "TIMEOUT", f"HTTP {e.code}"
        except Exception as e:
            return "TIMEOUT", type(e).__name__

    try:
        code, _ = http_get(url)
        return "ALIVE", f"page HTTP {code}"
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return "DEAD", f"page HTTP {e.code}"
        return "BLOCKED", f"page HTTP {e.code}"
    except Exception as e:
        return "TIMEOUT", type(e).__name__


def probe_with_retry(url):
    result = probe(url)
    if result[0] in ("TIMEOUT", "BLOCKED") and RETRY_TRANSIENT:
        time.sleep(6 + random.random() * 4)
        result = probe(url)
    return result


def probe_title(urls):
    """Probe one title's episodes sequentially, with a circuit breaker: if 4
    consecutive probes on the same host fail (403/timeout), the rest of that
    host's episodes are marked BLOCKED without probing — no point hammering a
    host that refuses datacenter checks 60 times."""
    eps = []
    fail_host, fail_run = None, 0
    for i, url in enumerate(urls, 1):
        host = re.match(r"https?://([^/]+)", url).group(1)
        if fail_run >= 4 and host == fail_host:
            eps.append((i, url, "BLOCKED", "host refuses checks — skipped (4 consecutive failures)"))
            continue
        st, detail = probe_with_retry(url)
        eps.append((i, url, st, detail))
        if st in ("BLOCKED", "TIMEOUT"):
            fail_host, fail_run = host, (fail_run + 1 if host == fail_host else 1)
        else:
            fail_run = 0
        time.sleep(SLEEP)
    return eps


def collapse(nums):
    if not nums:
        return ""
    runs, start, prev = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        runs.append((start, prev))
        start = prev = n
    runs.append((start, prev))
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)


def main():
    dramas = load_catalog()
    print(f"catalog: {len(dramas)} titles parsed", flush=True)
    views, views_src = load_views()
    print(f"views: {views_src} ({len(views)} slugs)", flush=True)

    popular = sorted(dramas, key=lambda d: views.get(d.get("slug"), 0), reverse=True)  # stable: ties keep newest-first order
    scope = popular[:TOP_N]
    print(f"scope: Popular pages 1-{PAGES} = top {len(scope)} titles", flush=True)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    results, totals = [], {"ALIVE": 0, "DEAD": 0, "BLOCKED": 0, "TIMEOUT": 0}
    for idx, rec in enumerate(scope):
        page = idx // ITEMS_PER_PAGE + 1
        eps = []
        urls = rec.get("urls") or []
        if not urls:
            results.append((page, rec, [], {"ALIVE": 0, "DEAD": 0, "BLOCKED": 0, "TIMEOUT": 0}))
            print(f"[{idx+1}/{len(scope)}] {rec.get('slug')} p{page}: NO EPISODE URLS", flush=True)
            continue
        eps = probe_title(urls)
        for (_, _, st, _) in eps:
            totals[st] = totals.get(st, 0) + 1
        bad = sum(1 for _, _, s, _ in eps if s != "ALIVE")
        results.append((page, rec, eps, totals.copy()))
        print(f"[{idx+1}/{len(scope)}] {rec.get('slug')} p{page}: {len(eps)} eps, {bad} not alive", flush=True)

    # ---------- report ----------
    rows = []
    for page, rec, eps, _ in results:
        dead = [i for i, _, s, _ in eps if s == "DEAD"]
        blocked = [i for i, _, s, _ in eps if s in ("BLOCKED", "TIMEOUT")]
        alive = len(eps) - len(dead) - len(blocked)
        if not eps:
            badge, cls, detail = "⚠️ no episode urls", "warn", "<span class='tag warn'>record has no urls[]</span>"
        elif dead:
            badge, cls = f"❌ {len(dead)} dead", "bad"
            detail = f"<span class='tag dead'>dead: eps {collapse(dead)}</span>"
            if blocked:
                detail += f" <span class='tag warn'>blocked: eps {collapse(blocked)}</span>"
        elif blocked:
            badge, cls = f"⚠️ {len(blocked)} blocked", "warn"
            detail = f"<span class='tag warn'>blocked: eps {collapse(blocked)}</span>"
        else:
            badge, cls = "✅ all good", "ok"
            detail = f"<span class='tag ok'>all {len(eps)} episodes playing</span>"
        slug = html.escape(rec.get("slug") or "")
        rows.append(f"""
      <tr class="{cls}">
        <td class="num">p{page}</td>
        <td><a href="{SITE}/{PAGE_URL}?slug={slug}" target="_blank">{html.escape(rec.get('title') or slug)}</a></td>
        <td class="num">{len(eps)}</td>
        <td class="num">{alive}</td>
        <td>{badge}</td>
        <td>{detail}</td>
      </tr>""")

    order = {"bad": 0, "warn": 1, "ok": 2}
    rows.sort(key=lambda r: order[re.search(r'class="(bad|warn|ok)"', r).group(1)])
    n_ok = sum(1 for _, _, eps, _ in results if eps and all(s == "ALIVE" for _, _, s, _ in eps))

    report = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Fulldrama Video Health Report — {now}</title>
<style>
  :root {{ --bg: #0d0d0f; --card: #17171a; --line: #2a2a2e; --ok: #22c55e; --bad: #ef4444; --warn: #f59e0b; --txt: #e8e8ea; --dim: #9a9aa0; }}
  body {{ margin: 0; background: var(--bg); color: var(--txt); font: 15px/1.5 -apple-system, 'Segoe UI', Roboto, sans-serif; }}
  .wrap {{ max-width: 1020px; margin: 0 auto; padding: 1.5rem 1rem 3rem; }}
  h1 {{ font-size: 1.5rem; margin: 0 0 .3rem; }}
  .meta {{ color: var(--dim); font-size: .9rem; margin-bottom: 1.2rem; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: .8rem; margin-bottom: 1.5rem; }}
  .card {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: .9rem 1rem; }}
  .card b {{ font-size: 1.6rem; display: block; }}
  .card span {{ color: var(--dim); font-size: .85rem; }}
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; background: var(--card); border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }}
  th, td {{ text-align: left; padding: .7rem .9rem; border-top: 1px solid var(--line); vertical-align: top; }}
  th {{ background: #202024; font-size: .85rem; color: var(--dim); text-transform: uppercase; letter-spacing: .04em; border-top: none; }}
  td a {{ color: var(--txt); font-weight: 600; text-decoration: none; }}
  td a:hover {{ color: #ffc94d; }}
  td.num {{ white-space: nowrap; }}
  tr.bad {{ box-shadow: inset 3px 0 0 var(--bad); }}
  tr.warn {{ box-shadow: inset 3px 0 0 var(--warn); }}
  .tag {{ display: inline-block; padding: .15rem .55rem; border-radius: 20px; font-size: .82rem; margin: .15rem .3rem .15rem 0; }}
  .tag.dead {{ background: rgba(239,68,68,.15); color: var(--bad); }}
  .tag.warn {{ background: rgba(245,158,11,.15); color: var(--warn); }}
  .tag.ok {{ background: rgba(34,197,94,.15); color: var(--ok); }}
  .foot {{ color: var(--dim); font-size: .85rem; margin-top: 1.2rem; }}
  @media (max-width: 640px) {{ th, td {{ padding: .55rem .6rem; }} h1 {{ font-size: 1.2rem; }} }}
</style>
</head>
<body>
<div class="wrap">
  <h1>🎬 Fulldrama Video Health Report</h1>
  <div class="meta">Generated {now} · scope: <b>Popular pages 1-{PAGES}</b> (top {len(scope)} titles by views, {views_src}) · site: <a style="color:#9a9aa0" href="{SITE}/?sort=popular">{SITE}/?sort=popular</a></div>
  <div class="cards">
    <div class="card"><b>{totals['ALIVE']}</b><span>episodes alive</span></div>
    <div class="card"><b style="color:var(--bad)">{totals['DEAD']}</b><span>dead (404 — video gone)</span></div>
    <div class="card"><b style="color:var(--warn)">{totals['BLOCKED']}</b><span>blocked (403/429 — check by hand)</span></div>
    <div class="card"><b style="color:var(--warn)">{totals['TIMEOUT']}</b><span>timed out / unclear</span></div>
    <div class="card"><b>{n_ok}/{len(results)}</b><span>titles fully OK</span></div>
  </div>
  <div class="table-wrap">
  <table>
    <tr><th>Page</th><th>Title</th><th>Eps</th><th>Playing</th><th>Status</th><th>Details</th></tr>
    {''.join(rows)}
  </table>
  </div>
  <div class="foot">"Page" = position on fulldrama.stream/?sort=popular (20 titles per page). DEAD = host returns 404/410 (video deleted/expired — needs re-upload). BLOCKED = host refused the check (403/429 anti-bot or rate limit) — the video may still play in the browser. TIMEOUT = no answer in {TIMEOUT}s; transient failures are retried once before being reported. Titles are re-probed fresh each run; this file is overwritten daily (no history kept).</div>
</div>
</body>
</html>"""

    with open("health-report.html", "w", encoding="utf-8") as f:
        f.write(report)

    print(f"\n=== SUMMARY {now} ===")
    print(f"scope: popular top {len(scope)} | episodes probed: {sum(totals.values())}")
    print(f"ALIVE={totals['ALIVE']} DEAD={totals['DEAD']} BLOCKED={totals['BLOCKED']} TIMEOUT={totals['TIMEOUT']}")
    for page, rec, eps, _ in results:
        bad_eps = [i for i, _, s, _ in eps if s in ("DEAD", "BLOCKED", "TIMEOUT")]
        if bad_eps or not eps:
            print(f"BROKEN: p{page} {rec.get('title')} -> eps {collapse(bad_eps) if bad_eps else 'NO URLS'}")


if __name__ == "__main__":
    main()
