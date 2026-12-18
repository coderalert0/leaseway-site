#!/usr/bin/env python3
"""Builds the data behind Leaseway's state, county, operator, lease and well pages (serve.py) from the app's own
well packs: the same files the app downloads, published nightly by the pack server (coderalert0/leaseway-app,
pipeline/server). Python 3 standard library only.

    python3 -I server/build_data.py --packs /srv/leaseway/publish/v1 --data /srv/leaseway-pages/data

Inflates each state's pack listed in manifest.json, copies its wells into one SQLite file with the slugs and indexes the
pages need, adds the county, operator, operator-in-county and lease summaries, writes pages-<UTC stamp>.sqlite, then
points current.sqlite at it (relative symlink swapped atomically; the web container reopens by itself). Keeps only the current build
(about 1.4 GB for 3.3 million wells; an open connection keeps a replaced file readable until it closes).
Runs daily after the nightly pack run (leaseway-pages-refresh.timer).
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
import zlib
from datetime import datetime, timezone
from pathlib import Path

LIVE = ("active", "permitted", "drilling", "shutIn")
STATUSES = ("active", "permitted", "drilling", "shutIn", "plugged", "dry", "cancelled", "unknown")
MIN_PAGE = 10      # wells an operator, county or operator-in-county needs for an indexed page
MIN_LEASE = 2      # wells sharing a name in a county before it gets a lease page

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE states (code TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, wells INTEGER, data_as_of TEXT, sources TEXT,
    pack_built TEXT, active INTEGER, permitted INTEGER, drilling INTEGER, shutIn INTEGER, plugged INTEGER, dry INTEGER,
    cancelled INTEGER, unknown INTEGER, counties INTEGER, operators INTEGER);
CREATE TABLE wells (state TEXT, id INTEGER, api TEXT, name TEXT, number TEXT, operator TEXT, status TEXT, statusRaw TEXT,
    type TEXT, county TEXT, location TEXT, lat REAL, lon REAL, field TEXT, spud TEXT, updated TEXT,
    county_slug TEXT, op_slug TEXT, lease_slug TEXT);
"""


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower().replace("&", " and ")).strip("-")


def county_slug(county):
    s = slugify(county)
    return f"{s}-county" if s else ""


def inflate(src, dst):
    d = zlib.decompressobj(-15)
    with open(src, "rb") as f, open(dst, "wb") as o:
        while chunk := f.read(1 << 20):
            o.write(d.decompress(chunk))
        o.write(d.flush())


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


def load_state(db, state, pack_file, tmpdir):
    """Copies one state's wells into the build. pack_file may be the .deflate the app downloads or a plain .sqlite."""
    if str(pack_file).endswith(".deflate"):
        raw = Path(tmpdir) / f"{state['code']}.sqlite"
        inflate(pack_file, raw)
    else:
        raw = Path(pack_file)
    db.execute("ATTACH DATABASE ? AS pack", (f"file:{raw}?mode=ro",))
    meta = dict(db.execute("SELECT key, value FROM pack.meta").fetchall())
    code = state["code"]
    db.execute("""INSERT INTO wells SELECT ?, id, api, name, number, operator, status, statusRaw, type, county, location,
        lat, lon, field, spud, updated, county_slug(county), slugify(operator),
        CASE WHEN name <> '' THEN slugify(name) ELSE '' END FROM pack.wells""", (code,))
    n = db.execute("SELECT count(*) FROM pack.wells").fetchone()[0]
    db.commit()
    db.execute("DETACH DATABASE pack")
    if raw != Path(pack_file):
        raw.unlink()
    return n, meta


def summarize(db):
    """County, operator, operator-in-county and lease summaries, from the wells table."""
    counts = ", ".join(f"total(status = '{s}') AS {s}" for s in STATUSES)
    db.executescript(f"""
    CREATE INDEX w_api ON wells(state, api);
    CREATE INDEX w_api8 ON wells(substr(api, 3, 8));
    CREATE INDEX w_county ON wells(state, county_slug, status);
    CREATE INDEX w_op ON wells(state, op_slug, county_slug);
    CREATE INDEX w_lease ON wells(state, county_slug, lease_slug);
    CREATE INDEX w_lat ON wells(state, lat, lon);   -- the lon test runs on the index: only nearby rows are read

    CREATE TABLE counties AS SELECT state, county_slug AS slug, max(county) AS name, count(*) AS wells, {counts},
        count(DISTINCT op_slug) AS operators, max(spud) AS newest_spud
        FROM wells WHERE county_slug <> '' GROUP BY state, county_slug;
    CREATE UNIQUE INDEX c_pk ON counties(state, slug);

    CREATE TABLE operators AS SELECT state, op_slug AS slug, count(*) AS wells, {counts},
        count(DISTINCT county_slug) AS counties FROM wells WHERE op_slug <> '' GROUP BY state, op_slug;
    CREATE UNIQUE INDEX o_pk ON operators(state, slug);
    ALTER TABLE operators ADD COLUMN name TEXT;
    UPDATE operators SET name = (SELECT operator FROM wells w WHERE w.state = operators.state AND w.op_slug = operators.slug
        GROUP BY operator ORDER BY count(*) DESC LIMIT 1);

    CREATE TABLE op_counties AS SELECT state, op_slug, county_slug, count(*) AS wells, {counts}
        FROM wells WHERE op_slug <> '' AND county_slug <> '' GROUP BY state, op_slug, county_slug;
    CREATE UNIQUE INDEX oc_pk ON op_counties(state, op_slug, county_slug);
    CREATE INDEX oc_county ON op_counties(state, county_slug, wells);

    CREATE TABLE leases AS SELECT state, county_slug, lease_slug AS slug, max(name) AS name, count(*) AS wells, {counts},
        avg(lat) AS lat, avg(lon) AS lon, count(DISTINCT op_slug) AS operators
        FROM wells WHERE lease_slug <> '' AND county_slug <> '' GROUP BY state, county_slug, lease_slug
        HAVING count(*) >= {MIN_LEASE};
    CREATE UNIQUE INDEX l_pk ON leases(state, county_slug, slug);
    ALTER TABLE leases ADD COLUMN operator TEXT;
    ALTER TABLE leases ADD COLUMN op_slug TEXT;
    ALTER TABLE leases ADD COLUMN field TEXT;
    """)
    # Most common operator and field per lease, in SQL (a Python dict of every name group would not fit the memory cap).
    db.executescript("""
    CREATE TEMP TABLE lease_ops AS SELECT state, county_slug, lease_slug, operator, op_slug, field, count(*) AS n FROM wells
        WHERE lease_slug <> '' AND county_slug <> '' GROUP BY state, county_slug, lease_slug, operator, field;
    CREATE TEMP TABLE lease_best AS SELECT state, county_slug, lease_slug, operator, op_slug, field FROM (
        SELECT *, row_number() OVER (PARTITION BY state, county_slug, lease_slug ORDER BY n DESC, operator, field) AS rn
        FROM lease_ops) WHERE rn = 1;
    CREATE INDEX temp.lb_pk ON lease_best(state, county_slug, lease_slug);
    UPDATE leases SET operator = b.operator, op_slug = b.op_slug, field = b.field FROM lease_best b
        WHERE b.state = leases.state AND b.county_slug = leases.county_slug AND b.lease_slug = leases.slug;
    DROP TABLE lease_ops;
    DROP TABLE lease_best;
    """)
    db.execute("CREATE INDEX l_op ON leases(state, op_slug, county_slug, wells)")
    db.execute("CREATE INDEX l_county ON leases(state, county_slug, wells)")
    db.commit()


