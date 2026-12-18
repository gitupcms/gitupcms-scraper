"""Google Maps search in a tab: open the search, pass the consent page, scroll the result feed,
and collect the places from the result batches the page itself downloads. Standard library only.
"""
import json, queue, re, time, urllib.parse

import details
from cdp import CDPError

# Google's consent interstitial (EU and some other regions) is skipped when these cookies exist.
CONSENT_COOKIES = {"CONSENT": "YES+cb.20210720-07-p0.en+FX+410",
                   "SOCS": "CAISHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg"}
# The feed's last line once the list ends. The element's class has been HlvSq for years; the
# texts back it up in case Google renames the class (en, fr and es checked live on 2026-10-31).
END_CLASS = "HlvSq"
END_MARKERS = ("You've reached the end of the list", "reached the end",
               "Vous êtes arrivé à la fin de la liste", "Has llegado al final de la lista",
               "Du hast das Ende der Liste erreicht", "Hai raggiunto la fine dell'elenco",
               "Você chegou ao fim da lista", "Chegou ao fim da lista", "Je hebt het einde van de lijst bereikt",
               "Listenin sonuna ulaştınız", "Dotarłeś do końca listy", "Du har nått slutet av listan")
BATCH_URL = re.compile(r"^https://www\.google\.[a-z.]+/search\?.*tbm=map")
# After a scroll: seconds to wait for the page to request the next batch (Google asks at once or
# never), and seconds to wait for that batch once requested (seen live up to 40 s on a busy tile).
SETTLE, SLOW_BATCH = 6, 45
_CID = re.compile(r"!1s(0x[0-9a-f]+:0x[0-9a-f]+)")
_LAT_LON = re.compile(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)")
_KGMID = re.compile(r"!16s(%2Fg%2F[\w-]+)")
_PLACE_ID = re.compile(r"!19s(ChIJ[\w-]+)")

# JavaScript run in the page. The feed is the scrollable results column.
JS_FEED = "!!document.querySelector('div[role=\"feed\"]')"
JS_LINKS = """(() => {
  const out = [];
  for (const a of document.querySelectorAll('div[role="feed"] a[href*="/maps/place/"]'))
    out.push({href: a.href, label: a.getAttribute('aria-label') || ''});
  return out;
})()"""
JS_SCROLL = """(() => {
  const f = document.querySelector('div[role="feed"]');
  if (!f) return null;
  f.scrollTo(0, f.scrollHeight);
  return f.scrollHeight;
})()"""
JS_END = f"""(() => {{
  const f = document.querySelector('div[role="feed"]');
  return f ? {{cls: !!f.querySelector('.{END_CLASS}'), text: f.innerText}} : null;
}})()"""
# Google's consent page in any language: its "Reject all" form posts set_eom=true to
# consent.google.com/save (the "Accept all" form posts false). The button texts are the fallback.
# Not seen live from the kit's test machines (Google skips it outside the EEA, and the cookies
# above usually skip it inside), so both ways stay.
CONSENT_WORDS = ("reject all", "accept all", "alle ablehnen", "alle akzeptieren", "tout refuser", "tout accepter",
                 "rechazar todo", "aceptar todo", "rifiuta tutto", "accetta tutto", "rejeitar tudo", "aceitar tudo",
                 "alles afwijzen", "alles accepteren", "tümünü reddet", "tümünü kabul et", "odrzuć wszystko",
                 "zaakceptuj wszystko", "avvisa alla", "godkänn alla", "afvis alle", "accepter alle")
JS_CONSENT = """(() => {
  const forms = [...document.querySelectorAll('form[action*="consent"]')];
  const reject = forms.find(f => f.querySelector('input[name="set_eom"][value="true"]'));
  let b = reject && reject.querySelector('button, input[type="submit"]');
  const words = %s;
  if (!b) b = [...document.querySelectorAll('button')].find(x => words.some(w => x.innerText.toLowerCase().includes(w)));
  if (b) { b.click(); return true; } return false;
})()""" % json.dumps(CONSENT_WORDS, ensure_ascii=False)


