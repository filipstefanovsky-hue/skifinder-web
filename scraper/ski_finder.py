#!/usr/bin/env python3
"""
Ski Finder - closest open ski resorts to any point in Europe.

Data sources (merged)
  - LiftRadar (liftradar.eu) - MAIN SOURCE: free JSON API, no key, ~1000 European resorts
    with coordinates, status, lifts, slopes, snow, avalanche level. Updated 3x a day.
  - Snezni telefon (snezni-telefon.si) - Slovenian gap filler, used automatically when you
    are within reach of Slovenia: covers the small resorts LiftRadar lacks (Izver, Ulovka...),
    plus hours and night skiing. When both have a resort, Snezni telefon's status wins.

What it does
  1. Downloads today's status from both sources.
  2. Finds coordinates for resorts LiftRadar doesn't know (once; cached in cache.json):
       override file  ->  address on the resort's Snezni telefon page  ->  resort name
     geocoded with OpenStreetMap Nominatim.
  3. Gets real driving time and distance from home with OSRM (OpenStreetMap routing).
  4. Prints a ranked list and writes ski_today.html + ski_today.json.

Usage
  py ski_finder.py                      # open resorts, closest first
  py ski_finder.py --all                # include closed resorts
  py ski_finder.py --top 5 --max-min 90 # 5 closest open within 90 min drive
  py ski_finder.py --from "Innsbruck"   # any start address in Europe
  py ski_finder.py --home "46.05,14.50" # start point as lat,lon
  py ski_finder.py --radius 400         # search radius in km, straight line (default 250)
  py ski_finder.py --country at,it      # only these countries
  py ski_finder.py --dump               # save raw HTML to debug/ (send it to Claude if parsing breaks)

ADDING SOURCES
  Write fetch_xxx(...) -> dict[id, Resort] (fill status, lifts, slopes, snow and, if the
  source has them, lat/lon with coord_source="source"), then add a line to SOURCES in
  main(). Order = priority. Matching across sources is by name/alias or < 3 km apart.

Data notes
  - Snezni telefon data is scraped from their public page; check their terms, and keep
    usage light (this script makes 1 request per run once coordinates are cached).
  - Nominatim and the public OSRM server are free community services: no heavy use.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.snezni-telefon.si"
LIFTRADAR_INDEX = "https://liftradar.eu/json/index.json"
LIFTRADAR_REPORT = "https://liftradar.eu/json/{ref}.json"      # ref = "<country>/<id>"
HI_BASE = "https://www.holidayinfo.sk"
HOME_ADDRESS = "Unec, 1381 Rakek, Slovenia"
HERE = Path(__file__).resolve().parent
CACHE_FILE = HERE / "cache.json"
OVERRIDES_FILE = HERE / "resort_overrides.json"
OUT_HTML = HERE / "ski_today.html"
OUT_JSON = HERE / "ski_today.json"

UA = "ski-finder/1.0 (personal script; contact via github)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "sl,en;q=0.8"})

# Resorts listed on the Snezni telefon home page: slug -> display name.
# New resorts on the page are picked up automatically; this list is only a fallback.
KNOWN_SLUGS = {
    "rogla": "Rogla", "vogel": "Vogel", "cerkno": "Cerkno",
    "mariborsko-pohorje": "Mariborsko Pohorje", "kranjska-gora": "Kranjska Gora",
    "kanin": "Kanin", "stari-vrh": "Stari vrh", "velika-planina": "Velika planina",
    "kope": "Kope", "trije-kralji": "Trije Kralji", "bukovnik": "Bukovnik",
    "skibor-crnivrh": "Ski Bor Črni Vrh", "celjska-koca": "Celjska koča",
    "sd-sentjost": "Šentjošt", "crna-na-koroskem": "Črna na Koroškem",
    "bukovica": "Bukovica", "soriska-planina": "Soriška planina",
    "bad-kleinkirchheim": "Bad Kleinkirchheim", "nassfeld": "Nassfeld",
    "katschberg": "Katschberg", "kozji-hrbet": "Kozji hrbet", "goldeck": "Goldeck",
    "kotlje": "Kotlje", "platak": "Platak", "mojstrana": "Mojstrana",
    "sc-rudno": "Rudno", "straza-bled": "Straža Bled", "krvavec": "Krvavec",
    "gerlitzen": "Gerlitzen", "izver-sodrazica": "Izver Sodražica",
    "ribnisko-pohorje": "Ribniško Pohorje", "sc-gace": "Gače", "golte": "Golte",
    "oc-jahorina": "OC Jahorina", "ravne-na-koroskem": "Ravne na Koroškem",
    "kamna-gorica": "Kamna Gorica",
}

TIME_RANGE = r"(\d{1,2}[:.]\d{2})\s*[-–]\s*(\d{1,2}[:.]\d{2})"


@dataclass
class Resort:
    slug: str
    name: str
    url: str
    status: str = "unknown"          # open / closed / unknown
    hours: str | None = None
    lifts_open: int | None = None
    lifts_total: int | None = None
    slopes_open: int | None = None
    slopes_total: int | None = None
    night: str | None = None         # "17:00-21:00" or "closed"
    snow_cm: int | None = None
    lat: float | None = None
    lon: float | None = None
    coord_source: str | None = None
    source: str = "snezni-telefon"   # snezni-telefon / liftradar / both
    checked_at: str | None = None    # LiftRadar timestamp of the report
    drive_min: float | None = None
    drive_km: float | None = None
    warnings: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    refs: dict = field(default_factory=dict)     # id at each source, for loading details later

    @property
    def really_open(self) -> bool:
        """Open today and at least one lift running (or lift count unknown)."""
        return self.status == "open" and (self.lifts_open is None or self.lifts_open > 0)


# ----------------------------------------------------------------------------- cache

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError:
        print(f"! {path.name} is not valid JSON, ignoring it", file=sys.stderr)
        return default


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ----------------------------------------------------------------------------- scraping

_HTTP_CACHE: dict[str, tuple[float, object]] = {}
SOURCE_TTL = 15 * 60   # seconds; status data changes a few times a day at most


def _cached(key: str, loader, ttl: float = SOURCE_TTL):
    hit = _HTTP_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = loader()
    _HTTP_CACHE[key] = (time.time(), val)
    return val


def fetch(url: str) -> str:
    def load():
        r = SESSION.get(url, timeout=20)
        r.raise_for_status()
        if "charset" not in r.headers.get("content-type", "").lower():
            r.encoding = "utf-8"            # requests would guess Latin-1 and garble č, š, ž
        return r.text
    return _cached(url, load)


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_status_text(text: str, r: Resort) -> None:
    """Fill status fields from the visible text of one resort block or resort page."""
    t = clean(text)
    low = t.lower()

    # "Danes 09:00-16:00" (open), "Danes ne obratuje" (closed); older layout: "Danes obratuje 09:00 - 16:00"
    m = re.search(r"danes\s*(ne obratuje|zaprto|obratuje|odprto|" + TIME_RANGE + ")", low)
    if m:
        r.status = "closed" if m.group(1) in ("ne obratuje", "zaprto") else "open"

    if r.status == "open":
        m = re.search(r"danes\s*(?:obratuje|odprto)?\s*\(?\s*" + TIME_RANGE, low)
        if m:
            r.hours = f"{m.group(1).replace('.', ':')}-{m.group(2).replace('.', ':')}"

    # counts come before their label: "8/12 Naprave 9/16 Proge"
    def count(label):
        return re.search(r"(\d+)\s*/\s*(\d+)\s*" + label, low)
    m = count("naprave")
    if m:
        r.lifts_open, r.lifts_total = int(m.group(1)), int(m.group(2))

    m = count("proge")
    if m:
        r.slopes_open, r.slopes_total = int(m.group(1)), int(m.group(2))

    m = re.search(r"no[čc]na smuka\s*:?\s*(ne obratuje|" + TIME_RANGE + ")", low)
    if m:
        if m.group(1).startswith("ne"):
            r.night = "closed"
        else:
            r.night = f"{m.group(2).replace('.', ':')}-{m.group(3).replace('.', ':')}"

    m = re.search(r"sne[žz]n[ae] odeja\s*:?\s*(\d{1,3})\b", low) \
        or re.search(r"(?:sne[žz]n[ae] odeja|sneg)\D{0,15}?(\d{1,3})\s*cm", low) \
        or re.search(r"(\d{1,3})\s*cm", low)
    if m:
        r.snow_cm = int(m.group(1))


def slug_from_href(href: str) -> str | None:
    """Resort slug from a Snežni telefon link: "/krvavec", "krvavec", "https://www.snezni-telefon.si/krvavec",
    "/smucisca/krvavec", "/smucisce/krvavec.html" all give "krvavec"."""
    href = (href or "").strip().split("?")[0].split("#")[0].rstrip("/")
    if re.match(r"^(https?:)?//", href):
        m = re.match(r"^(?:https?:)?//(?:www\.)?snezni-telefon\.si(/.*)?$", href)
        if not m:
            return None
        href = m.group(1) or ""
    if href.startswith(("mailto:", "tel:", "javascript:")):
        return None
    parts = [p for p in href.split("/") if p and p != "."]
    if len(parts) == 2 and parts[0] in ("smucisca", "smucisce", "smucisce-info", "resort"):
        parts = parts[1:]
    if len(parts) != 1:
        return None
    slug = re.sub(r"\.(html?|php|aspx?)$", "", parts[0])
    return slug if re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) else None


def find_block(anchor, own_slug: str, all_slugs: set[str]):
    """The resort link itself if it is the whole card, else its smallest ancestor that holds the
    status without other resorts."""
    node = anchor
    for step in range(9):
        if step:
            node = node.parent
        if node is None:
            return None
        text = node.get_text(" ", strip=True).lower()
        other = {slug_from_href(a.get("href", "")) for a in node.find_all("a", href=True)}
        other.discard(own_slug)
        if other & all_slugs:
            return None                       # went too high: block contains other resorts
        if "danes" in text and ("proge" in text or "naprave" in text or "obratuje" in text):
            return node
    return None


ST_NOT_RESORTS = {"novice", "smucisca", "dogodki", "o-nas", "piskotki", "kamere", "kontakt", "assets", "iskanje"}


ST_LABELS = {"danes", "jutri", "naprave", "proge", "aktivnosti", "ostalo", "nočna smuka", "nocna smuka",
             "nadm. višina", "snežna odeja", "ne obratuje", "obratuje", "zaprto", "description", "logo"}


def st_name(anchor, slug: str) -> str:
    """Resort name from the card: the logo's alt text when it reads "<name> logo", else the first text
    on the card that isn't a label or a number (the name comes before "Danes")."""
    img = anchor.find("img", alt=re.compile(r"\S\s+logo\s*$", re.I))
    if img:
        return re.sub(r"\s*logo\s*$", "", img["alt"].strip(), flags=re.I)
    for text in anchor.stripped_strings:
        t = clean(text)
        if t.lower() in ST_LABELS or t.lower().endswith(" logo") or re.search(r"\d", t) or not 2 < len(t) < 40:
            continue
        return t
    return KNOWN_SLUGS.get(slug, slug.replace("-", " ").title())


