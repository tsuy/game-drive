#!/usr/bin/env python3
"""Prepares the geotagged photos from qgis/fotos.geojson for fotos.html.

- Thumbnails (max. 480 px) -> photos/thumbs/<file name incl. extension>.jpg
  (IMG_1.jpeg and IMG_1.JPG can both exist, so the extension stays in the name)
  (images via sips, videos via qlmanage). Existing thumbnails are kept.
- Camera model per photo (EXIF via sips, QuickTime tags via ffprobe for videos),
  so the photos of the two cars/phones can be told apart.
- Output: photos/photos-web.json (stays in the private photos/ folder,
  is NOT part of the app shell / service worker).

Usage (from the project folder):  python3 tools/build_fotos.py
Run again after every change to qgis/fotos.geojson.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "qgis" / "fotos.geojson"
THUMBS = ROOT / "photos" / "thumbs"
TARGET = ROOT / "photos" / "photos-web.json"
VIDEO_EXT = {".mov", ".mp4", ".m4v"}


def run(*args):
    return subprocess.run(args, capture_output=True, text=True)


def camera_model(path: Path) -> str:
    if path.suffix.lower() not in VIDEO_EXT:
        out = run("sips", "-g", "model", str(path)).stdout
        for line in out.splitlines():
            if line.strip().startswith("model:"):
                value = line.split(":", 1)[1].strip()
                if value and value != "<nil>":
                    return value
    if shutil.which("ffprobe"):  # videos: QuickTime metadata
        out = run("ffprobe", "-v", "quiet", "-show_entries",
                  "format_tags=com.apple.quicktime.model",
                  "-of", "default=nw=1:nk=1", str(path)).stdout.strip()
        if out:
            return out
    return "unbekannt"


def make_thumb(src: Path, dst: Path) -> bool:
    if dst.exists():
        return True
    if src.suffix.lower() in VIDEO_EXT:
        with tempfile.TemporaryDirectory() as tmp:
            run("qlmanage", "-t", "-s", "480", "-o", tmp, str(src))
            produced = next(Path(tmp).glob("*.png"), None)
            if not produced:
                return False
            run("sips", "-s", "format", "jpeg", str(produced), "--out", str(dst))
    else:
        run("sips", "-Z", "480", "-s", "format", "jpeg", str(src), "--out", str(dst))
    return dst.exists()


def main():
    THUMBS.mkdir(parents=True, exist_ok=True)
    features = json.loads(SOURCE.read_text())["features"]
    photos, failed = [], []
    for i, f in enumerate(features, 1):
        p = f["properties"]
        src = Path(p["pfad"])
        thumb = THUMBS / f"{src.name}.jpg"
        ok = src.exists() and make_thumb(src, thumb)
        if not ok:
            failed.append(str(src))
        lon, lat = f["geometry"]["coordinates"][:2]
        photos.append({
            "file": p["datei"],
            "folder": p["ordner"],
            # paths relative to the project root (= web server root)
            "src": str(src.relative_to(ROOT)) if src.is_relative_to(ROOT) else None,
            "thumb": str(thumb.relative_to(ROOT)) if ok else None,
            "video": src.suffix.lower() in VIDEO_EXT,
            "time": p.get("zeit_lokal"),
            "track": p.get("track"),
            "status": p.get("status"),
            "gap_s": p.get("abstand_s"),
            "camera": camera_model(src) if src.exists() else "fehlt",
            "lat": lat,
            "lon": lon,
        })
        if i % 50 == 0:
            print(f"  {i}/{len(features)}")
    TARGET.write_text(json.dumps({"photos": photos}, ensure_ascii=False, indent=0))
    cams = {}
    for ph in photos:
        cams[ph["camera"]] = cams.get(ph["camera"], 0) + 1
    print(f"{len(photos)} Fotos -> {TARGET.relative_to(ROOT)}")
    print("Kameras:", ", ".join(f"{k}: {v}" for k, v in sorted(cams.items())))
    if failed:
        print(f"{len(failed)} ohne Vorschau:", *failed, sep="\n  ")


if __name__ == "__main__":
    if not shutil.which("sips"):
        raise SystemExit("sips not found (macOS only)")
    main()