def search_url(query, lat=None, lon=None, zoom=15, lang="en", country=""):
    """The Maps search URL: hl is the interface language (category names, opening-hours text), gl
    the country Google ranks and formats results for (without it, the country of this IP)."""
    q = urllib.parse.quote(query, safe="")
    at = f"/@{lat},{lon},{zoom}z" if lat is not None and lon is not None else ""
    return f"https://www.google.com/maps/search/{q}{at}?hl={lang}" + (f"&gl={country}" if country else "")


def ended(feed):
    """True when the feed shows its end-of-list line (JS_END's answer)."""
    if not isinstance(feed, dict):
        return False
    return bool(feed.get("cls")) or any(m in (feed.get("text") or "") for m in END_MARKERS)


def parse_link(href, label=""):
    """{link, title, data_id, latitude, longitude, place_id} from a /maps/place/ URL (the fallback
    when no result batch could be read)."""
    path = urllib.parse.urlparse(href).path
    name = ""
    if "/maps/place/" in path:
        name = urllib.parse.unquote_plus(path.split("/maps/place/", 1)[1].split("/", 1)[0])
    m = _CID.search(href)
    ll = _LAT_LON.search(href)
    pid = _PLACE_ID.search(href)
    kg = _KGMID.search(href)
    return {"link": href, "title": label or name, "data_id": m.group(1) if m else "",
            "kgmid": urllib.parse.unquote(kg.group(1)) if kg else "",
            "latitude": ll.group(1) if ll else "", "longitude": ll.group(2) if ll else "",
            "place_id": pid.group(1) if pid else ""}


class Batches:
    """Collects the result batches the page downloads: subscribe before navigating, then drain()."""

    def __init__(self, page):
        self.page = page
        # One queue for the three events a result batch goes through, so drain() sees them in order.
        self.q = page.cdp.subscribe("Network.requestWillBeSent", page.sid)
        for method in ("Network.responseReceived", "Network.loadingFailed"):
            page.cdp.subscribe(method, page.sid, q=self.q)
        self.pending = {}   # requestId -> tries, for batches seen but not yet readable
        self.inflight = set()  # batch requests the page has sent and Google has not answered yet
        self.asked = 0      # batch requests the page sent in all
        self.count = 0
        self.limited = 0    # batch requests Google answered with 429 Too Many Requests

    def drain(self):
        """New places from batches that finished since the last call."""
        while True:
            try:
                p = self.q.get_nowait()
            except queue.Empty:
                break
            if not isinstance(p, dict):  # the connection died (cdp puts a marker on every queue)
                raise CDPError(f"connection lost: {self.page.cdp.closed}")
            rid = p.get("requestId")
            if "request" in p:  # requestWillBeSent: the page asks Google for the next batch
                if BATCH_URL.match(p["request"].get("url", "")):
                    self.inflight.add(rid)
                    self.asked += 1
                continue
            if "errorText" in p:  # loadingFailed: no answer is coming for this one
                self.inflight.discard(rid)
                continue
            r = p.get("response", {})
            if not BATCH_URL.match(r.get("url", "")):
                continue
            self.inflight.discard(rid)
            if r.get("status") == 429:
                self.limited += 1
            elif "json" in (r.get("mimeType") or ""):
                self.pending[rid] = 0
        rows = []
        for rid in list(self.pending):
            try:
                body = self.page.send("Network.getResponseBody", {"requestId": rid})["body"]
            except CDPError:
                if self.page.cdp.closed:
                    raise
                self.pending[rid] += 1  # not finished yet; try again next time, for about 10 s
                if self.pending[rid] > 25:  # failed or evicted: it never will be
                    del self.pending[rid]
                continue
            del self.pending[rid]
            self.count += 1
            rows += details.parse_batch(body)
        return rows

    def close(self):
        for method in ("Network.requestWillBeSent", "Network.responseReceived", "Network.loadingFailed"):
            self.page.cdp.unsubscribe(method, self.q, self.page.sid)


