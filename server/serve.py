#!/usr/bin/env python3
"""Server-rendered well pages for Leaseway: states, counties, operators, operators in a county, leases and wells (by API
number), each answering "where is this well and how do I get there", with Leaseway as the offline way in.

    python3 -I server/serve.py --data /data/current.sqlite --static /app/static --guides /app/guides --port 8080

Reads the SQLite file build_data.py publishes daily from the app's own well packs (current.sqlite, a symlink: each
request checks where it points). Python 3 standard library only. Lives at https://wells.5-78-157-32.sslip.io behind the
Hetzner box's edge Caddy (repo coderalert0/hetzner-edge), which adds HTTPS and gzip.

Pages (indexed when they have enough to say; the rest are served with noindex or not at all):
  /                                   states, API number lookup
  /<st>/                              a state: counties, biggest operators
  /<st>/<county>-county/              a county: wells by status, operators, leases, newest permits      (10+ wells)
  /<st>/operator/<operator>/          an operator in a state: counties, leases                         (10+ wells)
  /<st>/operator/<operator>/<county>-county/   that operator's wells in one county, paged             (10+ wells)
  /<st>/lease/<county>-county/<lease>/         wells sharing a lease name in a county (2+ wells; indexed if one is live)
  /<st>/well/<api>/                   one well: location, directions, legal description, pad, nearby  (indexed if live)
  /search?q=                          API number, operator or lease lookup (noindex)
  /sitemap.xml, /sitemaps/*.xml, robots.txt, llms.txt, /healthz
"""
import argparse
import html
import json
import math
import os
import re
import sqlite3
import sys
import threading
import traceback
import urllib.parse
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "https://wells.5-78-157-32.sslip.io"
SITE = "https://coderalert0.github.io/leaseway-site/"
APP_ID = "6838147808"
APP = f"https://apps.apple.com/us/app/id{APP_ID}"
NAME = "Leaseway"
GOOGLE_FILE = "googlebcd67451a2e45ce3.html"
INDEXNOW_KEY = "46e5f2425cc92a9e37d221a6b26acfaa"
DISCLAIMER = ("Well locations are public records as filed by operators with each state's oil and gas agency and can be wrong "
              "or out of date: follow lease signs, the operator's directions and site safety rules. Leaseway is not affiliated "
              "with any state agency or operator.")
LIVE = ("active", "permitted", "drilling", "shutIn")
STATUS = {"active": "Active", "permitted": "Permitted, not drilled", "drilling": "Drilling", "shutIn": "Shut in",
          "plugged": "Plugged", "dry": "Dry hole", "cancelled": "Permit cancelled", "unknown": "Status not given"}
STATUS_PHRASE = {"active": "an active", "permitted": "a permitted (not yet drilled)", "drilling": "a drilling",
                 "shutIn": "a shut-in", "plugged": "a plugged", "dry": "a dry-hole", "cancelled": "a cancelled-permit",
                 "unknown": "a"}
TYPE = {"oil": "oil", "gas": "gas", "oilGas": "oil and gas", "injection": "injection", "disposal": "saltwater disposal",
        "water": "water supply", "storage": "gas storage", "service": "service", "unknown": ""}
MIN_PAGE = 10
LIST_PAGE = 250
SITEMAP_SIZE = 40_000
PAD_M = 60

e = html.escape


# ---------- Data ----------

