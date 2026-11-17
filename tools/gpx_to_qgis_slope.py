#!/usr/bin/env python3
"""Merges all GPX tracks of one or more folders into ONE GeoJSON network for QGIS,
split into short sections, each with its slope and a slope class.

Output (next to each other, same base name):
  <out>.geojson  LineStrings with attributes:
                   gebiet     folder the GPX file comes from
                   track      name of the GPX file
                   slope_pct  signed slope in % (+ = uphill in recording direction)
                   abs_slope  absolute slope in %
                   klasse     "flach" | "mittel" | "steil" | "keine Höhe"
                   length_m   section length in metres
                   speed_kmh  assumed driving speed for the slope class
                   time_min   driving time for the section in minutes
  <out>.qml      QGIS style (green / yellow / red), loaded automatically
                 by QGIS when the GeoJSON is opened.
  <out>-pois.geojson  POIs from gpx-source/points-of-interests.gpx (start/end
                 points for routing).
  <out>-fahrzeiten.csv  Driving time + distance between all POI pairs along
                 the network (fastest route, ";"-separated, decimal comma
                 for Excel). POIs are attached to the nearest network point.

Network: GPX tracks don't share points exactly at junctions. Every track end
is therefore connected to the nearest point of another track within --snap m
(a short connector is added), so QGIS can route across tracks with a
topology tolerance of 0 (Processing > Network analysis > Shortest path,
path type "Fastest", speed field "speed_kmh"; the result's "cost" is in hours).

Slope is measured like in the app (app.js): smoothed over a ±30 m window
(GPS elevations are noisy), then averaged per section (default ≥ 5 m,
--segment). Line width shrinks when zooming out (WIDTH_EXPR).

Usage (from the project folder):
  python3 tools/gpx_to_qgis_slope.py gpx-source/Dopotta-Optimized
  python3 tools/gpx_to_qgis_slope.py gpx-source/Dopotta-Optimized --flat 4 --steep 8 -o qgis/dopotta
  python3 tools/gpx_to_qgis_slope.py gpx-source/*-Optimized -o qgis/optimized-slope
"""

import argparse
import csv
import heapq
import html
import json
import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

NS = {"g": "http://www.topografix.com/GPX/1/1"}
WINDOW_M = 60    # slope window (±30 m), same as SLOPE_WINDOW_M in app.js
SEGMENT_M = 5    # default min. section length (app.js uses 25 m)
SNAP_M = 15      # connect track ends to other tracks within this distance
SPEEDS = {"flach": 18, "mittel": 12, "steil": 7, "keine Höhe": 12}  # km/h
POIS = Path(__file__).resolve().parent.parent / "gpx-source" / "points-of-interests.gpx"

# Line width in mm depending on map scale: 1.2 mm when zoomed in (≤ 1:4000),
# thinner when zooming out, never below 0.15 mm.
WIDTH_EXPR = "clamp(0.15, 5000 / @map_scale, 1.2)"

COLORS = {  # QGIS "r,g,b,a"
    "flach": "46,170,60,255",
    "mittel": "240,200,0,255",
    "steil": "220,30,30,255",
    "keine Höhe": "150,150,150,255",
}


def haversine(a, b):
    r = 6371000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def read_tracks(path):
    root = ET.parse(path).getroot()
    for seg in root.iterfind(".//g:trkseg", NS):
        pts = []
        for pt in seg.iterfind("g:trkpt", NS):
            ele = pt.find("g:ele", NS)
            pts.append((float(pt.get("lat")), float(pt.get("lon")),
                        float(ele.text) if ele is not None and ele.text else None))
        if len(pts) >= 2:
            yield pts


def read_pois(path):
    if not path.exists():
        return []
    root = ET.parse(path).getroot()
    return [{"type": "Feature",
             "properties": {"name": (w.findtext("g:name", "", NS) or "").strip()},
             "geometry": {"type": "Point", "coordinates": [float(w.get("lon")), float(w.get("lat"))]}}
            for w in root.iterfind("g:wpt", NS)]


