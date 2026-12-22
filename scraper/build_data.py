"""Run by the scheduled GitHub job: reads Snežni telefon (Slovenia) and Holidayinfo.sk (Slovakia), LiftRadar's list,
and skiresort.com prices for LiftRadar resorts elsewhere (skiresort.py),
and writes site/data/live.json (open/closed, every run) and site/data/details.json (prices and
official websites, refreshed once a day, one resort page per second). Coordinates and details are
kept between runs in cache.json and details.json, which the workflow saves."""
import json, sys, time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import ski_finder as sf

out_file = Path(sys.argv[1] if len(sys.argv) > 1 else "site/data/live.json")
DETAILS_FILE = Path(__file__).with_name("details.json")
DETAILS_MAX_AGE = 20 * 3600            # read every resort page again after this (so once a day)
DETAILS_VERSION = 7                     # raise when the price parsing changes, to read everything again now
COORDS_VERSION = 4                      # raise to look up every resort's position again
found: dict[str, list] = {}
parsed: dict[str, dict] = {}
out_file.parent.mkdir(parents=True, exist_ok=True)
cache = sf.load_json(sf.CACHE_FILE, {})
if cache.get("coords_version") != COORDS_VERSION:     # earlier lookups placed some resorts in the wrong country
    cache["coords"], cache["coords_version"] = {}, COORDS_VERSION
data = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sources": {}, "errors": {}}

def describe_page(url: str) -> None:
    """Print how the page is built (into the job's log only), so the parser can be fixed against
    the real page: size, whether the resort cards are in the HTML, the links, and the HTML around
    the first lift count."""
    import re
    try:
        page = sf.fetch(url)
    except Exception as e:
        print(f"  [page] could not read {url}: {e}")
        return
    low = page.lower()
    print(f"  [page] {len(page)} characters; 'naprave' x{low.count('naprave')}, 'danes' x{low.count('danes')}, "
          f"'<script' x{low.count('<script')}; framework hints: "
          + ", ".join(k for k in ("__next_data__", "ng-version", "data-reactroot", "id=\"app\"", "id=\"root\"", "wire:", "x-data", "livewire") if k in low))
    hrefs = []
    for h in re.findall(r'href\s*=\s*["\']([^"\']+)', page):
        if h not in hrefs and not h.startswith(("#", "mailto:", "tel:")) and not h.endswith((".css", ".png", ".jpg", ".svg", ".ico", ".js", ".webp")):
            hrefs.append(h)
    print(f"  [page] {len(hrefs)} links, first 40: {hrefs[:40]}")
    i = low.find("naprave")
    if i >= 0:
        snippet = re.sub(r"\s+", " ", page[max(0, i - 1500): i + 300])
        print(f"  [page] HTML around the first 'Naprave':\n{snippet}")
    else:
        m = re.search(r"<body[^>]*>(.{0,1500})", page, re.S | re.I)
        body = re.sub(r"\s+", " ", m.group(1) if m else page[:1500])
        print(f"  [page] no 'Naprave' in the HTML; start of body:\n{body}")


for name, fetch in (("snezni-telefon", lambda: sf.scrape_home(False)), ("holidayinfo", sf.fetch_holidayinfo)):
    try:
        resorts = fetch()
        if not resorts:
            raise RuntimeError("no resorts parsed - the page layout may have changed")
        sf.resolve_coords(resorts, cache)
        parsed[name] = resorts
        data["sources"][name] = [asdict(r) for r in resorts.values()]
        found[name] = list(resorts)
        print(f"{name}: {len(resorts)} resorts, {sum(r.really_open for r in resorts.values())} open")
    except Exception as e:                       # one source failing must not take the other down
        data["errors"][name] = str(e)
        print(f"! {name} failed: {e}")
        if name == "snezni-telefon":
            describe_page(sf.BASE + "/")
    time.sleep(1)