class Data:
    """Read-only connections to the current build, pooled across request threads and reopened when current.sqlite
    points at a new build."""

    POOL = 8

    def __init__(self, path):
        self.path = Path(path)
        self.local = threading.local()
        self.lock = threading.Lock()
        self.pool = []

    def db(self):
        conn = getattr(self.local, "conn", None)
        if conn is not None:
            return conn
        target = os.path.realpath(self.path)
        with self.lock:
            while self.pool:
                t, c, meta = self.pool.pop()
                if t == target:
                    self.local.conn, self.local.target, self.local.meta = c, t, meta
                    return c
                c.close()
        conn = sqlite3.connect(f"file:{target}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self.local.conn, self.local.target = conn, target
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        meta["states"] = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM states")}
        self.local.meta = meta
        return conn

    def meta(self):
        self.db()
        return self.local.meta

    def release(self):
        conn = getattr(self.local, "conn", None)
        if conn is None:
            return
        item = (self.local.target, conn, self.local.meta)
        self.local.conn = None
        with self.lock:
            if len(self.pool) < self.POOL and item[0] == os.path.realpath(self.path):
                self.pool.append(item)
                return
        conn.close()


# ---------- Formatting ----------

def api_fmt(api):
    a = api or ""
    if len(a) < 10:
        return a
    out = f"{a[:2]}-{a[2:5]}-{a[5:10]}"
    if len(a) >= 12:
        out += f"-{a[10:12]}"
    if len(a) >= 14:
        out += f"-{a[12:14]}"
    return out


def long_day(s):
    try:
        return date.fromisoformat((s or "")[:10]).strftime("%B %-d, %Y")
    except ValueError:
        return ""


def short_day(s):
    try:
        return date.fromisoformat((s or "")[:10]).strftime("%b %-d, %Y")
    except ValueError:
        return ""


def plural(n, word, words=None):
    return f"{n:,} {word if n == 1 else (words or word + 's')}"


def clip(text, n):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


SHORT_WORDS = {"OIL", "GAS", "AND", "THE", "OF", "FOR", "NEW", "OLD", "BIG", "RED", "ST", "MT", "FT", "BAR", "ELK",
               "FOX", "OAK", "SUN", "TOP", "WAY", "LEE", "RAY", "DAY", "KEY", "INC", "LTD", "CO"}


def nice(text):
    """Display case for names the states file in capitals: words of 4+ letters are capitalized ('BRISCOE RANCH' ->
    'Briscoe Ranch'); short words stay as filed, since they are mostly initials and abbreviations (XTO, EOG, LLC, USA),
    except a few common short words. Mixed-case text is left alone."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text.isupper():
        return text
    out = []
    for w in text.split(" "):
        letters = re.sub(r"[^A-Z]", "", w)
        if any(ch.isdigit() for ch in w) or (len(letters) <= 3 and letters not in SHORT_WORDS):
            out.append(w)
        else:
            out.append("-".join(re.sub(r"[a-z]", lambda m: m.group().upper(), part.lower(), count=1) for part in w.split("-")))
    return " ".join(out)


def well_name(w):
    name = nice(w["name"])
    num = (w["number"] or "").strip()
    return f"{name} {num}".strip() if num and not name.endswith(num) else (name or f"API {api_fmt(w['api'])}")


def distance_m(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = 0.5 - math.cos((lat2 - lat1) * p) / 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * (1 - math.cos((lon2 - lon1) * p)) / 2
    return 12_742_000 * math.asin(math.sqrt(max(0.0, a)))


def bearing(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    y = math.sin((lon2 - lon1) * p) * math.cos(lat2 * p)
    x = math.cos(lat1 * p) * math.sin(lat2 * p) - math.sin(lat1 * p) * math.cos(lat2 * p) * math.cos((lon2 - lon1) * p)
    deg = (math.atan2(y, x) / p + 360) % 360
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg + 22.5) // 45) % 8]


def dms(v, pos, neg):
    h = pos if v >= 0 else neg
    tenths = round(abs(v) * 36000)   # tenths of a second, rounded once so 59.96" never prints as 60.0"
    d, rest = divmod(tenths, 36000)
    m, t = divmod(rest, 600)
    return f"{d}°{m:02d}′{t // 10:02d}.{t % 10}″{h}"


def jsonld(data):
    return f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False).replace("</", "<\\/")}</script>'


def crumbs_ld(items):
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": n, "item": HOST + u} for i, (n, u) in enumerate(items)]}


def crumbs_html(items):
    parts = [f'<a href="{e(u)}">{e(n)}</a>' for n, u in items[:-1]] + [f"<span>{e(items[-1][0])}</span>"]
    return '<nav class="crumbs" aria-label="Breadcrumb">' + ' <span aria-hidden="true">/</span> '.join(parts) + "</nav>"


def table(head, rows, cls=""):
    if not rows:
        return ""
    th = "".join(f'<th scope="col">{h}</th>' for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="table-wrap"><table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def stats(items):
    return '<dl class="stats">' + "".join(f"<div><dt>{e(k)}</dt><dd>{v}</dd></div>" for k, v in items) + "</dl>"


def status_counts(r):
    return [(STATUS[s], f"{int(r[s]):,}") for s in ("active", "permitted", "drilling", "shutIn", "plugged") if r[s]]


def live(r):
    return int(sum(r[s] for s in LIVE))


# ---------- Pages ----------

class Site:
    def __init__(self, data, static, guides_dir):
        self.data = data
        self.static = Path(static)
        self.guides = []
        for p in sorted(Path(guides_dir).glob("*.md")) if guides_dir else []:
            head = p.read_text().split("---\n", 2)[1]
            meta = dict(line.split(": ", 1) for line in head.strip().splitlines() if ": " in line)
            self.guides.append((p.stem, meta.get("nav", p.stem), meta.get("h1", p.stem)))

    # URLs
    @staticmethod
    def u_state(st):
        return f"/{st.lower()}/"

    @staticmethod
    def u_county(st, cs):
        return f"/{st.lower()}/{cs}/"

    @staticmethod
    def u_op(st, os_, cs=""):
        return f"/{st.lower()}/operator/{os_}/" + (f"{cs}/" if cs else "")

    @staticmethod
    def u_lease(st, cs, ls):
        return f"/{st.lower()}/lease/{cs}/{ls}/"

    @staticmethod
    def u_well(st, api):
        return f"/{st.lower()}/well/{api}/"

    def state(self, code):
        return self.data.meta()["states"].get(code.upper())

    def source_html(self, st):
        sources = json.loads(st["sources"] or "[]")
        names = " and ".join(f'<a href="{e(s["url"])}" rel="noopener">{e(s["name"])}</a>' for s in sources)
        return (f'<section class="sources"><h2>Data source</h2><p>{e(st["name"])} wells come from {names}, as of '
                f'{e(long_day(st["data_as_of"]))}. Leaseway rebuilds them nightly; this page reads the same data the app '
                f'downloads. <a href="{SITE}oil-gas-well-data-by-state.html">Where each state\'s well data comes from</a>.</p>'
                f'<p class="muted">{e(DISCLAIMER)}</p></section>')

    def app_cta(self, heading, text):
        return f"""<aside class="app-cta">
  <div><h2>{e(heading)}</h2><p>{e(text)}</p></div>
  <a class="badge" href="{APP}"><img src="/img/app-store-badge.svg" alt="Download on the App Store" width="150" height="50"></a>
</aside>"""

    def offline_cta(self, st_name):
        return self.app_cta("Find it with no signal",
                            f"Download {st_name} once and Leaseway keeps every well there on your iPhone or iPad, so search, the map "
                            "and the well's details work with no signal. It lists every well on the pad, opens directions in Apple Maps, "
                            "Google Maps or Waze, and points the last mile with a compass guide. No account. Free: the map, "
                            "search, details and 3 trips a week.")

    def page(self, path, title, description, body, *, schema=(), robots="index,follow,max-snippet:-1,max-image-preview:large"):
        url = HOST + path
        ld = "\n".join(jsonld(x) for x in schema)
        guides = "".join(f'<a href="{SITE}{s}.html">{e(nav)}</a>' for s, nav, _ in self.guides)
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(description)}">
<meta name="robots" content="{robots}">
<link rel="canonical" href="{e(url)}">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#f5f7fb" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0b1020" media="(prefers-color-scheme: dark)">
<meta name="apple-itunes-app" content="app-id={APP_ID}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{NAME}">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(description)}">
<meta property="og:url" content="{e(url)}">
<meta property="og:image" content="{HOST}/img/og.png">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="apple-touch-icon" href="/icon.png">
<link rel="stylesheet" href="/style.css">
<link rel="stylesheet" href="/pages.css">
{ld}
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="topbar">
  <div class="topbar-in">
    <a class="brand" href="/"><img src="/icon.png" alt="" width="34" height="34"><span>{NAME} wells</span></a>
    <nav class="nav" aria-label="Site">
      <a class="hide-sm" href="/">States</a>
      <a class="hide-sm" href="{SITE}#guides">Guides</a>
      <a href="{SITE}support.html">Support</a>
      <a class="nav-cta" href="{APP}">Get the app</a>
    </nav>
  </div>
</header>
<main id="main">
{body}
</main>
<footer>
  <div class="in">
    <div class="foot-about">
      <a class="brand" href="{SITE}"><img src="/icon.png" alt="" width="28" height="28"><span>{NAME}</span></a>
      <p>The oil well map for iPhone and iPad.</p>
      <p>© 2026 {NAME}. {e(DISCLAIMER)}</p>
    </div>
    <nav aria-label="Guides"><p class="foot-title">Guides</p>{guides}</nav>
    <nav aria-label="App"><p class="foot-title">App</p><a href="{APP}">App Store</a><a href="{SITE}">About Leaseway</a><a href="{SITE}support.html">Support</a><a href="{SITE}privacy.html">Privacy Policy</a><a href="{SITE}terms.html">Terms of Use</a></nav>
  </div>
</footer>
</body>
</html>
"""

    def search_form(self, q=""):
        return f"""<form class="lookup" action="/search" method="get" role="search">
<label for="q">API number, operator or lease</label>
<div><input id="q" name="q" type="search" value="{e(q)}" placeholder="e.g. 42-389-31234 or Devon Energy" maxlength="80" required><button type="submit">Find</button></div>
</form>"""

    def well_rows(self, rows, *, county=False, operator=False):
        out = []
        for w in rows:
            name = e(well_name(w))
            link = f'<a href="{self.u_well(w["state"], w["api"])}">{name}</a>' if w["api"] else name
            row = [link, e(api_fmt(w["api"])) or '<span class="muted">none</span>', e(STATUS.get(w["status"], w["status"])),
                   e(TYPE.get(w["type"], "")).capitalize() if w["type"] else ""]
            if operator:
                row.append(e(nice(w["operator"])))
            if county:
                row.append(e(w["county"]))
            row.append(f'{w["lat"]:.5f}, {w["lon"]:.5f}')
            out.append(row)
        head = ["Well", "API", "Status", "Type"] + (["Operator"] if operator else []) + (["County"] if county else []) + ["Location"]
        return head, out

    def pager(self, base, page, pages):
        if pages <= 1:
            return ""
        links = []
        for p in range(1, pages + 1):
            if pages > 15 and p not in (1, pages) and abs(p - page) > 3:
                if links[-1] != "…":
                    links.append("…")
                continue
            href = base if p == 1 else f"{base}?page={p}"
            links.append(f'<span aria-current="page">{p}</span>' if p == page else f'<a href="{href}">{p}</a>')
        return '<nav class="pager" aria-label="Pages">' + "".join(x if x != "…" else "<em>…</em>" for x in links) + "</nav>"

    # /
    def home(self):
        m = self.data.meta()
        states = sorted(m["states"].values(), key=lambda s: s["name"])
        total = sum(s["wells"] for s in states)
        rows = [(f'<a href="{self.u_state(s["code"])}">{e(s["name"])}</a>', f'{s["wells"]:,}', f'{s["active"]:,}',
                 f'{s["permitted"]:,}', f'{s["counties"]:,}', e(short_day(s["data_as_of"]))) for s in states]
        body = f"""<div class="guide data-page">
<article>
<h1>Oil and gas well locations by state, county and operator</h1>
<p class="lead-sm">{total:,} wells in {len(states)} states, from each state's oil and gas regulator. Every well page gives the location, directions, the legal description and the other wells on its pad.</p>
{self.search_form()}
<h2>States</h2>
{table(["State", "Wells", "Active", "Permitted", "Counties", "Data as of"], rows, "num-cols")}
{self.app_cta("Take every well with you, offline", "Leaseway keeps the wells of each state you download on your iPhone or iPad: search by lease, API number or operator, see every well on the pad, and get there with no signal. No account.")}
<section class="related"><h2>Guides</h2><ul><li><a href="{SITE}find-a-well-site-and-drive-to-it.html">How to find a well site and drive to it</a></li><li><a href="{SITE}how-to-read-an-api-well-number.html">How to read an API well number</a></li><li><a href="{SITE}oil-gas-well-data-by-state.html">Where each state's well data comes from</a></li><li><a href="{SITE}nad27-nad83-well-coordinates.html">NAD27 vs NAD83 well coordinates</a></li></ul></section>
</article>
</div>"""
        schema = [{"@context": "https://schema.org", "@type": "WebSite", "name": "Leaseway wells", "url": HOST + "/",
                   "potentialAction": {"@type": "SearchAction", "target": HOST + "/search?q={query}", "query-input": "required name=query"}}]
        return self.page("/", "Oil and Gas Well Locations by State, County and Operator",
                         f"Find any of {total:,} oil and gas wells in {len(states)} states by API number, operator, county or lease: location, directions, pad wells. From state regulators' records.",
                         body, schema=schema)

    # /tx/
    def state_page(self, code):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        counties = db.execute("SELECT * FROM counties WHERE state = ? ORDER BY name", (c,)).fetchall()
        ops = db.execute("SELECT * FROM operators WHERE state = ? AND wells >= ? ORDER BY active + permitted + drilling DESC, wells DESC LIMIT 50",
                         (c, MIN_PAGE)).fetchall()
        c_rows = [(f'<a href="{self.u_county(c, r["slug"])}">{e(r["name"])}</a>', f'{r["wells"]:,}', f'{int(r["active"]):,}', f'{int(r["permitted"]):,}',
                   f'{r["operators"]:,}') for r in counties if r["wells"] >= MIN_PAGE]
        small = [r for r in counties if r["wells"] < MIN_PAGE]
        o_rows = [(f'<a href="{self.u_op(c, r["slug"])}">{e(nice(r["name"]))}</a>', f'{int(r["active"]):,}', f'{int(r["permitted"]):,}', f'{r["wells"]:,}',
                   f'{r["counties"]:,}') for r in ops]
        answer = (f'{st["name"]} has {st["wells"]:,} oil and gas wells and well locations in the records Leaseway reads: '
                  f'{st["active"]:,} active, {st["permitted"]:,} permitted and not yet drilled, {st["shutIn"]:,} shut in and '
                  f'{st["plugged"]:,} plugged, across {len(counties):,} counties and {st["operators"]:,} operators with 10 or more wells.')
        trail = [("States", "/"), (st["name"], self.u_state(c))]
        small_html = (f'<p class="note">Counties with fewer than {MIN_PAGE} wells: ' + ", ".join(f'<a href="{self.u_county(c, r["slug"])}">{e(r["name"])}</a> ({r["wells"]})' for r in small) + ".</p>") if small else ""
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>{e(st["name"])} oil and gas wells by county and operator</h1>
<p class="updated">From {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Wells", f'{st["wells"]:,}'), ("Active", f'{st["active"]:,}'), ("Permitted", f'{st["permitted"]:,}'), ("Shut in", f'{st["shutIn"]:,}'), ("Plugged", f'{st["plugged"]:,}')])}
{self.search_form()}
<h2>Counties</h2>
{table(["County", "Wells", "Active", "Permitted", "Operators"], c_rows, "num-cols")}
{small_html}
<h2>Operators with the most active and permitted wells</h2>
{table(["Operator", "Active", "Permitted", "All wells", "Counties"], o_rows, "num-cols")}
{self.offline_cta(st["name"])}
{self.source_html(st)}
</article>
</div>"""
        return self.page(self.u_state(c), f'{st["name"]} Oil and Gas Wells by County and Operator', clip(answer, 170), body,
                         schema=[crumbs_ld(trail)])

    # /tx/reeves-county/
    def county(self, code, cs):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        r = db.execute("SELECT * FROM counties WHERE state = ? AND slug = ?", (c, cs)).fetchone()
        if not r:
            return None
        place = f'{r["name"]} County, {st["name"]}'
        ops = db.execute("SELECT oc.*, o.name FROM op_counties oc JOIN operators o ON o.state = oc.state AND o.slug = oc.op_slug "
                         "WHERE oc.state = ? AND oc.county_slug = ? ORDER BY oc.active + oc.permitted + oc.drilling DESC, oc.wells DESC LIMIT 40",
                         (c, cs)).fetchall()
        o_rows = [((f'<a href="{self.u_op(c, o["op_slug"], cs)}">{e(nice(o["name"]))}</a>' if o["wells"] >= MIN_PAGE
                    else f'<a href="{self.u_op(c, o["op_slug"])}">{e(nice(o["name"]))}</a>'), f'{int(o["active"]):,}', f'{int(o["permitted"]):,}', f'{o["wells"]:,}') for o in ops]
        leases = db.execute("SELECT * FROM leases WHERE state = ? AND county_slug = ? ORDER BY active + permitted + drilling DESC, wells DESC LIMIT 40",
                            (c, cs)).fetchall()
        l_rows = [(f'<a href="{self.u_lease(c, cs, l["slug"])}">{e(nice(l["name"]))}</a>', e(nice(l["operator"] or "")), f'{int(l["active"]):,}', f'{l["wells"]:,}') for l in leases]
        permits = db.execute("SELECT * FROM wells WHERE state = ? AND county_slug = ? AND status IN ('permitted', 'drilling') "
                             "ORDER BY coalesce(nullif(updated, ''), spud) DESC, id DESC LIMIT 25", (c, cs)).fetchall()
        fields = db.execute("SELECT field, count(*) n FROM wells WHERE state = ? AND county_slug = ? AND field <> '' "
                            "GROUP BY field ORDER BY n DESC LIMIT 12", (c, cs)).fetchall()
        types = db.execute("SELECT type, count(*) n FROM wells WHERE state = ? AND county_slug = ? AND status IN ('active','shutIn','drilling') "
                           "GROUP BY type ORDER BY n DESC", (c, cs)).fetchall()
        top = ", ".join(nice(o["name"]) for o in ops[:3])
        answer = (f'{place} has {r["wells"]:,} oil and gas wells and locations in the state\'s records: {int(r["active"]):,} active, '
                  f'{int(r["permitted"]):,} permitted and not yet drilled, {int(r["shutIn"]):,} shut in and {int(r["plugged"]):,} plugged, '
                  f'from {plural(r["operators"], "operator")}.' + (f" The most active operators are {top}." if top else ""))
        trail = [("States", "/"), (st["name"], self.u_state(c)), (f'{r["name"]} County', self.u_county(c, cs))]
        p_head, p_rows = self.well_rows(permits, operator=True)
        type_rows = [(e((TYPE.get(t["type"]) or "type not given").capitalize()), f'{t["n"]:,}') for t in types]
        field_list = ", ".join(f'{e(nice(f["field"]))} ({f["n"]:,})' for f in fields)
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>Oil and gas wells in {e(place)}</h1>
<p class="updated">From {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Wells", f'{r["wells"]:,}')] + status_counts(r))}
<h2>Operators</h2>
{table(["Operator", "Active", "Permitted", "All wells here"], o_rows, "num-cols")}
{("<h2>Leases with the most wells</h2>" + table(["Lease", "Operator", "Active", "Wells"], l_rows, "num-cols")) if l_rows else ""}
{("<h2>Newest permits and wells being drilled</h2>" + table(p_head, p_rows)) if p_rows else ""}
{("<h2>Producing and shut-in wells by type</h2>" + table(["Type", "Wells"], type_rows, "num-cols")) if type_rows else ""}
{("<h2>Fields</h2><p>" + field_list + ".</p>") if field_list else ""}
<h2>Getting to a well in {e(r["name"])} County</h2>
<p>Every well page here gives the surface location in decimal degrees (NAD83), directions links for Apple Maps and Google Maps, and the legal description from the permit. Map apps know county roads, but many lease roads aren't on them, so follow lease signs and the operator's directions for the last stretch, and expect gates. <a href="{SITE}find-a-well-site-and-drive-to-it.html">How to find a well site and drive to it</a>.</p>
{self.search_form()}
{self.offline_cta(st["name"])}
{self.source_html(st)}
</article>
</div>"""
        robots = "index,follow" if r["wells"] >= MIN_PAGE else "noindex,follow"
        title = f'Oil and Gas Wells in {r["name"]} County, {st["name"]}: Operators, Leases'
        if len(title) > 70:
            title = f'Oil and Gas Wells in {r["name"]} County, {st["code"]}'
        return self.page(self.u_county(c, cs), title, clip(answer, 170), body, schema=[crumbs_ld(trail)], robots=robots)

    # /tx/operator/devon-energy/
    def operator(self, code, os_):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        o = db.execute("SELECT * FROM operators WHERE state = ? AND slug = ?", (c, os_)).fetchone()
        if not o:
            return None
        name = nice(o["name"])
        counties = db.execute("SELECT oc.*, ct.name FROM op_counties oc JOIN counties ct ON ct.state = oc.state AND ct.slug = oc.county_slug "
                              "WHERE oc.state = ? AND oc.op_slug = ? ORDER BY oc.wells DESC", (c, os_)).fetchall()
        c_rows = [((f'<a href="{self.u_op(c, os_, r["county_slug"])}">{e(r["name"])}</a>' if r["wells"] >= MIN_PAGE
                    else f'<a href="{self.u_county(c, r["county_slug"])}">{e(r["name"])}</a>'),
                   f'{int(r["active"]):,}', f'{int(r["permitted"]):,}', f'{int(r["shutIn"]):,}', f'{r["wells"]:,}') for r in counties]
        leases = db.execute("SELECT * FROM leases WHERE state = ? AND op_slug = ? ORDER BY active + permitted DESC, wells DESC LIMIT 60",
                            (c, os_)).fetchall()
        cname = {r["county_slug"]: r["name"] for r in counties}
        l_rows = [(f'<a href="{self.u_lease(c, l["county_slug"], l["slug"])}">{e(nice(l["name"]))}</a>', e(cname.get(l["county_slug"], "")),
                   f'{int(l["active"]):,}', f'{l["wells"]:,}') for l in leases]
        wells_html = ""
        if o["wells"] < MIN_PAGE:
            rows = db.execute("SELECT * FROM wells WHERE state = ? AND op_slug = ? ORDER BY status, name LIMIT 50", (c, os_)).fetchall()
            head, w_rows = self.well_rows(rows, county=True)
            wells_html = "<h2>Wells</h2>" + table(head, w_rows)
        top = ", ".join(f'{r["name"]} ({r["wells"]:,})' for r in counties[:3])
        answer = (f'{name} has {plural(o["wells"], "well")} in {st["name"]} in the state\'s records: {int(o["active"]):,} active, '
                  f'{int(o["permitted"]):,} permitted and not yet drilled, {int(o["shutIn"]):,} shut in and {int(o["plugged"]):,} plugged, '
                  f'in {plural(o["counties"], "county", "counties")}' + (f", most in {top}." if top else "."))
        trail = [("States", "/"), (st["name"], self.u_state(c)), (name, self.u_op(c, os_))]
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>{e(name)} oil and gas wells in {e(st["name"])}</h1>
<p class="updated">Operator as filed with {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Wells", f'{o["wells"]:,}')] + status_counts(o))}
<h2>Counties</h2>
{table(["County", "Active", "Permitted", "Shut in", "All wells"], c_rows, "num-cols")}
{("<h2>Leases</h2>" + table(["Lease", "County", "Active", "Wells"], l_rows, "num-cols")) if l_rows else ""}
{wells_html}
<p class="note">Wells are grouped by the operator name the state has on file; a company that files under more than one name has a page for each.</p>
{self.offline_cta(st["name"])}
{self.source_html(st)}
</article>
</div>"""
        title = f"{clip(name, 34)} Wells in {st['name']}: Counties, Leases, Locations"
        if len(title) > 70:
            title = f"{clip(name, 40)} Oil and Gas Wells in {st['code']}"
        robots = "index,follow" if o["wells"] >= MIN_PAGE else "noindex,follow"
        return self.page(self.u_op(c, os_), title, clip(answer, 170), body, schema=[crumbs_ld(trail)], robots=robots)

    # /tx/operator/devon-energy/reeves-county/
    def op_county(self, code, os_, cs, page):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        r = db.execute("SELECT oc.*, o.name, ct.name AS county FROM op_counties oc JOIN operators o ON o.state = oc.state AND o.slug = oc.op_slug "
                       "JOIN counties ct ON ct.state = oc.state AND ct.slug = oc.county_slug WHERE oc.state = ? AND oc.op_slug = ? AND oc.county_slug = ?",
                       (c, os_, cs)).fetchone()
        if not r or r["wells"] < MIN_PAGE:
            return None
        pages = max(1, math.ceil(r["wells"] / LIST_PAGE))
        if page > pages:
            return None
        name = nice(r["name"])
        rows = db.execute("SELECT * FROM wells WHERE state = ? AND op_slug = ? AND county_slug = ? "
                          "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'drilling' THEN 1 WHEN 'permitted' THEN 2 WHEN 'shutIn' THEN 3 ELSE 4 END, name, number "
                          "LIMIT ? OFFSET ?", (c, os_, cs, LIST_PAGE, (page - 1) * LIST_PAGE)).fetchall()
        head, w_rows = self.well_rows(rows)
        leases = db.execute("SELECT * FROM leases WHERE state = ? AND op_slug = ? AND county_slug = ? ORDER BY wells DESC LIMIT 40", (c, os_, cs)).fetchall()
        l_list = ", ".join(f'<a href="{self.u_lease(c, cs, l["slug"])}">{e(nice(l["name"]))}</a> ({l["wells"]})' for l in leases)
        place = f'{r["county"]} County, {st["name"]}'
        answer = (f'{name} has {plural(r["wells"], "well")} in {place}: {int(r["active"]):,} active, {int(r["permitted"]):,} permitted '
                  f'and not yet drilled, {int(r["shutIn"]):,} shut in and {int(r["plugged"]):,} plugged. Each well below links to its '
                  'location, directions and the other wells on its pad.')
        suffix = f" (page {page} of {pages})" if page > 1 else ""
        base = self.u_op(c, os_, cs)
        trail = [("States", "/"), (st["name"], self.u_state(c)), (name, self.u_op(c, os_)), (f'{r["county"]} County', base)]
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>{e(name)} wells in {e(place)}{e(suffix)}</h1>
<p class="updated">From {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Wells", f'{r["wells"]:,}')] + status_counts(r))}
{("<h2>Leases</h2><p>" + l_list + ".</p>") if l_list and page == 1 else ""}
<h2>Wells{e(suffix)}</h2>
{table(head, w_rows)}
{self.pager(base, page, pages)}
<p><a href="{self.u_county(c, cs)}">All operators in {e(r["county"])} County</a> · <a href="{self.u_op(c, os_)}">All {e(name)} wells in {e(st["name"])}</a></p>
{self.offline_cta(st["name"])}
{self.source_html(st)}
</article>
</div>"""
        title = f"{clip(name, 30)} Wells in {r['county']} County, {st['code']}{suffix}"
        return self.page(base if page == 1 else f"{base}?page={page}", title, clip(answer, 170), body, schema=[crumbs_ld(trail)],
                         robots="index,follow" if page == 1 else "noindex,follow")

    # /tx/lease/reeves-county/university-7-21/
    def lease(self, code, cs, ls):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        l = db.execute("SELECT l.*, ct.name AS county FROM leases l JOIN counties ct ON ct.state = l.state AND ct.slug = l.county_slug "
                       "WHERE l.state = ? AND l.county_slug = ? AND l.slug = ?", (c, cs, ls)).fetchone()
        if not l:
            return None
        rows = db.execute("SELECT * FROM wells WHERE state = ? AND county_slug = ? AND lease_slug = ? "
                          "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'drilling' THEN 1 WHEN 'permitted' THEN 2 WHEN 'shutIn' THEN 3 ELSE 4 END, number LIMIT 500",
                          (c, cs, ls)).fetchall()
        name = nice(l["name"])
        place = f'{l["county"]} County, {st["name"]}'
        head, w_rows = self.well_rows(rows, operator=l["operators"] > 1)
        legal = sorted({w["location"] for w in rows if w["location"]})[:6]
        op = nice(l["operator"] or "")
        answer = (f'The {name} lease in {place} has {plural(l["wells"], "well")} in the state\'s records ({int(l["active"]):,} active, '
                  f'{int(l["permitted"]):,} permitted, {int(l["plugged"]):,} plugged)' + (f", operated by {op}" if op else "") +
                  f'. Its wells center on {l["lat"]:.5f}, {l["lon"]:.5f}; each well below has its own location and directions.')
        trail = [("States", "/"), (st["name"], self.u_state(c)), (f'{l["county"]} County', self.u_county(c, cs)), (name, self.u_lease(c, cs, ls))]
        op_link = f'<a href="{self.u_op(c, l["op_slug"])}">{e(op)}</a>' if l["op_slug"] else ""
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>{e(name)} lease, {e(place)}: wells and directions</h1>
<p class="updated">From {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Wells", f'{l["wells"]:,}')] + status_counts(l))}
<dl class="facts-list">{f"<div><dt>Operator</dt><dd>{op_link}</dd></div>" if op_link else ""}{f'<div><dt>Field</dt><dd>{e(nice(l["field"]))}</dd></div>' if l["field"] else ""}<div><dt>County</dt><dd><a href="{self.u_county(c, cs)}">{e(l["county"])}</a></dd></div>{"".join(f"<div><dt>Legal description</dt><dd>{e(x)}</dd></div>" for x in legal)}</dl>
<h2>Wells on the lease</h2>
{table(head, w_rows)}
{f'<p class="note">Showing 500 of {l["wells"]:,}.</p>' if l["wells"] > 500 else ""}
<h2>Getting there</h2>
<p>Open a well's page for directions to it. Map apps know county roads, but many lease roads aren't on them: follow the lease road signs for {e(name)} and the operator's directions from there. <a href="{SITE}find-a-well-site-and-drive-to-it.html">How to find a well site and drive to it</a>.</p>
{self.offline_cta(st["name"])}
{self.source_html(st)}
</article>
</div>"""
        title = f"{clip(name, 30)} Lease, {l['county']} County, {st['code']}: Wells, Directions"
        if len(title) > 70:
            title = f"{clip(name, 34)} Lease, {l['county']} County, {st['code']}"
        robots = "index,follow" if live(l) else "noindex,follow"
        return self.page(self.u_lease(c, cs, ls), title, clip(answer, 170), body, schema=[crumbs_ld(trail)], robots=robots)

    # /tx/well/4238931234/
    def well(self, code, api):
        st = self.state(code)
        if not st:
            return None
        db = self.data.db()
        c = st["code"]
        recs = db.execute("SELECT * FROM wells WHERE state = ? AND api = ? ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'drilling' THEN 1 "
                          "WHEN 'permitted' THEN 2 WHEN 'shutIn' THEN 3 ELSE 4 END, id", (c, api)).fetchall()
        if not recs:
            return None
        w = recs[0]
        name = well_name(w)
        lat, lon = w["lat"], w["lon"]
        dlat, dlon = 0.012, 0.012 / max(0.2, math.cos(math.radians(lat)))   # about 1.3 km each way
        near = db.execute("SELECT id, state, api, name, number, operator, status, type, lat, lon FROM wells "
                          "WHERE state = ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                          (c, lat - dlat, lat + dlat, lon - dlon, lon + dlon)).fetchall()
        near = sorted(((distance_m(lat, lon, x["lat"], x["lon"]), x) for x in near if x["id"] != w["id"] and x["api"] != w["api"]), key=lambda t: t[0])
        pad = [x for d, x in near if d <= PAD_M]
        nearby = [(d, x) for d, x in near if d > PAD_M][:10]
        county = db.execute("SELECT * FROM counties WHERE state = ? AND slug = ?", (c, w["county_slug"])).fetchone() if w["county_slug"] else None
        op = db.execute("SELECT * FROM operators WHERE state = ? AND slug = ?", (c, w["op_slug"])).fetchone() if w["op_slug"] else None
        lease = db.execute("SELECT * FROM leases WHERE state = ? AND county_slug = ? AND slug = ?", (c, w["county_slug"], w["lease_slug"])).fetchone() if w["lease_slug"] else None
        typ = TYPE.get(w["type"], "")
        place = f'{w["county"]} County, {st["name"]}' if w["county"] else st["name"]
        opname = nice(w["operator"])
        answer = (f'{name} (API {api_fmt(api)}) is {STATUS_PHRASE.get(w["status"], "a")} {typ + " " if typ else ""}well'
                  + (f" operated by {opname}" if opname else "") + f' in {place}. Its surface location is {lat:.6f}, {lon:.6f} (NAD83)'
                  + (f', {w["location"]}' if w["location"] else "") + "."
                  + (f" {plural(len(pad), 'other well')} share its pad." if pad else ""))
        apple = f"https://maps.apple.com/?daddr={lat:.6f},{lon:.6f}"
        google = f"https://www.google.com/maps/dir/?api=1&destination={lat:.6f},{lon:.6f}"
        facts = [("API number", e(api_fmt(api))), ("Status", e(STATUS.get(w["status"], w["status"])) + (f' <span class="muted">({e(w["statusRaw"])})</span>' if w["statusRaw"] else "")),
                 ("Type", e(typ.capitalize()) if typ else '<span class="muted">Not given</span>')]
        if opname:
            facts.append(("Operator", f'<a href="{self.u_op(c, w["op_slug"])}">{e(opname)}</a>' if op else e(opname)))
        if lease:
            facts.append(("Lease", f'<a href="{self.u_lease(c, w["county_slug"], w["lease_slug"])}">{e(nice(lease["name"]))}</a> ({lease["wells"]} wells)'))
        if w["county"]:
            facts.append(("County", f'<a href="{self.u_county(c, w["county_slug"])}">{e(w["county"])}</a>' if county else e(w["county"])))
        if w["field"]:
            facts.append(("Field", e(nice(w["field"]))))
        if w["location"]:
            facts.append(("Legal description", e(w["location"])))
        if w["spud"]:
            facts.append(("Spud date", e(short_day(w["spud"]) or w["spud"])))
        if w["updated"]:
            facts.append(("Last state update", e(short_day(w["updated"]) or w["updated"])))
        facts_html = '<dl class="facts-list">' + "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in facts) + "</dl>"
        pad_html = ""
        if pad:
            head, rows = self.well_rows(pad[:60], operator=True)
            pad_html = f"<h2>Other wells on this pad ({len(pad)})</h2><p>Wells within about {PAD_M} meters of this one.</p>" + table(head, rows)
        near_html = ""
        if nearby:
            items = []
            for d, x in nearby:
                label = e(well_name(x))
                link = f'<a href="{self.u_well(c, x["api"])}">{label}</a>' if x["api"] else label
                items.append(f'<li>{link} <small>{e(STATUS.get(x["status"], ""))}, {d / 1000:.1f} km {bearing(lat, lon, x["lat"], x["lon"])}</small></li>')
            items = "".join(items)
            near_html = f'<h2>Nearby wells</h2><ul class="link-list">{items}</ul>'
        others = ""
        if len(recs) > 1:
            others = "<h2>Other records with this API number</h2><ul>" + "".join(
                f'<li>{e(well_name(r))}: {e(STATUS.get(r["status"], ""))}, {r["lat"]:.6f}, {r["lon"]:.6f}</li>' for r in recs[1:6]) + "</ul>"
        trail = [("States", "/"), (st["name"], self.u_state(c))]
        if county:
            trail.append((f'{w["county"]} County', self.u_county(c, w["county_slug"])))
        trail.append((f"API {api_fmt(api)}", self.u_well(c, api)))
        body = f"""<div class="guide data-page">
{crumbs_html(trail)}
<article>
<h1>{e(name)}, API {e(api_fmt(api))}: location and directions</h1>
<p class="updated">From {e(", ".join(s["name"] for s in json.loads(st["sources"])))}, as of {e(long_day(st["data_as_of"]))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
<h2>Location</h2>
<dl class="facts-list"><div><dt>Latitude, longitude</dt><dd>{lat:.6f}, {lon:.6f}</dd></div><div><dt>Degrees, minutes, seconds</dt><dd>{dms(lat, "N", "S")} {dms(lon, "E", "W")}</dd></div><div><dt>Datum</dt><dd>NAD83 / WGS84</dd></div></dl>
<p class="actions"><a class="btn btn-primary" href="{e(apple)}" rel="nofollow noopener">Directions in Apple Maps</a> <a class="btn" href="{e(google)}" rel="nofollow noopener">Directions in Google Maps</a></p>
<p>Map apps know county roads, but many lease roads aren't on them, and a straight-line route can end at a locked gate: follow lease signs and the operator's directions for the last stretch, and keep to site safety rules. If a paper map or old permit gives different coordinates, check its datum: <a href="{SITE}nad27-nad83-well-coordinates.html">NAD27 vs NAD83</a>.</p>
<h2>Well</h2>
{facts_html}
{pad_html}
{near_html}
{others}
{self.offline_cta(st["name"])}
<section class="related"><h2>Related</h2><ul><li><a href="{SITE}how-to-read-an-api-well-number.html">How to read an API well number</a></li><li><a href="{SITE}find-a-well-site-and-drive-to-it.html">How to find a well site and drive to it</a></li></ul></section>
{self.source_html(st)}
</article>
</div>"""
        title = f"{clip(name, 30)} Well, API {api_fmt(api)}: Location, Directions"
        if len(title) > 70:
            title = f"{clip(name, 30)}, API {api_fmt(api)}: Location"
        place_ld = {"@context": "https://schema.org", "@type": "Place", "name": f"{name} (API {api_fmt(api)})",
                    "geo": {"@type": "GeoCoordinates", "latitude": round(lat, 6), "longitude": round(lon, 6)},
                    "address": {"@type": "PostalAddress", "addressRegion": st["code"], "addressCountry": "US"},
                    "identifier": {"@type": "PropertyValue", "propertyID": "API well number", "value": api}}
        robots = "index,follow" if w["status"] in LIVE else "noindex,follow"
        return self.page(self.u_well(c, api), title, clip(answer, 170), body, schema=[crumbs_ld(trail), place_ld], robots=robots)

    def search(self, q):
        db = self.data.db()
        q = (q or "").strip()[:80]
        digits = re.sub(r"[\s-]", "", q)
        results, note = [], ""
        if digits.isdigit() and len(digits) >= 8:
            if len(digits) >= 10:
                rows = db.execute("SELECT * FROM wells WHERE substr(api, 3, 8) = ? AND substr(api, 1, 2) = ? AND api <> '' LIMIT 20",
                                  (digits[2:10], digits[:2])).fetchall()
                exact = [r for r in rows if r["api"] == digits]
                if exact:
                    return ("redirect", self.u_well(exact[0]["state"], exact[0]["api"]))
            else:
                rows = db.execute("SELECT * FROM wells WHERE substr(api, 3, 8) = ? LIMIT 20", (digits[:8],)).fetchall()
            if len(rows) == 1:
                return ("redirect", self.u_well(rows[0]["state"], rows[0]["api"]))
            head, w_rows = self.well_rows(rows, county=True)
            results.append(("Wells", head, w_rows))
            if not rows:
                note = ("No well with that API number in the states Leaseway covers. The first two digits are the state code "
                        "(42 Texas, 35 Oklahoma, 30 New Mexico, 33 North Dakota, 05 Colorado, 15 Kansas, 04 California, 34 Ohio, 25 Montana, 47 West Virginia).")
        elif digits.isdigit():
            note = "Use at least 8 digits of the API number (with or without the 2-digit state code), or a name."
        elif len(q) >= 3:
            s = re.sub(r"[^a-z0-9]+", "-", q.lower()).strip("-")
            ops = db.execute("SELECT * FROM operators WHERE slug LIKE ? ORDER BY wells DESC LIMIT 25", (f"%{s}%",)).fetchall()
            if ops:
                results.append(("Operators", ["Operator", "State", "Wells"],
                                [(f'<a href="{self.u_op(o["state"], o["slug"])}">{e(nice(o["name"]))}</a>', e(o["state"]), f'{o["wells"]:,}') for o in ops]))
            leases = db.execute("SELECT l.*, ct.name AS county FROM leases l JOIN counties ct ON ct.state = l.state AND ct.slug = l.county_slug "
                                "WHERE l.slug >= ? AND l.slug < ? ORDER BY l.wells DESC LIMIT 25", (s, s + "~")).fetchall()
            if leases:
                results.append(("Leases", ["Lease", "County", "Wells"],
                                [(f'<a href="{self.u_lease(l["state"], l["county_slug"], l["slug"])}">{e(nice(l["name"]))}</a>', e(f'{l["county"]}, {l["state"]}'), f'{l["wells"]:,}') for l in leases]))
            if not results:
                note = "Nothing matched. Try part of the operator's name, the start of the lease name, or the API number."
        html_results = "".join(f"<h2>{e(t)}</h2>" + table(h, r) for t, h, r in results if r)
        body = f"""<div class="guide data-page">
<article>
<h1>Find a well</h1>
{self.search_form(q)}
{f'<p>{e(note)}</p>' if note else ''}
{html_results}
{self.app_cta("Search every well offline", "Leaseway searches by lease name, well number, operator, county or any form of the API number, with no signal once a state is downloaded.")}
</article>
</div>"""
        return self.page("/search", "Find an Oil or Gas Well by API Number, Operator or Lease",
                         "Look up an oil or gas well by API number, operator or lease name in the 10 states Leaseway covers.", body, robots="noindex,follow")

    def not_found(self):
        body = f"""<div class="doc"><h1>Page not found</h1><p>No page here for that address. Wells without an API number, operators with no wells and one-well leases have no page.</p>
{self.search_form()}<p><a href="/">All states</a> · <a href="{SITE}">About Leaseway</a></p></div>"""
        return self.page("/404", "Page not found · Leaseway wells", "This page could not be found.", body, robots="noindex")

    # Sitemaps
    def sitemap_files(self):
        """The sitemap file names for the current build (counted once per build)."""
        db = self.data.db()
        key = self.data.local.target
        cached = getattr(self, "_sitemaps", None)
        if cached and cached[0] == key:
            return cached[1]
        m = self.data.meta()
        if "sitemap_wells" in m:   # counted by build_data.py
            n_ops, n_leases, n_wells = int(m["sitemap_operators"]), int(m["sitemap_leases"]), int(m["sitemap_wells"])
        else:
            n_ops = db.execute(f"SELECT (SELECT count(*) FROM operators WHERE wells >= {MIN_PAGE}) + (SELECT count(*) FROM op_counties WHERE wells >= {MIN_PAGE})").fetchone()[0]
            n_leases = db.execute("SELECT count(*) FROM leases WHERE active + permitted + drilling + shutIn > 0").fetchone()[0]
            n_wells = db.execute("SELECT count(*) FROM (SELECT DISTINCT state, api FROM wells WHERE api <> '' AND status IN ('active','permitted','drilling','shutIn'))").fetchone()[0]
        files = ["hubs"] + [f"operators-{i + 1}" for i in range(math.ceil(n_ops / SITEMAP_SIZE))]
        files += [f"leases-{i + 1}" for i in range(math.ceil(n_leases / SITEMAP_SIZE))]
        files += [f"wells-{i + 1}" for i in range(math.ceil(n_wells / SITEMAP_SIZE))]
        self._sitemaps = (key, files)
        return files

    def sitemap_index(self):
        lastmod = self.data.meta().get("built", "")[:10]
        items = "".join(f"<sitemap><loc>{HOST}/sitemaps/{f}.xml</loc><lastmod>{lastmod}</lastmod></sitemap>" for f in self.sitemap_files())
        return f'<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>\n'

    def sitemap(self, name):
        if name not in self.sitemap_files():
            return None
        db, m = self.data.db(), self.data.meta()
        lastmod = m.get("built", "")[:10]
        kind, _, num = name.partition("-")
        off = (int(num) - 1) * SITEMAP_SIZE if num else 0
        if kind == "hubs":
            urls = ["/"] + [self.u_state(c) for c in sorted(m["states"])]
            urls += [self.u_county(s, cs) for s, cs in db.execute(f"SELECT state, slug FROM counties WHERE wells >= {MIN_PAGE} ORDER BY state, slug")]
        elif kind == "operators":
            urls = [self.u_op(s, o, cs) for s, o, cs in db.execute(
                f"SELECT state, slug, '' FROM operators WHERE wells >= {MIN_PAGE} UNION ALL "
                f"SELECT state, op_slug, county_slug FROM op_counties WHERE wells >= {MIN_PAGE} ORDER BY 1, 2, 3 LIMIT ? OFFSET ?", (SITEMAP_SIZE, off))]
        elif kind == "leases":
            urls = [self.u_lease(s, cs, ls) for s, cs, ls in db.execute(
                "SELECT state, county_slug, slug FROM leases WHERE active + permitted + drilling + shutIn > 0 ORDER BY state, county_slug, slug LIMIT ? OFFSET ?",
                (SITEMAP_SIZE, off))]
        else:
            urls = [self.u_well(s, a) for s, a in db.execute(
                "SELECT DISTINCT state, api FROM wells WHERE api <> '' AND status IN ('active','permitted','drilling','shutIn') "
                "ORDER BY state, api LIMIT ? OFFSET ?", (SITEMAP_SIZE, off))]
        items = "".join(f"<url><loc>{HOST}{e(u)}</loc><lastmod>{lastmod}</lastmod></url>\n" for u in urls)
        return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{items}</urlset>\n'

    def robots(self):
        return f"User-agent: *\nAllow: /\nDisallow: /search\n\nSitemap: {HOST}/sitemap.xml\n"

    def llms(self):
        m = self.data.meta()
        states = sorted(m["states"].values(), key=lambda s: s["name"])
        lines = "\n".join(f'- [{s["name"]}]({HOST}{self.u_state(s["code"])}): {s["wells"]:,} wells, data as of {s["data_as_of"]}' for s in states)
        return f"""# Leaseway wells: oil and gas well locations by state, county, operator, lease and API number

> Pages for {sum(s["wells"] for s in states):,} oil and gas wells in {len(states)} states, built daily from each state regulator's public records (the same data the Leaseway iPhone and iPad app downloads). Each well page gives the API number, operator, status, surface coordinates (NAD83), legal description, directions links and the other wells on its pad. {DISCLAIMER}

## States

{lines}

## Page patterns

- Well by API number: {HOST}/<state>/well/<api digits>/
- County: {HOST}/<state>/<county>-county/
- Operator in a state: {HOST}/<state>/operator/<operator>/
- [Sitemap]({HOST}/sitemap.xml)

## App

- [Leaseway on the App Store]({APP}): offline well search, pad lists, directions and a last-mile guide
- [About Leaseway and guides]({SITE})
"""


# ---------- HTTP ----------

STATIC_TYPES = {".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml", ".js": "text/javascript; charset=utf-8"}
STATIC_FILES = {"/style.css", "/pages.css", "/icon.png", "/favicon-32.png", "/img/app-store-badge.svg", "/img/og.png", "/img/icon-512.png"}
SITE_OBJ = None


class Handler(BaseHTTPRequestHandler):
    server_version = "leaseway-pages"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass   # no access logs (privacy)

    def do_HEAD(self):
        self.do_GET(head=True)

    def send(self, code, body, ctype="text/html; charset=utf-8", cache=3600):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", f"public, max-age={cache}" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not self.head:
            self.wfile.write(data)

    def redirect(self, location, code=301):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "public, max-age=3600" if code == 301 else "no-store")
        self.end_headers()

    def do_GET(self, head=False):
        self.head = head
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except sqlite3.OperationalError as err:   # no data build published yet (first install), or it can't be opened
            print(f"data unavailable: {err}", file=sys.stderr, flush=True)
            try:
                self.send(503, "<!DOCTYPE html><title>Updating</title><p>These pages are being updated. Try again in a few minutes.</p>", cache=0)
            except Exception:
                pass
        except Exception:
            traceback.print_exc(file=sys.stderr)
            try:
                self.send(500, "<!doctype html><title>Error</title><p>Something went wrong. Try again in a minute.</p>", cache=0)
            except Exception:
                pass
        finally:
            SITE_OBJ.data.release()

    def route(self):
        s = SITE_OBJ
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        qs = urllib.parse.parse_qs(url.query)
        page = qs.get("page", ["1"])[0]
        page = int(page) if page.isdigit() and 0 < int(page) < 100_000 else 0
        if path == "/healthz":
            s.data.db()
            return self.send(200, "ok\n", "text/plain; charset=utf-8", cache=0)
        if path == f"/{GOOGLE_FILE}":
            return self.send(200, f"google-site-verification: {GOOGLE_FILE}")
        if path == f"/{INDEXNOW_KEY}.txt":
            return self.send(200, INDEXNOW_KEY, "text/plain; charset=utf-8")
        if path in STATIC_FILES:
            for folder in (s.static, Path(__file__).resolve().parent.parent):
                f = folder / path.lstrip("/")
                if f.is_file():
                    return self.send(200, f.read_bytes(), STATIC_TYPES[f.suffix], cache=86400)
            return self.send(404, "not found", "text/plain; charset=utf-8")
        if path == "/robots.txt":
            return self.send(200, s.robots(), "text/plain; charset=utf-8")
        if path == "/llms.txt":
            return self.send(200, s.llms(), "text/plain; charset=utf-8")
        if path == "/sitemap.xml":
            return self.send(200, s.sitemap_index(), "application/xml; charset=utf-8")
        if m := re.fullmatch(r"/sitemaps/([a-z]+(?:-\d+)?)\.xml", path):
            out = s.sitemap(m.group(1))
            return self.send(200, out, "application/xml; charset=utf-8") if out else self.send(404, s.not_found())
        if path == "/search":
            out = s.search(qs.get("q", [""])[0])
            if isinstance(out, tuple):
                return self.redirect(out[1], 302)
            return self.send(200, out, cache=0)
        if page == 0:
            return self.send(404, s.not_found())
        if path != "/" and not path.endswith("/") and re.fullmatch(r"/[a-z]{2}(/[a-z0-9-]+)*", path):
            return self.redirect(path + "/" + (f"?{url.query}" if url.query else ""))
        out = None
        if path == "/":
            out = s.home()
        elif m := re.fullmatch(r"/([a-z]{2})/", path):
            out = s.state_page(m.group(1))
        elif m := re.fullmatch(r"/([a-z]{2})/well/(\d{10,14})/", path):
            out = s.well(m.group(1), m.group(2))
        elif m := re.fullmatch(r"/([a-z]{2})/operator/([a-z0-9-]+)/", path):
            out = s.operator(m.group(1), m.group(2))
        elif m := re.fullmatch(r"/([a-z]{2})/operator/([a-z0-9-]+)/([a-z0-9-]+-county)/", path):
            out = s.op_county(m.group(1), m.group(2), m.group(3), page)
        elif m := re.fullmatch(r"/([a-z]{2})/lease/([a-z0-9-]+-county)/([a-z0-9-]+)/", path):
            out = s.lease(m.group(1), m.group(2), m.group(3))
        elif m := re.fullmatch(r"/([a-z]{2})/([a-z0-9-]+-county)/", path):
            out = s.county(m.group(1), m.group(2))
        if isinstance(out, tuple):
            return self.redirect(out[1])
        if out is None:
            return self.send(404, s.not_found(), cache=600)
        self.send(200, out)


def make_site(data, static, guides):
    global SITE_OBJ
    SITE_OBJ = Site(Data(data), static, guides)
    return SITE_OBJ


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/data/current.sqlite")
    ap.add_argument("--static", default=str(Path(__file__).parent / "static"))
    ap.add_argument("--guides", default=str(Path(__file__).parent / "guides"))
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()
    make_site(args.data, args.static, args.guides)
    httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
    httpd.daemon_threads = True
    print(f"serving {args.data} on {args.bind}:{args.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