def snap_ends(tracks, tol):
    """Extends each track end to the nearest vertex of another track (≤ tol m),
    so junctions share identical coordinates. Returns the number of connectors."""
    cell = tol / 111000 * 2  # grid cell in degrees (generous, lon shrinks with lat)
    grid = {}
    for ti, (_, _, pts) in enumerate(tracks):
        for p in pts:
            grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append((ti, p))
    added = 0
    for ti, (_, _, pts) in enumerate(tracks):
        new_ends = []
        for end in (pts[0], pts[-1]):
            cx, cy = int(end[0] // cell), int(end[1] // cell)
            best = min(((haversine(end, p), p) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                        for tj, p in grid.get((cx + dx, cy + dy), []) if tj != ti),
                       default=(None, None), key=lambda x: x[0])
            new_ends.append(best[1] if best[0] is not None and best[0] <= tol else None)
        first, last = new_ends
        # take only the position of the other track, keep our own elevation:
        # GPS elevations of two recordings differ by metres -> fake slopes
        if first and first[:2] != pts[0][:2]:
            pts.insert(0, (*first[:2], pts[0][2]))
            added += 1
        if last and last[:2] != pts[-1][:2]:
            pts.append((*last[:2], pts[-1][2]))
            added += 1
    return added


def slopes(cum, ele):
    n, half, out = len(cum), WINDOW_M / 2, []
    a = b = 0
    for i in range(n):
        while cum[i] - cum[a] > half:
            a += 1
        while b < n - 1 and cum[b + 1] - cum[i] <= half:
            b += 1
        d = cum[b] - cum[a]
        out.append((ele[b] - ele[a]) / d * 100 if d > 5 else 0.0)
    return out


def classify(pct, flat, steep):
    a = abs(pct)
    return "flach" if a < flat else "mittel" if a < steep else "steil"


def sections(area, name, pts, flat, steep, seg_m, speeds):
    cum = [0.0]
    for p, q in zip(pts, pts[1:]):
        cum.append(cum[-1] + haversine(p, q))
    has_ele = all(p[2] is not None for p in pts)
    s = slopes(cum, [p[2] for p in pts]) if has_ele else None

    start = 0
    for i in range(1, len(pts)):
        if cum[i] - cum[start] < seg_m and i < len(pts) - 1:
            continue
        props = {"gebiet": area, "track": name, "length_m": round(cum[i] - cum[start], 1)}
        if s:
            pct = sum(s[start:i + 1]) / (i - start + 1)
            props.update(slope_pct=round(pct, 1), abs_slope=round(abs(pct), 1),
                         klasse=classify(pct, flat, steep))
        else:
            props.update(slope_pct=None, abs_slope=None, klasse="keine Höhe")
        v = speeds[props["klasse"]]
        props.update(speed_kmh=v, time_min=round(props["length_m"] / 1000 / v * 60, 3))
        yield {
            "type": "Feature",
            "properties": props,
            "geometry": {"type": "LineString",
                         "coordinates": [[p[1], p[0]] + ([p[2]] if p[2] is not None else [])
                                         for p in pts[start:i + 1]]},
        }
        start = i


def qml(flat, steep):
    labels = {"flach": f"flach (< {flat} %)", "mittel": f"mittel ({flat}–{steep} %)",
              "steil": f"steil (≥ {steep} %)", "keine Höhe": "keine Höhendaten"}
    cats = "".join(f'<category render="true" symbol="{i}" value="{k}" label="{html.escape(labels[k])}"/>'
                   for i, k in enumerate(COLORS))
    syms = "".join(
        f'<symbol type="line" name="{i}" alpha="1" clip_to_extent="1" force_rhr="0">'
        f'<layer class="SimpleLine" enabled="1" locked="0" pass="0">'
        f'<Option type="Map">'
        f'<Option name="line_color" type="QString" value="{c}"/>'
        f'<Option name="line_width" type="QString" value="1.2"/>'
        f'<Option name="line_width_unit" type="QString" value="MM"/>'
        f'<Option name="capstyle" type="QString" value="round"/>'
        f'<Option name="joinstyle" type="QString" value="round"/>'
        f'</Option>'
        f'<data_defined_properties><Option type="Map">'
        f'<Option name="name" type="QString" value=""/>'
        f'<Option name="properties" type="Map">'
        f'<Option name="outlineWidth" type="Map">'
        f'<Option name="active" type="bool" value="true"/>'
        f'<Option name="expression" type="QString" value="{html.escape(WIDTH_EXPR)}"/>'
        f'<Option name="type" type="int" value="3"/>'
        f'</Option></Option>'
        f'<Option name="type" type="QString" value="collection"/>'
        f'</Option></data_defined_properties>'
        f'</layer></symbol>'
        for i, c in enumerate(COLORS.values()))
    return ('<!DOCTYPE qgis PUBLIC \'http://mrcc.com/qgis.dtd\' \'SYSTEM\'>\n'
            '<qgis version="3.34" styleCategories="Symbology">\n'
            '<renderer-v2 type="categorizedSymbol" attr="klasse" enableorderby="0" '
            'forceraster="0" symbollevels="0">\n'
            f'<categories>{cats}</categories>\n<symbols>{syms}</symbols>\n'
            '</renderer-v2>\n</qgis>\n')


def travel_times(features, pois):
    """Fastest route (Dijkstra) between all POI pairs -> [(from, to, km, min)]."""
    graph = {}
    for f in features:
        coords = [tuple(c[:2]) for c in f["geometry"]["coordinates"]]
        v = f["properties"]["speed_kmh"]
        for a, b in zip(coords, coords[1:]):
            d = haversine(a[::-1], b[::-1])
            t = d / 1000 / v * 60
            graph.setdefault(a, []).append((b, t, d))
            graph.setdefault(b, []).append((a, t, d))

    def nearest(lonlat):
        return min(graph, key=lambda n: haversine(n[::-1], lonlat[::-1]))

    nodes = [(p["properties"]["name"], nearest(tuple(p["geometry"]["coordinates"]))) for p in pois]
    rows = []
    for name, start in nodes:
        best = {start: (0.0, 0.0)}
        queue = [(0.0, 0.0, start)]
        while queue:
            t, d, n = heapq.heappop(queue)
            if best[n][0] < t:
                continue
            for m, dt, dd in graph[n]:
                if m not in best or t + dt < best[m][0]:
                    best[m] = (t + dt, d + dd)
                    heapq.heappush(queue, (t + dt, d + dd, m))
        for other, target in nodes:
            if other != name and target in best:
                t, d = best[target]
                rows.append((name, other, d / 1000, t))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folders", type=Path, nargs="+", help="folder(s) with GPX files (searched recursively)")
    ap.add_argument("-o", "--out", type=Path, help="output path without extension "
                    "(default: qgis/<folder name>-slope, or qgis/network-slope for several folders)")
    ap.add_argument("--flat", type=float, default=4, help="below this %% = flach/green (default 4)")
    ap.add_argument("--steep", type=float, default=8, help="from this %% = steil/red (default 8)")
    ap.add_argument("--segment", type=float, default=SEGMENT_M,
                    help="min. section length in m (default %(default)s)")
    ap.add_argument("--snap", type=float, default=SNAP_M,
                    help="connect track ends to other tracks within this many m (default %(default)s, 0 = off)")
    ap.add_argument("--speeds", type=float, nargs=3, metavar=("FLACH", "MITTEL", "STEIL"),
                    default=[SPEEDS["flach"], SPEEDS["mittel"], SPEEDS["steil"]],
                    help="speeds in km/h (default %(default)s)")
    args = ap.parse_args()
    speeds = dict(SPEEDS, flach=args.speeds[0], mittel=args.speeds[1], steil=args.speeds[2])

    files = [(d.name, f) for d in args.folders for f in sorted(d.rglob("*.gpx"))]
    if not files:
        sys.exit(f"No GPX files in {', '.join(map(str, args.folders))}")
    default = f"{args.folders[0].name}-slope" if len(args.folders) == 1 else "network-slope"
    out = args.out or Path("qgis") / default
    out.parent.mkdir(parents=True, exist_ok=True)

    tracks = [(area, f.stem, pts) for area, f in files for pts in read_tracks(f)]
    connectors = snap_ends(tracks, args.snap) if args.snap > 0 else 0

    features, totals = [], {}
    for area, name, pts in tracks:
        for feat in sections(area, name, pts, args.flat, args.steep, args.segment, speeds):
            features.append(feat)
            k = feat["properties"]["klasse"]
            totals[k] = totals.get(k, 0) + feat["properties"]["length_m"]

    out.with_suffix(".geojson").write_text(json.dumps(
        {"type": "FeatureCollection", "name": out.name, "features": features}, ensure_ascii=False))
    out.with_suffix(".qml").write_text(qml(args.flat, args.steep), encoding="utf-8")
    pois = read_pois(POIS)
    if pois:
        out.with_name(out.name + "-pois.geojson").write_text(json.dumps(
            {"type": "FeatureCollection", "name": "pois", "features": pois}, ensure_ascii=False))

    times = travel_times(features, pois) if pois else []
    if times:
        with out.with_name(out.name + "-fahrzeiten.csv").open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, delimiter=";")
            w.writerow(["von", "nach", "distanz_km", "fahrzeit_min"])
            for a, b, km, mins in sorted(times, key=lambda r: (r[0], r[3])):
                w.writerow([a, b, f"{km:.1f}".replace(".", ","), round(mins)])

    print(f"{len(args.folders)} folders, {len(files)} files -> {len(features)} sections -> {out}.geojson (+ .qml)")
    print(f"  {connectors} junction connectors added (snap {args.snap:g} m), {len(pois)} POIs -> {out}-pois.geojson")
    if times:
        print(f"  {len(times)} POI connections -> {out}-fahrzeiten.csv")
    for k in COLORS:
        if k in totals:
            print(f"  {k:11s} {totals[k] / 1000:6.2f} km")


if __name__ == "__main__":
    main()