def build(packs_dir, out_file, only=None):
    manifest = json.loads((Path(packs_dir) / "manifest.json").read_text())
    db = sqlite3.connect(out_file)
    db.create_function("slugify", 1, slugify, deterministic=True)
    db.create_function("county_slug", 1, county_slug, deterministic=True)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA cache_size=-65536")
    db.executescript(SCHEMA)
    with tempfile.TemporaryDirectory(dir=Path(out_file).parent) as tmp:
        for st in manifest["states"]:
            if only and st["code"] not in only:
                continue
            pack = Path(packs_dir) / st["pack"]["path"]
            n, meta = load_state(db, st, pack, tmp)
            db.execute("INSERT INTO states (code, slug, name, wells, data_as_of, sources, pack_built) VALUES (?,?,?,?,?,?,?)",
                       (st["code"], st["code"].lower(), st["name"], n, st.get("dataAsOf") or meta.get("dataAsOf", ""),
                        json.dumps(st.get("sources") or json.loads(meta.get("sources", "[]"))), meta.get("built", "")))
            log(f"{st['code']}: {n:,} wells")
    summarize(db)
    for s in STATUSES:
        db.execute(f"UPDATE states SET {s} = (SELECT count(*) FROM wells WHERE wells.state = states.code AND status = ?)", (s,))
    db.execute("UPDATE states SET counties = (SELECT count(*) FROM counties c WHERE c.state = states.code), "
               "operators = (SELECT count(*) FROM operators o WHERE o.state = states.code AND o.wells >= ?)", (MIN_PAGE,))
    live = ", ".join(f"'{s}'" for s in LIVE)
    sitemap_counts = {   # what serve.py lists in its sitemaps (indexed pages only), counted once here
        "sitemap_operators": db.execute(f"SELECT (SELECT count(*) FROM operators WHERE wells >= {MIN_PAGE}) + "
                                        f"(SELECT count(*) FROM op_counties WHERE wells >= {MIN_PAGE})").fetchone()[0],
        "sitemap_leases": db.execute("SELECT count(*) FROM leases WHERE active + permitted + drilling + shutIn > 0").fetchone()[0],
        "sitemap_wells": db.execute(f"SELECT count(*) FROM (SELECT DISTINCT state, api FROM wells WHERE api <> '' AND status IN ({live}))").fetchone()[0],
    }
    db.executemany("INSERT INTO meta VALUES (?,?)", [("built", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
                                                     ("manifest_generated", manifest.get("generated", ""))]
                   + [(k, str(v)) for k, v in sitemap_counts.items()])
    db.commit()
    counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("states", "wells", "counties", "operators", "leases")}
    db.close()
    return counts


def publish(data_dir, new_file, keep=1):
    link = data_dir / "current.sqlite"
    tmp = data_dir / "current.sqlite.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(new_file.name)
    os.replace(tmp, link)
    for old in sorted(data_dir.glob("pages-*.sqlite"))[:-keep]:
        old.unlink()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--packs", default="/srv/leaseway/publish/v1", help="folder with manifest.json and packs/")
    ap.add_argument("--data", default="/srv/leaseway-pages/data")
    ap.add_argument("--states", nargs="*", help="only these state codes (default: every state in the manifest)")
    args = ap.parse_args()
    data = Path(args.data)
    data.mkdir(parents=True, exist_ok=True)
    out = data / f"pages-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.sqlite"
    work = out.with_suffix(".building")
    for stale in data.glob("pages-*.building"):   # left by a run that was stopped part way (written without a journal)
        stale.unlink()
    counts = build(args.packs, work, set(args.states or []))
    if counts["wells"] < 1000:
        log(f"refusing to publish: too little data {counts}")
        work.unlink()
        sys.exit(2)
    os.replace(work, out)
    publish(data, out)
    log(f"published {out.name}: {counts}")


if __name__ == "__main__":
    main()
