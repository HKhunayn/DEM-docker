# One package, two images (targets) sharing every layer up to the app code:
#   platform -> local-gis-data-platform  GIS_ROLE=platform: downloads only
#   engine   -> local-gis-engine         GIS_ROLE=engine: builds + serves tiles
#               (adds nginx, Java + Planetiler and the vector assets; tini runs
#               uvicorn + nginx via engine-entrypoint.sh)
# Both targets build FROM the shared `base` stage, so an app-code change only
# rebuilds the small app layer of each image (not the JRE/nginx layers).
# Base pinned to the Python patch release the image was validated with.
# Bump deliberately (and re-run the tests) rather than floating on 3.13-slim.
ARG PYTHON_IMAGE=python:3.13.18-slim-trixie
# Node only runs at build time (vector-styles stage); nothing of it ships.
ARG NODE_IMAGE=node:22-alpine

# ---- stage: compile the Lerc1 encoder used for ArcGIS elevation tiles ----
# Source is GDAL's frmts/mrf/LERCV1 (Esri Lerc1, Apache-2.0), bundled in
# engine/scripts/ so the image builds with no engine checkout and no MSVC.
FROM ${PYTHON_IMAGE} AS lerc
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY engine/scripts/lerc1enc.cpp engine/scripts/lercv1/Lerc1Image.cpp engine/scripts/lercv1/Lerc1Image.h ./
# CLI + in-process shared library (ctypes, build_lerc.py) from the same source
RUN g++ -O2 -std=c++17 lerc1enc.cpp Lerc1Image.cpp -o lerc1enc \
    && g++ -O2 -std=c++17 -shared -fPIC -fvisibility=hidden -DLERC1ENC_NO_MAIN \
       lerc1enc.cpp Lerc1Image.cpp -o liblerc1enc.so

# ---- stage: vector fonts + sprites (protomaps/basemaps-assets, pinned commit) ----
# The repository tarball is streamed and only the glyph stacks the styles use
# (incl. the Arabic range 1536-1791) + the v4 light/dark sprites are written.
FROM ${PYTHON_IMAGE} AS vector-assets
RUN python - <<'PY'
import tarfile
import urllib.request
from pathlib import Path

commit = "028c18f713baecad011301ff7a69acc39bcc2ae7"
url = f"https://codeload.github.com/protomaps/basemaps-assets/tar.gz/{commit}"
fonts = ("Noto Sans Regular", "Noto Sans Medium", "Noto Sans Italic")
sprites = {f"{flavor}{scale}.{ext}" for flavor in ("light", "dark") for scale in ("", "@2x") for ext in ("json", "png")}
out = Path("/out")
count = 0
with urllib.request.urlopen(url, timeout=120) as response:
    with tarfile.open(fileobj=response, mode="r|gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            parts = member.name.split("/")[1:]          # strip "basemaps-assets-<commit>/"
            keep = (len(parts) == 3 and parts[0] == "fonts" and parts[1] in fonts and parts[2].endswith(".pbf")) \
                or (len(parts) == 2 and parts == ["fonts", "OFL.txt"]) \
                or (len(parts) == 3 and parts[:2] == ["sprites", "v4"] and parts[2] in sprites)
            if keep:
                target = out.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tar.extractfile(member).read())
                count += 1
for font in fonts[:2]:   # Noto Sans Italic has no Arabic glyphs upstream (Latin/Greek/Cyrillic only)
    arabic = out / "fonts" / font / "1536-1791.pbf"
    if not arabic.is_file() or arabic.stat().st_size < 1000:
        raise SystemExit(f"basemaps-assets: {font} has no Arabic glyph range")
missing = sorted(s for s in sprites if not (out / "sprites" / "v4" / s).is_file())
if missing:
    raise SystemExit(f"basemaps-assets: sprites missing {missing}")
print("basemaps-assets", commit[:10], ":", count, "files")
PY

