#!/usr/bin/env python3
"""Sync the house map with the Chrome bookmark folder "bol".

Run:  python3 update.py

- Reads bookmarks from the first Chrome profile with a "bol" folder
  (falls back to any profile that has a folder called "bol").
- New listing URLs are fetched; price, size, plot, rooms, year, energy label and
  monthly cost are parsed from the page text.
- Address is geocoded (OpenStreetMap Nominatim) and car + bike times to the
  destination are computed (OSRM via routing.openstreetmap.de, free-flow traffic).
- Pros/cons are generated automatically for new houses. Hand-written pros/cons in
  houses.json ("curated": true) are never overwritten.
- Bookmarks you remove are marked "removed" and hidden on the map (not deleted).
- Writes houses.json (the data store) and houses.js (what index.html loads).
"""
import html
import json
import os
import subprocess
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "houses.json"
JS_OUT = HERE / "houses.js"
CHROME = Path.home() / "Library/Application Support/Google/Chrome"
# Optional: export CHROME_ACCOUNT=you@example.com to prefer that profile.
# Otherwise the first profile that has a "bol" folder is used.
ACCOUNT = os.environ.get("CHROME_ACCOUNT", "")
FOLDER = "bol"
DEST = {"name": "Katrinebjergvej 115, 8200 Aarhus N", "lat": 56.17438, "lon": 10.183658}
UA_BROWSER = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
UA_API = "house-map-script/1.0"
BUDGET = int(os.environ.get("HOUSE_BUDGET", "0"))  # optional: export HOUSE_BUDGET=<max price in kr>


# ---------------------------------------------------------------- bookmarks
def bookmark_files():
    profiles = []
    for prefs in CHROME.glob("*/Preferences"):
        try:
            p = json.loads(prefs.read_text())
        except Exception:
            continue
        emails = [a.get("email") for a in p.get("account_info", [])]
        profiles.append((ACCOUNT in emails and len(emails) == 1, ACCOUNT in emails, prefs.parent))
    profiles.sort(key=lambda t: (not t[0], not t[1]))
    for _, _, d in profiles:
        for name in ("AccountBookmarks", "Bookmarks"):
            f = d / name
            if f.exists():
                yield f


def read_bol_folder():
    for f in bookmark_files():
        try:
            b = json.loads(f.read_text())
        except Exception:
            continue
        found = []

        def walk(n):
            if n.get("type") == "folder":
                if n.get("name", "").strip().lower() == FOLDER:
                    for c in n.get("children", []):
                        if c.get("type") == "url":
                            found.append({"url": c["url"], "title": c.get("name", "")})
                        elif c.get("type") == "folder":  # sub-folders too
                            for cc in c.get("children", []):
                                if cc.get("type") == "url":
                                    found.append({"url": cc["url"], "title": cc.get("name", "")})
                for c in n.get("children", []):
                    walk(c)

        for r in b.get("roots", {}).values():
            if isinstance(r, dict):
                walk(r)
        if found:
            print(f"Bookmarks: {len(found)} in '{FOLDER}' ({f.parent.name}/{f.name})")
            return found
    sys.exit(f"No bookmark folder named '{FOLDER}' found.")


def is_search_page(url):
    return any(k in url.lower() for k in ("soegeresultat", "search", "soeg?", "/soeg/", "boligsoegning"))


# ---------------------------------------------------------------- parsing
def get(url, ua=UA_BROWSER, tries=2):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Language": "da,en"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(2)


def page_text(raw):
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", "\n", raw)
    t = html.unescape(raw)
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n", t))


def num(s):
    return int(re.sub(r"[^\d]", "", s)) if s and re.search(r"\d", s) else None


def first(patterns, text, conv=num):
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            v = conv(m.group(1))
            if v:
                return v
    return None