def scrape_home(dump: bool) -> dict[str, Resort]:
    page = fetch(BASE + "/")
    if dump:
        dbg = HERE / "debug"
        dbg.mkdir(exist_ok=True)
        (dbg / "home.html").write_text(page, encoding="utf-8")
        print(f"  raw HTML saved to {dbg / 'home.html'}")

    soup = BeautifulSoup(page, "html.parser")
    anchors = {}
    for a in soup.find_all("a", href=True):
        s = slug_from_href(a["href"])
        if s and s not in ST_NOT_RESORTS:
            anchors.setdefault(s, []).append(a)

    # Resort slugs = known ones + any link whose block contains a status line
    candidate_slugs = set(KNOWN_SLUGS) | set(anchors)
    resorts: dict[str, Resort] = {}
    for slug in sorted(candidate_slugs):
        for a in anchors.get(slug, []):
            block = find_block(a, slug, candidate_slugs)
            if block is None:
                continue
            name = st_name(a, slug)
            r = Resort(slug=slug, name=name, url=f"{BASE}/{slug}", refs={"snezni-telefon": slug})
            parse_status_text(block.get_text(" ", strip=True), r)
            if r.status != "unknown":
                resorts[slug] = r
                break
    return resorts


def scrape_resort_page(r: Resort) -> str | None:
    """Fill missing status from the resort's own page; return its address if shown."""
    try:
        page = fetch(r.url)
    except requests.RequestException as e:
        r.warnings.append(f"resort page failed: {e}")
        return None
    text = BeautifulSoup(page, "html.parser").get_text("\n", strip=True)
    if r.status == "unknown":
        parse_status_text(text, r)
    m = re.search(r"Lokacija:\s*([^\n]+)", text)
    return clean(m.group(1)) if m else None


# ----------------------------------------------------------------------------- LiftRadar

