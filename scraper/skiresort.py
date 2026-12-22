"""Day-ticket prices from skiresort.com for LiftRadar resorts (every country except Slovenia and Slovakia,
which Snežni telefon and Holidayinfo cover with their own price lists).

Polite by design: each country's resort list is read once a week, each resort page at most once a week,
one page per second, and at most PAGES_PER_RUN pages per run (the rest follow in later runs).
State is kept in skiresort.json between runs (the workflow saves it like cache.json)."""
import re
import time
import unicodedata
from pathlib import Path

import ski_finder as sf

BASE = "https://www.skiresort.com/en"
STATE_FILE = Path(__file__).with_name("skiresort.json")
WEEK = 7 * 24 * 3600
PAGES_PER_RUN = 150
SKIP = {"si", "sk"}                                   # own sources with full price lists
COUNTRY = {                                           # LiftRadar country code -> skiresort.com country page
    "at": "austria", "ch": "switzerland", "de": "germany", "it": "italy", "fr": "france", "li": "liechtenstein",
    "cz": "czech-republic", "pl": "poland", "hu": "hungary", "hr": "croatia", "ba": "bosnia-and-herzegovina",
    "rs": "serbia", "me": "montenegro", "mk": "north-macedonia", "al": "albania", "ro": "romania", "bg": "bulgaria",
    "gr": "greece", "ua": "ukraine", "no": "norway", "se": "sweden", "fi": "finland", "es": "spain", "ad": "andorra",
    "pt": "portugal", "be": "belgium", "nl": "netherlands", "gb": "united-kingdom", "uk": "united-kingdom",
    "ie": "ireland", "tr": "turkey", "ge": "georgia", "am": "armenia", "is": "iceland",
}
STOP = {"ski", "skiareal", "skiarena", "areal", "arena", "resort", "mountain", "centrum", "center", "stacja",
        "narciarska", "osrodek", "narciarski", "lyzarsky", "lyzarske", "stredisko", "park", "skipark", "sport",
        "the", "and", "pod", "nad", "na", "w", "am", "im", "an", "der", "die", "das", "de", "la", "le", "di"}


def tokens(s: str) -> set[str]:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return {t for t in re.split(r"[^a-z0-9]+", s.replace("ł", "l")) if len(t) > 1 and t not in STOP}


def match(index: dict[str, str], names: list[str]) -> str | None:
    """skiresort.com page whose name shares most of the resort's own words (at least half, one of 4+ letters)."""
    want = set().union(*(tokens(n) for n in names if n))
    if not want:
        return None
    best, best_score = None, -1.0
    for slug, title in index.items():
        have = tokens(title) | tokens(slug)
        common = want & have
        if not any(len(t) >= 4 for t in common) or len(common) / len(want) < 0.5:
            continue
        score = len(common) / len(want) - len(have) * 0.001
        if score > best_score:
            best, best_score = slug, score
    return best


def read_index(country_slug: str) -> dict[str, str]:
    out, last, n = {}, 1, 1
    while n <= last and n <= 20:
        url = f"{BASE}/ski-resorts/{country_slug}/" + (f"page/{n}/" if n > 1 else "")
        page = sf.fetch(url)
        for href, text in re.findall(r'<a[^>]+href="https://www\.skiresort\.com/en/ski-resort/([a-z0-9-]+)/"[^>]*>(.*?)</a>', page, re.S):
            name = sf.clean(re.sub(r"<[^>]+>", " ", text))
            if len(name) > 1 and href not in out:
                out[href] = name
        for p in re.findall(rf"/en/ski-resorts/{re.escape(country_slug)}/page/(\d+)/", page):
            last = max(last, int(p))
        n += 1
        time.sleep(1)
    return out


def _amount(text: str) -> float | None:
    m = re.search(r"(\d+(?:[.,]\d+)?)", (text or "").replace(" ", "").replace("\u00a0", ""))
    return float(m.group(1).replace(",", ".")) if m else None