def collect(page, url, depth=1, max_seconds=180, log=print, stop=lambda: False, on_batch=None):
    """Open `url`, scroll the result feed, and return (places, stop reason, stats).
    `depth` is the number of result batches to read (about 20 places each, like the old engine's
    depth); the list may end sooner. Places are de-duplicated on data_id. `stop()` returning True
    ends the scroll early (a deleted job). on_batch(new places, batches read) is called as the
    batches arrive, so a caller can save them before the keyword ends. Reason "blocked" means
    Google answered with its unusual-traffic page, or 429 to the result batches."""
    for k, v in CONSENT_COOKIES.items():
        page.set_cookie(k, v, ".google.com")
    batches = Batches(page)
    seen, started, reason, stale = {}, time.time(), "depth", 0
    try:
        page.navigate(url)
        if "/sorry/" in page.url():
            return [], "blocked", {"batches": 0, "dom_links": 0}
        if "consent.google" in page.url():
            page.eval(JS_CONSENT)
            page.wait_for("!location.href.includes('consent.google')", timeout=15)
        if not page.wait_for(JS_FEED, timeout=15):
            if "/maps/place/" in page.url():  # the query resolved to a single place
                return [parse_link(page.url())], "single", {"batches": 0, "dom_links": 1}
            return [], "no-feed", {"batches": 0, "dom_links": 0}

        def take():
            new = []
            for row in batches.drain():
                key = row.get("data_id") or row.get("place_id") or row["title"]
                if key not in seen:
                    seen[key] = row
                    new.append(row)
            if new and on_batch:
                on_batch(new, batches.count)
            return len(new)

        try:  # a Chrome error mid-scroll keeps the places already read
            end = time.time() + 10  # the first batch arrives with the page
            while time.time() < end and batches.count == 0 and not batches.limited:
                take()
                time.sleep(0.4)
            log(f"  batch {batches.count}: {len(seen)} places")
            while batches.count < depth and time.time() - started < max_seconds and not stop():
                if ended(page.eval(JS_END)):
                    reason = "end-of-list"
                    break
                if batches.limited or "/sorry/" in (page.url() or ""):
                    reason = "blocked"
                    break
                before, asked = batches.count, batches.asked
                height = page.eval(JS_SCROLL)
                # The page asks Google for the next batch within a moment of reaching the bottom, or
                # never (the list is complete, even when Google draws no end line). So: SETTLE seconds
                # of a still feed for the request to appear, then up to SLOW_BATCH for its answer once
                # it is in flight. While the feed is still drawing the last batch (its height grows),
                # the bottom has not been reached yet, so the settle clock starts over.
                scrolled = time.time()
                end = scrolled + SETTLE
                while time.time() < end and batches.count == before and not stop():
                    time.sleep(0.4)
                    take()
                    if batches.inflight:
                        end = scrolled + SLOW_BATCH
                    elif batches.count == before:
                        if batches.asked > asked and not batches.pending:  # answered (or failed), nothing new
                            break
                        h = page.eval(JS_SCROLL)  # the feed renders in small steps; keep nudging
                        if h != height:
                            height, scrolled = h, time.time()
                            end = scrolled + SETTLE
                if batches.count == before:
                    if batches.limited:  # Google refused the next batch: slow down, do not keep asking
                        reason = "blocked"
                        break
                    stale += 1
                    if batches.asked == asked:  # two scrolls that asked Google for nothing: it is complete
                        if stale >= 2:
                            reason = "end-of-list"
                            break
                    elif stale >= 2:  # Google answered twice with nothing new, or is slower than SLOW_BATCH
                        reason = "no-growth"
                        break
                else:
                    stale = 0
                    log(f"  batch {batches.count}: {len(seen)} places")
            else:
                if stop():
                    reason = "stopped"
                elif time.time() - started >= max_seconds:
                    reason = "timeout"
                elif batches.count == 0 and batches.limited:
                    reason = "blocked"
            take()
            links = page.eval(JS_LINKS) or []
        except CDPError as e:
            if not seen:
                raise
            return list(seen.values()), f"error: {e}", {"batches": batches.count, "dom_links": 0}
        if not seen and reason != "blocked":  # the batch format changed under us: fall back to the page
            for a in links:
                p = parse_link(a["href"], a["label"])
                seen.setdefault(p["data_id"] or p["link"], p)
            reason = reason + "+dom-fallback"
        return list(seen.values()), reason, {"batches": batches.count, "dom_links": len(links)}
    finally:
        batches.close()