def norm(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"^(sc|sd|oc|ski)[- ]", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def fetch_liftradar(home: tuple[float, float], radius_km: float,
                    countries: set[str] | None = None) -> dict[str, Resort]:
    """LiftRadar resorts within radius_km (straight line) of home, keyed by LiftRadar id."""
    try:
        def load():
            r = SESSION.get(LIFTRADAR_INDEX, timeout=30)
            r.raise_for_status()
            return r.json()
        data = _cached(LIFTRADAR_INDEX, load, ttl=3600)        # LiftRadar: each file at most once an hour
    except (requests.RequestException, ValueError) as e:
        print(f"! LiftRadar not available ({e}); continuing with Snezni telefon only", file=sys.stderr)
        return {}
    items = data if isinstance(data, list) else data.get("resorts", data.get("items", []))
    out = {}
    for it in items:
        loc = it.get("location") or {}
        lat, lon = loc.get("lat"), loc.get("lon")
        if lat is None or lon is None or haversine(home, (lat, lon)) > radius_km:
            continue
        if countries and (it.get("country") or "").lower() not in countries:
            continue
        lifts, slopes, snow = it.get("lifts") or {}, it.get("slopes") or {}, it.get("snow") or {}
        st = it.get("status")
        r = Resort(
            slug=it["id"], name=it.get("name", it["id"]),
            url=f"https://liftradar.eu/resort.html?r={it.get('country')}/{it['id']}",
            status={"open": "open", "closed": "closed"}.get(st, "unknown"),
            lifts_open=lifts.get("open"), lifts_total=lifts.get("total"),
            slopes_open=slopes.get("open"), slopes_total=slopes.get("total"),
            snow_cm=snow.get("mountain_cm"), lat=lat, lon=lon,
            coord_source="source", source="liftradar", checked_at=it.get("checked_at"),
            refs={"liftradar": f"{(it.get('country') or '').lower()}/{it['id']}"},
        )
        r.aliases = [norm(a) for a in (it.get("aliases") or [])]
        out[it["id"]] = r
    return out


# ----------------------------------------------------------------------------- Holidayinfo.sk (Slovakia)

SK_ANCHORS = ((48.15, 17.11), (48.75, 19.45), (48.72, 21.26))     # Bratislava, centre, Kosice
HI_NOT_RESORTS = {"en", "sk", "cz", "de", "pl", "hu", "lanovky", "zjazdovky", "kamery", "aquaparky", "pocasie",
                  "magazin", "snehove-spravy", "kontakt", "reklama", "o-nas", "lyziarske-strediska"}
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
        "po": 0, "ut": 1, "st": 2, "št": 3, "st.": 2, "pi": 4, "so": 5, "ne": 6}


def near_slovakia(home: tuple[float, float], radius: float) -> bool:
    return min(haversine(home, a) for a in SK_ANCHORS) <= radius + 60


def hi_slug(href: str) -> str | None:
    href = href.split("?")[0].split("#")[0].rstrip("/")
    if href.startswith(HI_BASE):
        href = href[len(HI_BASE):]
    m = re.fullmatch(r"/(?:en/)?([a-z0-9-]+)", href)
    return m.group(1) if m and m.group(1) not in HI_NOT_RESORTS else None


def day_in_range(text: str) -> bool | None:
    m = re.search(r"([a-zšč]{2,3})\.?\s*[-–]\s*([a-zšč]{2,3})", text.lower())
    if not m or m.group(1) not in DAYS or m.group(2) not in DAYS:
        return None
    a, b, today = DAYS[m.group(1)], DAYS[m.group(2)], dt.date.today().weekday()
    return a <= today <= b if a <= b else (today >= a or today <= b)


def fetch_holidayinfo() -> dict[str, Resort]:
    """All Slovak resorts from one page: lifts running / total, or the days a resort operates."""
    soup = BeautifulSoup(fetch(HI_BASE + "/en/lanovky"), "html.parser")
    anchors: dict[str, list] = {}
    for a in soup.find_all("a", href=True):
        sl = hi_slug(a["href"])
        if sl:
            anchors.setdefault(sl, []).append(a)
    all_slugs = set(anchors)
    out = {}
    for sl, links in anchors.items():
        for a in links:
            name = clean(a.get_text(" "))
            if len(name) < 3:
                continue
            node, block = a, None
            for _ in range(8):                 # smallest ancestor with this resort's "Operation" only
                node = node.parent
                if node is None:
                    break
                others = {hi_slug(x.get("href", "")) for x in node.find_all("a", href=True)} - {sl, None}
                if others & all_slugs:
                    break
                if "operation" in node.get_text(" ").lower():
                    block = node
                    break
            if block is None:
                continue
            low = clean(block.get_text(" ")).lower()
            r = Resort(slug=sl, name=name, url=f"{HI_BASE}/{sl}", source="holidayinfo", refs={"holidayinfo": sl})
            m = re.search(r"operation\s*(\d+)\s*/\s*(\d+)", low)
            if m:
                r.lifts_open, r.lifts_total = int(m.group(1)), int(m.group(2))
                r.status = "open" if r.lifts_open > 0 else "closed"
            else:
                op = low.split("operation", 1)[1][:30]
                today = day_in_range(op)
                r.status = "open" if today else "closed" if today is False or "closed" in op or "zatvor" in op else "unknown"
                if today is not None:
                    r.warnings.append(f"Operates {op.strip().split()[0]} only")
            out[sl] = r
            break
    return group_parts(out)


PART_SUFFIX = re.compile(r"^(.+?)\s+(sever|juh|north|south|východ|západ)$", re.I)


def part_base(name: str) -> str | None:
    """"Jasná sever" -> "Jasná", "Donovaly - Záhradište" -> "Donovaly"; None if the name has no parts."""
    n = clean(name)
    if m := PART_SUFFIX.match(n):
        return m.group(1)
    if " - " in n:
        return n.split(" - ", 1)[0].strip()
    return None


def group_parts(resorts: dict[str, Resort]) -> dict[str, Resort]:
    """Holidayinfo lists some resorts in parts (Jasná sever / juh, Donovaly - Záhradište / Nová hoľa,
    Vrátna - Paseky / Chleb / …). Parts that share a base name become one resort: open if any part is
    open, lifts added up, prices and page from the first part."""
    groups: dict[str, list[Resort]] = {}
    for r in resorts.values():
        base = part_base(r.name)
        groups.setdefault(norm(base) if base and len(norm(base)) >= 4 else "#" + r.slug, []).append(r)
    out = {}
    for key, parts in groups.items():
        if len(parts) == 1:
            out[parts[0].slug] = parts[0]
            continue
        first, base = parts[0], part_base(parts[0].name)
        names = [clean(p.name)[len(base):].strip(" -") or p.name for p in parts]
        g = Resort(slug=first.slug, name=f"{base} ({', '.join(names)})", url=first.url, source=first.source,
                   refs=dict(first.refs), aliases=[norm(base)] + [norm(p.name) for p in parts] + [norm(p.slug) for p in parts])
        statuses = {p.status for p in parts}
        g.status = "open" if "open" in statuses else "closed" if statuses == {"closed"} else "unknown"
        known = [p for p in parts if p.lifts_total is not None]
        if known:
            g.lifts_open = sum(p.lifts_open or 0 for p in known)
            g.lifts_total = sum(p.lifts_total for p in known)
        g.warnings = sorted({w for p in parts for w in p.warnings if p.status == "open" or g.status != "open"})
        out[g.slug] = g
    return out


