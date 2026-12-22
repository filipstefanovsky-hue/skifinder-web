# Ski Finder: website

The Ski Finder app as a website on GitHub Pages. Same page as the Android app
(`index.html`, `core.js`); this repo only adds a scheduled job for the two sources a website
can't read directly.

## How it works

- **In the browser, live:** LiftRadar (resorts across Europe), Open-Meteo (weather), OSRM
  (drive times, routes), Nominatim and Photon (search).
- **From the job:** Snežni telefon (Slovenia) and Holidayinfo.sk (Slovakia) block reading from
  other websites, so `.github/workflows/pages.yml` reads them and publishes the result with the page:
  - every 30 minutes, 6:00-22:00: the two lift-status lists (2 pages) → `data/live.json`
  - once a day: every resort's page, one per second, for prices and official websites → `data/details.json`
- Coordinates and prices are kept between runs in the Actions cache.

## Setup

1. Settings → Pages → Build and deployment → Source: **GitHub Actions**.
2. Actions → "Update data and publish site" → **Run workflow** (the first run takes a few minutes
   while resorts are located on the map).
3. The site is at `https://<user>.github.io/<repo>/`.

## Notes

- Status on the website is up to 30 minutes old; prices up to a day old.
- GitHub pauses scheduled jobs in a repo with no activity for 60 days (it emails first).
  Re-enable it on the Actions tab, or push any change.
- When `index.html` or `core.js` change in the app repo, copy them here too.

## Ski trip on the website

Needs the relay Worker from the app repo (`relay/worker.js`): put its address in `const RELAY = "…"` in `index.html`.
Without it the ski-trip button is hidden and the website shows the job's 30-minute data.

`live.json` also carries a trimmed copy of LiftRadar's list (`"liftradar"`), so normal searches read one file;
ski trips still read LiftRadar directly.

`scraper/skiresort.py` adds skiresort.com day-ticket prices for LiftRadar resorts (outside SI/SK) to `details.json`,
under `liftradar:<country>/<id>`: a weekly list per country, each resort page at most weekly, 150 pages per run.
Its state is kept in `scraper/skiresort.json` (saved by the workflow).