PLACE_URL = re.compile(r"^https://www\.google\.[a-z.]+/maps/preview/place\?")


def place_panel(page, url, timeout=10):
    """Open one place's panel and return the body of the `/maps/preview/place` response it downloads
    (details.parse_place reads it); "blocked" for Google's unusual-traffic page, "" when none came."""
    q = page.cdp.subscribe("Network.responseReceived", page.sid)
    try:
        page.navigate(url)
        if "/sorry/" in (page.url() or ""):
            return "blocked"
        end, rid = time.time() + timeout, None
        while time.time() < end:
            while rid is None:
                try:
                    p = q.get_nowait()
                except queue.Empty:
                    break
                if not isinstance(p, dict):
                    raise CDPError(f"connection lost: {page.cdp.closed}")
                r = p.get("response", {})
                if PLACE_URL.match(r.get("url", "")) and "json" in (r.get("mimeType") or ""):
                    rid = p["requestId"]
            if rid:
                try:
                    return page.send("Network.getResponseBody", {"requestId": rid})["body"]
                except CDPError:  # still downloading
                    if page.cdp.closed:
                        raise
            time.sleep(0.3)
        return ""
    finally:
        page.cdp.unsubscribe("Network.responseReceived", q, page.sid)


# The owner's "Services" list of a business: Google shows it only on its mobile search page (not in
# the Maps panel data, not on the desktop page), under a "Services" tab, ending in "All services".
MOBILE_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/126.0.0.0 Mobile Safari/537.36")
SERVICES_TAB = ("Services", "Hizmetler")
SERVICES_END = ("All services", "Tüm hizmetler")
_COUNT_LINE = re.compile(r"^[\d.,]+[KMB]?\+?$")  # "233+": the photo count above the list
JS_SERVICES_TAB = """(() => {
  const words = %s;
  const e = [...document.querySelectorAll('a,button,[role=tab],[role=link],div,span')]
    .find(x => x.children.length == 0 && x.innerText && words.includes(x.innerText.trim()));
  if (!e) return false;
  (e.closest('a,button,[role=tab],[role=link]') || e).click();
  return true;
})()""" % json.dumps(SERVICES_TAB, ensure_ascii=False)


def parse_services(text, limit=30):
    """The service names in the text of Google's mobile search page: the lines right above
    "All services", up to the category line ("Mechanical engineer in Istanbul‧Open") or the photo
    count ("233+") above them. [] when there is no such block."""
    lines = [x.strip() for x in (text or "").splitlines()]
    for i, line in enumerate(lines):
        if line not in SERVICES_END:
            continue
        out = []
        for x in reversed(lines[max(0, i - limit - 1):i]):
            if not x or "‧" in x or _COUNT_LINE.match(x):
                return list(dict.fromkeys(reversed(out)))
            out.append(x)
    return []  # shortcut: a block without a boundary line within `limit` lines is not trusted

