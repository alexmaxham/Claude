# Site Watch

Checks manufacturers' sites in every country every 6 hours and lists the **new pages** and **new images** it finds, as well as pages that were removed or updated.

| Watcher | Site | Dashboard | Schedule (UTC) | Findings branch |
|---|---|---|---|---|
| Samsung Watch | www.samsung.com, about 91 country sites and 3.1 million pages | https://alexmaxham.github.io/Claude/samsung-watch/ | 00:23, 06:23, 12:23, 18:23 | `samsung-watch-data` |
| Google Store Watch | store.google.com, 35 countries and about 10,000 pages | https://alexmaxham.github.io/Claude/google-store-watch/ | 00:41, 06:41, 12:41, 18:41 | `google-store-watch-data` |
| Apple.com Watch | www.apple.com and its online store, 108 country sites | https://alexmaxham.github.io/Claude/apple-com-watch/ | 00:59, 06:59, 12:59, 18:59 | `apple-com-watch-data` |

- **Scraper:** [`watcher.py`](watcher.py), plain Python 3 with no packages to install. `--site samsung`, `--site google-store` or `--site apple`. What differs between the sites is in the `SITES` table at the end of the file's site section.
- **Schedules:** [`samsung-watch.yml`](../.github/workflows/samsung-watch.yml), [`google-store-watch.yml`](../.github/workflows/google-store-watch.yml) and [`apple-com-watch.yml`](../.github/workflows/apple-com-watch.yml). All call the shared steps in [`site-watch.yml`](../.github/workflows/site-watch.yml).
- **Dashboards:** [`tools/samsung-watch/`](../tools/samsung-watch/), [`tools/google-store-watch/`](../tools/google-store-watch/) and [`tools/apple-com-watch/`](../tools/apple-com-watch/). All use the code in [`tools/site-watch/`](../tools/site-watch/).

## How it works

1. **Countries.** It reads the site's `robots.txt`, which points to its sitemaps, and works out each country's sitemaps from it. New countries are picked up automatically.
   - Samsung lists one sitemap per country site in `robots.txt`, from `africa_en` to `za`, plus `global/business` and the sustainability sites.
   - The Google Store lists one index, `sitemap.xml`, with one sitemap per country (`sitemap_us.xml` …). It also has `sitemap_default.xml`, the addresses without a country, which is skipped: from GitHub's servers they show the US store.
   - Apple lists three kinds of sitemap, and each is counted under its country:
     - the main site: page, image and video sitemaps for each of its 106 country sites (`/autopush/sitemap/<country>/`; the US one has no country);
     - the online store, in 45 countries (`/<country>/shop/sitemap-index.xml`), with image sitemaps for its product pages;
     - the newsroom (US).

     Apple Retail store pages and Today at Apple sessions are left out: they change all the time and say nothing about products. Apple's store spells some codes differently (`ch-de`); those are counted under the site's code (`chde`).