def parse_listing(url, title):
    raw = get(url)
    t = page_text(raw)
    meta = " ".join(html.unescape(m) for m in re.findall(r'<meta[^>]+content="([^"]+)"', raw))
    both = t + "\n" + meta
    sep = r"[\s:\t]*"
    f = {
        "price": first([rf"Kontantpris{sep}([\d.]+)\s*kr", rf"\nPris{sep}([\d.]+)\s*kr", r"([\d]\.\d{3}\.\d{3})\s*kr"], both),
        "size": first([rf"Boligareal{sep}(\d+)\s*m", r"(\d{2,3})\s*m²"], both),
        "plot": first([rf"Grundareal{sep}(\d[\d.]*)\s*m"], both),
        "basement": first([rf"Kælderareal{sep}(\d+)\s*m"], both),
        "rooms": first([rf"Værelser(?: inkl\. stuer)?{sep}(\d+)", rf"\nRum{sep}(\d+)", r"(\d+)\s*rum\b", r"(\d+)\s*værelser"], both),
        "year": first([rf"Bygge-/ombygningsår{sep}(\d{{4}}(?:/\d{{4}})?)", rf"Byggeår{sep}(\d{{4}})"], both, conv=lambda s: s),
        "energy": first([rf"Energimærke{sep}([A-G](?:20\d\d|\d{{4}}|\+*)?)\b"], both, conv=lambda s: s.upper()),
        "monthly": first([rf"Mdl\. ejerudgifter{sep}([\d.]+)", rf"(?<!ekskl\. )Ejerudg(?:ift|\.)?(?: pr\. md\.)?{sep}([\d.]+)"], both),
    }
    # address: from page title / bookmark title, postcode from the text or URL
    tl = re.search(r"<title>(.*?)</title>", raw, re.S)
    head = html.unescape(tl.group(1)).strip() if tl else title
    addr = re.split(r"\s+[–|-]\s+|\s+til salg", head, maxsplit=1, flags=re.I)[0].strip()
    if not re.search(r"\b\d{4}\b", addr):
        pc = re.search(r"/(\d{4})/", url) or re.search(r"\b([1-9]\d{3})\s+[A-ZÆØÅ][a-zæøå]+", t)
        if pc:
            addr = f"{addr}, {pc.group(1)}"
    f["address"] = addr
    desc = re.search(r'<meta[^>]+(?:name|property)="(?:og:)?description"[^>]+content="([^"]+)"', raw)
    f["blurb"] = html.unescape(desc.group(1)).strip()[:400] if desc else ""
    return {k: v for k, v in f.items() if v not in (None, "")}


# ---------------------------------------------------------------- geo
def geocode(address):
    q = urllib.parse.urlencode({"q": address, "format": "jsonv2", "limit": 1, "countrycodes": "dk"})
    r = json.loads(get(f"https://nominatim.openstreetmap.org/search?{q}", ua=UA_API))
    time.sleep(1.1)  # Nominatim usage policy: max 1 req/s
    if not r and "," in address:  # retry without the village part ("Vej 3, Landsby, 8870")
        parts = [p.strip() for p in address.split(",")]
        return geocode(f"{parts[0]}, {parts[-1]}") if len(parts) > 2 else None
    return (float(r[0]["lat"]), float(r[0]["lon"])) if r else None


def route(profile, lat, lon):
    u = (f"https://routing.openstreetmap.de/routed-{profile}/route/v1/driving/"
         f"{lon},{lat};{DEST['lon']},{DEST['lat']}?overview=false")
    r = json.loads(get(u, ua=UA_API))
    if r.get("code") != "Ok":
        return None
    leg = r["routes"][0]
    return {"min": round(leg["duration"] / 60), "km": round(leg["distance"] / 1000, 1)}