STATUS_FIELDS = ("status", "hours", "lifts_open", "lifts_total", "slopes_open",
                 "slopes_total", "night", "snow_cm", "checked_at")


def merge_sources(sources: list[tuple[str, dict[str, Resort]]]) -> dict[str, Resort]:
    """Merge resorts from several sources, given in priority order (best first).

    A resort is the same if its normalized name/slug/alias matches, or (when both have
    coordinates) it lies within 3 km. Status fields come from the highest-priority source
    that has a definite status (open/closed); other fields are filled from the rest.
    Coordinates prefer real ones over geocoded ones.
    """
    merged: list[Resort] = []
    keys: list[set[str]] = []
    for src_name, items in sources:
        for r in items.values():
            rk = {norm(r.slug), norm(r.name), *r.aliases}
            hit = None
            for i, m in enumerate(merged):
                if src_name in m.source.split("+"):
                    continue                          # a source never lists the same resort twice
                if rk & keys[i] or (r.lat is not None and m.lat is not None
                                    and haversine((r.lat, r.lon), (m.lat, m.lon)) < 3):
                    hit = i
                    break
            if hit is None:
                r.source = src_name
                merged.append(r)
                keys.append(rk)
                continue
            m = merged[hit]
            keys[hit] |= rk
            m.source = f"{m.source}+{src_name}"
            if m.status == "unknown" and r.status != "unknown":
                for f in STATUS_FIELDS:            # take the whole status block together
                    setattr(m, f, getattr(r, f))
            else:
                for f in STATUS_FIELDS:
                    if getattr(m, f) is None and getattr(r, f) is not None:
                        setattr(m, f, getattr(r, f))
            # positions: checked by hand ("known") > the source's own > looked up by name/address
            rank = {"known": 3, "source": 2}
            if r.lat is not None and (m.lat is None or rank.get(r.coord_source, 1) > rank.get(m.coord_source, 1)):
                m.lat, m.lon, m.coord_source = r.lat, r.lon, r.coord_source
            m.warnings += [w for w in r.warnings if w not in m.warnings]
            for k, v in r.refs.items():
                m.refs.setdefault(k, v)
    for m in merged:
        if m.lat is not None:
            m.warnings = [w for w in m.warnings if not w.startswith("no coordinates")]
    return {r.slug if r.source.split("+")[0] == "snezni-telefon" else f"{r.source.split('+')[0]}:{r.slug}": r
            for r in merged}


# ----------------------------------------------------------------------------- geo

def geocode(query: str, countries: str | None = "si,at,hr,it,ba,sk,cz,pl,hu") -> tuple[float, float] | None:
    time.sleep(1.1)  # Nominatim policy: max 1 request per second
    params = {"q": query, "format": "json", "limit": 1}
    if countries:
        params["countrycodes"] = countries
    r = SESSION.get("https://nominatim.openstreetmap.org/search", params=params, timeout=20)
    r.raise_for_status()
    hits = r.json()
    return (float(hits[0]["lat"]), float(hits[0]["lon"])) if hits else None


# Resorts whose position the lookup gets wrong or can't find (checked by hand): names and slugs as the
# sources write them -> (lat, lon). Matched after norm(), so spelling, accents and "SKI" don't matter.
_KNOWN = [
    (("SKI PARK Kubínska hoľa", "ski-park-kubinska-hola", "Kubínska hoľa"), (49.25037, 19.26583)),
    (("Donovaly", "Donovaly - Záhradište", "Donovaly - Nová hoľa", "donovaly-zahradiste", "donovaly-nova-hola"), (48.87630, 19.22668)),
    (("Roháče - Spálená dolina", "rohace-spalena-dolina"), (49.23737, 19.71461)),
    (("Areál PODBREZINY", "ski-sun-podbreziny", "Podbreziny"), (49.08895, 19.64928)),
    (("Ski centrum Strednica - Ždiar", "skicentrum-strednica-zdiar", "Strednica"), (49.27362, 20.22853)),
    (("Ski Monkova dolina - Ždiar", "monkova-dolina-zdiar", "Monkova dolina"), (49.26838, 20.24754)),
    (("SNOWPARADISE Veľká Rača", "snowparadise-velka-raca", "Veľká Rača"), (49.41525, 18.92102)),
    (("Ranč Regetovka SKI", "ranc-regetovka-ski", "Regetovka"), (49.41968, 21.27331)),
]
KNOWN_COORDS = {norm(n): ll for names, ll in _KNOWN for n in names}


def known_coords(r: Resort) -> tuple[float, float] | None:
    for k in (norm(r.name), norm(r.slug), *r.aliases):
        if k in KNOWN_COORDS:
            return KNOWN_COORDS[k]
    base = part_base(r.name)
    return KNOWN_COORDS.get(norm(base)) if base else None


def resolve_coords(resorts: dict[str, Resort], cache: dict) -> None:
    overrides = load_json(OVERRIDES_FILE, {})
    coords = cache.setdefault("coords", {})
    for slug, r in resorts.items():
        if (k := known_coords(r)) and slug not in overrides:
            r.lat, r.lon, r.coord_source = k[0], k[1], "known"
            continue
        if r.lat is not None and slug not in overrides:
            continue
        if slug in overrides:
            r.lat, r.lon = overrides[slug]["lat"], overrides[slug]["lon"]
            r.coord_source = "override"
            continue
        if slug in coords:
            r.lat, r.lon, r.coord_source = coords[slug]["lat"], coords[slug]["lon"], coords[slug]["source"]
            continue
        print(f"  locating {r.name} ...")
        address = scrape_resort_page(r) if "snezni-telefon" in r.refs else None
        found, source = None, None
        slovak = "holidayinfo" in r.refs and "snezni-telefon" not in r.refs
        tries = ((f"{r.name}, Slovakia", "name"), (f"{r.name} lyžiarske stredisko", "name"), (r.name, "name")) if slovak else \
            ((address, "address"), (f"{r.name} smučišče", "name"), (r.name, "name"))
        countries = "sk" if slovak else "si,at,hr,it,ba"     # Snežni telefon covers Slovenia and its neighbours
        for q, src in tries:
            if not q:
                continue
            try:
                found = geocode(q, countries)
            except requests.RequestException as e:
                r.warnings.append(f"geocoding failed: {e}")
                break
            if found:
                source = f"{src}: {q}"
                break
        if found:
            r.lat, r.lon, r.coord_source = found[0], found[1], source
            coords[slug] = {"lat": found[0], "lon": found[1], "source": source}
        else:
            r.warnings.append("no coordinates - add it to resort_overrides.json")