JS_CARD = """(name => {
  const n = name.trim().toLowerCase();
  const e = [...document.querySelectorAll('div,span,a')]
    .find(x => x.children.length == 0 && x.innerText && x.innerText.trim().toLowerCase().startsWith(n));
  if (!e) return false;
  e.click();
  return true;
})(%s)"""
# The row "Hizmetler: A, B and C" of the side panel opens a dialog with the whole list. `%d` picks
# which of the row's ancestors (0 = the text itself) receives the click.
JS_ROW = """(up => {
  const words = %s;
  const rows = [...document.querySelectorAll('div,span,a,b')].filter(x => x.innerText && x.innerText.length < 600
    && words.some(w => x.innerText.trim().startsWith(w + ':')));
  let e = rows[rows.length - 1];
  if (!e) return false;
  for (let i = 0; i < up && e.parentElement; i++) e = e.parentElement;
  e.click();
  return true;
})(%%d)""" % json.dumps(SERVICES_TAB, ensure_ascii=False)
JS_DIALOG = "(() => [...document.querySelectorAll('[role=dialog]')].map(x => x.innerText).join('\\n=====\\n'))()"
_NOT_SERVICE = re.compile(r"(https?://|www\.|\.com\b|\+?\d[\d ()-]{6,})", re.I)


def parse_dialog_services(text, name="", limit=30):
    """The service names in the "Hizmetler"/"Services" dialog of the side panel: the lines under
    its title, without the website, phone and address lines Google appends to the list."""
    for block in (text or "").split("====="):
        lines = [x.strip() for x in block.strip().splitlines() if x.strip()]
        if lines and lines[0] in SERVICES_TAB:
            out = []
            for x in lines[1:]:
                if _NOT_SERVICE.search(x):
                    break
                if x.lower() not in name.lower():  # the tail of the business's own title is not a service
                    out.append(x)
            return list(dict.fromkeys(out))[:limit]
    return []


def local_services(page, name, lang="en", country="", wait=3):
    """The owner's Services list read from Google's local results (desktop): search the business
    by name, open its card, open the "Services" row of the side panel. [] when anything is missing."""
    page.navigate("https://www.google.com/search?" + urllib.parse.urlencode(
        {"q": name, "udm": "local", "hl": lang, **({"gl": country} if country else {})}))
    if "/sorry/" in (page.url() or "") or not page.wait_for(JS_CARD % json.dumps(name, ensure_ascii=False), timeout=10):
        return []
    time.sleep(wait)
    if not page.wait_for(JS_ROW % 0, timeout=8):
        return []
    for up in range(5):  # the clickable part is some ancestor of the row's text
        if up:
            page.eval(JS_ROW % up)
        for _ in range(8):
            time.sleep(0.5)
            got = parse_dialog_services(page.eval(JS_DIALOG) or "", name)
            if got:
                return got
    return []


def place_services(page, name, kgmid, lang="en", country="", wait=4):
    """The owner's Services list of one business (its name and knowledge-graph id), read from
    Google's mobile search page in `page`; [] when it has none or anything fails. The tab's
    mobile emulation is undone afterwards."""
    try:
        for _ in range(2):  # the local results page is the likelier source; Google serves it unevenly
            page.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False})
            for k, v in CONSENT_COOKIES.items():
                page.set_cookie(k, v, ".google.com")
            got = local_services(page, name, lang, country)
            if got:
                return got
        page.send("Emulation.setDeviceMetricsOverride", {"width": 412, "height": 900, "deviceScaleFactor": 2, "mobile": True})
        page.send("Emulation.setUserAgentOverride", {"userAgent": MOBILE_UA})
        for k, v in CONSENT_COOKIES.items():
            page.set_cookie(k, v, ".google.com")
        page.navigate("https://www.google.com/search?" + urllib.parse.urlencode(
            {"q": name, "kgmid": kgmid, "hl": lang, **({"gl": country} if country else {})}))
        if "/sorry/" in (page.url() or ""):
            return []
        text = page.eval("document.body.innerText") or ""
        if not parse_services(text) and page.eval(JS_SERVICES_TAB):
            time.sleep(wait)
            text = page.eval("document.body.innerText") or ""
        return parse_services(text)
    except (CDPError, OSError):
        return []
    finally:
        try:
            page.send("Emulation.clearDeviceMetricsOverride")
            page.send("Emulation.setUserAgentOverride", {"userAgent": page.cdp.user_agent or ""})
        except (CDPError, OSError):
            pass
