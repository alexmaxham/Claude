# Samsung Watch

Checks samsung.com in every country every 6 hours and lists the **new pages** and **new images** it finds, as well as pages that were removed or updated.

- **Dashboard:** https://alexmaxham.github.io/Claude/samsung-watch/ (source in [`tools/samsung-watch/`](../tools/samsung-watch/))
- **Scraper:** [`watcher.py`](watcher.py), plain Python 3 with no packages to install
- **Schedule:** [`.github/workflows/samsung-watch.yml`](../.github/workflows/samsung-watch.yml), at 23 minutes past 00:00, 06:00, 12:00 and 18:00 UTC

## How it works

1. **Countries.** It reads `https://www.samsung.com/robots.txt`, which lists a sitemap for each country site (about 94, from `africa_en` to `za`, plus `global/business` and the sustainability sites). New country sites are picked up automatically.
2. **Pages.** It reads every country's sitemap (about 3 million URLs in all, including support pages) and compares it with what it saw before:
   - **New:** a URL that wasn't in that country's sitemap before. New support pages are often the first sign of a new model number.
   - **Updated:** the sitemap's `lastmod` date for the page changed.
   - **Removed:** the URL dropped out of a sitemap that was read in full. A page that comes back is listed as new, marked "back after being removed".
3. **Images.** It opens each country's home page, every new and updated page (shop pages first, then support pages), up to 250 pages per country per run, and collects every `images.samsung.com` picture and video on them, including product gallery images that are only in the page's data. Size presets and query strings are dropped, so one picture counts once whatever size it's shown at.
   - A picture is reported as **new** only when it appears on a page that is new or that was opened on an earlier run.
   - Each run also opens 40 pages per country that were never opened before, so the record of known pictures grows over time. Pictures found that way are recorded quietly, so years-old pictures aren't reported as new.
4. **Results.** It writes the results to the `samsung-watch-data` branch, under `findings/`:
   - `index.json` lists the last 30 days of runs.
   - `latest.json` is the newest run.
   - `runs/<day>/<time>.json` and `.md` hold each run.

   The dashboard reads those files.

The first run only records what's already there (the baseline) and reports nothing. Findings start with the second run, 6 hours later.

The list of everything seen so far (a SQLite file) is kept in the GitHub Actions cache between runs. If the cache is ever lost (GitHub drops cache entries unused for 7 days), the next run quietly builds a new baseline.

## Alerts on Discord or Slack

Add a repository secret named `SAMSUNG_WATCH_WEBHOOK` (Settings → Secrets and variables → Actions) with a Discord or Slack incoming webhook URL. After every run that finds new pages or images, the workflow posts a short summary with the first links and a link to the dashboard.

## Run it by hand

From the Actions tab, **Samsung Watch → Run workflow**. You can limit a run to some countries (e.g. `us,uk,de`).

Or on any computer with Python 3.9 or later:

```sh
python3 samsung-watch/watcher.py                      # one run, all countries
python3 samsung-watch/watcher.py --countries us,uk    # some countries
python3 samsung-watch/watcher.py --every 6            # keep running, every 6 hours
python3 samsung-watch/watcher.py --help               # all options
```

State goes to `state/watch.db` and reports to `findings/` (both git-ignored). To see local findings in the dashboard, serve the repo root (`python3 -m http.server`) and open `/tools/samsung-watch/?data=/findings`.

## Being polite

It respects samsung.com's `robots.txt` and makes 8 requests at a time at most. It retries slowly on errors. A run downloads about 1.5 GB of sitemaps and a few thousand pages, and takes about 15 to 30 minutes.