def read_prices(slug: str) -> dict | None:
    url = f"{BASE}/ski-resort/{slug}/"
    page = sf.fetch(url)
    cell = lambda i: sf.clean(re.sub(r"<[^>]+>", " ", (re.search(rf'id="{i}"[^>]*>(.*?)</td>', page, re.S) or [None, ""])[1]))
    local = {k: cell(f"selTicket{k}") for k in "AYC"}
    eur = {k: cell(f"selTicketEur{k}") for k in "AYC"}
    cur = (re.match(r"([A-Z]{3}|€)", local["A"]) or [None, None])[1]
    in_eur = cur in ("€", "EUR")
    pick = lambda k: _amount(local[k]) if in_eur else _amount(eur[k])
    adult = pick("A")
    if adult is None:
        return None
    child = pick("C") if (local["C"] or eur["C"]) else None
    youth = pick("Y") if (local["Y"] or eur["Y"]) else None
    note = []
    if not in_eur and local["A"]:
        note.append(f"At the resort: {cur} {_amount(local['A']):g}"
                    + (f" (child {_amount(local['C']):g})" if local["C"] else "") + "; euro amounts are approximate.")
    if youth is not None:
        note.append(f"Youth {youth:g} €.")
    return {"source": "skiresort.com", "url": url, "currency": "€", "season_label": "main season",
            "note": " ".join(note) or None, "day": {"adult": adult, "child": child}, "season": None}


def update(lr_items: list[dict], details: dict) -> None:
    """Fill details["liftradar:<cc>/<id>"] = {"prices": …, "sr": slug} for LiftRadar resorts, a bit per run."""
    state = sf.load_json(STATE_FILE, {"index": {}, "pages": {}})
    now, pages = time.time(), 0
    wanted = [it for it in lr_items if (it.get("country") or "").lower() in COUNTRY and (it.get("country") or "").lower() not in SKIP]
    # 1) country lists: one stale country per run (a list is a few pages)
    for cc in sorted({(it.get("country") or "").lower() for it in wanted}):
        ix = state["index"].get(cc)
        if ix and now - ix.get("t", 0) < WEEK:
            continue
        try:
            got = read_index(COUNTRY[cc])
            state["index"][cc] = {"t": now, "list": got}
            print(f"skiresort.com: {cc} list, {len(got)} resorts")
        except Exception as e:                        # e.g. a country page that doesn't exist: try again next week
            state["index"][cc] = {"t": now, "list": (ix or {}).get("list", {}), "error": str(e)}
            print(f"! skiresort.com {cc} list: {e}")
        break
    # 2) resort pages: matched resorts whose price is missing or a week old
    todo = []
    for it in wanted:
        cc = it["country"].lower()
        ref = f"{cc}/{it['id']}"
        index = (state["index"].get(cc) or {}).get("list") or {}
        slug = match(index, [it.get("name", ""), it["id"], *(it.get("aliases") or [])]) if index else None
        if not slug:
            continue
        page = state["pages"].get(slug)
        if page and now - page.get("t", 0) < WEEK:
            details[f"liftradar:{ref}"] = {"prices": page.get("prices"), "website": None, "sr": slug}
        else:
            todo.append((ref, slug))
    for ref, slug in todo:
        if pages >= PAGES_PER_RUN:
            break
        try:
            prices = read_prices(slug)
        except Exception as e:
            print(f"! skiresort.com {slug}: {e}")
            prices = None
        state["pages"][slug] = {"t": now, "prices": prices}
        details[f"liftradar:{ref}"] = {"prices": prices, "website": None, "sr": slug}
        pages += 1
        time.sleep(1)
    sf.save_json(STATE_FILE, state)
    have = sum(1 for k, v in details.items() if k.startswith("liftradar:") and v.get("prices"))
    print(f"skiresort.com: {pages} pages read this run, {len(todo) - pages if len(todo) > pages else 0} waiting; "
          f"{have} LiftRadar resorts with prices")