# ---- stage: Protomaps basemap layer arrays (build time only) ----
# styles/protomaps-{light,dark}-{en,ar}.json = layers("protomaps",
# namedFlavor(flavor), {lang}) of @protomaps/basemaps (pinned); the engine
# renames the source to the set when it serves a basemap style.
FROM ${NODE_IMAGE} AS vector-styles
WORKDIR /b
RUN npm install --no-audit --no-fund --no-save --loglevel=error @protomaps/basemaps@5.7.2
COPY <<'JS' /b/gen.mjs
import { mkdirSync, writeFileSync } from "node:fs";
import { layers, namedFlavor } from "@protomaps/basemaps";
mkdirSync("/out/styles", { recursive: true });
for (const flavor of ["light", "dark"]) {
  for (const lang of ["en", "ar"]) {
    const list = layers("protomaps", namedFlavor(flavor), { lang });
    if (!Array.isArray(list) || list.length < 20) throw new Error(`protomaps ${flavor}/${lang}: no layers`);
    writeFileSync(`/out/styles/protomaps-${flavor}-${lang}.json`, JSON.stringify(list));
    console.log(`protomaps-${flavor}-${lang}.json: ${list.length} layers`);
  }
}
JS
RUN node gen.mjs

# ---- stage: Planetiler (pinned release, sha256-verified) ----
FROM ${PYTHON_IMAGE} AS planetiler
RUN python - <<'PY'
import hashlib
import urllib.request
from pathlib import Path

version = "0.10.2"
expected = "f310bd0413e2e4512b27f4046d418664e8e1d3bf31603c2a70e23de06c167e4d"
url = f"https://github.com/onthegomap/planetiler/releases/download/v{version}/planetiler.jar"
target = Path("/opt/planetiler/planetiler.jar")
target.parent.mkdir(parents=True, exist_ok=True)
digest = hashlib.sha256()
with urllib.request.urlopen(url, timeout=300) as response, open(target, "wb") as fh:
    while chunk := response.read(1 << 20):
        digest.update(chunk)
        fh.write(chunk)
if digest.hexdigest() != expected:
    raise SystemExit(f"planetiler.jar: sha256 {digest.hexdigest()} != expected {expected}")
print("planetiler", version, "verified")
PY

# ---- stage: shared base of both images (system tools, deps, DEM engine) ----
FROM ${PYTHON_IMAGE} AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GIS_DATA_ROOT=/app/data \
    HEIGHTMAP_ENGINE_ROOT=/opt/heightmap-30m \
    HEIGHTMAP_PYTHON=/usr/local/bin/python \
    LEAFLET_ROOT=/opt/leaflet

WORKDIR /app

