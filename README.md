# Google Maps scraper engine

The engine of [google-maps-scraper-kit](https://github.com/Mahanaicoach/google-maps-scraper-kit) (MIT, see LICENSE),
copied from it: `engine/` (tests left out) and its `Dockerfile`, with one change: a place opened from its link ("From a Maps link") also gets its category, address, phone, website, rating and the owner's description from its panel (`details.PANEL_FIELDS`, `DESCRIPTION`, and the reviews pass in `jobs.py` takes rows without a `place_id`). Gitupcms's "Find businesses on Google Maps" talks to its API
(`SCRAPER_URL`, `SCRAPER_API_KEY` in the CMS environment).

```bash
docker build -t gitupcms-scraper scraper
docker run -d --name gitupcms-scraper --restart unless-stopped --init -e SCRAPER_API_KEY=... \
  -p 127.0.0.1:8080:8080 -v gitupcms-scraper:/kit/.engine/data gitupcms-scraper
```

The port stays on 127.0.0.1: the engine trusts only localhost callers.
