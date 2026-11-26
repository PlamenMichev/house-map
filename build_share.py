#!/usr/bin/env python3
"""Build share.html: a self-contained copy of index.html for the Claude share link.

The shared page can't load anything from other sites at view time, so this bundles
the house data, the driving routes, the Leaflet stylesheet and the map tiles
(OpenStreetMap, zoom 9-12, cached in tiles/) into one file.

Run after update.py:  python3 build_share.py
"""
import base64
import json
import math
import re
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TILES = HERE / "tiles"
UA = "house-map-script/1.0"
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
LEAFLET_CSS = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
LEAFLET_JS = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.js"
ZOOMS = range(9, 13)
BLANK = "data:image/gif;base64,R0lGODlhAQABAIAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def tile_xy(lat, lon, z):
    n = 2 ** z
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def main():
    data = json.loads((HERE / "houses.json").read_text())
    data.pop("searches", None)
    data["houses"] = [h for h in data["houses"] if not h.get("removed") and h.get("lat")]
    d = data["destination"]
    lats = [h["lat"] for h in data["houses"]] + [d["lat"]]
    lons = [h["lon"] for h in data["houses"]] + [d["lon"]]
    pad = 0.12
    s, n_, w, e = min(lats) - pad, max(lats) + pad, min(lons) - pad * 1.8, max(lons) + pad * 1.8

    TILES.mkdir(exist_ok=True)
    tiles, fetched = {}, 0
    for z in ZOOMS:
        x0, y0 = tile_xy(n_, w, z)
        x1, y1 = tile_xy(s, e, z)
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                f = TILES / f"{z}_{x}_{y}.png"
                if not f.exists():
                    f.write_bytes(fetch(TILE_URL.format(z=z, x=x, y=y)))
                    fetched += 1
                    time.sleep(0.1)
                tiles[f"{z}/{x}/{y}"] = "data:image/png;base64," + base64.b64encode(f.read_bytes()).decode()
    print(f"Tiles: {len(tiles)} ({fetched} downloaded)")

    css_file = TILES / "leaflet.css"
    if not css_file.exists():
        css_file.write_bytes(fetch(LEAFLET_CSS))
    css = css_file.read_text()

    page = (HERE / "index.html").read_text()
    page = re.sub(r"(?is)<!doctype html>|</?html[^>]*>|</?head>|</?body>|<meta charset[^>]*>|<meta name=\"viewport\"[^>]*>", "", page)
    page = page.replace('<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">', f"<style>{css}</style>")
    page = page.replace('<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>', f'<script src="{LEAFLET_JS}"></script>')
    payload = {"minZoom": min(ZOOMS), "maxZoom": max(ZOOMS), "bounds": [[s, w], [n_, e]], "blank": BLANK, "tiles": tiles}
    page = page.replace('<script src="houses.js"></script>',
                        "<script>window.HOUSE_DATA = " + json.dumps(data, ensure_ascii=False) +
                        ";\nwindow.MAP_TILES = " + json.dumps(payload) + ";</script>")
    assert "houses.js" not in page and "unpkg.com" not in page
    out = HERE / "share.html"
    out.write_text(page.strip() + "\n")
    print(f"Wrote {out.name}: {out.stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