def home_coords(arg: str | None, address: str, cache: dict) -> tuple[float, float]:
    if arg:
        lat, lon = (float(x) for x in arg.split(","))
        return lat, lon
    places = cache.setdefault("places", {})
    if address in places:
        return places[address]["lat"], places[address]["lon"]
    found = geocode(address, countries=None)
    if not found:
        sys.exit(f"Could not geocode '{address}'. Use --home lat,lon")
    places[address] = {"lat": found[0], "lon": found[1]}
    return found


def drive_times(home: tuple[float, float], resorts: list[Resort]) -> None:
    pts = [r for r in resorts if r.lat is not None]
    if not pts:
        return
    # public OSRM table limit is ~100 coordinates: route the nearest 90 (straight line)
    pts.sort(key=lambda r: haversine(home, (r.lat, r.lon)))
    for r in pts[90:]:
        r.drive_km = round(haversine(home, (r.lat, r.lon)), 1)
        r.warnings.append("straight-line distance, not driving")
    pts = pts[:90]
    coords = ";".join([f"{home[1]},{home[0]}"] + [f"{r.lon},{r.lat}" for r in pts])
    url = f"https://router.project-osrm.org/table/v1/driving/{coords}"
    try:
        resp = SESSION.get(url, params={"sources": 0, "annotations": "duration,distance"}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"! routing failed ({e}); falling back to straight-line distance", file=sys.stderr)
        for r in pts:
            r.drive_km = round(haversine(home, (r.lat, r.lon)), 1)
            r.warnings.append("straight-line distance, not driving")
        return
    for i, r in enumerate(pts, start=1):
        d = data["durations"][0][i]
        k = data["distances"][0][i]
        r.drive_min = round(d / 60) if d is not None else None
        r.drive_km = round(k / 1000, 1) if k is not None else None