# rasterio's bundled GDAL libraries need libexpat.so.1 at runtime; the
# python:slim base image does not ship it and the wheels do not bundle it.
# gdal-bin (ogr2ogr/ogrinfo): vector imports/borders on the data-platform
# and test fixtures; the rasterio wheel keeps its own GDAL.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libexpat1 gdal-bin \
    && rm -rf /var/lib/apt/lists/*

# go-pmtiles CLI (`pmtiles extract` of the Protomaps daily build on the
# data-platform), pinned + sha256-verified like the Leaflet files below.
RUN python - <<'PY'
import hashlib
import io
import tarfile
import urllib.request

version = "1.31.2"
expected = "3ed7dbf4ec2e6dfe5e25b6f70d1ffc932729f93c86db353bf514dd71010a312f"
url = f"https://github.com/protomaps/go-pmtiles/releases/download/v{version}/go-pmtiles_{version}_Linux_x86_64.tar.gz"
data = urllib.request.urlopen(url, timeout=120).read()
actual = hashlib.sha256(data).hexdigest()
if actual != expected:
    raise SystemExit(f"go-pmtiles: sha256 {actual} != expected {expected}")
with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
    member = tar.getmember("pmtiles")
    with open("/usr/local/bin/pmtiles", "wb") as fh:
        fh.write(tar.extractfile(member).read())
import os
os.chmod("/usr/local/bin/pmtiles", 0o755)
print("go-pmtiles", version, "verified")
PY

# Leaflet for the /fetch page, served locally from /vendor/leaflet. Own layer
# (before requirements) so dependency changes don't re-download it; every file
# is SHA-256 verified so a tampered or changed CDN response fails the build.
RUN python - <<'PY'
import hashlib
import urllib.request
from pathlib import Path

version = "1.9.4"
base = f"https://unpkg.com/leaflet@{version}/dist"
target = Path("/opt/leaflet/dist")
files = {
    "leaflet.js": "db49d009c841f5ca34a888c96511ae936fd9f5533e90d8b2c4d57596f4e5641a",
    "leaflet.css": "a7837102824184820dfa198d1ebcd109ff6d0ff9a2672a074b9a1b4d147d04c6",
    "images/layers.png": "1dbbe9d028e292f36fcba8f8b3a28d5e8932754fc2215b9ac69e4cdecf5107c6",
    "images/layers-2x.png": "066daca850d8ffbef007af00b06eac0015728dee279c51f3cb6c716df7c42edf",
    "images/marker-icon.png": "574c3a5cca85f4114085b6841596d62f00d7c892c7b03f28cbfa301deb1dc437",
    "images/marker-icon-2x.png": "00179c4c1ee830d3a108412ae0d294f55776cfeb085c60129a39aa6fc4ae2528",
    "images/marker-shadow.png": "264f5c640339f042dd729062cfc04c17f8ea0f29882b538e3848ed8f10edb4da",
}
for name, expected in files.items():
    data = urllib.request.urlopen(f"{base}/{name}", timeout=30).read()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise SystemExit(f"leaflet {name}: sha256 {actual} != expected {expected}")
    destination = target / name
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
print("leaflet", version, "verified:", len(files), "files")
PY

# Runtime dependencies only (pinned). Test tooling is in requirements-dev.txt.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# heightmap-30m engine (fetch/build/verify/serve) + its prebuilt Lerc1 encoder
COPY engine /opt/heightmap-30m
COPY --from=lerc /build/lerc1enc /opt/heightmap-30m/scripts/lerc1enc
COPY --from=lerc /build/liblerc1enc.so /opt/heightmap-30m/scripts/liblerc1enc.so

# NOTE: runs as root on purpose for now: the existing gis-data volume (tens of
# GB of tiles) is root-owned. Moving to a non-root user needs a one-off
# chown of the volume first.
RUN mkdir -p /app/data

# ---- target "platform": API (downloads) ----
FROM base AS platform
COPY app ./app
ENV GIS_ROLE=platform
EXPOSE 8787

HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=10 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)"

CMD ["python", "-m", "app", "--host", "0.0.0.0", "--port", "8787"]

# ---- target "engine": base + nginx (tile files) + tini + Java/Planetiler ----
FROM base AS engine
RUN apt-get update \
    && apt-get install -y --no-install-recommends nginx tini openjdk-21-jre-headless \
    && rm -rf /var/lib/apt/lists/* /etc/nginx/sites-enabled /etc/nginx/sites-available \
    && rm -f /etc/nginx/conf.d/*.conf
COPY --from=planetiler /opt/planetiler /opt/planetiler
COPY --from=vector-assets /out /opt/vector-assets
COPY --from=vector-styles /out/styles /opt/vector-assets/styles
ENV PLANETILER_VERSION=0.10.2 \
    PLANETILER_JAR=/opt/planetiler/planetiler.jar \
    GIS_VECTOR_ASSETS=/opt/vector-assets
COPY nginx/nginx.conf /etc/nginx/nginx.conf
COPY nginx/engine.conf /etc/nginx/conf.d/default.conf
COPY nginx/gis-tiles.conf /etc/nginx/gis/gis-tiles.conf
COPY --chmod=0755 engine-entrypoint.sh /usr/local/bin/engine-entrypoint.sh
COPY app ./app
ENV GIS_ROLE=engine
EXPOSE 80 8787
# through nginx -> uvicorn: both must answer
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=10 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1/health', timeout=3)"
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/engine-entrypoint.sh"]
CMD []