2. **Pages.** It reads every country's sitemap and compares it with what it saw before:
   - **New:** a URL that wasn't in that country's sitemap before. New Samsung support pages are often the first sign of a new model number, and new Google Store `product` and `config` pages of a new device.
   - **Updated:** the sitemap's `lastmod` date for the page changed. Apple's sitemaps have no dates, so Apple.com Watch shows no updated pages; a changed page shows up through its new pictures instead.
   - **Removed:** the URL was missing from a sitemap that was read in full on two runs in a row. One missing run is not enough, because some servers (Apple's in particular) take turns serving an older and a newer copy of the same sitemap. When a sitemap comes back with known pages missing, it is read up to three more times and the copies are combined. A page that comes back is listed as new, marked "back after being removed".
3. **Images.** It opens each country's home page and every new and updated page, product pages first. It also opens a few pages per country that were never opened before. On those pages it collects every picture and video from the site's image hosts, including gallery images that are only in the page's data:
   - Samsung: `images.samsung.com` and `image-us.samsung.com`. Size presets and query strings are dropped, so one picture counts once whatever size it's shown at.
   - Google Store: `lh3.googleusercontent.com` (product pictures, counted without their `=w800` size options) and `storage.googleapis.com/mannequin/blobs/` (videos and artwork).

   - Apple: nothing needs opening. Apple lists every picture and video on its site and store in image and video sitemaps, with a caption that often names the product and colour ("iPhone 18 Pro Max, burgundy color"). Every run reads all of them, so any picture not seen before is new, wherever it is. Pictures published in several sizes (`_small`, `_medium`, `_large`) count once, as the `_large` copy. Store pictures are counted without their `?wid=` size options. New Apple pages are still opened, for pictures not in the sitemaps.

   On Samsung and the Google Store, a picture is reported as **new** only when it appears on a page that is new or that was opened on an earlier run. Pictures found on a page opened for the first time are recorded quietly, so years-old pictures aren't reported as new.
4. **Results.** It writes the results to the site's findings branch, under `findings/`:
   - `index.json` lists the last 30 days of runs.
   - `latest.json` is the newest run.
   - `runs/<day>/<time>.json` and `.md` hold each run.

   The dashboard reads those files.

## Checking on demand

Each dashboard has a **Check whole site now** button that starts a full check of every country, the same as a scheduled one. Starting a GitHub Actions run needs permission, so the first time you press it the dashboard offers two ways:

- **Open on GitHub**, sign in and press *Run workflow*.
- **Save a token** for one-click checks: a [fine-grained token](https://github.com/settings/personal-access-tokens/new) with access to only this repository and the permission *Actions: Read and write*. It is kept in that browser only (`localStorage`), works for all three watchers, and can be removed with *Forget saved token*.

While a check runs, scheduled or on demand, every visitor sees it on the dashboard with a link to follow it on GitHub, and the new findings load by themselves when it finishes. Only one check per site runs at a time.

Pages opened per country per run:

| | Most per run | Never-opened pages per run | On the first run |
|---|---|---|---|
| Samsung | 250 | 40 | 150 |
| Google Store | 120 | 10 | 40 |
| Apple | 60 | 0 | 0 (its sitemaps list every picture) |

Google Store pages are about 5 MB each, so it opens fewer of them.

A new page that doesn't fit under the limit isn't skipped: it waits for the next run, where it is opened ahead of everything except that run's own new pages, and its pictures are reported as new. A new page that fails to load is tried on 3 runs before it is given up on. When a run would open more than 12,000 pages in all, the never-opened backlog is dropped first.

The first run only records what's already there (the baseline) and reports nothing. Findings start with the second run, 6 hours later. A country that appears later (a new country site) is recorded quietly the first time too, so it doesn't fill the report with thousands of "new" pages.

The list of everything seen so far (a SQLite file) is kept in the GitHub Actions cache between runs. If the cache is ever lost (GitHub drops cache entries unused for 7 days), the next run quietly builds a new baseline.

## Alerts on Discord or Slack

Add a repository secret (Settings → Secrets and variables → Actions) with a Discord or Slack incoming webhook URL:
- `SAMSUNG_WATCH_WEBHOOK` for Samsung.
- `GOOGLE_STORE_WATCH_WEBHOOK` for the Google Store.
- `APPLE_COM_WATCH_WEBHOOK` for Apple.

After every run that finds new pages or images, the workflow posts a short summary with the first links and a link to the dashboard.

## Run it by hand

From the Actions tab, pick **Samsung Watch**, **Google Store Watch** or **Apple.com Watch**, then **Run workflow**. You can limit a run to some countries (e.g. `us,gb,de`).

Or on any computer with Python 3.9 or later:

```sh
python3 site-watch/watcher.py --site samsung                     # one run, every country
python3 site-watch/watcher.py --site google-store --countries us,gb
python3 site-watch/watcher.py --site google-store --every 6      # keep running, every 6 hours
python3 site-watch/watcher.py --help                             # all options
```

State goes to `state/<site>.db` and reports to `findings/<site>/` (both git-ignored). To see local findings in a dashboard, serve the repo root (`python3 -m http.server`) and open, for example, `/tools/google-store-watch/?data=/findings/google-store`.

## Adding a site

1. Add an entry to `SITES` in `watcher.py`, with:
   - how to read a page's section from its URL;
   - how to find the images in a page;
   - which sections to open last;
   - how many pages to open.
2. Copy `google-store-watch.yml` and give the copy its own site, branch, state folder, cache prefix and time.
3. Copy `tools/google-store-watch/` and change the `data-` attributes on its `<body>` and the section list.

## Being polite

It respects each site's `robots.txt`, makes 8 requests at a time at most, and retries slowly on errors.
- Samsung runs download about 1.5 GB of sitemaps and a few thousand pages, and take about 15 to 25 minutes.
- Google Store runs take about 5 minutes the first time and 1 to 2 minutes after that.
- Apple runs read about 300 sitemaps and open very few pages.
