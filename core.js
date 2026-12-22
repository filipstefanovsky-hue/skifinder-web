/*
  Ski Finder core — the same logic as ski_finder.py, in JavaScript, so the Android app
  needs no server. Used by index.html when running inside the app (Capacitor), or in a
  browser with ?local=1. On desktop, server.py is still used by default.

  Inside the app, Capacitor's native HTTP is switched on (capacitor.config.json), so
  fetch() goes through Android, not the browser engine: no CORS limits, which lets us
  read Snežni telefon directly.
*/
(function () {
  "use strict";

  const ST_BASE = "https://www.snezni-telefon.si";
  const LR_INDEX = "https://liftradar.eu/json/index.json";
  const LR_REPORT = ref => `https://liftradar.eu/json/${ref}.json`;   // ref = "<country>/<id>"
  const HI_BASE = "https://www.holidayinfo.sk";
  const SOURCE_TTL = 15 * 60 * 1000;
  const UA = "SkiFinder/1.0 (personal Android app)";
  // On a plain website (GitHub Pages) the browser may only read sources that allow it (CORS):
  // LiftRadar, Open-Meteo, OSRM, Nominatim, Photon. Snežni telefon and Holidayinfo only work in the app.
  // There a scheduled GitHub job reads those two sites every 30 minutes and leaves data/live.json next to
  // the page; the website takes their resorts from that file (no prices on the website).
  // The app reads the same files for a normal search (fast: two small files instead of dozens of pages),
  // and goes to Snežni telefon and Holidayinfo itself only "On a ski trip" (setLive) or if the website can't be reached.
  // The website can go live too through a relay (a small Cloudflare Worker, see relay/worker.js) that reads the
  // two sites for it; without one it only has the job's data.
  let webOnly = false, live = true, relay = "";
  const pageSources = () => (!webOnly || !!relay) && live;
  const RELAYED = /^https:\/\/(www\.)?(snezni-telefon\.si|holidayinfo\.sk|skiresort\.com)\//;
  const SITE_DATA = "https://filipstefanovsky-hue.github.io/skifinder-web/data/";
  const dataUrl = file => (webOnly ? "data/" : SITE_DATA) + file;
  // kept on the phone too, so the app has results right away when it opens
  async function persisted(key, loader, ttl) {
    const hit = ls.get("p:" + key, null);
    if (hit && Date.now() - hit.t < ttl) return hit.v;
    try { const v = await loader(); ls.set("p:" + key, { t: Date.now(), v }); return v; }
    catch (e) { if (hit && Date.now() - hit.t < 24 * 3600e3) return hit.v; throw e; }       // offline: last copy (up to a day old)
  }
  const siteData = () => cached("snapshot", () => persisted("live", async () => {
    const r = await fetch(dataUrl("live.json"), { cache: "no-cache" });
    if (!r.ok) throw new Error(`website data: HTTP ${r.status}`);
    return r.json();
  }, 10 * 60 * 1000), 5 * 60 * 1000);
  async function snapshot(source) {
    const d = await siteData();
    rememberPositions(d);
    const out = {};
    for (const o of d.sources?.[source] || []) out[o.slug] = newResort({ ...o, refs: o.refs || {}, warnings: o.warnings || [], aliases: o.aliases || [] });
    return out;
  }

  // Positions the scheduled job found, by source page and by name. A live read (ski trip) has no positions,
  // so it takes them from here; kept on the device so they're there even if the website can't be reached.
  let sitePos = null;
  function rememberPositions(d) {
    const pos = {};
    for (const list of Object.values(d.sources || {})) for (const o of list) {
      if (o.lat == null) continue;
      const p = [o.lat, o.lon, o.coord_source || "website"];
      for (const [src, slug] of Object.entries(o.refs || {})) pos[`${src}:${slug}`] = p;
      if (o.source && o.slug) pos[`${o.source}:${o.slug}`] = p;
      for (const n of [o.name, ...(o.aliases || [])]) if (n && norm(n).length >= 4) pos["n:" + norm(n)] ||= p;
    }
    if (Object.keys(pos).length) { sitePos = { ...ls.get("learnedPos", {}), ...pos }; ls.set("sitePos", pos); }
  }
  // Positions found during a normal search (e.g. Jasná placed by LiftRadar, which a short ski-trip radius never reaches),
  // kept on the device under every page the resort is listed on.
  function learnPositions(merged) {
    const learned = ls.get("learnedPos", {});
    let changed = false;
    for (const m of merged) {
      if (m.lat == null) continue;
      const p = [m.lat, m.lon, m.coord_source || "learned"];
      for (const [src, slug] of Object.entries(m.refs || {})) {
        const k = `${src}:${slug}`, old = learned[k];
        if (!old || old[0] !== p[0] || old[1] !== p[1]) { learned[k] = p; changed = true; }
      }
    }
    if (changed) { ls.set("learnedPos", learned); sitePos = { ...learned, ...(sitePos || ls.get("sitePos", {})) }; }
  }
  function sitePosition(r) {
    sitePos ||= { ...ls.get("learnedPos", {}), ...ls.get("sitePos", {}) };
    for (const [src, slug] of Object.entries(r.refs || {})) if (sitePos[`${src}:${slug}`]) return sitePos[`${src}:${slug}`];
    if (r.source && sitePos[`${r.source}:${r.slug}`]) return sitePos[`${r.source}:${r.slug}`];
    for (const n of [r.name, ...(r.aliases || [])]) if (n && sitePos["n:" + norm(n)]) return sitePos["n:" + norm(n)];
    return null;
  }

  async function viaSite(source, liveFn) {
    if (pageSources()) {                                          // ski trip: read the source now, but keep the job's positions
      const [fresh, site] = await Promise.all([liveFn(), snapshot(source).catch(() => ({}))]);
      for (const [slug, r] of Object.entries(fresh)) {
        const o = site[slug];
        if (!o) continue;
        if (r.lat == null && o.lat != null) Object.assign(r, { lat: o.lat, lon: o.lon, coord_source: o.coord_source || "website" });
        r.aliases = [...new Set([...(r.aliases || []), ...(o.aliases || [])])];
      }
      return fresh;
    }
    try {
      const got = await snapshot(source);
      if (Object.keys(got).length || webOnly) return got;
    } catch (e) { if (webOnly) throw e; }
    return liveFn();                                              // app without the website: read the source itself
  }

  const KNOWN_SLUGS = {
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
  };
  const TIME_RANGE = "(\\d{1,2}[:.]\\d{2})\\s*[-–]\\s*(\\d{1,2}[:.]\\d{2})";

  // ------------------------------------------------------------------ storage
  const ls = {
    get(k, d) { try { const v = localStorage.getItem("skifinder." + k); return v ? JSON.parse(v) : d; } catch { return d; } },
    set(k, v) { try { localStorage.setItem("skifinder." + k, JSON.stringify(v)); } catch {} },
  };

  // ------------------------------------------------------------------ http with short cache
  const mem = new Map();
  // Custom headers make a browser ask the server for permission first (an extra round trip per request),
  // so they are only sent from the app, where requests go out natively.
  const NATIVE_HTTP = !!(window.Capacitor && window.Capacitor.isNativePlatform && window.Capacitor.isNativePlatform());
  const hdrs = (extra = {}) => NATIVE_HTTP ? { "User-Agent": UA, ...extra } : {};
  async function cached(key, loader, ttl = SOURCE_TTL) {
    const hit = mem.get(key);
    if (hit && Date.now() - hit.t < ttl) return hit.v;
    const v = await loader();
    mem.set(key, { t: Date.now(), v });
    return v;
  }
  async function getText(url) {
    return cached(url, async () => {
      // the two resort sites go through the relay when there is one (faster: Cloudflare keeps each page 2 minutes);
      // the app falls back to reading the site itself if the relay is down
      if (relay && RELAYED.test(url)) {
        try {
          const r = await fetch(`${relay}?url=${encodeURIComponent(url)}`);
          if (r.ok) return r.text();
          if (!NATIVE_HTTP) throw new Error(`relay ${r.status}`);
        } catch (e) { if (!NATIVE_HTTP) throw e; }
      }
      const r = await fetch(url, { headers: hdrs({ "Accept-Language": "sl,en;q=0.8" }) });
      if (!r.ok) throw new Error(`${new URL(url).host} ${r.status}`);
      return r.text();
    });
  }
  // page text with line breaks kept (DOMParser documents have no layout, so no innerText)
  function pageText(html) {
    const withBreaks = html.replace(/<(br|\/p|\/div|\/tr|\/li|\/h[1-6]|\/section|\/table)\b[^>]*>/gi, "$&\n").replace(/<\/t[dh]>/gi, " $&");
    return new DOMParser().parseFromString(withBreaks, "text/html").body?.textContent || "";
  }
  async function getJson(url, ttl) {
    return cached(url, async () => {
      const r = await fetch(url, { headers: hdrs() });
      if (!r.ok) throw new Error(`${new URL(url).host} ${r.status}`);
      return r.json();
    }, ttl);
  }

  // ------------------------------------------------------------------ helpers
  const clean = s => String(s || "").replace(/\s+/g, " ").trim();
  function norm(s) {
    s = String(s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
    s = s.replace(/^(sc|sd|oc|ski)[- ]/, "");
    return s.replace(/[^a-z0-9]+/g, "");
  }
  function haversine(a, b) {
    const R = 6371, rad = Math.PI / 180;
    const dLat = (b[0] - a[0]) * rad, dLon = (b[1] - a[1]) * rad;
    const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dLon / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  function newResort(o) {
    return Object.assign({
      slug: "", name: "", url: "", status: "unknown", hours: null, lifts_open: null, lifts_total: null,
      slopes_open: null, slopes_total: null, night: null, snow_cm: null, lat: null, lon: null,
      coord_source: null, source: "snezni-telefon", checked_at: null, drive_min: null, drive_km: null,
      warnings: [], aliases: [], refs: {},
    }, o);
  }
  const reallyOpen = r => r.status === "open" && (r.lifts_open == null || r.lifts_open > 0);

  // ------------------------------------------------------------------ Snežni telefon
  function parseStatusText(text, r) {
    const low = clean(text).toLowerCase();
    // "Danes 09:00-16:00" (open), "Danes ne obratuje" (closed); older layout: "Danes obratuje 09:00 - 16:00"
    let m = low.match(new RegExp("danes\\s*(ne obratuje|zaprto|obratuje|odprto|" + TIME_RANGE + ")"));
    if (m) r.status = (m[1] === "ne obratuje" || m[1] === "zaprto") ? "closed" : "open";
    if (r.status === "open") {
      m = low.match(new RegExp("danes\\s*(?:obratuje|odprto)?\\s*\\(?\\s*" + TIME_RANGE));
      if (m) r.hours = `${m[1].replace(".", ":")}-${m[2].replace(".", ":")}`;
    }
    // counts come before their label: "8/12 Naprave 9/16 Proge"
    m = low.match(/(\d+)\s*\/\s*(\d+)\s*naprave/);
    if (m) { r.lifts_open = +m[1]; r.lifts_total = +m[2]; }
    m = low.match(/(\d+)\s*\/\s*(\d+)\s*proge/);
    if (m) { r.slopes_open = +m[1]; r.slopes_total = +m[2]; }
    m = low.match(new RegExp("no[čc]na smuka\\s*:?\\s*(ne obratuje|" + TIME_RANGE + ")"));
    if (m) r.night = m[1].startsWith("ne") ? "closed" : `${m[2].replace(".", ":")}-${m[3].replace(".", ":")}`;
    m = low.match(/sne[žz]n[ae] odeja\s*:?\s*(\d{1,3})\b/) || low.match(/(?:sne[žz]n[ae] odeja|sneg)\D{0,15}?(\d{1,3})\s*cm/) || low.match(/(\d{1,3})\s*cm/);
    if (m) r.snow_cm = +m[1];
  }

  // "/krvavec", "krvavec", "https://www.snezni-telefon.si/krvavec", "/smucisca/krvavec" -> "krvavec"
  function slugFromHref(href) {
    href = String(href || "").trim().split("?")[0].split("#")[0].replace(/\/+$/, "");
    if (/^(https?:)?\/\//.test(href)) {
      const m = href.match(/^(?:https?:)?\/\/(?:www\.)?snezni-telefon\.si(\/.*)?$/);
      if (!m) return null;
      href = m[1] || "";
    }
    if (/^(mailto|tel|javascript):/.test(href)) return null;
    let parts = href.split("/").filter(p => p && p !== ".");
    if (parts.length === 2 && ["smucisca", "smucisce", "smucisce-info", "resort"].includes(parts[0])) parts = parts.slice(1);
    if (parts.length !== 1) return null;
    const slug = parts[0].replace(/\.(html?|php|aspx?)$/, "");
    return /^[a-z0-9][a-z0-9-]*$/.test(slug) ? slug : null;
  }

  // the resort link itself when it is the whole card (current site), else its smallest ancestor
  // that holds the status without other resorts
  function findBlock(anchor, ownSlug, allSlugs) {
    let node = anchor;
    for (let k = 0; k < 9; k++) {
      if (k) node = node.parentElement;
      if (!node) return null;
      const text = (node.textContent || "").toLowerCase();
      const others = new Set([...node.querySelectorAll("a[href]")].map(a => slugFromHref(a.getAttribute("href"))));
      others.delete(ownSlug);
      for (const o of others) if (o && allSlugs.has(o)) return null;
      if (text.includes("danes") && (text.includes("proge") || text.includes("naprave") || text.includes("obratuje"))) return node;
    }
    return null;
  }

  const ST_NOT_RESORTS = new Set(["novice", "smucisca", "dogodki", "o-nas", "piskotki", "kamere", "kontakt", "assets", "iskanje"]);
  const ST_LABELS = new Set(["danes", "jutri", "naprave", "proge", "aktivnosti", "ostalo", "nočna smuka", "nocna smuka",
                             "nadm. višina", "snežna odeja", "ne obratuje", "obratuje", "zaprto", "description", "logo"]);
  // the logo's alt text when it reads "<name> logo", else the first text on the card that isn't a label or a number
  function stName(a, slug) {
    const img = [...a.querySelectorAll("img[alt]")].find(i => /\S\s+logo\s*$/i.test(i.getAttribute("alt")));
    if (img) return img.getAttribute("alt").trim().replace(/\s*logo\s*$/i, "");
    const walker = a.ownerDocument.createTreeWalker(a, NodeFilter.SHOW_TEXT);
    for (let n = walker.nextNode(); n; n = walker.nextNode()) {
      const t = clean(n.textContent), low = t.toLowerCase();
      if (!t || ST_LABELS.has(low) || low.endsWith(" logo") || /\d/.test(t) || t.length <= 2 || t.length >= 40) continue;
      return t;
    }
    return KNOWN_SLUGS[slug] || slug.replace(/-/g, " ").replace(/\b\w/g, c => c.toUpperCase());
  }

  async function scrapeSnezni() {
    const html = await getText(ST_BASE + "/");
    const doc = new DOMParser().parseFromString(html, "text/html");
    const anchors = new Map();
    for (const a of doc.querySelectorAll("a[href]")) {
      const s = slugFromHref(a.getAttribute("href"));
      if (s && !ST_NOT_RESORTS.has(s)) { if (!anchors.has(s)) anchors.set(s, []); anchors.get(s).push(a); }
    }
    const all = new Set([...Object.keys(KNOWN_SLUGS), ...anchors.keys()]);
    const out = {};
    for (const slug of [...all].sort()) {
      for (const a of anchors.get(slug) || []) {
        const block = findBlock(a, slug, all);
        if (!block) continue;
        const name = stName(a, slug);
        const r = newResort({ slug, name, url: `${ST_BASE}/${slug}`, refs: { "snezni-telefon": slug } });
        parseStatusText(block.textContent, r);
        if (r.status !== "unknown") { out[slug] = r; break; }
      }
    }
    return out;
  }

  async function sneznAddress(r) {
    try {
      const html = await getText(r.url);
      const doc = new DOMParser().parseFromString(html, "text/html");
      const text = doc.body ? doc.body.innerText || doc.body.textContent : "";
      const m = text.match(/Lokacija:\s*([^\n]+)/);
      return m ? clean(m[1]) : null;
    } catch (e) { r.warnings.push(`resort page failed: ${e.message}`); return null; }
  }

  // ------------------------------------------------------------------ Holidayinfo.sk (Slovakia)
  const SK_ANCHORS = [[48.15, 17.11], [48.75, 19.45], [48.72, 21.26]];   // Bratislava, centre, Košice
  const HI_NOT_RESORTS = new Set(["en", "sk", "cz", "de", "pl", "hu", "lanovky", "zjazdovky", "kamery", "aquaparky", "pocasie",
                                  "magazin", "snehove-spravy", "kontakt", "reklama", "o-nas", "lyziarske-strediska"]);
  const DAYS = { mon: 0, tue: 1, wed: 2, thu: 3, fri: 4, sat: 5, sun: 6, po: 0, ut: 1, st: 2, "št": 3, pi: 4, so: 5, ne: 6 };
  const nearSlovakia = (home, radius) => Math.min(...SK_ANCHORS.map(a => haversine(home, a))) <= radius + 60;
  function hiSlug(href) {
    href = String(href || "").split("?")[0].split("#")[0].replace(/\/+$/, "");
    if (href.startsWith(HI_BASE)) href = href.slice(HI_BASE.length);
    const m = href.match(/^\/(?:en\/)?([a-z0-9-]+)$/);
    return m && !HI_NOT_RESORTS.has(m[1]) ? m[1] : null;
  }
  function dayInRange(text) {
    const m = String(text).toLowerCase().match(/([a-zšč]{2,3})\.?\s*[-–]\s*([a-zšč]{2,3})/);
    if (!m || !(m[1] in DAYS) || !(m[2] in DAYS)) return null;
    const a = DAYS[m[1]], b = DAYS[m[2]], today = (new Date().getDay() + 6) % 7;
    return a <= b ? a <= today && today <= b : today >= a || today <= b;
  }
  async function fetchHolidayinfo() {
    const doc = new DOMParser().parseFromString(await getText(HI_BASE + "/en/lanovky"), "text/html");
    const anchors = new Map();
    for (const a of doc.querySelectorAll("a[href]")) {
      const sl = hiSlug(a.getAttribute("href"));
      if (sl) { if (!anchors.has(sl)) anchors.set(sl, []); anchors.get(sl).push(a); }
    }
    const all = new Set(anchors.keys()), out = {};
    for (const [sl, links] of anchors) {
      for (const a of links) {
        const name = clean(a.textContent);
        if (name.length < 3) continue;
        let node = a, block = null;
        for (let k = 0; k < 8; k++) {
          node = node.parentElement; if (!node) break;
          const others = [...node.querySelectorAll("a[href]")].map(x => hiSlug(x.getAttribute("href"))).filter(x => x && x !== sl);
          if (others.some(o => all.has(o))) break;
          if ((node.textContent || "").toLowerCase().includes("operation")) { block = node; break; }
        }
        if (!block) continue;
        const low = clean(block.textContent).toLowerCase();
        const r = newResort({ slug: sl, name, url: `${HI_BASE}/${sl}`, source: "holidayinfo", refs: { holidayinfo: sl } });
        const m = low.match(/operation\s*(\d+)\s*\/\s*(\d+)/);
        if (m) { r.lifts_open = +m[1]; r.lifts_total = +m[2]; r.status = r.lifts_open > 0 ? "open" : "closed"; }
        else {
          const op = low.split("operation")[1].slice(0, 30), today = dayInRange(op);
          r.status = today ? "open" : today === false || /closed|zatvor/.test(op) ? "closed" : "unknown";
          if (today != null) r.warnings.push(`Operates ${op.trim().split(/\s+/)[0]} only`);
        }
        out[sl] = r; break;
      }
    }
    return groupParts(out);
  }

  // "Jasná sever" -> "Jasná", "Donovaly - Záhradište" -> "Donovaly"; null if the name has no parts
  const PART_SUFFIX = /^(.+?)\s+(sever|juh|north|south|východ|západ)$/i;
  function partBase(name) {
    const n = clean(name), m = n.match(PART_SUFFIX);
    if (m) return m[1];
    return n.includes(" - ") ? n.split(" - ")[0].trim() : null;
  }
  // Holidayinfo lists some resorts in parts (Jasná sever / juh, Donovaly - Záhradište / Nová hoľa, Vrátna - …):
  // parts with the same base name become one resort, open if any part is, lifts added up, page of the first part
  function groupParts(resorts) {
    const groups = new Map();
    for (const r of Object.values(resorts)) {
      const base = partBase(r.name), key = base && norm(base).length >= 4 ? norm(base) : "#" + r.slug;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(r);
    }
    const out = {};
    for (const parts of groups.values()) {
      if (parts.length === 1) { out[parts[0].slug] = parts[0]; continue; }
      const first = parts[0], base = partBase(first.name);
      const names = parts.map(p => clean(p.name).slice(base.length).replace(/^[\s-]+/, "") || p.name);
      const g = newResort({ slug: first.slug, name: `${base} (${names.join(", ")})`, url: first.url, source: first.source,
                            refs: { ...first.refs }, aliases: [norm(base), ...parts.map(p => norm(p.name)), ...parts.map(p => norm(p.slug))] });
      const st = new Set(parts.map(p => p.status));
      g.status = st.has("open") ? "open" : (st.size === 1 && st.has("closed")) ? "closed" : "unknown";
      const known = parts.filter(p => p.lifts_total != null);
      if (known.length) { g.lifts_open = known.reduce((a, p) => a + (p.lifts_open || 0), 0); g.lifts_total = known.reduce((a, p) => a + p.lifts_total, 0); }
      g.warnings = [...new Set(parts.flatMap(p => (p.status === "open" || g.status !== "open") ? p.warnings : []))].sort();
      out[g.slug] = g;
    }
    return out;
  }

  // ------------------------------------------------------------------ LiftRadar
  async function fetchLiftradar(home, radiusKm, countries) {
    // the website's file has a copy of LiftRadar's list (one request less on every normal search); a ski trip,
    // or a website file without the copy, reads LiftRadar itself (each file at most once an hour)
    let data = null;
    if (!pageSources()) { try { data = (await siteData()).liftradar || null; } catch {} }
    data ||= await persisted("lrindex", () => getJson(LR_INDEX, 3600 * 1000), 3600 * 1000);
    const items = Array.isArray(data) ? data : (data.resorts || data.items || []);
    const out = {};
    for (const it of items) {
      const loc = it.location || {};
      if (loc.lat == null || loc.lon == null || haversine(home, [loc.lat, loc.lon]) > radiusKm) continue;
      if (countries && !countries.has(String(it.country || "").toLowerCase())) continue;
      const lifts = it.lifts || {}, slopes = it.slopes || {}, snow = it.snow || {};
      out[it.id] = newResort({
        slug: it.id, name: it.name || it.id,
        url: `https://liftradar.eu/resort.html?r=${it.country}/${it.id}`,
        status: it.status === "open" ? "open" : it.status === "closed" ? "closed" : "unknown",
        lifts_open: lifts.open ?? null, lifts_total: lifts.total ?? null,
        slopes_open: slopes.open ?? null, slopes_total: slopes.total ?? null,
        snow_cm: snow.mountain_cm ?? null, lat: loc.lat, lon: loc.lon,
        coord_source: "source", source: "liftradar", checked_at: it.checked_at || null,
        aliases: (it.aliases || []).map(norm), refs: { liftradar: `${String(it.country || "").toLowerCase()}/${it.id}` },
      });
    }
    return out;
  }

  // ------------------------------------------------------------------ merge (priority order)
  const STATUS_FIELDS = ["status", "hours", "lifts_open", "lifts_total", "slopes_open", "slopes_total", "night", "snow_cm", "checked_at"];
  function mergeSources(sources) {
    const merged = [], keys = [];
    for (const [srcName, items] of sources) {
      for (const r of Object.values(items)) {
        const rk = new Set([norm(r.slug), norm(r.name), ...r.aliases]);
        let hit = -1;
        for (let i = 0; i < merged.length; i++) {
          const m = merged[i];
          if (m.source.split("+").includes(srcName)) continue;      // a source never lists the same resort twice
          if ([...rk].some(k => keys[i].has(k)) ||
              (r.lat != null && m.lat != null && haversine([r.lat, r.lon], [m.lat, m.lon]) < 3)) { hit = i; break; }
        }
        if (hit < 0) { r.source = srcName; merged.push(r); keys.push(rk); continue; }
        const m = merged[hit];
        rk.forEach(k => keys[hit].add(k));
        m.source = `${m.source}+${srcName}`;
        if (m.status === "unknown" && r.status !== "unknown") STATUS_FIELDS.forEach(f => { m[f] = r[f]; });
        else STATUS_FIELDS.forEach(f => { if (m[f] == null && r[f] != null) m[f] = r[f]; });
        // positions: checked by hand ("known") > the source's own > looked up by name/address
        const rank = c => ({ known: 3, source: 2 })[c] || 1;
        if (r.lat != null && (m.lat == null || rank(r.coord_source) > rank(m.coord_source))) {
          m.lat = r.lat; m.lon = r.lon; m.coord_source = r.coord_source;
        }
        m.warnings.push(...r.warnings.filter(w => !m.warnings.includes(w)));
        for (const [k, v] of Object.entries(r.refs || {})) if (!(k in m.refs)) m.refs[k] = v;
      }
    }
    for (const m of merged) if (m.lat != null) m.warnings = m.warnings.filter(w => !w.startsWith("no coordinates"));
    return merged;
  }

  // ------------------------------------------------------------------ geo
  let lastGeocode = 0;
  async function geocode(q, countries = "si,at,hr,it,ba,sk,cz,pl,hu") {
    const wait = 1100 - (Date.now() - lastGeocode);     // Nominatim: max 1 request per second
    if (wait > 0) await sleep(wait);
    lastGeocode = Date.now();
    const qs = new URLSearchParams({ q, format: "json", limit: 1 });
    if (countries) qs.set("countrycodes", countries);
    const r = await fetch(`https://nominatim.openstreetmap.org/search?${qs}`, { headers: hdrs() });
    if (!r.ok) throw new Error(`nominatim ${r.status}`);
    const hits = await r.json();
    return hits.length ? [+hits[0].lat, +hits[0].lon] : null;
  }

  // Resorts whose position the lookup gets wrong or can't find (checked by hand); matched after norm()
  const KNOWN = [
    [["SKI PARK Kubínska hoľa", "ski-park-kubinska-hola", "Kubínska hoľa"], [49.25037, 19.26583]],
    [["Donovaly", "Donovaly - Záhradište", "Donovaly - Nová hoľa", "donovaly-zahradiste", "donovaly-nova-hola"], [48.87630, 19.22668]],
    [["Roháče - Spálená dolina", "rohace-spalena-dolina"], [49.23737, 19.71461]],
    [["Areál PODBREZINY", "ski-sun-podbreziny", "Podbreziny"], [49.08895, 19.64928]],
    [["Ski centrum Strednica - Ždiar", "skicentrum-strednica-zdiar", "Strednica"], [49.27362, 20.22853]],
    [["Ski Monkova dolina - Ždiar", "monkova-dolina-zdiar", "Monkova dolina"], [49.26838, 20.24754]],
    [["SNOWPARADISE Veľká Rača", "snowparadise-velka-raca", "Veľká Rača"], [49.41525, 18.92102]],
    [["Ranč Regetovka SKI", "ranc-regetovka-ski", "Regetovka"], [49.41968, 21.27331]],
  ];
  const KNOWN_COORDS = new Map(KNOWN.flatMap(([names, ll]) => names.map(n => [norm(n), ll])));
  function knownCoords(r) {
    for (const k of [norm(r.name), norm(r.slug), ...(r.aliases || [])]) if (KNOWN_COORDS.has(k)) return KNOWN_COORDS.get(k);
    const base = partBase(r.name);
    return base ? KNOWN_COORDS.get(norm(base)) || null : null;
  }

  async function resolveCoords(resorts, log) {
    const coords = ls.get("coords", {}), misses = ls.get("coordMisses", {});
    let changed = false;
    for (const r of resorts) {
      const k = knownCoords(r);
      if (k) { [r.lat, r.lon] = k; r.coord_source = "known"; r.warnings = r.warnings.filter(w => !w.startsWith("no coordinates")); continue; }
      if (r.lat != null) continue;
      const sp = sitePosition(r);
      if (sp) { [r.lat, r.lon, r.coord_source] = sp; r.warnings = r.warnings.filter(w => !w.startsWith("no coordinates")); continue; }
      if (coords[r.slug]) { Object.assign(r, { lat: coords[r.slug].lat, lon: coords[r.slug].lon, coord_source: coords[r.slug].source }); continue; }
      // Data from the website: the scheduled job already looked these up and found nothing, so don't try again here;
      // each try costs over a second (one lookup per second is allowed), which made the app's first load slow.
      // Only a live read (ski trip in the app) still looks up resorts the job has never seen.
      if (webOnly || !pageSources()) { if (!r.warnings.some(w => w.startsWith("no coordinates"))) r.warnings.push("no coordinates found"); continue; }
      if (misses[r.slug] && Date.now() - misses[r.slug] < 7 * 864e5) { r.warnings.push("no coordinates found"); continue; }
      log(`  locating ${r.name} …`);
      const slovak = r.refs.holidayinfo && !r.refs["snezni-telefon"];
      const address = slovak || webOnly ? null : await sneznAddress(r);
      let found = null, source = null;
      const tries = slovak ? [[`${r.name}, Slovakia`, "name"], [`${r.name} lyžiarske stredisko`, "name"], [r.name, "name"]]
                           : [[address, "address"], [`${r.name} smučišče`, "name"], [r.name, "name"]];
      const countries = slovak ? "sk" : "si,at,hr,it,ba";      // Snežni telefon covers Slovenia and its neighbours
      for (const [q, src] of tries) {
        if (!q) continue;
        try { found = await geocode(q, countries); } catch (e) { r.warnings.push(`geocoding failed: ${e.message}`); break; }
        if (found) { source = `${src}: ${q}`; break; }
      }
      if (found) {
        [r.lat, r.lon] = found; r.coord_source = source;
        coords[r.slug] = { lat: found[0], lon: found[1], source }; changed = true;
      } else { r.warnings.push("no coordinates found"); misses[r.slug] = Date.now(); changed = true; }
    }
    if (changed) { ls.set("coords", coords); ls.set("coordMisses", misses); }
  }

  async function driveTimes(home, rows) {
    let pts = rows.filter(r => r.lat != null).sort((a, b) => haversine(home, [a.lat, a.lon]) - haversine(home, [b.lat, b.lon]));
    for (const r of pts.slice(90)) { r.drive_km = +haversine(home, [r.lat, r.lon]).toFixed(1); r.warnings.push("straight-line distance, not driving"); }
    pts = pts.slice(0, 90);
    if (!pts.length) return;
    // remembered for 12 h per starting point (rounded to ~1 km) and resort, so a repeat search needs no request
    const memo = ls.get("drive", {}), now = Date.now(), from = `${home[0].toFixed(2)},${home[1].toFixed(2)}`;
    const keyOf = p => `${from}|${p.lat.toFixed(4)},${p.lon.toFixed(4)}`;
    const todo = [];
    for (const p of pts) {
      const m = memo[keyOf(p)];
      if (m && now - m.t < 12 * 3600e3) { p.drive_min = m.min; p.drive_km = m.km; } else todo.push(p);
    }
    if (!todo.length) return;
    const coords = [`${home[1]},${home[0]}`, ...todo.map(r => `${r.lon},${r.lat}`)].join(";");
    try {
      const r = await fetch(`https://router.project-osrm.org/table/v1/driving/${coords}?sources=0&annotations=duration,distance`, { headers: hdrs() });
      if (!r.ok) throw new Error(`osrm ${r.status}`);
      const d = await r.json();
      todo.forEach((p, i) => {
        const s = d.durations[0][i + 1], k = d.distances[0][i + 1];
        p.drive_min = s != null ? Math.round(s / 60) : null;
        p.drive_km = k != null ? +(k / 1000).toFixed(1) : null;
        if (s != null) memo[keyOf(p)] = { min: p.drive_min, km: p.drive_km, t: now };
      });
      for (const k of Object.keys(memo)) if (now - memo[k].t > 12 * 3600e3) delete memo[k];   // keep it small
      ls.set("drive", memo);
    } catch (e) {
      for (const p of todo) { p.drive_km = +haversine(home, [p.lat, p.lon]).toFixed(1); p.warnings.push("straight-line distance, not driving"); }
    }
  }

  async function route(home, dest) {
    const url = `https://router.project-osrm.org/route/v1/driving/${home[1]},${home[0]};${dest[1]},${dest[0]}?overview=full&geometries=geojson`;
    const d = await getJson(url);
    if (d.code !== "Ok" || !d.routes || !d.routes.length) throw new Error(d.message || "no route found");
    const best = d.routes[0];
    return { coords: best.geometry.coordinates.map(([lon, lat]) => [lat, lon]),
             minutes: Math.round(best.duration / 60), km: +(best.distance / 1000).toFixed(1) };
  }

  // ------------------------------------------------------------------ main search
  async function findResorts({ home, radius = 250, countries = null, includeClosed = false, maxMin = 0, top = 0 }, log = () => {}) {
    const sources = [
      ["snezni-telefon", async () => {
        if (haversine(home, [46.05, 14.5]) > radius + 100 || (countries && !countries.has("si"))) return {};
        const st = await viaSite("snezni-telefon", scrapeSnezni);
        if (!Object.keys(st).length) log("! No resorts parsed from Snežni telefon - its page layout may have changed.");
        return st;
      }],
      ["holidayinfo", async () => (!nearSlovakia(home, radius) || (countries && !countries.has("sk"))) ? {}
                                   : viaSite("holidayinfo", fetchHolidayinfo)],
      ["liftradar", () => fetchLiftradar(home, radius, countries)],
    ];
    const t0 = performance.now(), took = {};
    const step = async (name, fn) => { const t = performance.now(); try { return await fn(); } finally { took[name] = Math.round(performance.now() - t); } };
    // all sources at the same time (in the order of priority for merging)
    const collected = await Promise.all(sources.map(async ([name, fn]) => {
      let items = {};
      try { items = await step(name, fn); } catch (e) { log(`! ${name} failed: ${e.message}`); }
      log(`  ${name}: ${Object.keys(items).length} resorts`);
      return [name, items];
    }));
    const merged = mergeSources(collected);
    await step("positions", () => resolveCoords(merged, log));
    if (!pageSources()) learnPositions(merged);
    // A resort with no known position can't be shown as "within X km": on a ski trip (short radius) leave it out,
    // otherwise it may be anywhere in the country; the normal search keeps it with its "no coordinates" note.
    let rows = merged.filter(r => r.lat == null ? !pageSources() : haversine(home, [r.lat, r.lon]) <= radius);
    if (!includeClosed) rows = rows.filter(r => r.status === "open");
    await step("drive times", () => driveTimes(home, rows));
    console.info("Ski Finder search took", Math.round(performance.now() - t0), "ms:", took);
    if (maxMin) rows = rows.filter(r => r.drive_min != null && r.drive_min <= maxMin);
    rows.sort((a, b) =>
      (includeClosed ? (reallyOpen(a) ? 0 : 1) - (reallyOpen(b) ? 0 : 1) : 0) ||
      (a.drive_min ?? 1e9) - (b.drive_min ?? 1e9) || (a.drive_km ?? 1e9) - (b.drive_km ?? 1e9));
    if (top) rows = rows.slice(0, top);
    return rows.map(r => { const o = { ...r, really_open: reallyOpen(r) }; delete o.aliases; return o; });
  }

  // ------------------------------------------------------------------ details for one resort
  // "49,00 €", "1.250,00 €", "35", "12.5"
  const num = x => {
    if (!x) return null;
    const m = String(x).replace(/\u00a0/g, " ").match(/\d{1,3}(?:[ .]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?/);
    if (!m) return null;
    const t = /[ .]\d{3}/.test(m[0]) ? m[0].replace(/[ .]/g, "").replace(",", ".") : m[0].replace(",", ".");
    const v = parseFloat(t); return isNaN(v) ? null : v;
  };
  const SOCIAL = /facebook|instagram|youtube|twitter|x\.com|tiktok|whatsupcams|arso|accuweather|weather\.com|google|snezni-telefon|holidayinfo|liftradar|apple\.com/i;
  function officialSite(doc) {
    for (const a of doc.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href") || "", text = clean(a.textContent);
      if (/^https?:/.test(href) && !SOCIAL.test(href) && /^(https?:\/\/)?(www\.)?[a-z0-9-]+(\.[a-z0-9-]+)+\/?$/i.test(text)) return href;
    }
    return null;
  }
  // Snežni telefon price list, laid out in columns ("Dnevna karta", "Sezonska karta", "Odrasli: 49 €",
  // "Odrasli: 689 €", "Otroci: 31 €", ...) or card by card: the n-th card goes with the n-th prices
  // the price list by its markup: <span class="day-ticket-price"> / "season-ticket-price" in "Odrasli:" / "Otroci:" lines
  function stPricesHtml(doc) {
    const out = {};
    for (const [key, cls] of [["day", "day-ticket-price"], ["season", "season-ticket-price"]]) {
      let adult = null, child = null;
      for (const sp of doc.querySelectorAll("." + cls)) {
        const who = clean((sp.parentElement || sp).textContent).toLowerCase(), v = num(sp.textContent);
        if (v == null) continue;
        if (who.startsWith("otroci") && child == null) child = v;
        else if (who.startsWith("odrasli") && adult == null) adult = v;
        else if (adult == null) adult = v;
      }
      if (adult != null) out[key] = { adult, child };
    }
    return Object.keys(out).length ? out : null;
  }
  function stPrices(text) {
    const low = text.toLowerCase();
    if (!low.includes("cenik")) return {};
    const lines = text.slice(low.indexOf("cenik") + 5).replace(/^\s*:/, "").split("\n").map(clean).filter(Boolean).slice(0, 60);
    const cards = [], adults = [], kids = [];
    for (const ln of lines) {
      let m;
      if (/karta\b/i.test(ln) && !/\d/.test(ln)) cards.push(ln.toLowerCase());
      else if ((m = ln.match(/^odrasli\s*:?\s*([\d.,]+)\s*€/i))) adults.push(num(m[1]));
      else if ((m = ln.match(/^otroci\s*:?\s*([\d.,]+)\s*€/i))) kids.push(num(m[1]));
      else if (/^(lokacija|splet|telefon|e-?po[šs]ta|kontakt)\b/i.test(ln)) break;
    }
    const out = {};
    cards.forEach((c, i) => {
      const key = c.includes("dnevn") ? "day" : c.includes("sezon") ? "season" : null;
      if (key && !out[key] && i < adults.length) out[key] = { adult: adults[i], child: i < kids.length ? kids[i] : null };
    });
    return out;
  }
  // Holidayinfo: columns Adult | Junior/Senior | Child, so the child price is the row's last number;
  // a number followed by "hours"/"days" starts the next row, and a year ("SEASON 2023/2024") is no price
  // Holidayinfo price tables in English or Slovak: rows "1 day" / "Denný" / "Celodenný" and "Seasonal" / "Sezónny";
  // adult and child columns from the header ("Adult", "DOSPELÍ", "Child", "DETI do 140 cm"), else first and last
  const HI_DAY_ROW = /^(1\s*-?\s*(day|deň|den|dňov|dnov|denn)|jednodňov|denn[ýáy]|celodenn[ýáy]|full[- ]day|whole[- ]day|all[- ]day|day\b|deň\b)/i;
  const HI_DAY_TABLE = /1\s*-?\s*(deň|den|day|dňov)|denn[ýáy]/i;      // a whole table of day passes (rows by month)
  const HI_SEASON_ROW = /^(season|sezón|sezon|celosezón)/i, HI_ADULT_COL = /adult|dosp/i, HI_CHILD_COL = /child|kid|deti|dieť|diet|junior/i;
  const HI_YEARS = /(20\d\d)\s*\/\s*(20\d\d|\d\d)\b/, HI_DATES = /\d{1,2}\.\s?\d{1,2}\.\s?(20\d\d)\s*[-–]\s*\d{1,2}\.\s?\d{1,2}\.\s?(20\d\d)/;
  // "34", "49,00 Eur" -> [34, null]; "67 - 79 Eur" -> [67, 79]; anything else -> null
  function cellPrice(t) {
    const m = String(t).match(/^\s*(\d{1,4}(?:[.,]\d{1,2})?)\s*(?:[-–]\s*(\d{1,4}(?:[.,]\d{1,2})?))?\s*(?:€|eur\.?)?\s*$/i);
    if (!m) return null;
    const ok = x => { const v = num(x); return v != null && v > 0 && v < 2000 ? v : null; };
    const lo = ok(m[1]), hi = m[2] ? ok(m[2]) : null;
    return lo ? [lo, hi && hi !== lo ? hi : null] : null;
  }
  // the table as a grid of texts, colspan / rowspan cells repeated in every column / row they cover
  function tableGrid(table) {
    const grid = [], carry = {};
    for (const tr of table.querySelectorAll("tr")) {
      const row = [], cells = [...tr.querySelectorAll(":scope > th, :scope > td")];
      let col = 0, k = 0;
      while (k < cells.length || carry[col]) {
        if (carry[col]) {
          const [left, text] = carry[col];
          row.push(text); carry[col] = left > 1 ? [left - 1, text] : null; col++; continue;
        }
        const c = cells[k++], text = clean(c.textContent).replace(/\u00a0/g, " ");
        const span = Math.max(+c.getAttribute("colspan") || 1, 1), down = +c.getAttribute("rowspan") || 1;
        for (let x = 0; x < span; x++) { row.push(text); if (down > 1) carry[col] = [down - 1, text]; col++; }
      }
      if (row.length) grid.push(row);
    }
    return grid;
  }
  // Holidayinfo price tables differ per resort: day rows "1 day", "Denný", "Celodenný - …", "1-dňový (…)" or a whole
  // "skipas 1 deň" table by month; season rows "Sezónny …"; adult/child columns from a (two-level) header
  // ("Dospelý", "dosp.", "Deti", "Dieťa"); several day rows become one from-to range; season label from the same table
  function hiPricesTable(doc) {
    for (const table of doc.querySelectorAll("table")) {
      const grid = tableGrid(table), width = Math.max(0, ...grid.map(r => r.length));
      const heads = [], body = [];
      for (let r of grid) { r = [...r, ...Array(width - r.length).fill("")]; (r.slice(1).some(cellPrice) ? body : heads).push(r); }
      if (!body.length) continue;
      const labels = Array.from({ length: width }, (_, j) => heads.map(h => h[j]).join(" "));
      let adultCols = labels.map((l, j) => j && HI_ADULT_COL.test(l) ? j : -1).filter(j => j > 0);
      let childCols = labels.map((l, j) => j && HI_CHILD_COL.test(l) ? j : -1).filter(j => j > 0);
      if (!adultCols.length) adultCols = [1];
      if (!childCols.length) childCols = width > 2 ? [width - 1] : [];
      const dayTable = heads.length > 0 && HI_DAY_TABLE.test(heads[0][0]);
      const collect = (rows, cols) => {
        const vals = rows.flatMap(r => cols.map(j => cellPrice(r[j] || ""))).filter(Boolean);
        if (!vals.length) return [null, null];
        const lo = Math.min(...vals.map(v => v[0])), hi = Math.max(...vals.map(v => v[1] || v[0]));
        return [lo, hi !== lo ? hi : null];
      };
      const entry = rows => {
        const [a, aTo] = collect(rows, adultCols), [c, cTo] = collect(rows, childCols);
        return a ? { adult: a, adult_to: aTo, child: c, child_to: cTo } : null;
      };
      const dayRows = dayTable ? body : body.filter(r => HI_DAY_ROW.test(r[0]));
      const seasonRows = body.filter(r => HI_SEASON_ROW.test(r[0]));
      const day = dayRows.length ? entry(dayRows) : null;
      let season = seasonRows.length ? entry(seasonRows) : null;
      if (season && season.adult < 50) season = null;
      if (!day && !season) continue;
      const headText = heads.map(h => h.join(" ")).join(" ");
      let m = headText.match(HI_YEARS), label = m ? `${m[1]}/${m[2]}` : null;
      if (!label && (m = headText.match(HI_DATES))) label = m[1] !== m[2] ? `${m[1]}/${m[2].slice(2)}` : m[1];
      return { day, season, label };
    }
    return { day: null, season: null, label: null };
  }
  function hiPrices(flat) {
    const price = x => { const v = num(x); return v != null && v > 0 && v < 2000 ? v : null; };
    const N = "\\d+(?:[.,]\\d+)?(?![\\d/])(?!\\s*(?:hours?|hod|days?|dn[ií]|h\\b))";
    let day = null, season = null;
    let m = flat.match(new RegExp("\\b1 (?:day|deň)\\b((?:\\s+" + N + "){1,4})", "i"));
    if (m) { const n = m[1].trim().split(/\s+/).map(price); if (n[0]) day = { adult: n[0], child: n.length >= 2 ? n[n.length - 1] : null }; }
    for (const mm of flat.matchAll(new RegExp("\\bseason(?:al)?\\b[^\\d]{0,30}?((?:" + N + "\\s*){1,4})", "gi"))) {
      const n = mm[1].trim().split(/\s+/).map(price);
      if (n[0] && n[0] >= 50) { season = { adult: n[0], child: n.length >= 2 ? n[n.length - 1] : null }; break; }
    }
    return { day, season };
  }

  // ------------------------------------------------------------------ skiresort.com (prices outside Slovenia/Slovakia)
  // The daily job reads them for every LiftRadar resort (skiresort.py); on a ski trip the device reads them again,
  // only for resorts shown within SR_LIVE_KM.
  const SR_LIVE_KM = 100;
  const SR_BASE = "https://www.skiresort.com/en";
  const SR_COUNTRY = { cz: "czech-republic", pl: "poland", at: "austria", de: "germany", it: "italy", ch: "switzerland", hu: "hungary", hr: "croatia" };
  const srTokens = s => new Set(String(s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
    .replace(/ł/g, "l").split(/[^a-z0-9]+/).filter(t => t.length > 1 && !SR_STOP.has(t)));
  const SR_STOP = new Set(["ski", "skiareal", "skiarena", "areal", "arena", "resort", "mountain", "centrum", "center", "stacja", "narciarska",
                           "osrodek", "narciarski", "lyzarsky", "lyzarske", "stredisko", "park", "skipark", "sport", "the", "and", "pod", "nad", "na", "v", "w"]);
  async function srIndex(country) {
    return persisted("sr:" + country, async () => {
      const list = {};
      const readPage = async url => {
        const doc = new DOMParser().parseFromString(await getText(url), "text/html");
        let last = 1;
        for (const a of doc.querySelectorAll("a[href]")) {
          const href = a.getAttribute("href") || "";
          let m = href.match(/\/en\/ski-resort\/([a-z0-9-]+)\/?$/);
          if (m && clean(a.textContent).length > 1 && !list[m[1]]) list[m[1]] = clean(a.textContent);
          m = href.match(new RegExp(`/en/ski-resorts/${SR_COUNTRY[country]}/page/(\\d+)/`));
          if (m) last = Math.max(last, +m[1]);
        }
        return last;
      };
      const last = Math.min(15, await readPage(`${SR_BASE}/ski-resorts/${SR_COUNTRY[country]}/`));
      for (let n = 2; n <= last; n++) await readPage(`${SR_BASE}/ski-resorts/${SR_COUNTRY[country]}/page/${n}/`);
      if (!Object.keys(list).length) throw new Error("skiresort.com: no resorts in the list");
      return list;
    }, 7 * 864e5);
  }
  // the best skiresort.com page for a resort: most shared words between its name (and LiftRadar id) and theirs
  function srMatch(list, names) {
    const want = new Set(names.flatMap(n => [...srTokens(n)]));
    let best = null, bestScore = 0;
    for (const [slug, title] of Object.entries(list)) {
      const have = new Set([...srTokens(title), ...srTokens(slug)]);
      const common = [...want].filter(t => have.has(t));
      if (!common.some(t => t.length >= 4)) continue;
      // share of our words they have (most important), then fewer extra words on their side
      if (common.length / want.size < 0.5) continue;
      const score = common.length / want.size - have.size * 0.001;
      if (score > bestScore) { best = slug; bestScore = score; }
    }
    return best;
  }
  const srAmount = t => { const m = String(t || "").replace(/\s/g, "").match(/(\d+(?:[.,]\d+)?)/); return m ? parseFloat(m[1].replace(",", ".")) : null; };
  async function srPrices(slug, fresh = false) {
    return persisted("srp:" + slug, async () => {
      const url = `${SR_BASE}/ski-resort/${slug}/`;
      const doc = new DOMParser().parseFromString(await getText(url), "text/html");
      const cell = id => clean(doc.getElementById(id)?.textContent || "");
      const local = ["A", "Y", "C"].map(k => cell("selTicket" + k)), eur = ["A", "Y", "C"].map(k => cell("selTicketEur" + k));
      const cur = (local[0].match(/^([A-Z]{3}|€)/) || [])[1] || null;
      const inEur = cur === "€" || cur === "EUR";
      const pick = i => inEur ? srAmount(local[i]) : srAmount(eur[i]);
      if (pick(0) == null) return null;
      const localTxt = !inEur && local[0] ? `${cur} ${srAmount(local[0])}${local[2] ? ` (child ${srAmount(local[2])})` : ""}` : null;
      return { source: "skiresort.com", url, currency: "€", season_label: "main season",
               note: [localTxt && `At the resort: ${localTxt}; euro amounts are approximate.`,
                      pick(1) != null && `Youth ${pick(1)} €.`].filter(Boolean).join(" ") || null,
               day: { adult: pick(0), child: pick(2) }, season: null };
    }, fresh ? 15 * 60e3 : 24 * 3600e3);
  }
  // no page known from the job yet: find it in the country's list (read at most once a week)
  async function skiresortSlug(refs, name) {
    const country = String(refs.liftradar || "").split("/")[0];
    if (!SR_COUNTRY[country]) return null;
    return srMatch(await srIndex(country), [name, String(refs.liftradar).split("/")[1]].filter(Boolean));
  }

  async function details(refs, name = "", km = null) {
    const out = { website: null, prices: null, extra: {}, links: {} };
    let srSlug = null, fromBook = false;
    {                                     // prices and sites from the daily job (also on a ski trip, as a start)                 // website: prices and sites from the daily job
      try {
        const all = await cached("snapshot-details", () => persisted("details", async () => {
          const r = await fetch(dataUrl("details.json"), { cache: "no-cache" });
          if (!r.ok) throw new Error(`website prices: HTTP ${r.status}`);
          return r.json();
        }, 6 * 3600e3), 60 * 60 * 1000);
        for (const src of ["snezni-telefon", "holidayinfo", "liftradar"]) {
          const hit = refs[src] && all[`${src}:${refs[src]}`];
          if (!hit) continue;
          if (!out.prices && hit.prices) { out.prices = hit.prices; fromBook = true; }
          out.website = out.website || hit.website || null;
          if (hit.sr) { srSlug = hit.sr; out.links.skiresort = `${SR_BASE}/ski-resort/${hit.sr}/`; }
          else out.links[src] = src === "holidayinfo" ? `${HI_BASE}/${refs[src]}` : src === "liftradar" ? out.links[src] : `${ST_BASE}/${refs[src]}`;
        }
      } catch {}
    }
    if (refs.liftradar) {
      try {
        const d = await getJson(LR_REPORT(refs.liftradar), 3600 * 1000);
        if (!d || typeof d !== "object" || Array.isArray(d)) throw new Error("no report for this resort");
        const snow = d.snow || {}, av = d.avalanche || {};
        out.website = d.website || out.website || null;
        out.extra = { last_snowfall: snow.last_snowfall ?? null, condition: snow.condition ?? null, fresh_cm: snow.fresh_cm ?? null,
                      slopes_by_difficulty: d.slopes_by_difficulty ?? null, avalanche_level: av.danger_level ?? null, avalanche: av.danger ?? null };
        out.links.liftradar = `https://liftradar.eu/resort.html?r=${refs.liftradar}`;
      } catch (e) { out.extra.error = `LiftRadar: ${e.message}`; }
    }
    // ski trip: read skiresort.com now, only for resorts shown within 100 km (so we never hammer it)
    if (pageSources() && !refs["snezni-telefon"] && !refs.holidayinfo && refs.liftradar && km != null && km <= SR_LIVE_KM) {
      try {
        const slug = srSlug || await skiresortSlug(refs, name);
        if (slug) { mem.delete(`${SR_BASE}/ski-resort/${slug}/`); const p = await srPrices(slug, true); if (p) { out.prices = p; out.links.skiresort = p.url; } }
      } catch (e) { out.extra.error = (out.extra.error ? out.extra.error + " · " : "") + `skiresort.com: ${e.message}`; }
    }
    if (refs["snezni-telefon"] && pageSources()) {
      const url = `${ST_BASE}/${refs["snezni-telefon"]}`;
      out.links["snezni-telefon"] = url;
      try {
        const html = await getText(url), text = pageText(html), low = text.toLowerCase();
        const t = stPricesHtml(new DOMParser().parseFromString(html, "text/html")) || stPrices(text);
        if (t.day || t.season) out.prices = { source: "snezni-telefon", url, currency: "€", season_label: null, note: null,
          day: t.day || null, season: t.season || null };
        out.website = out.website || officialSite(new DOMParser().parseFromString(html, "text/html"));
      } catch (e) { out.extra.error = `Snežni telefon: ${e.message}`; }
    }
    if (refs.holidayinfo && pageSources()) {
      out.links.holidayinfo = `${HI_BASE}/${refs.holidayinfo}`;
      try {
        const hiHtml = await getText(`${HI_BASE}/sk/${refs.holidayinfo}`);   // the English page keeps old price tables
        const flat = clean(pageText(hiHtml));
        if (!out.website) { const m = flat.match(/Web:\s*(\S+)/); if (m) { const w = m[1].replace(/[.,]$/, ""); out.website = /^http/.test(w) ? w : "https://" + w; } }
        const title = flat.match(/skipas[a-z]*\b[^\d\n]{0,60}?(\d{4}\/\d{2,4})/i), head = flat.match(/(?:WINTER|ZIMA|SEASON|SEZÓNA|SEZONA)\s+(\d{4}\/\d{2,4})/);
        let { day, season, label: tableSeason } = hiPricesTable(new DOMParser().parseFromString(hiHtml, "text/html"));
        if (!day && !season) { ({ day, season } = hiPrices(flat)); tableSeason = head?.[1] || null; }
        if ((day || season) && (!out.prices || fromBook)) {
          const t = title?.[1], h = tableSeason;
          let note = t && h && t.slice(0, 4) !== h.slice(0, 4) ? `The page is titled ${t} but its price table says ${h}; check the resort's site.` : null;
          if (/dynamick|dynamic pric/i.test(flat)) note = (note ? note + " " : "") + "Dynamic pricing: the price depends on the day, often cheaper online.";
          out.prices = { source: "holidayinfo", url: out.links.holidayinfo, currency: "€", season_label: h || t || null, note, day, season };
        }
        const sn = flat.match(/(?:Snow|Sneh|Snehu|Výška snehu):\s*(\d+)\s*cm(?:,\s*([^\d,]{3,20}?))?(?=\s+\S|$)/);
        if (sn) { out.extra.snow_cm = +sn[1]; out.extra.condition = out.extra.condition || (sn[2] || "").trim() || null; }
        const wd = new Date().toLocaleDateString("en-GB", { weekday: "long" });
        const wdSk = ["Nedeľa", "Pondelok", "Utorok", "Streda", "Štvrtok", "Piatok", "Sobota"][new Date().getDay()];
        const hrs = flat.match(new RegExp(`(?:${wd}|${wdSk})` + ":\\s*(\\d{1,2}:\\d{2}\\s*-\\s*\\d{1,2}:\\d{2})(?:\\s+(\\d{1,2}:\\d{2}\\s*-\\s*\\d{1,2}:\\d{2}))?"));
        if (hrs) out.extra.hours_today = [hrs[1], hrs[2]].filter(Boolean).map(x => x.replace(/\s/g, "")).join(" and ");
      } catch (e) { out.extra.error = `Holidayinfo: ${e.message}`; }
    }
    return out;
  }

  // current status of specific resorts (saved / hidden), wherever they are - no search radius
  async function findByKeys(keys, home, log = () => {}) {
    const want = new Set(keys);
    if (!want.size) return [];
    const anywhere = home || [47, 11];
    const collected = [];
    const list = [["snezni-telefon", () => viaSite("snezni-telefon", scrapeSnezni)], ["holidayinfo", () => viaSite("holidayinfo", fetchHolidayinfo)]];
    for (const [name, fn] of [...list, ["liftradar", () => fetchLiftradar(anywhere, 20000, null)]]) {
      let items = {};
      try { items = await fn(); } catch (e) { log(`! ${name} failed: ${e.message}`); }
      collected.push([name, items]);
    }
    const rows = mergeSources(collected).filter(r => want.has(r.slug));
    await resolveCoords(rows, log);
    if (home) await driveTimes(home, rows);
    rows.sort((a, b) => (reallyOpen(a) ? 0 : 1) - (reallyOpen(b) ? 0 : 1) || (a.drive_min ?? 1e9) - (b.drive_min ?? 1e9) || a.name.localeCompare(b.name));
    return rows.map(r => { const o = { ...r, really_open: reallyOpen(r) }; delete o.aliases; return o; });
  }

  // same shapes as server.py's /api endpoints
  window.SkiCore = {
    async byKeys({ keys, lat, lon }) {
      const messages = [];
      const home = lat != null && lon != null ? [lat, lon] : null;
      const resorts = await findByKeys(keys, home, m => messages.push(m));
      return { generated: new Date().toISOString(), home: home ? { lat, lon } : null, messages, resorts };
    },
    async resorts({ lat, lon, radius, closed, maxMin, countries }) {
      const messages = [];
      const set = countries ? new Set(countries.split(",").map(c => c.trim().toLowerCase()).filter(Boolean)) : null;
      const resorts = await findResorts({ home: [lat, lon], radius, countries: set && set.size ? set : null,
                                          includeClosed: !!closed, maxMin: +maxMin || 0 }, m => messages.push(m));
      return { generated: new Date().toISOString(), home: { lat, lon }, radius_km: radius, messages, resorts };
    },
    async geocode(q) {
      const places = ls.get("places", {});
      if (!places[q]) {
        const found = await geocode(q, null);
        if (!found) throw new Error(`'${q}' not found`);
        places[q] = { lat: found[0], lon: found[1] };
        ls.set("places", places);
      }
      return { query: q, ...places[q] };
    },
    route(from, to) { return route(from, to); },
    details(refs, name, km) { return details(refs || {}, name || "", km ?? null); },
    clearCache() { mem.clear(); },             // "On a ski trip" refresh: read the sources again
    setWebOnly(v) { webOnly = !!v; },
    setLive(v) { live = !!v; },
    setRelay(url) { relay = String(url || "").replace(/\/+$/, ""); },                // app: true "On a ski trip", false = use the website's data
    get webOnly() { return webOnly; },
    _test: { srMatch, srTokens, fetchHolidayinfo, nearSlovakia, dayInRange, scrapeSnezni, groupParts, mergeSources, knownCoords },
    // exposed for testing
    _parseStatusText: parseStatusText, _mergeSources: mergeSources, _norm: norm,
  };
})();