def route(home: tuple[float, float], dest: tuple[float, float]) -> dict:
    """Driving route geometry home -> dest: {"coords": [[lat, lon], ...], "minutes", "km"}."""
    key = f"route:{home[0]:.4f},{home[1]:.4f}>{dest[0]:.4f},{dest[1]:.4f}"

    def load():
        url = (f"https://router.project-osrm.org/route/v1/driving/"
               f"{home[1]},{home[0]};{dest[1]},{dest[0]}")
        r = SESSION.get(url, params={"overview": "full", "geometries": "geojson"}, timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            raise ValueError(data.get("message") or "no route found")
        best = data["routes"][0]
        return {"coords": [[lat, lon] for lon, lat in best["geometry"]["coordinates"]],
                "minutes": round(best["duration"] / 60), "km": round(best["distance"] / 1000, 1)}
    return _cached(key, load)


def haversine(a, b) -> float:
    from math import radians, sin, cos, asin, sqrt
    lat1, lon1, lat2, lon2 = map(radians, (*a, *b))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * asin(sqrt(h))


# ----------------------------------------------------------------------------- output

def frac(o, t) -> str:
    return "-" if o is None else f"{o}/{t}"


def fmt_min(m) -> str:
    if m is None:
        return "-"
    return f"{int(m // 60)} h {int(m % 60):02d}" if m >= 60 else f"{int(m)} min"


def print_table(rows: list[Resort]) -> None:
    print(f"\n{'Resort':22} {'Drive':>9} {'km':>6}  {'Status':14} {'Hours':12} {'Lifts':>6} {'Slopes':>7} {'Night':12} {'Snow':>5}  Source")
    print("-" * 120)
    for r in rows:
        status = "OPEN" if r.really_open else ("open, 0 lifts" if r.status == "open" else r.status)
        print(f"{r.name[:22]:22} {fmt_min(r.drive_min):>9} {r.drive_km if r.drive_km is not None else '-':>6}  "
              f"{status:14} {r.hours or '-':12} {frac(r.lifts_open, r.lifts_total):>6} "
              f"{frac(r.slopes_open, r.slopes_total):>7} {r.night or '-':12} "
              f"{(str(r.snow_cm) + ' cm') if r.snow_cm is not None else '-':>5}  {r.source}")
        for w in r.warnings:
            print(f"{'':24}! {w}")


def write_html(rows: list[Resort], home: tuple[float, float], when: str) -> None:
    def esc(x):
        return html.escape(str(x)) if x is not None else "-"

    trs = []
    for r in rows:
        cls = "open" if r.really_open else ("maybe" if r.status == "open" else "closed")
        label = {"open": "Open", "maybe": "Open, 0 lifts", "closed": "Closed"}[cls]
        maps = (f"https://www.google.com/maps/dir/{home[0]},{home[1]}/{r.lat},{r.lon}"
                if r.lat is not None else None)
        trs.append(f"""
        <tr class="{cls}">
          <td><a href="{esc(r.url)}" target="_blank">{esc(r.name)}</a></td>
          <td class="num">{esc(fmt_min(r.drive_min))}</td>
          <td class="num">{esc(r.drive_km)}</td>
          <td><span class="tag {cls}">{label}</span></td>
          <td>{esc(r.hours)}</td>
          <td class="num">{esc(frac(r.lifts_open, r.lifts_total))}</td>
          <td class="num">{esc(frac(r.slopes_open, r.slopes_total))}</td>
          <td>{esc(r.night)}</td>
          <td class="num">{esc(r.snow_cm)}</td>
          <td class="src">{esc(r.source)}</td>
          <td>{f'<a href="{maps}" target="_blank">Route</a>' if maps else '-'}</td>
        </tr>""")

    OUT_HTML.write_text(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ski today</title>
<style>
  * {{ border-radius: 0; box-sizing: border-box; }}
  body {{ font-family: Segoe UI, system-ui, sans-serif; margin: 24px; color: #1a1a1a; background: #fafafa; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .meta {{ color: #666; font-size: 13px; margin-bottom: 16px; }}
  table {{ border-collapse: collapse; width: 100%; background: #fff; font-size: 14px; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #e5e5e5; text-align: left; white-space: nowrap; }}
  th {{ background: #1f2a44; color: #fff; font-weight: 600; }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  tr.closed td {{ color: #999; }}
  td.src {{ color: #888; font-size: 12px; }}
  .tag {{ display: inline-block; padding: 2px 8px; font-size: 12px; font-weight: 600; }}
  .tag.open {{ background: #d7f0dd; color: #136c2e; }}
  .tag.maybe {{ background: #fff1c9; color: #7a5a00; }}
  .tag.closed {{ background: #eee; color: #777; }}
  a {{ color: #1f5fbf; text-decoration: none; }}
  .wrap {{ overflow-x: auto; }}
</style></head><body>
<h1>Closest open ski resorts</h1>
<div class="meta">From {esc(HOME_ADDRESS)} · data: Snežni telefon + LiftRadar · generated {esc(when)} · drive times: OSRM</div>
<div class="wrap"><table>
<tr><th>Resort</th><th>Drive</th><th>km</th><th>Status</th><th>Hours</th><th>Lifts</th><th>Slopes</th><th>Night</th><th>Snow cm</th><th>Source</th><th></th></tr>
{''.join(trs)}
</table></div>
</body></html>""", encoding="utf-8")


# ----------------------------------------------------------------------------- core

def find_resorts(home: tuple[float, float], radius: float = 250, countries: set[str] | None = None,
                 include_closed: bool = False, max_min: int = 0, top: int = 0,
                 use_snezni: bool = True, use_liftradar: bool = True, dump: bool = False,
                 log=print) -> list[Resort]:
    """All the work: collect sources, merge, locate, route, filter, sort. Used by CLI and server."""

    def snezni():
        if haversine(home, (46.05, 14.50)) > radius + 100 or (countries and "si" not in countries):
            return {}                                  # Slovenia not in range
        st = scrape_home(dump)
        if not st:
            log("! No resorts parsed from Snezni telefon - layout may have changed. "
                "Run the CLI with --dump and send debug/home.html.")
        return st

    # ---- sources, in priority order (best status first). Add new ones here. ----
    def holidayinfo():
        if not near_slovakia(home, radius) or (countries and "sk" not in countries):
            return {}                                  # Slovakia not in range
        return fetch_holidayinfo()

    SOURCES = [
        ("snezni-telefon", snezni, not use_snezni),               # SI, resort-reported daily
        ("holidayinfo", holidayinfo, False),                      # SK, resort-reported
        ("liftradar", lambda: fetch_liftradar(home, radius, countries), not use_liftradar),
        # ("snowsure", lambda: fetch_snowsure(home, radius), False),   # see ADDING SOURCES
    ]
    collected = []
    for name, fn, skip in SOURCES:
        if skip:
            continue
        try:
            items = fn()
        except (requests.RequestException, ValueError, KeyError) as e:
            log(f"! {name} failed: {e}")
            items = {}
        log(f"  {name}: {len(items)} resorts")
        collected.append((name, items))
    resorts = merge_sources(collected)

    cache = load_json(CACHE_FILE, {})
    resolve_coords(resorts, cache)
    save_json(CACHE_FILE, cache)

    rows = [r for r in resorts.values()
            if r.lat is None or haversine(home, (r.lat, r.lon)) <= radius]
    if not include_closed:
        rows = [r for r in rows if r.status == "open"]
    drive_times(home, rows)
    if max_min:
        rows = [r for r in rows if r.drive_min is not None and r.drive_min <= max_min]
    rows.sort(key=lambda r: (not r.really_open if include_closed else False,
                             r.drive_min if r.drive_min is not None else 1e9,
                             r.drive_km if r.drive_km is not None else 1e9))
    return rows[:top] if top else rows


def _num(x: str | None) -> float | None:
    if not x:
        return None
    # "49,00 €", "1.250,00 €", "35", "12.5"
    m = re.search(r"\d{1,3}(?:[ .]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?", str(x).replace("\xa0", " "))
    if not m:
        return None
    t = m.group(0)
    t = t.replace(" ", "").replace(".", "").replace(",", ".") if re.search(r"[ .]\d{3}", t) else t.replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


SOCIAL = re.compile(r"facebook|instagram|youtube|twitter|x\.com|tiktok|whatsupcams|arso|accuweather|weather\.com|google|"
                    r"snezni-telefon|holidayinfo|liftradar|apple\.com|play\.google", re.I)


def _official_site(soup) -> str | None:
    for a in soup.find_all("a", href=True):
        href, text = a["href"], clean(a.get_text(" "))
        if href.startswith("http") and not SOCIAL.search(href) and re.match(r"(https?://)?(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+/?$", text, re.I):
            return href
    return None


def st_prices(text: str) -> dict:
    """Day and season pass from a Snežni telefon resort page. The price list may be laid out in
    columns ("Dnevna karta", "Sezonska karta", "Odrasli: 49 €", "Odrasli: 689 €", "Otroci: 31 €", ...)
    or one card after another; either way the n-th card goes with the n-th adult and child price."""
    low = text.lower()
    if "cenik" not in low:
        return {}
    lines = [x for x in (clean(y) for y in re.sub(r"^\s*:", "", text[low.find("cenik") + 5:]).split("\n")) if x][:60]
    cards, adults, kids = [], [], []
    for ln in lines:
        if re.search(r"karta\b", ln, re.I) and not re.search(r"\d", ln):
            cards.append(ln.lower())
        elif m := re.match(r"odrasli\s*:?\s*([\d.,]+)\s*€", ln, re.I):
            adults.append(_num(m.group(1)))
        elif m := re.match(r"otroci\s*:?\s*([\d.,]+)\s*€", ln, re.I):
            kids.append(_num(m.group(1)))
        elif re.match(r"(lokacija|splet|telefon|e-?po[šs]ta|kontakt)\b", ln, re.I):
            break
    out = {}
    for i, c in enumerate(cards):
        key = "day" if "dnevn" in c else "season" if "sezon" in c else None
        if key and key not in out and i < len(adults):
            out[key] = {"adult": adults[i], "child": kids[i] if i < len(kids) else None}
    return out


def st_prices_html(soup) -> dict:
    """Price list by its markup: <span class="day-ticket-price"> and "season-ticket-price", inside
    lines that start with "Odrasli:" (adults) or "Otroci:" (children)."""
    out = {}
    for key, cls in (("day", "day-ticket-price"), ("season", "season-ticket-price")):
        adult = child = None
        for sp in soup.find_all(class_=cls):
            who = clean((sp.parent or sp).get_text(" ")).lower()
            v = _num(sp.get_text())
            if v is None:
                continue
            if who.startswith("otroci") and child is None:
                child = v
            elif who.startswith("odrasli") and adult is None:
                adult = v
            elif adult is None:
                adult = v
        if adult is not None:
            out[key] = {"adult": adult, "child": child}
    return out


def _price(v) -> float | None:
    """A ski pass price, not a year from a table header."""
    x = _num(v)
    return x if x is not None and 0 < x < 2000 else None


HI_DAY_ROW = re.compile(r"^(1\s*-?\s*(day|deň|den|dňov|dnov|denn)|jednodňov|denn[ýáy]|celodenn[ýáy]|full[- ]day|whole[- ]day|all[- ]day|day\b|deň\b)", re.I)
HI_DAY_TABLE = re.compile(r"1\s*-?\s*(deň|den|day|dňov)|denn[ýáy]", re.I)       # a whole table of day passes (rows by month)
HI_SEASON_ROW = re.compile(r"^(season|sezón|sezon|celosezón)", re.I)
HI_ADULT_COL = re.compile(r"adult|dosp", re.I)
HI_CHILD_COL = re.compile(r"child|kid|deti|dieť|diet|junior", re.I)
HI_YEARS = re.compile(r"(20\d\d)\s*/\s*(20\d\d|\d\d)\b")
HI_DATES = re.compile(r"\d{1,2}\.\s?\d{1,2}\.\s?(20\d\d)\s*[-–]\s*(?:&nbsp;)?\s*\d{1,2}\.\s?\d{1,2}\.\s?(20\d\d)")
NUM = r"\d{1,4}(?:[.,]\d{1,2})?"


def cell_price(text: str):
    """"34", "34 €", "49,00 Eur" -> (34, None); "67 - 79 Eur" -> (67, 79); anything else -> None."""
    m = re.fullmatch(r"\s*(" + NUM + r")\s*(?:[-–]\s*(" + NUM + r"))?\s*(?:€|eur|eur\.)?\s*", text, re.I)
    if not m:
        return None
    lo, hi = _price(m.group(1)), _price(m.group(2)) if m.group(2) else None
    return (lo, hi if hi and hi != lo else None) if lo else None


def table_grid(table) -> list[list[str]]:
    """The table as a grid of cell texts, with colspan / rowspan cells repeated in every column / row
    they cover, so a column index means the same thing in every row."""
    grid, carry = [], {}                       # carry: column -> (rows left, text) from rowspans above
    for tr in table.find_all("tr"):
        row, col = [], 0
        cells = iter(tr.find_all(["th", "td"]))
        cell = next(cells, None)
        while cell is not None or carry.get(col):
            if carry.get(col):
                left, text = carry[col]
                row.append(text)
                carry[col] = (left - 1, text) if left > 1 else None
                col += 1
                continue
            text = clean(cell.get_text(" ")).replace("\xa0", " ")
            span = int(cell.get("colspan", 1) or 1)
            down = int(cell.get("rowspan", 1) or 1)
            for _ in range(max(span, 1)):
                row.append(text)
                if down > 1:
                    carry[col] = (down - 1, text)
                col += 1
            cell = next(cells, None)
        if row:
            grid.append(row)
    return grid


def hi_prices_table(soup):
    """Day and season pass from Holidayinfo's price tables, which differ per resort (English or Slovak):
    day rows "1 day", "Denný", "Celodenný - …", "1-dňový (…)" or a whole "skipas 1 deň" table by month;
    season rows "Seasonal", "Sezónny …"; prices "34", "49,00 €" or ranges "67 - 79 Eur". Adult and
    child columns come from the (possibly two-level) header: "Adult", "Dospelý", "dosp.", "Child",
    "Deti", "Dieťa". Several day rows become one from-to range. Returns (day, season, season label of
    that same table)."""
    for table in soup.find_all("table"):
        grid = table_grid(table)
        width = max((len(r) for r in grid), default=0)
        heads, body = [], []
        for r in grid:
            r = r + [""] * (width - len(r))
            (body if any(cell_price(t) for t in r[1:]) else heads).append(r)
        if not body:
            continue
        labels = [" ".join(h[j] for h in heads) for j in range(width)]
        adult_cols = [j for j in range(1, width) if HI_ADULT_COL.search(labels[j])] or [1]
        child_cols = [j for j in range(1, width) if HI_CHILD_COL.search(labels[j])] or ([width - 1] if width > 2 else [])
        day_table = bool(heads) and bool(HI_DAY_TABLE.search(heads[0][0]))

        def collect(rows, cols):
            vals = [cell_price(r[j]) for r in rows for j in cols if j < len(r)]
            vals = [v for v in vals if v]
            if not vals:
                return None, None
            lo, hi = min(v[0] for v in vals), max(v[1] or v[0] for v in vals)
            return lo, (hi if hi != lo else None)

        def entry(rows):
            a, a_to = collect(rows, adult_cols)
            c, c_to = collect(rows, child_cols)
            return {"adult": a, "adult_to": a_to, "child": c, "child_to": c_to} if a else None

        day_rows = body if day_table else [r for r in body if HI_DAY_ROW.search(r[0])]
        season_rows = [r for r in body if HI_SEASON_ROW.search(r[0])]
        day, season = entry(day_rows) if day_rows else None, entry(season_rows) if season_rows else None
        if season and season["adult"] < 50:
            season = None
        if not (day or season):
            continue
        head_text = " ".join(" ".join(h) for h in heads)
        m = HI_YEARS.search(head_text)
        label = f"{m.group(1)}/{m.group(2)}" if m else None
        if not label and (m := HI_DATES.search(head_text)):
            label = f"{m.group(1)}/{m.group(2)[2:]}" if m.group(1) != m.group(2) else m.group(1)
        return day, season, label
    return None, None, None


def hi_prices(flat: str):
    """Day and season pass from a Holidayinfo resort page. Columns are Adult | Junior/Senior | Child,
    so the child price is the last number of the row. A number followed by "hours"/"days" starts the
    next row; a year ("SEASON 2023/2024") is never a price."""
    num = r"\d+(?:[.,]\d+)?(?![\d/])(?!\s*(?:hours?|hod|days?|dn[ií]|h\b))"
    day = season = None
    m = re.search(r"\b1 (?:day|deň)\b((?:\s+" + num + "){1,4})", flat, re.I)
    if m:
        nums = [_price(x) for x in m.group(1).split()]
        if nums and nums[0]:
            day = {"adult": nums[0], "adult_to": None, "child": nums[-1] if len(nums) >= 2 else None, "child_to": None}
    for m in re.finditer(r"\bseason(?:al)?\b[^\d]{0,30}?((?:" + num + r"\s*){1,4})", flat, re.I):
        nums = [_price(x) for x in m.group(1).split()]
        if nums and nums[0] and nums[0] >= 50:
            season = {"adult": nums[0], "adult_to": None, "child": nums[-1] if len(nums) >= 2 else None, "child_to": None}
            break
    return day, season


def resort_details(refs: dict) -> dict:
    """Extra info for one resort, from every source that knows it: official website, prices, snow, avalanche."""
    out: dict = {"website": None, "prices": None, "extra": {}, "links": {}}
    lr = refs.get("liftradar")
    if lr:
        try:
            d = _cached("lr:" + lr, lambda: SESSION.get(LIFTRADAR_REPORT.format(ref=lr), timeout=20).json(), ttl=3600)
            if not isinstance(d, dict):
                raise ValueError("no report for this resort")
            out["website"] = d.get("website")
            snow, av = d.get("snow") or {}, d.get("avalanche") or {}
            out["extra"] = {"last_snowfall": snow.get("last_snowfall"), "condition": snow.get("condition"),
                            "fresh_cm": snow.get("fresh_cm"), "slopes_by_difficulty": d.get("slopes_by_difficulty"),
                            "avalanche_level": av.get("danger_level"), "avalanche": av.get("danger")}
            out["links"]["liftradar"] = f"https://liftradar.eu/resort.html?r={lr}"
        except (requests.RequestException, ValueError) as e:
            out["extra"]["error"] = f"LiftRadar: {e}"
    st = refs.get("snezni-telefon")
    if st:
        url = f"{BASE}/{st}"
        out["links"]["snezni-telefon"] = url
        try:
            soup = BeautifulSoup(fetch(url), "html.parser")
            text = soup.get_text("\n", strip=True)
            tickets = st_prices_html(soup) or st_prices(text)
            if tickets.get("day") or tickets.get("season"):
                out["prices"] = {"source": "snezni-telefon", "url": url, "currency": "€", "season_label": None, "note": None,
                                 "day": tickets.get("day"), "season": tickets.get("season")}
            out["website"] = out["website"] or _official_site(soup)
        except requests.RequestException as e:
            out["extra"]["error"] = f"Snezni telefon: {e}"
    hi = refs.get("holidayinfo")
    if hi:
        url = f"{HI_BASE}/sk/{hi}"                 # the Slovak page; the English one keeps old price tables
        out["links"]["holidayinfo"] = f"{HI_BASE}/{hi}"
        try:
            soup = BeautifulSoup(fetch(url), "html.parser")
            text = soup.get_text("\n", strip=True)
            flat = clean(text)
            if not out["website"]:
                m = re.search(r"Web:\s*(\S+)", flat)
                if m:
                    site = m.group(1).rstrip(".,")
                    out["website"] = site if site.startswith("http") else "https://" + site
            title = re.search(r"skipas[a-z]*\b[^\d\n]{0,60}?(\d{4}/\d{2,4})", flat, re.I)
            head = re.search(r"(?:WINTER|ZIMA|SEASON|SEZÓNA|SEZONA)\s+(\d{4}/\d{2,4})", flat)
            day, season, table_season = hi_prices_table(soup)
            if not (day or season):
                day, season = hi_prices(flat)
                table_season = head.group(1) if head else None
            if (day or season) and not (out["prices"]):
                # season: the table's header ("WINTER 2024/25", "SEASON 2023/2024") or its dates (28.11.2026 - 29.3.2027)
                t, h = (title.group(1) if title else None), table_season
                note = None
                if t and h and t[:4] != h[:4]:
                    note = f"The page is titled {t} but its price table says {h}; check the resort's site."
                if re.search(r"dynamick|dynamic pric", flat, re.I):
                    note = (note + " " if note else "") + "Dynamic pricing: the price depends on the day, often cheaper online."
                out["prices"] = {"source": "holidayinfo", "url": out["links"]["holidayinfo"], "currency": "€",
                                 "season_label": h or t, "note": note,
                                 "day": day, "season": season}
            sn = re.search(r"(?:Snow|Sneh|Snehu|Výška snehu):\s*(\d+)\s*cm(?:,\s*([^\d,]{3,20}?))?(?=\s{1,}\S|$)", flat)
            if sn:
                out["extra"]["snow_cm"] = int(sn.group(1))
                out["extra"]["condition"] = out["extra"].get("condition") or (sn.group(2) or "").strip() or None
            wd_en = dt.date.today().strftime("%A")
            wd_sk = ["Pondelok", "Utorok", "Streda", "Štvrtok", "Piatok", "Sobota", "Nedeľa"][dt.date.today().weekday()]
            hrs = re.search(f"(?:{wd_en}|{wd_sk})" + r":\s*(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2})(?:\s+(\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}))?", flat)
            if hrs:
                out["extra"]["hours_today"] = " and ".join(x.replace(" ", "") for x in hrs.groups() if x)
        except requests.RequestException as e:
            out["extra"]["error"] = f"Holidayinfo: {e}"
    return out


def find_by_keys(keys: set[str], home: tuple[float, float] | None = None, log=print) -> list[Resort]:
    """Current status of specific resorts (saved / hidden ones), wherever they are - no search radius."""
    if not keys:
        return []
    anywhere = home or (47.0, 11.0)
    collected = []
    for name, fn in (("snezni-telefon", lambda: scrape_home(False)),
                     ("holidayinfo", fetch_holidayinfo),
                     ("liftradar", lambda: fetch_liftradar(anywhere, 20000, None))):
        try:
            items = fn()
        except (requests.RequestException, ValueError, KeyError) as e:
            log(f"! {name} failed: {e}")
            items = {}
        collected.append((name, items))
    resorts = {k: r for k, r in merge_sources(collected).items() if r.slug in keys}
    cache = load_json(CACHE_FILE, {})
    resolve_coords(resorts, cache)            # only the requested ones get located
    save_json(CACHE_FILE, cache)
    rows = list(resorts.values())
    if home:
        drive_times(home, rows)
    rows.sort(key=lambda r: (not r.really_open, r.drive_min if r.drive_min is not None else 1e9, r.name))
    return rows


def resort_dict(r: Resort) -> dict:
    d = asdict(r)
    d.pop("aliases", None)                      # refs stay: the app passes them back to /api/details
    d["really_open"] = r.really_open
    return d


# ----------------------------------------------------------------------------- main

def main() -> None:
    global HOME_ADDRESS
    ap = argparse.ArgumentParser(description="Closest open ski resorts in Europe.")
    ap.add_argument("--all", action="store_true", help="include closed resorts")
    ap.add_argument("--top", type=int, default=0, help="show only the N closest")
    ap.add_argument("--max-min", type=int, default=0, help="max driving minutes")
    ap.add_argument("--from", dest="address", default=HOME_ADDRESS, help="start address (default: Unec, Rakek)")
    ap.add_argument("--home", help='start point as "lat,lon" (overrides --from)')
    ap.add_argument("--country", help="comma-separated country codes, e.g. si,at,it")
    ap.add_argument("--radius", type=float, default=250, help="search radius in km (straight line)")
    ap.add_argument("--no-liftradar", action="store_true", help="skip LiftRadar")
    ap.add_argument("--no-snezni", action="store_true", help="skip Snezni telefon (Slovenia gap filler)")
    ap.add_argument("--dump", action="store_true", help="save raw HTML to debug/")
    args = ap.parse_args()

    HOME_ADDRESS = args.home or args.address
    countries = {c.strip().lower() for c in args.country.split(",")} if args.country else None
    cache = load_json(CACHE_FILE, {})
    home = home_coords(args.home, args.address, cache)
    save_json(CACHE_FILE, cache)

    print("Reading sources ...")
    rows = find_resorts(home, args.radius, countries, args.all, args.max_min, args.top,
                        not args.no_snezni, not args.no_liftradar, args.dump,
                        log=lambda m: print(m, file=sys.stderr if m.startswith("!") else sys.stdout))

    when = dt.datetime.now().strftime("%d.%m.%Y %H:%M")
    print_table(rows)
    write_html(rows, home, when)
    save_json(OUT_JSON, {"generated": when, "home": {"address": HOME_ADDRESS, "lat": home[0], "lon": home[1]},
                         "resorts": [resort_dict(r) for r in rows]})
    print(f"\nSaved {OUT_HTML} and {OUT_JSON}")


if __name__ == "__main__":
    main()