# LiftRadar's whole list, trimmed to what the app shows, so the app and the website read one file instead of
# LiftRadar's (bigger) index on every visit. LiftRadar itself updates a few times a day, so a 30-minute copy is as fresh.
LR_KEEP = ("id", "name", "country", "location", "status", "lifts", "slopes", "snow", "checked_at", "aliases")
try:
    def _load_lr():
        resp = sf.SESSION.get(sf.LIFTRADAR_INDEX, timeout=30)
        resp.raise_for_status()
        return resp.json()
    lr_raw = sf._cached(sf.LIFTRADAR_INDEX, _load_lr, ttl=3600)      # fetch_liftradar below reuses this copy
    items = lr_raw if isinstance(lr_raw, list) else lr_raw.get("resorts", lr_raw.get("items", []))
    def _trim(it):
        o = {k: it[k] for k in LR_KEEP if it.get(k) not in (None, {}, [])}
        if "location" in o: o["location"] = {"lat": o["location"].get("lat"), "lon": o["location"].get("lon")}
        if "snow" in o: o["snow"] = {"mountain_cm": o["snow"].get("mountain_cm")}
        for k in ("lifts", "slopes"):
            if k in o: o[k] = {"open": o[k].get("open"), "total": o[k].get("total")}
        return o
    data["liftradar"] = [_trim(it) for it in items if (it.get("location") or {}).get("lat") is not None]
    print(f"liftradar: {len(data['liftradar'])} resorts copied")
except Exception as e:
    data["errors"]["liftradar"] = str(e)
    print(f"! liftradar failed: {e}")

# Resorts the lookup couldn't place (e.g. "Jasná (sever, juh)") often are on LiftRadar, which has exact positions:
# take them from there, so the website file has them and ski trips (short radius, no LiftRadar that far) keep them.
if any(r.lat is None for rs in parsed.values() for r in rs.values()):
    try:
        lr = sf.fetch_liftradar((47.5, 16.5), 2500)              # everything LiftRadar has in this part of Europe
        import copy                                            # merging changes the resorts it's given: merge copies
        merged = sf.merge_sources([*copy.deepcopy(list(parsed.items())), ("liftradar", lr)])
        filled = 0
        for m in merged.values():
            if m.lat is None or "liftradar" not in m.source.split("+"):
                continue
            for src, slug in m.refs.items():
                r = parsed.get(src, {}).get(slug)
                if r is not None and r.lat is None:
                    r.lat, r.lon, r.coord_source = m.lat, m.lon, "liftradar"
                    r.warnings = [w for w in r.warnings if not w.startswith("no coordinates")]
                    filled += 1
        for name, resorts in parsed.items():
            data["sources"][name] = [asdict(r) for r in resorts.values()]
        print(f"positions from LiftRadar: {filled}; still without: "
              f"{[r.name for rs in parsed.values() for r in rs.values() if r.lat is None]}")
    except Exception as e:
        print(f"! LiftRadar positions failed: {e}")

sf.save_json(sf.CACHE_FILE, cache)

# prices and websites: once a day, one page per second
details = sf.load_json(DETAILS_FILE, {"updated": 0, "resorts": {}})
# every resort gets an entry (also without prices), so new resorts are read on the next run, not tomorrow
stale = time.time() - details.get("updated", 0) > DETAILS_MAX_AGE or details.get("version") != DETAILS_VERSION
if stale:
    details["resorts"] = {}
todo = [(src, slug) for src, slugs in found.items() for slug in slugs if f"{src}:{slug}" not in details["resorts"]]
if todo:
    print(f"reading prices and websites for {len(todo)} resorts ...")
    for source, slug in todo:
        d = sf.resort_details({source: slug})
        details["resorts"][f"{source}:{slug}"] = {"prices": d.get("prices"), "website": d.get("website")}
        time.sleep(1)
    if stale:
        details["updated"], details["version"] = time.time(), DETAILS_VERSION
    sf.save_json(DETAILS_FILE, details)
    print(f"  {sum(1 for v in details['resorts'].values() if v.get('prices'))} resorts with prices")
    # which pages gave no prices: open these to see how their price list is written
    for src in found:
        missing = [k.split(":", 1)[1] for k, v in details["resorts"].items() if k.startswith(src + ":") and not v.get("prices")]
        if missing:
            print(f"  no prices read from {src} ({len(missing)}): {', '.join(sorted(missing))}")
# day-ticket prices for LiftRadar resorts (Czechia, Poland, Austria, …) from skiresort.com, a bit per run
try:
    import skiresort
    skiresort.update(data.get("liftradar") or [], details["resorts"])
    sf.save_json(DETAILS_FILE, details)
except Exception as e:
    print(f"! skiresort.com prices failed: {e}")

(out_file.parent / "details.json").write_text(json.dumps(details["resorts"], ensure_ascii=False), encoding="utf-8")
out_file.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
if not data["sources"]:
    sys.exit("both sources failed")