def route_shape(lat, lon, max_points=250):
    """Driving route as [[lat, lon], ...], thinned so it can be embedded in the page."""
    u = (f"https://routing.openstreetmap.de/routed-car/route/v1/driving/"
         f"{lon},{lat};{DEST['lon']},{DEST['lat']}?overview=full&geometries=geojson")
    r = json.loads(get(u, ua=UA_API))
    if r.get("code") != "Ok":
        return None
    pts = r["routes"][0]["geometry"]["coordinates"]
    step = max(1, len(pts) // max_points)
    pts = pts[::step] + ([pts[-1]] if (len(pts) - 1) % step else [])
    return [[round(y, 5), round(x, 5)] for x, y in pts]


# ---------------------------------------------------------------- pros/cons
def auto_pros_cons(h):
    pros, cons = [], []
    car = (h.get("travel") or {}).get("car")
    bike = (h.get("travel") or {}).get("bike")
    if car:
        if car["min"] <= 25:
            pros.append(f"Short drive to Katrinebjergvej: ~{car['min']} min ({car['km']} km)")
        elif car["min"] >= 40:
            cons.append(f"Long commute: ~{car['min']} min by car each way ({car['km']} km)")
    if bike and bike["min"] <= 45:
        pros.append(f"Bikeable to work: ~{bike['min']} min")
    p, s = h.get("price"), h.get("size")
    if p and s:
        ppm = round(p / s / 1000, 1)
        if ppm <= 11:
            pros.append(f"Cheap per m²: {ppm}k kr/m²")
        elif ppm >= 16:
            cons.append(f"Pricey per m²: {ppm}k kr/m²")
    if BUDGET and p and p > BUDGET:
        cons.append(f"Over budget ({p:,} kr vs {BUDGET:,})".replace(",", "."))
    if s:
        (pros if s >= 130 else cons if s < 100 else [])\
            .append(f"{'Spacious' if s >= 130 else 'Compact'}: {s} m²")
    if h.get("basement"):
        pros.append(f"Extra {h['basement']} m² basement")
    if h.get("plot"):
        if h["plot"] >= 1000:
            pros.append(f"Big plot: {h['plot']} m²")
        elif h["plot"] < 400:
            cons.append(f"Small plot: {h['plot']} m²")
    e = (h.get("energy") or "").upper()
    if e.startswith("A") or e == "B":
        pros.append(f"Good energy label {e} – low heating bills")
    elif e[:1] in ("D", "E", "F", "G"):
        cons.append(f"Weak energy label {e} – expect high heating bills / upgrades")
    y = str(h.get("year") or "")[:4]
    if y.isdigit() and int(y) < 1940 and "/" not in str(h.get("year")):
        cons.append(f"Old house (built {y}) – check condition report")
    if h.get("rooms") and h["rooms"] <= 3:
        cons.append(f"Only {h['rooms']} rooms")
    return pros, cons


# ---------------------------------------------------------------- main
def main():
    data = json.loads(DATA.read_text()) if DATA.exists() else {"destination": DEST, "houses": []}
    data["destination"] = DEST
    by_url = {h["url"]: h for h in data["houses"]}
    marks = read_bol_folder()
    live = set()
    added = 0
    for b in marks:
        url = b["url"]
        if is_search_page(url):  # saved searches are skipped (and not stored – the data is public)
            continue
        live.add(url)
        h = by_url.get(url)
        if h and h.get("lat"):
            h.pop("removed", None)
            continue
        print(f"+ new: {b['title'][:70]}")
        try:
            h = {"url": url, **parse_listing(url, b["title"])}
            ll = geocode(h["address"])
            if not ll:
                print(f"  ! could not geocode '{h['address']}' – add lat/lon in houses.json and rerun")
                h["lat"] = h["lon"] = None
            else:
                h["lat"], h["lon"] = ll
                h["travel"] = {"car": route("car", *ll), "bike": route("bike", *ll)}
            h["pros"], h["cons"] = auto_pros_cons(h)
            h["curated"] = False
            h["added"] = time.strftime("%Y-%m-%d")
        except Exception as e:
            print(f"  ! failed: {e}")
            continue
        by_url[url] = h
        data["houses"].append(h) if url not in [x["url"] for x in data["houses"]] else None
        added += 1
    for h in data["houses"]:
        if h["url"] not in live:
            h["removed"] = True
        elif not h.get("curated"):
            h["pros"], h["cons"] = auto_pros_cons(h)
        if h.get("lat") and not h.get("route") and not h.get("removed"):
            try:
                h["route"] = route_shape(h["lat"], h["lon"])
            except Exception as e:
                print(f"  ! route shape failed for {h.get('address')}: {e}")
    data["houses"] = list({h["url"]: h for h in data["houses"]}.values())
    data["updated"] = time.strftime("%Y-%m-%d %H:%M")
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    public = {k: v for k, v in data.items() if k != "searches"}  # keep saved searches/budget private
    public["houses"] = [h for h in data["houses"] if not h.get("removed")]
    JS_OUT.write_text("window.HOUSE_DATA = " + json.dumps(public, ensure_ascii=False) + ";\n")
    shown = sum(1 for h in data["houses"] if not h.get("removed") and h.get("lat"))
    print(f"Done: {added} new, {shown} on map. Open index.html")
    if (HERE / ".git").exists() and "--no-publish" not in sys.argv:
        publish()


def publish():
    """Commit houses.js/houses.json and push, so GitHub Pages updates."""
    git = lambda *a: subprocess.run(["git", "-C", str(HERE), *a], capture_output=True, text=True)
    if not git("remote").stdout.strip():
        return  # no GitHub remote set up: nothing to push
    git("add", "houses.js", "houses.json", "index.html", "update.py", "games.html", "games.js", "arena.html")
    if git("diff", "--cached", "--quiet").returncode == 0:
        print("Published site already up to date.")
        return
    git("commit", "-m", f"Update houses {time.strftime('%Y-%m-%d %H:%M')}")
    r = git("push")
    print("Pushed – the public site updates in ~1 minute." if r.returncode == 0 else f"Push failed:\n{r.stderr}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--parse":  # debug: python3 update.py --parse URL
        print(json.dumps(parse_listing(sys.argv[2], ""), ensure_ascii=False, indent=1))
    else:
        main()
