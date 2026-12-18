"""Builder and page tests on a small made-up pack (no network).

    python3 -m unittest discover -s server/tests -v
"""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
REPO = SERVER.parent
sys.path.insert(0, str(SERVER))
import build_data  # noqa: E402
import serve  # noqa: E402

PACK_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE wells (id INTEGER PRIMARY KEY, api TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', number TEXT NOT NULL DEFAULT '',
  operator TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, statusRaw TEXT NOT NULL DEFAULT '', type TEXT NOT NULL,
  county TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', lat REAL NOT NULL, lon REAL NOT NULL,
  field TEXT NOT NULL DEFAULT '', spud TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL DEFAULT '');
"""
SOURCES = [{"name": "Railroad Commission of Texas", "url": "https://www.rrc.texas.gov/"}]


def tx_wells():
    """12 Devon wells in Reeves (one lease of 11 + a pad), 3 in Ward, a one-well operator, a well without an API."""
    rows = []
    for i in range(11):
        rows.append((f"42389{31200 + i:05d}", "UNIVERSITY 7-21", f"{i + 1}H", "DEVON ENERGY PRODUCTION CO, L.P.",
                     "active" if i < 8 else ("permitted" if i < 10 else "plugged"), "Oil Well", "oil", "Reeves",
                     "A-123 UNIVERSITY LANDS, Blk 7, Sec 21", 31.4 + i * 0.0001, -103.5, "PHANTOM (WOLFCAMP)", "", "2026-11-01"))
    rows.append(("4238931299", "SMITH", "1", "DEVON ENERGY PRODUCTION CO, L.P.", "shutIn", "Gas Well", "gas", "Reeves", "", 31.45, -103.55, "", "", ""))
    for i in range(3):
        rows.append((f"42475{10000 + i:05d}", "JONES RANCH", f"{i + 1}", "DEVON ENERGY PRODUCTION CO, L.P.", "active", "Oil Well", "oil", "Ward", "", 31.6 + i * 0.01, -103.1, "", "", ""))
    rows.append(("4238940000", "LONE", "1", "TINY OIL LLC", "plugged", "Plugged", "oil", "Reeves", "", 31.3, -103.6, "", "", ""))
    rows.append(("", "NO API LOCATION", "", "DEVON ENERGY PRODUCTION CO, L.P.", "permitted", "Permit", "oil", "Reeves", "", 31.41, -103.51, "", "", ""))
    return rows


def make_pack(folder, code, name, rows):
    raw = Path(folder) / f"{code}.sqlite"
    db = sqlite3.connect(raw)
    db.executescript(PACK_SCHEMA)
    db.executemany("INSERT INTO wells (api, name, number, operator, status, statusRaw, type, county, location, lat, lon, field, spud, updated) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("schema", "1"), ("state", code), ("stateName", name), ("dataAsOf", "2026-12-17"),
                                                     ("built", "2026-12-18T10:00:00Z"), ("wells", str(len(rows))), ("sources", json.dumps(SOURCES))])
    db.commit()
    db.close()
    packs = Path(folder) / "packs"
    packs.mkdir(exist_ok=True)
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    out = packs / f"{code}-20261218.sqlite.deflate"
    out.write_bytes(c.compress(raw.read_bytes()) + c.flush())
    raw.unlink()
    return {"code": code, "name": name, "wells": len(rows), "dataAsOf": "2026-12-17", "pack": {"path": f"packs/{out.name}"}, "sources": SOURCES}


def build_fixture(folder):
    packs = Path(folder) / "v1"
    packs.mkdir()
    states = [make_pack(packs, "TX", "Texas", tx_wells()),
              make_pack(packs, "ND", "North Dakota", [("3305300001", "BAKKEN 1-2", "", "HESS BAKKEN INVESTMENTS II, LLC", "active", "A", "oil",
                                                        "McKenzie", "NENW Sec 2-T150N-R95W", 47.8, -103.2, "", "2014-01-01", "")])]
    (packs / "manifest.json").write_text(json.dumps({"schema": 1, "generated": "2026-12-18T10:43:30Z", "states": states}))
    data = Path(folder) / "data"
    data.mkdir()
    out = data / "pages-test.sqlite"
    counts = build_data.build(packs, out)
    build_data.publish(data, out)
    return data / "current.sqlite", counts


class Page(HTMLParser):
    void = {"meta", "link", "img", "br", "hr", "input"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.links, self.h1, self.title, self.ld = [], [], 0, "", []
        self.in_title = self.in_ld = False
        self.meta, self.canonical, self.errors = {}, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in self.void:
            self.stack.append(tag)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag in ("link", "img", "script") and (a.get("href") or a.get("src")):
            self.links.append(a.get("href") or a.get("src"))
        if tag == "img" and "alt" not in a:
            self.errors.append("img without alt")
        self.h1 += tag == "h1"
        self.in_title = tag == "title"
        self.in_ld = tag == "script" and a.get("type") == "application/ld+json"
        if tag == "meta" and a.get("name"):
            self.meta[a["name"]] = a.get("content", "")
        if tag == "link" and a.get("rel") == "canonical":
            self.canonical = a.get("href")

    def handle_endtag(self, tag):
        if tag in self.void:
            return
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"mismatched </{tag}>")
        self.in_title = self.in_ld = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.in_ld:
            self.ld.append(data)


class Unit(unittest.TestCase):
    def test_slugs(self):
        self.assertEqual(build_data.slugify("DEVON ENERGY PRODUCTION CO, L.P."), "devon-energy-production-co-l-p")
        self.assertEqual(build_data.slugify("OIL & GAS"), "oil-and-gas")
        self.assertEqual(build_data.county_slug("La Salle"), "la-salle-county")
        self.assertEqual(build_data.county_slug(""), "")

    def test_formatting(self):
        self.assertEqual(serve.api_fmt("4238931234"), "42-389-31234")
        self.assertEqual(serve.api_fmt("15129217480000"), "15-129-21748-00-00")
        self.assertEqual(serve.nice("XTO ENERGY INC."), "XTO Energy Inc.")
        self.assertEqual(serve.nice("LORENZO (AUSTIN CHALK)"), "Lorenzo (Austin Chalk)")
        self.assertEqual(serve.nice("Avalanche Oil & Gas LLC"), "Avalanche Oil & Gas LLC")
        self.assertEqual(serve.dms(31.416727, "N", "S"), "31°25′00.2″N")
        self.assertEqual(serve.dms(31.4, "N", "S"), "31°24′00.0″N")
        self.assertEqual(serve.dms(-103.5, "E", "W"), "103°30′00.0″W")
        self.assertAlmostEqual(serve.distance_m(31.4, -103.5, 31.4001, -103.5), 11.1, delta=0.2)
        self.assertEqual(serve.bearing(31.4, -103.5, 31.5, -103.5), "N")


class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.link, cls.counts = build_fixture(cls.tmp.name)
        cls.site = serve.make_site(str(cls.link), str(SERVER / "static"), str(REPO / "src" / "pages" / "guides"))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def get(self, path):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            r = urllib.request.build_opener(NoRedirect).open(self.base + path)
            return r.status, r.read().decode(errors="replace"), r.headers
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode(errors="replace"), err.headers

    def check(self, path, body, indexable):
        p = Page()
        p.feed(body)
        self.assertEqual(p.errors, [], path)
        self.assertEqual(p.stack, [], f"{path}: unclosed {p.stack}")
        self.assertEqual(p.h1, 1, path)
        self.assertTrue(20 <= len(p.title) <= 72, f"{path}: title {len(p.title)}: {p.title}")
        self.assertTrue(50 <= len(p.meta.get("description", "")) <= 175, f"{path}: description {p.meta.get('description')!r}")
        self.assertIn(serve.APP, body)
        self.assertIn("not affiliated", body)
        self.assertTrue(p.canonical and p.canonical.startswith(serve.HOST), path)
        self.assertEqual(p.meta["robots"].startswith("index"), indexable, f"{path}: {p.meta['robots']}")
        for block in p.ld:
            json.loads(block)
        return p

    def test_build_counts(self):
        self.assertEqual(self.counts["states"], 2)
        self.assertEqual(self.counts["wells"], 18)
        db = sqlite3.connect(self.link)
        self.assertEqual(db.execute("SELECT wells, active, permitted, plugged FROM counties WHERE state='TX' AND slug='reeves-county'").fetchone(),
                         (14, 8.0, 3.0, 2.0))
        self.assertEqual(db.execute("SELECT name, wells FROM operators WHERE state='TX' AND slug='devon-energy-production-co-l-p'").fetchone(),
                         ("DEVON ENERGY PRODUCTION CO, L.P.", 16))
        # A lease needs 2 wells sharing a name in a county: University 7-21 (11) and Jones Ranch (3); Smith and Lone don't.
        self.assertEqual({r[0] for r in db.execute("SELECT slug FROM leases")}, {"university-7-21", "jones-ranch"})
        self.assertEqual(db.execute("SELECT operator, field FROM leases WHERE slug='university-7-21'").fetchone(),
                         ("DEVON ENERGY PRODUCTION CO, L.P.", "PHANTOM (WOLFCAMP)"))
        db.close()

    def test_crawl_every_linked_page(self):
        seen, queue = set(), ["/"]
        while queue:
            path = queue.pop()
            if path in seen:
                continue
            seen.add(path)
            code, body, _ = self.get(path)
            self.assertEqual(code, 200, path)
            # Not indexed: plugged wells, operators and counties under 10 wells, later list pages.
            indexable = not ("?page=" in path or path.endswith(("/4238940000/", "/4238931210/"))
                             or path in ("/tx/operator/tiny-oil-llc/", "/tx/ward-county/", "/nd/mckenzie-county/",
                                         "/nd/operator/hess-bakken-investments-ii-llc/"))
            p = self.check(path, body, indexable)
            for link in p.links:
                if link.startswith("/") and not link.startswith("/search"):
                    if link.endswith((".css", ".png", ".svg")):
                        self.assertEqual(self.get(link)[0], 200, link)
                    else:
                        queue.append(link)
                elif link.startswith("http"):
                    self.assertTrue(link.startswith("https://"), link)
        for must in ("/tx/", "/tx/reeves-county/", "/tx/operator/devon-energy-production-co-l-p/",
                     "/tx/operator/devon-energy-production-co-l-p/reeves-county/", "/tx/lease/reeves-county/university-7-21/",
                     "/tx/well/4238931200/", "/nd/well/3305300001/"):
            self.assertIn(must, seen)
        # Operator-in-county pages need 10 wells: Devon has 3 in Ward, so no page.
        self.assertNotIn("/tx/operator/devon-energy-production-co-l-p/ward-county/", seen)

    def test_well_page(self):
        code, body, _ = self.get("/tx/well/4238931200/")
        self.assertEqual(code, 200)
        for text in ("University 7-21 1H, API 42-389-31200: location and directions", "an active oil well operated by Devon Energy Production Co, L.P.",
                     "31.400000, -103.500000", "https://maps.apple.com/?daddr=31.400000,-103.500000",
                     "https://www.google.com/maps/dir/?api=1&amp;destination=31.400000,-103.500000", "Other wells on this pad",
                     "A-123 UNIVERSITY LANDS, Blk 7, Sec 21", "Phantom (Wolfcamp)", "Railroad Commission of Texas", "as of December 17, 2026"):
            self.assertIn(text, body)
        # Plugged wells are served but not indexed.
        code, body, _ = self.get("/tx/well/4238940000/")
        self.assertEqual(code, 200)
        self.assertIn('content="noindex,follow"', body)

    def test_redirects_and_404s(self):
        self.assertEqual(self.get("/tx")[0], 301)
        self.assertEqual(self.get("/tx/reeves-county")[2]["Location"], "/tx/reeves-county/")
        for bad in ("/zz/", "/tx/nowhere-county/", "/tx/well/4200000000/", "/tx/operator/nobody/",
                    "/tx/operator/devon-energy-production-co-l-p/ward-county/", "/tx/lease/reeves-county/smith/",
                    "/tx/operator/devon-energy-production-co-l-p/reeves-county/?page=2", "/../../etc/passwd", "/style.css/../serve.py"):
            self.assertEqual(self.get(bad)[0], 404, bad)

    def test_search(self):
        for q, where in (("42-389-31200", "/tx/well/4238931200/"), ("4238931200", "/tx/well/4238931200/"),
                         ("38931200", "/tx/well/4238931200/"), ("33-053-00001", "/nd/well/3305300001/")):
            code, _, h = self.get("/search?q=" + q)
            self.assertEqual((code, h["Location"]), (302, where), q)
        code, body, _ = self.get("/search?q=devon")
        self.assertIn("/tx/operator/devon-energy-production-co-l-p/", body)
        code, body, _ = self.get("/search?q=univers")
        self.assertIn("/tx/lease/reeves-county/university-7-21/", body)
        code, body, _ = self.get("/search?q=4299999999")
        self.assertIn("No well with that API number", body)
        code, body, _ = self.get("/search?q=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script>alert", body)

    def test_sitemaps(self):
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        files = [x.text for x in ET.fromstring(self.get("/sitemap.xml")[1]).iter(ns + "loc")]
        self.assertEqual([f.rsplit("/", 1)[1] for f in files], ["hubs.xml", "operators-1.xml", "leases-1.xml", "wells-1.xml"])
        urls = []
        for f in files:
            code, xml, _ = self.get(f[len(serve.HOST):])
            self.assertEqual(code, 200, f)
            urls += [x.text[len(serve.HOST):] for x in ET.fromstring(xml).iter(ns + "loc")]
        self.assertEqual(len(urls), len(set(urls)))
        for u in urls:
            code, body, _ = self.get(u)
            self.assertEqual(code, 200, u)
            self.assertIn('content="index,follow', body, u)   # only indexable pages are listed
        self.assertNotIn("/tx/well/4238940000/", urls)        # plugged
        self.assertNotIn("/tx/operator/tiny-oil-llc/", urls)  # 1 well
        self.assertIn("/tx/well/4238931299/", urls)           # shut in counts as live
        self.assertEqual(self.get("/sitemaps/wells-2.xml")[0], 404)
        self.assertIn("Sitemap: " + serve.HOST + "/sitemap.xml", self.get("/robots.txt")[1])
        self.assertEqual(self.get(f"/{serve.INDEXNOW_KEY}.txt")[1], serve.INDEXNOW_KEY)
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertIn("/tx/", self.get("/llms.txt")[1])

    def test_no_data_yet_is_503(self):
        real = serve.SITE_OBJ.data
        serve.SITE_OBJ.data = serve.Data(Path(self.tmp.name) / "missing.sqlite")
        try:
            code, body, _ = self.get("/")
            self.assertEqual(code, 503)
            self.assertIn("being updated", body)
        finally:
            serve.SITE_OBJ.data = real
        self.assertEqual(self.get("/")[0], 200)

if __name__ == "__main__":
    unittest.main()
