#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
EO OBSERVABILITY MONITOR  -  "Seeing through the storm"
=======================================================
Sentinel-2 optical vs Sentinel-1 C-band SAR during an extreme weather event
(Western/Central Alps, July 2024).

100 % API-driven - no local input file is required:
    * Copernicus Sentinel-1 GRD & Sentinel-2 L2A ....... Earth Search STAC API (paginated)
    * Open-Meteo Archive API ........................... daily precipitation / cloud cover
    * Open-Meteo Elevation API ......................... DEM sampled inside every grid cell
    * OpenStreetMap Overpass API ....................... towns & named peaks (map labels)
    * Esri World Shaded Relief XYZ tiles ............... basemap (no API key)

PyQGIS geoprocessing : reproject, create grid, clip, extract by expression,
                       auto-increment field, attribute join, dissolve, spatial index
Database workflow    : SQLite analytical DB (tables + SQL views) next to GeoPackages
Dynamic outputs      : 2 poster-grade figures (PNG + PDF), styled QGIS project (.qgz),
                       CSV / GPKG / SQLite / JSON report - everything timestamped.

Run it inside the QGIS conda environment :   python MultiSensor-Observability-Assessment.py
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# === CONFIG-BEGIN ===========================================================
CONFIG = {
    "study_name": "EO_Observability_Monitor",
    "region_label": "Western/Central Alps",
    "bbox_wgs84": [6.75, 45.75, 8.05, 46.55],
    "metric_epsg": "EPSG:32632",
    "grid_size_m": 10000,
    "min_cell_area_ratio": 0.5,      # drop edge slivers created by the clip
    "min_footprint_overlap": 0.5,    # a scene "observes" a cell if it covers >= 50 % of it
    # --- analytical definitions (ONE source of truth for maps, SQL and legends) ---
    "max_cloud_pct": 20.0,           # a Sentinel-2 scene is usable if cloud <= 20 %
    "opt_threshold_pct": 35.0,       # optical-poor cell  : usable share <= 35 %
    "sar_min_passes": 10,            # SAR-capable cell   : >= 10 passes in the phase
    "phases": {
        "1_pre_event": "2024-06-01/2024-06-30",
        "2_during_event": "2024-07-01/2024-07-31",
        "3_post_event": "2024-08-01/2024-08-31",
    },
    "phase_labels": {
        "1_pre_event": ("Pre-event", "June 2024"),
        "2_during_event": ("Crisis window", "July 2024"),
        "3_post_event": ("Post-event", "August 2024"),
    },
    "event_phase": "2_during_event",
    "reference_phase": "1_pre_event",
    # --- APIs ---
    "stac_url": "https://earth-search.aws.element84.com/v1/search",
    "stac_collections": {"Optical_Sentinel2": "sentinel-2-l2a", "SAR_Sentinel1": "sentinel-1-grd"},
    "meteo_url": "https://archive-api.open-meteo.com/v1/archive",
    "elevation_url": "https://api.open-meteo.com/v1/elevation",
    "elevation_samples": 3,          # 3 x 3 DEM samples per cell
    "overpass_urls": [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ],
    "basemap": {
        "enabled": True,
        "zoom": 10,
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Shaded_Relief/MapServer/tile/{z}/{y}/{x}",
        "credit": "Esri World Shaded Relief",
    },
    "dpi": 220,
    "clean_previous_runs": True,
}
# === CONFIG-END =============================================================

PHASES = list(CONFIG["phases"].keys())
TAG = {pk: f"p{i + 1}" for i, pk in enumerate(PHASES)}          # 1_pre_event -> p1 ...
EV, REF = TAG[CONFIG["event_phase"]], TAG[CONFIG["reference_phase"]]


def log(block: str, msg: str) -> None:
    print(f"[{block}] {msg}", flush=True)


def make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=4, backoff_factor=1.2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=frozenset(["GET", "POST"]))
    s.mount("https://", HTTPAdapter(max_retries=retry, pool_maxsize=16))
    s.headers.update({"User-Agent": "EO-Observability-Monitor/2.0 (academic GIS project)"})
    return s


# ============================================================================
# STEP 0 - STAND-ALONE PYQGIS INITIALIZATION
# ============================================================================
os.environ["QGIS_PREFIX_PATH"] = sys.prefix
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.append(os.path.join(sys.prefix, "share", "qgis", "python"))
sys.path.append(os.path.join(sys.prefix, "share", "qgis", "python", "plugins"))

from qgis.core import (  # noqa: E402
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature,
    QgsFillSymbol, QgsGeometry, QgsGraduatedSymbolRenderer, QgsCategorizedSymbolRenderer,
    QgsPointXY, QgsProject, QgsRasterLayer, QgsRectangle, QgsRendererCategory,
    QgsRendererRange, QgsSpatialIndex, QgsVectorLayer,
)
import processing  # noqa: E402
from processing.core.Processing import Processing  # noqa: E402

QgsApplication.setPrefixPath(sys.prefix, True)
qgs = QgsApplication([], False)
qgs.initQgis()
Processing.initialize()

session = make_session()

# ============================================================================
# BLOCK 1 - IDEMPOTENT WORKSPACE & METRIC ANALYTICAL GRID (geoprocessing)
# ============================================================================
if CONFIG["clean_previous_runs"]:
    for old_dir in Path.cwd().glob(f"{CONFIG['study_name']}_*"):
        if old_dir.is_dir():
            shutil.rmtree(old_dir)

timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
project_dir = Path.cwd() / f"{CONFIG['study_name']}_{timestamp}"
dirs = {
    "raw": project_dir / "01_api_data",
    "gis": project_dir / "02_geoprocessing",
    "db": project_dir / "03_database",
    "maps": project_dir / "04_output_maps",
}
for p in dirs.values():
    p.mkdir(parents=True, exist_ok=True)

metric_crs = QgsCoordinateReferenceSystem(CONFIG["metric_epsg"])
BBOX = CONFIG["bbox_wgs84"]

extent_wgs = QgsVectorLayer("Polygon?crs=EPSG:4326", "extent_wgs", "memory")
extent_wgs.startEditing()
poly = QgsFeature()
poly.setGeometry(QgsGeometry.fromRect(QgsRectangle(*BBOX)))
extent_wgs.addFeature(poly)
extent_wgs.commitChanges()

extent_proj = processing.run("native:reprojectlayer", {
    "INPUT": extent_wgs, "TARGET_CRS": metric_crs, "OUTPUT": "memory:"})["OUTPUT"]

raw_grid = processing.run("native:creategrid", {
    "TYPE": 2, "EXTENT": extent_proj.extent(),
    "HSPACING": CONFIG["grid_size_m"], "VSPACING": CONFIG["grid_size_m"],
    "CRS": metric_crs, "OUTPUT": "memory:"})["OUTPUT"]

clipped = processing.run("native:clip", {
    "INPUT": raw_grid, "OVERLAY": extent_proj, "OUTPUT": "memory:"})["OUTPUT"]

# remove the thin edge slivers produced by clipping a rectangular grid with a skewed footprint
min_area = (CONFIG["grid_size_m"] ** 2) * CONFIG["min_cell_area_ratio"]
full_cells = processing.run("native:extractbyexpression", {
    "INPUT": clipped, "EXPRESSION": f"area($geometry) >= {min_area}", "OUTPUT": "memory:"})["OUTPUT"]

grid_path = dirs["gis"] / "analytical_grid.gpkg"
processing.run("native:addautoincrementalfield", {
    "INPUT": full_cells, "FIELD_NAME": "cell_id", "START": 1, "MODULUS": 0,
    "GROUP_FIELDS": [], "SORT_EXPRESSION": "", "SORT_ASCENDING": True,
    "SORT_NULLS_FIRST": False, "OUTPUT": str(grid_path)})

grid_layer = QgsVectorLayer(str(grid_path), "analytical_grid", "ogr")
log("Block 1", f"{grid_layer.featureCount()} analytical cells ({CONFIG['grid_size_m'] // 1000} km) generated.")

to_wgs = QgsCoordinateTransform(metric_crs, QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance())
to_merc = QgsCoordinateTransform(metric_crs, QgsCoordinateReferenceSystem("EPSG:3857"), QgsProject.instance())


def read_cells(layer, n_samples: int) -> pd.DataFrame:
    """Geometry export: Web-Mercator ring for plotting + n x n DEM sample points (lon/lat) per cell."""
    size = CONFIG["grid_size_m"]
    offs = (np.arange(n_samples) - (n_samples - 1) / 2.0) * size / n_samples
    rows = []
    for f in layer.getFeatures():
        g = f.geometry()
        c = g.centroid().asPoint()
        ll = to_wgs.transform(c)
        gm = QgsGeometry(g)
        gm.transform(to_merc)
        ring_pts = gm.asMultiPolygon()[0][0] if gm.isMultipart() else gm.asPolygon()[0]
        samples = []
        for dy in offs:
            for dx in offs:
                q = to_wgs.transform(QgsPointXY(c.x() + dx, c.y() + dy))
                samples.append((q.x(), q.y()))
        rows.append({
            "cell_id": int(f["cell_id"]), "lon": ll.x(), "lat": ll.y(),
            "area_km2": round(g.area() / 1e6, 2),
            "ring": np.array([[p.x(), p.y()] for p in ring_pts]),
            "samples": samples,
        })
    return pd.DataFrame(rows).sort_values("cell_id").reset_index(drop=True)


df_cells = read_cells(grid_layer, CONFIG["elevation_samples"])
cell_ids = df_cells["cell_id"].tolist()

# ============================================================================
# BLOCK 2 - MULTI-PHASE STAC ACQUISITION (paginated Sentinel-1 & Sentinel-2)
# ============================================================================


def stac_search(collection: str, start: str, end: str, limit: int = 200, max_pages: int = 40) -> list:
    payload = {"collections": [collection], "bbox": BBOX,
               "datetime": f"{start}T00:00:00Z/{end}T23:59:59Z", "limit": limit}
    items = []
    for _ in range(max_pages):
        r = session.post(CONFIG["stac_url"], json=payload, timeout=60)
        r.raise_for_status()
        data = r.json()
        items.extend(data.get("features", []))
        nxt = next((l for l in data.get("links", []) if l.get("rel") == "next"), None)
        if not nxt or not nxt.get("body"):
            break
        payload = {**payload, **nxt["body"]} if nxt.get("merge") else nxt["body"]
    return items


scene_records, geo_features, seen = [], [], set()
for phase, period in CONFIG["phases"].items():
    start, end = period.split("/")
    for sensor, collection in CONFIG["stac_collections"].items():
        items = stac_search(collection, start, end)
        with open(dirs["raw"] / f"stac_{phase}_{sensor}.json", "w", encoding="utf-8") as f:
            json.dump(items, f)
        for it in items:
            sid = it.get("id")
            if sid in seen or not it.get("geometry"):
                continue
            seen.add(sid)
            p = it.get("properties", {})
            cloud = p.get("eo:cloud_cover") if sensor == "Optical_Sentinel2" else None
            usable = (cloud is not None and cloud <= CONFIG["max_cloud_pct"]) if sensor == "Optical_Sentinel2" else True
            orbit = (f"{p.get('sat:orbit_state', '?')}-{p.get('sat:relative_orbit', '?')}"
                     if sensor == "SAR_Sentinel1" else None)
            rec = {"scene_id": sid, "phase": phase, "sensor": sensor,
                   "date": (p.get("datetime") or "")[:10], "cloud_pct": cloud,
                   "usable": int(usable), "orbit": orbit}
            scene_records.append(rec)
            geo_features.append({"type": "Feature", "geometry": it["geometry"], "properties": {"scene_id": sid}})
        log("Block 2", f"{phase:<15} {sensor:<18} {len(items):>4} scenes")

if not scene_records:
    raise SystemExit("No STAC scene returned - check network / dates.")

df_scenes = pd.DataFrame(scene_records)
df_scenes.to_csv(dirs["raw"] / "scenes_inventory.csv", index=False)
scene_meta = df_scenes.set_index("scene_id").to_dict("index")

footprints_geojson = dirs["raw"] / "stac_footprints_wgs84.geojson"
with open(footprints_geojson, "w", encoding="utf-8") as f:
    json.dump({"type": "FeatureCollection", "features": geo_features}, f)

footprints_gpkg = dirs["gis"] / "satellite_footprints.gpkg"
processing.run("native:reprojectlayer", {
    "INPUT": QgsVectorLayer(str(footprints_geojson), "footprints_wgs", "ogr"),
    "TARGET_CRS": metric_crs, "OUTPUT": str(footprints_gpkg)})
log("Block 2", f"{len(df_scenes)} unique scenes retrieved and reprojected to {CONFIG['metric_epsg']}.")

# ============================================================================
# BLOCK 3 - SPATIAL INDEX, OVERLAP-WEIGHTED OBSERVABILITY METRICS
# ============================================================================
sat_layer = QgsVectorLayer(str(footprints_gpkg), "satellite_footprints", "ogr")
sat = {}
for f in sat_layer.getFeatures():
    g = f.geometry()
    if g.isEmpty():
        continue
    if not g.isGeosValid():
        g = g.makeValid()
    sat[f.id()] = (f["scene_id"], g)
spatial_index = QgsSpatialIndex(sat_layer.getFeatures())

inter_rows = []
for cell in grid_layer.getFeatures():
    cg, carea, cid = cell.geometry(), cell.geometry().area(), int(cell["cell_id"])
    for fid in spatial_index.intersects(cg.boundingBox()):
        if fid not in sat:
            continue
        sid, sg = sat[fid]
        inter = cg.intersection(sg)
        if inter.isEmpty() or inter.area() / carea < CONFIG["min_footprint_overlap"]:
            continue
        m = scene_meta[sid]
        inter_rows.append({"cell_id": cid, "scene_id": sid, "phase": m["phase"], "sensor": m["sensor"],
                           "usable": m["usable"], "cloud_pct": m["cloud_pct"], "orbit": m["orbit"]})

df_inter = pd.DataFrame(inter_rows)
if df_inter.empty:
    raise SystemExit("No scene/cell intersection found.")


def classify(opt: np.ndarray, sar: np.ndarray) -> np.ndarray:
    """0 = optical-sufficient | 1 = SAR-recoverable gap | 2 = double blind-spot."""
    opt = np.where(np.isnan(opt), 0.0, opt)
    return np.where(opt > CONFIG["opt_threshold_pct"], 0,
                    np.where(sar >= CONFIG["sar_min_passes"], 1, 2)).astype(int)


def build_stats(df_in: pd.DataFrame) -> pd.DataFrame:
    st = pd.DataFrame({"cell_id": cell_ids})
    for pk, tag in TAG.items():
        sub = df_in[df_in["phase"] == pk]
        o = sub[sub["sensor"] == "Optical_Sentinel2"].groupby("cell_id").agg(
            n=("scene_id", "nunique"), ok=("usable", "sum"), cloud=("cloud_pct", "mean")).reindex(cell_ids)
        s = sub[sub["sensor"] == "SAR_Sentinel1"].groupby("cell_id").agg(
            n=("scene_id", "nunique"), orbits=("orbit", "nunique")).reindex(cell_ids)
        st[f"opt_n_{tag}"] = o["n"].fillna(0).astype(int).to_numpy()
        st[f"opt_ok_{tag}"] = o["ok"].fillna(0).astype(int).to_numpy()
        st[f"opt_usable_pct_{tag}"] = (100.0 * st[f"opt_ok_{tag}"] / st[f"opt_n_{tag}"].replace(0, np.nan)).round(1)
        st[f"opt_mean_cloud_{tag}"] = o["cloud"].round(1).to_numpy()
        st[f"sar_usable_cnt_{tag}"] = s["n"].fillna(0).astype(int).to_numpy()
        st[f"sar_orbits_{tag}"] = s["orbits"].fillna(0).astype(int).to_numpy()
    st["opt_delta_pts"] = (st[f"opt_usable_pct_{EV}"] - st[f"opt_usable_pct_{REF}"]).round(1)
    st["sar_delta_cnt"] = st[f"sar_usable_cnt_{EV}"] - st[f"sar_usable_cnt_{REF}"]
    for tag in TAG.values():
        st[f"cls_{tag}"] = classify(st[f"opt_usable_pct_{tag}"].to_numpy(float),
                                    st[f"sar_usable_cnt_{tag}"].to_numpy(float))
    return st


df_stats = build_stats(df_inter)
log("Block 3", f"{len(df_inter)} cell/scene intersections aggregated for {len(df_stats)} cells.")

# ============================================================================
# BLOCK 4 - WEATHER + DEM + OSM APIs, ATTRIBUTE JOIN, SQL WORKFLOW
# ============================================================================
# 4a. Open-Meteo archive (daily)
lat_c, lon_c = round((BBOX[1] + BBOX[3]) / 2, 4), round((BBOX[0] + BBOX[2]) / 2, 4)
first_day = min(v.split("/")[0] for v in CONFIG["phases"].values())
last_day = max(v.split("/")[1] for v in CONFIG["phases"].values())
mr = session.get(CONFIG["meteo_url"], params={
    "latitude": lat_c, "longitude": lon_c, "start_date": first_day, "end_date": last_day,
    "daily": "precipitation_sum,cloud_cover_mean", "timezone": "UTC"}, timeout=60)
mr.raise_for_status()
meteo_json = mr.json()
with open(dirs["raw"] / "open_meteo_raw.json", "w", encoding="utf-8") as f:
    json.dump(meteo_json, f, indent=2)

df_meteo = pd.DataFrame({
    "date": meteo_json["daily"]["time"],
    "precip_mm": meteo_json["daily"]["precipitation_sum"],
    "meteo_cloud_pct": meteo_json["daily"]["cloud_cover_mean"]})
df_meteo["precip_mm"] = df_meteo["precip_mm"].fillna(0.0)


def phase_of(day: str) -> str:
    for pk, period in CONFIG["phases"].items():
        a, b = period.split("/")
        if a <= day <= b:
            return pk
    return "out_of_window"


df_meteo["phase"] = df_meteo["date"].apply(phase_of)
df_meteo = df_meteo[df_meteo["phase"] != "out_of_window"].reset_index(drop=True)
df_meteo_phase = df_meteo.groupby("phase", as_index=False).agg(
    total_precip_mm=("precip_mm", "sum"), mean_cloud_pct=("meteo_cloud_pct", "mean"),
    rainy_days=("precip_mm", lambda s: int((s >= 1.0).sum()))).round(1)
df_meteo_phase.to_csv(dirs["raw"] / "meteo_phase_summary.csv", index=False)

ev_days = df_meteo[df_meteo["phase"] == CONFIG["event_phase"]].reset_index(drop=True)
peak = None
if len(ev_days) >= 5:
    roll = ev_days["precip_mm"].rolling(5).sum()
    if roll.notna().any():
        i = int(roll.idxmax())
        peak = {"start": ev_days.loc[i - 4, "date"], "end": ev_days.loc[i, "date"], "mm": float(roll[i])}
log("Block 4", f"Open-Meteo: {len(df_meteo)} daily records; peak 5-day rainfall: {peak}")


# 4b. Open-Meteo elevation API (3 x 3 DEM samples per cell)
def fetch_elevation(points: list) -> np.ndarray:
    out = []
    for i in range(0, len(points), 100):
        chunk = points[i:i + 100]
        r = session.get(CONFIG["elevation_url"], params={
            "latitude": ",".join(f"{la:.4f}" for lo, la in chunk),
            "longitude": ",".join(f"{lo:.4f}" for lo, la in chunk)}, timeout=30)
        r.raise_for_status()
        out.extend(r.json()["elevation"])
        time.sleep(0.25)
    return np.array(out, dtype=float)


try:
    flat = [(k, lo, la) for k, c in enumerate(df_cells["samples"]) for lo, la in c]
    elev = fetch_elevation([(lo, la) for _, lo, la in flat])
    de = pd.DataFrame({"k": [k for k, _, _ in flat], "e": elev}).groupby("k")["e"].agg(["mean", "min", "max"])
    df_cells["elev_mean_m"] = de["mean"].round(0).to_numpy()
    df_cells["relief_m"] = (de["max"] - de["min"]).round(0).to_numpy()
    log("Block 4", f"Open-Meteo elevation: {len(flat)} DEM samples (mean {df_cells['elev_mean_m'].mean():.0f} m).")
except Exception as exc:  # the pipeline must survive a DEM outage
    df_cells["elev_mean_m"], df_cells["relief_m"] = np.nan, np.nan
    log("Block 4", f"[WARN] elevation API unavailable ({exc}); elevation analysis skipped.")

df_all = df_cells.merge(df_stats, on="cell_id", how="left")


# 4c. OSM labels (Overpass API) - towns and named peaks
def fetch_osm_labels():
    w, s, e, n = BBOX
    q = (f'[out:json][timeout:40];(node["place"~"^(city|town)$"]["name"]({s},{w},{n},{e});'
         f'node["natural"="peak"]["name"]["ele"]({s},{w},{n},{e}););out body;')
    elements = None
    for url in CONFIG["overpass_urls"]:
        try:
            r = session.post(url, data={"data": q}, timeout=60)
            r.raise_for_status()
            elements = r.json().get("elements", [])
            break
        except Exception:
            continue
    if not elements:
        return [], []
    towns, peaks = [], []
    for el in elements:
        t = el.get("tags", {})
        name = t.get("name:en") or t.get("name")
        if "ele" in t and t.get("natural") == "peak":
            m = re.search(r"[\d.]+", t["ele"].replace(",", ""))
            if m:
                peaks.append({"name": name, "lon": el["lon"], "lat": el["lat"], "ele": float(m.group())})
        elif t.get("place") in ("city", "town"):
            pop = int(re.sub(r"\D", "", t.get("population", "0")) or 0)
            towns.append({"name": name, "lon": el["lon"], "lat": el["lat"], "pop": pop,
                          "rank": pop + (10 ** 6 if t["place"] == "city" else 0)})

    def thin(lst, key, n_max, min_dist):
        chosen = []
        for it in sorted(lst, key=key, reverse=True):
            if all(math.hypot(it["lon"] - c["lon"], it["lat"] - c["lat"]) > min_dist for c in chosen):
                chosen.append(it)
            if len(chosen) == n_max:
                break
        return chosen

    return thin(towns, lambda d: d["rank"], 9, 0.07), thin(peaks, lambda d: d["ele"], 6, 0.10)


places, peaks = fetch_osm_labels()
log("Block 4", f"Overpass: {len(places)} towns and {len(peaks)} peaks selected for labelling.")

# 4d. CSV (+ .csvt sidecar for strict types) -> PyQGIS attribute join
join_df = df_all.drop(columns=["ring", "samples"])
stats_csv = dirs["raw"] / "grid_observability_stats.csv"
join_df.to_csv(stats_csv, index=False)
csvt = []
for col in join_df.columns:
    dt = join_df[col].dtype
    csvt.append('"Integer"' if pd.api.types.is_integer_dtype(dt) else
                '"Real"' if pd.api.types.is_float_dtype(dt) else '"String"')
with open(dirs["raw"] / "grid_observability_stats.csvt", "w", encoding="utf-8") as f:
    f.write(",".join(csvt))

final_grid_path = dirs["gis"] / "grid_observability_final.gpkg"
processing.run("native:joinattributestable", {
    "INPUT": grid_layer, "FIELD": "cell_id",
    "INPUT_2": QgsVectorLayer(str(stats_csv), "stats_table", "ogr"), "FIELD_2": "cell_id",
    "METHOD": 1, "DISCARD_NONMATCHING": False, "PREFIX": "",
    "OUTPUT": str(final_grid_path)})
final_grid = QgsVectorLayer(str(final_grid_path), "grid_observability_final", "ogr")
log("Block 4", f"Attribute join done: {final_grid.featureCount()} cells, {len(final_grid.fields())} fields.")

# 4e. Geoprocessing on the result: critical cells + dissolved zones per class
critical_gpkg = dirs["gis"] / "sar_recoverable_cells.gpkg"
processing.run("native:extractbyexpression", {
    "INPUT": final_grid, "EXPRESSION": f'"cls_{EV}" = 1', "OUTPUT": str(critical_gpkg)})
zones_gpkg = dirs["gis"] / "observability_zones.gpkg"
processing.run("native:dissolve", {
    "INPUT": final_grid, "FIELD": [f"cls_{EV}"], "OUTPUT": str(zones_gpkg)})

# 4f. SQL workflow - analytical SQLite database (tables + views)
db_path = dirs["db"] / "eo_analytics.sqlite"
conn = sqlite3.connect(str(db_path))
df_all.drop(columns=["ring", "samples"]).to_sql("cells", conn, if_exists="replace", index=False)
df_scenes.to_sql("scenes", conn, if_exists="replace", index=False)
df_meteo.to_sql("weather_daily", conn, if_exists="replace", index=False)
df_meteo_phase.to_sql("weather_phase", conn, if_exists="replace", index=False)
conn.executescript(f"""
DROP VIEW IF EXISTS v_scene_budget;
CREATE VIEW v_scene_budget AS
    SELECT phase, sensor, COUNT(*) AS n_scenes, SUM(usable) AS n_usable,
           ROUND(100.0 * SUM(usable) / COUNT(*), 1) AS pct_usable
    FROM scenes GROUP BY phase, sensor;

DROP VIEW IF EXISTS v_class_summary;
CREATE VIEW v_class_summary AS
    SELECT cls_{EV} AS class_id,
           CASE cls_{EV} WHEN 0 THEN 'Optical-sufficient' WHEN 1 THEN 'SAR-recoverable gap'
                         ELSE 'Double blind-spot' END AS class_label,
           COUNT(*) AS n_cells, ROUND(SUM(area_km2), 0) AS area_km2,
           ROUND(AVG(opt_usable_pct_{EV}), 1) AS mean_opt_pct,
           ROUND(AVG(sar_usable_cnt_{EV}), 1) AS mean_sar_passes,
           ROUND(AVG(elev_mean_m), 0) AS mean_elev_m
    FROM cells GROUP BY cls_{EV} ORDER BY cls_{EV};

DROP VIEW IF EXISTS v_top_recoverable;
CREATE VIEW v_top_recoverable AS
    SELECT cell_id, elev_mean_m, opt_usable_pct_{EV}, opt_delta_pts, sar_usable_cnt_{EV}
    FROM cells WHERE cls_{EV} = 1
    ORDER BY opt_usable_pct_{EV} ASC, sar_usable_cnt_{EV} DESC LIMIT 10;
""")
conn.commit()
print("\n--- SQL: scene budget ---")
print(pd.read_sql_query("SELECT * FROM v_scene_budget", conn).to_string(index=False))
print("\n--- SQL: observability classes (event phase) ---")
df_classes_sql = pd.read_sql_query("SELECT * FROM v_class_summary", conn)
print(df_classes_sql.to_string(index=False))
print("\n--- SQL: top-10 SAR-recoverable cells ---")
print(pd.read_sql_query("SELECT * FROM v_top_recoverable", conn).to_string(index=False))
conn.close()
log("Block 4", f"Analytical database written: {db_path.name}")

# ============================================================================
# BLOCK 5 - CARTOGRAPHIC ENGINE (pure matplotlib, fed by the PyQGIS results)
# ============================================================================
# === VIZ-BEGIN ==============================================================
import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.patheffects as pe  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.collections import PolyCollection  # noqa: E402
from matplotlib.colors import BoundaryNorm, LinearSegmentedColormap, ListedColormap  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch, Rectangle  # noqa: E402
from PIL import Image  # noqa: E402

# ---- design system ---------------------------------------------------------
INK, MUTED, PAPER, GRID = "#14213d", "#5c677d", "#f6f4ee", "#d9dde3"
OPT_COLORS = ["#a50f15", "#ef6548", "#fdd49e", "#41ab5d"]
OPT_BINS = [0, 20, 35, 50, 100.0001]
OPT_LABELS = ["0–20 %", "20–35 %", "35–50 %", "> 50 %"]
OPT_CMAP, OPT_NORM = ListedColormap(OPT_COLORS), BoundaryNorm(OPT_BINS, 4)
SAR_COLORS = ["#e8eef9", "#9ecae1", "#4292c6", "#08306b"]
CLS_COLORS = {0: "#79c28f", 1: "#3b82c4", 2: "#c0392b"}
CLS_LABELS = {0: "Optical-sufficient", 1: "SAR-recoverable gap", 2: "Double blind-spot"}
NODATA = (0.80, 0.82, 0.85, 0.55)
RELIEF_CMAP = LinearSegmentedColormap.from_list("relief", ["#4a4743", "#9b968c", "#d8d3c8", "#f5f2ea"])
DELTA_CMAP = plt.get_cmap("RdBu", 7)
HALO = [pe.withStroke(linewidth=2.4, foreground="white", alpha=0.92)]
R_EARTH = 6378137.0

_avail = {f.name for f in font_manager.fontManager.ttflist}
for _fam in ("Inter", "Helvetica Neue", "Helvetica", "Arial", "Segoe UI", "DejaVu Sans"):
    if _fam in _avail:
        plt.rcParams["font.family"] = _fam
        break
plt.rcParams.update({"hatch.linewidth": 0.8, "axes.edgecolor": "#9aa3b2", "axes.labelcolor": MUTED,
                     "xtick.color": MUTED, "ytick.color": MUTED, "svg.fonttype": "none", "pdf.fonttype": 42})


def merc_x(lon):
    return np.radians(np.asarray(lon, float)) * R_EARTH


def merc_y(lat):
    return np.log(np.tan(np.pi / 4 + np.radians(np.asarray(lat, float)) / 2)) * R_EARTH


def sar_scheme(s_min: int):
    """SAR classes are anchored on the configured threshold, so legend == analysis."""
    bins = [-0.5, s_min - 0.5, s_min + 1.5, s_min + 3.5, 999]
    labels = [f"≤ {s_min - 1}", f"{s_min}–{s_min + 1}", f"{s_min + 2}–{s_min + 3}", f"≥ {s_min + 4}"]
    return ListedColormap(SAR_COLORS), BoundaryNorm(bins, 4), labels


# ---- basemap tiles -----------------------------------------------------------
def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return x, y


def tile_bounds_merc(x, y, z):
    size = 2 * math.pi * R_EARTH / 2 ** z
    x0, y1 = -math.pi * R_EARTH + x * size, math.pi * R_EARTH - y * size
    return x0, y1 - size, x0 + size, y1


def fetch_basemap(sess, bbox, zoom, url_tpl, pad=0.04):
    lon_min, lat_min, lon_max, lat_max = bbox
    dx, dy = (lon_max - lon_min) * pad, (lat_max - lat_min) * pad
    tx0, ty0 = lonlat_to_tile(lon_min - dx, lat_max + dy, zoom)
    tx1, ty1 = lonlat_to_tile(lon_max + dx, lat_min - dy, zoom)
    jobs = [(tx, ty) for ty in range(ty0, ty1 + 1) for tx in range(tx0, tx1 + 1)]

    def get(job):
        try:
            r = sess.get(url_tpl.format(z=zoom, x=job[0], y=job[1]), timeout=20)
            r.raise_for_status()
            return job, Image.open(BytesIO(r.content)).convert("L")
        except Exception:
            return job, None

    mosaic, ok = Image.new("L", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), 235), 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for (tx, ty), im in ex.map(get, jobs):
            if im is not None:
                mosaic.paste(im, ((tx - tx0) * 256, (ty - ty0) * 256))
                ok += 1
    if ok == 0:
        return None
    left, _, _, top = tile_bounds_merc(tx0, ty0, zoom)
    _, bottom, right, _ = tile_bounds_merc(tx1, ty1, zoom)
    arr = np.asarray(mosaic, dtype=float)
    return {"arr": arr, "extent": (left, right, bottom, top),
            "vmin": float(np.percentile(arr, 1.5)), "vmax": float(np.percentile(arr, 99.5))}


# ---- map building blocks ----------------------------------------------------
def draw_cells(ax, rings, facecolors, edge=(1, 1, 1, 0.65), lw=0.7, hatch=None, zorder=3):
    if len(rings) == 0:
        return
    pc = PolyCollection(rings, facecolors=facecolors, edgecolors=edge, linewidths=lw, zorder=zorder)
    if hatch:
        pc.set_hatch(hatch)
    ax.add_collection(pc)


def colors_for(values, cmap, norm, alpha=0.80):
    out = []
    for v in values:
        out.append(NODATA if np.isnan(v) else (*cmap(norm(v))[:3], alpha))
    return out


def add_scalebar(ax, lat, km=20, anchor=(0.035, 0.055)):
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    L = km * 1000 / math.cos(math.radians(lat))          # Mercator -> ground distance
    sx, sy = x0 + (x1 - x0) * anchor[0], y0 + (y1 - y0) * anchor[1]
    h, yspan, xspan = (y1 - y0) * 0.011, (y1 - y0), (x1 - x0)
    ax.add_patch(Rectangle((sx - xspan * 0.014, sy - yspan * 0.040), L + xspan * 0.028, h + yspan * 0.056,
                           facecolor="white", alpha=0.78, edgecolor="none", zorder=11))
    for k in range(2):
        ax.add_patch(Rectangle((sx + k * L / 2, sy), L / 2, h, facecolor=INK if k == 0 else "white",
                               edgecolor=INK, lw=0.6, zorder=12))
    for frac, txt in ((0, "0"), (0.5, f"{km // 2}"), (1, f"{km} km")):
        ax.text(sx + frac * L, sy - yspan * 0.008, txt, fontsize=7, ha="center", va="top", color=INK, zorder=13)


def add_north(ax):
    ax.annotate("", xy=(0.95, 0.935), xytext=(0.95, 0.865), xycoords="axes fraction",
                arrowprops=dict(arrowstyle="-|>", color=INK, lw=1.5, mutation_scale=13), zorder=13)
    ax.text(0.95, 0.955, "N", transform=ax.transAxes, ha="center", va="bottom", fontsize=11,
            fontweight="bold", color=INK, path_effects=HALO, zorder=13)


def draw_labels(ax, ctx, fs=7.2):
    xs = ax.get_xlim()
    off = (xs[1] - xs[0]) * 0.006
    for pk in ctx.get("peaks", []):
        x, y = merc_x(pk["lon"]), merc_y(pk["lat"])
        ax.plot(x, y, marker="^", ms=4.6, mfc="#3b2f2f", mec="white", mew=0.6, zorder=9)
        ax.text(x + off, y + off * 0.6, f"{pk['name']}  {pk['ele']:,.0f} m", fontsize=fs - 0.6, style="italic",
                color="#3b2f2f", ha="left", va="bottom", path_effects=HALO, zorder=10)
    for pl in ctx.get("places", []):
        x, y = merc_x(pl["lon"]), merc_y(pl["lat"])
        ax.plot(x, y, marker="o", ms=3.6, mfc="white", mec=INK, mew=1.0, zorder=9)
        ax.text(x + off, y + off * 0.6, pl["name"], fontsize=fs, fontweight="bold", color=INK,
                ha="left", va="bottom", path_effects=HALO, zorder=10)


def map_frame(ax, ctx, ticks=True, scalebar=True, north=False, labels=True, sb_km=20):
    lon_min, lat_min, lon_max, lat_max = ctx["bbox"]
    bm = ctx.get("basemap")
    if bm:
        ax.imshow(bm["arr"], extent=bm["extent"], origin="upper", cmap=RELIEF_CMAP, vmin=bm["vmin"],
                  vmax=bm["vmax"], interpolation="bilinear", aspect="auto", zorder=0)
    else:
        ax.set_facecolor("#e7e9ee")
    x0, x1, y0, y1 = merc_x(lon_min), merc_x(lon_max), merc_y(lat_min), merc_y(lat_max)
    px, py = (x1 - x0) * 0.025, (y1 - y0) * 0.025
    ax.set_xlim(x0 - px, x1 + px)
    ax.set_ylim(y0 - py, y1 + py)
    ax.set_aspect("equal", adjustable="box")
    if ticks:
        lons = np.round(np.arange(math.ceil(lon_min * 5) / 5, lon_max + 1e-9, 0.2), 1)
        lats = np.round(np.arange(math.ceil(lat_min * 5) / 5, lat_max + 1e-9, 0.2), 1)
        ax.set_xticks(merc_x(lons))
        ax.set_xticklabels([f"{v:.1f}°E" for v in lons], fontsize=7.5)
        ax.set_yticks(merc_y(lats))
        ax.set_yticklabels([f"{v:.1f}°N" for v in lats], fontsize=7.5)
        ax.tick_params(length=3, width=0.8)
    else:
        ax.set_xticks([])
        ax.set_yticks([])
    for sp in ax.spines.values():
        sp.set_linewidth(0.9)
    if labels:
        draw_labels(ax, ctx)
    if scalebar:
        add_scalebar(ax, ctx["lat_mid"], sb_km)
    if north:
        add_north(ax)


def panel_title(ax, text, sub, size=12.5):
    ax.set_title(text, loc="left", fontsize=size, fontweight="bold", color=INK, pad=18)
    ax.text(0, 1.012, sub, transform=ax.transAxes, fontsize=8.6, color=MUTED, va="bottom", ha="left")


def legend_strip(ax, handles, title, ncol, fs=8.5):
    ax.axis("off")
    leg = ax.legend(handles=handles, title=title, loc="center", ncol=ncol, frameon=False, fontsize=fs,
                    title_fontsize=fs, handlelength=1.5, handleheight=1.0, columnspacing=1.3, borderaxespad=0)
    leg._legend_box.align = "center"
    leg.get_title().set_color(MUTED)


def patch(color, label, hatch=None, edge="#7b8494"):
    return Patch(facecolor=color, edgecolor=edge, linewidth=0.6, label=label, hatch=hatch)


def optical_handles():
    return [patch(c, l) for c, l in zip(OPT_COLORS, OPT_LABELS)] + [patch(NODATA[:3], "no scene")]


def sar_handles(s_min):
    cmap, _, labels = sar_scheme(s_min)
    return [patch(c, l) for c, l in zip(SAR_COLORS, labels)]


def class_handles():
    return [patch(CLS_COLORS[0], CLS_LABELS[0]), patch(CLS_COLORS[1], CLS_LABELS[1]),
            patch(CLS_COLORS[2], CLS_LABELS[2], hatch="////", edge="#7f1d1d")]


def draw_optical(ax, df, tag, ctx, **kw):
    v = df[f"opt_usable_pct_{tag}"].to_numpy(float)
    map_frame(ax, ctx, **kw)
    draw_cells(ax, df["ring"].tolist(), colors_for(v, OPT_CMAP, OPT_NORM))
    nd = [r for r, x in zip(df["ring"], v) if np.isnan(x)]
    draw_cells(ax, nd, "none", edge="#8a93a3", hatch="////", lw=0.4, zorder=4)


def draw_sar(ax, df, tag, ctx, s_min, **kw):
    cmap, norm, _ = sar_scheme(s_min)
    map_frame(ax, ctx, **kw)
    draw_cells(ax, df["ring"].tolist(), colors_for(df[f"sar_usable_cnt_{tag}"].to_numpy(float), cmap, norm))


def draw_classes(ax, df, tag, ctx, **kw):
    cls = df[f"cls_{tag}"].to_numpy(int)
    map_frame(ax, ctx, **kw)
    cols = [(*matplotlib.colors.to_rgb(CLS_COLORS[c]), 0.62 if c == 0 else 0.78) for c in cls]
    draw_cells(ax, df["ring"].tolist(), cols)
    dbl = [r for r, c in zip(df["ring"], cls) if c == 2]
    draw_cells(ax, dbl, "none", edge="#7f1d1d", hatch="////", lw=0.8, zorder=4)
    rec = [r for r, c in zip(df["ring"], cls) if c == 1]
    draw_cells(ax, rec, "none", edge="#1d4f91", lw=1.3, zorder=4)


# ---- analytic charts ---------------------------------------------------------
def style_chart(ax, title, sub):
    ax.set_facecolor("white")
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.tick_params(labelsize=8)
    panel_title(ax, title, sub, size=11.5)


def plot_timeline(ax, meteo, scenes, peak_win, title_sub):
    style_chart(ax, "D  Weather vs. acquisitions", title_sub)
    dates = pd.to_datetime(meteo["date"])
    thr = CONFIG["max_cloud_pct"]
    for pk, period in CONFIG["phases"].items():
        a, b = (pd.Timestamp(x) for x in period.split("/"))
        hot = pk == CONFIG["event_phase"]
        ax.axvspan(a, b + pd.Timedelta(days=1), color="#fde8e4" if hot else "#eef2f7", zorder=0, lw=0)
        ax.text(a + (b - a) / 2, 0.985, CONFIG["phase_labels"][pk][0].upper(), transform=ax.get_xaxis_transform(),
                ha="center", va="top", fontsize=7.8, fontweight="bold", color="#9b2226" if hot else MUTED, zorder=7)
    ax.bar(dates, meteo["precip_mm"], width=0.85, color="#6fa3d8", zorder=3)
    ax.set_ylabel("Precipitation (mm/day)", fontsize=8.5)
    ax.set_ylim(0, max(float(meteo["precip_mm"].max()) * 1.25, 5))
    axr = ax.twinx()
    axr.spines["top"].set_visible(False)
    axr.plot(dates, meteo["meteo_cloud_pct"], color="#6b7785", lw=1.3, zorder=4)
    s2 = scenes[(scenes["sensor"] == "Optical_Sentinel2") & scenes["cloud_pct"].notna()]
    d2, ok = pd.to_datetime(s2["date"]), s2["usable"].to_numpy(bool)
    axr.scatter(d2[ok], s2["cloud_pct"][ok], s=17, c="#2f9e60", edgecolors="white", linewidths=0.4, zorder=6)
    axr.scatter(d2[~ok], s2["cloud_pct"][~ok], s=17, c="#d1495b", edgecolors="white", linewidths=0.4, zorder=6)
    d1 = pd.to_datetime(scenes.loc[scenes["sensor"] == "SAR_Sentinel1", "date"])
    axr.scatter(d1, np.full(len(d1), -7.0), marker="|", s=70, c="#08519c", linewidths=1.1, zorder=6)
    axr.axhline(thr, ls=(0, (4, 3)), color="#2f9e60", lw=0.9, zorder=2)
    axr.set_ylim(-14, 105)
    axr.set_yticks([0, 20, 40, 60, 80, 100])
    axr.set_ylabel("Cloud cover (%)", fontsize=8.5)
    axr.tick_params(labelsize=8)
    if peak_win:
        a, b = pd.Timestamp(peak_win["start"]), pd.Timestamp(peak_win["end"]) + pd.Timedelta(days=1)
        ax.axvspan(a, b, color="#c0392b", alpha=0.17, zorder=1, lw=0)
        ax.text(a + (b - a) / 2, ax.get_ylim()[1] * 0.90, f"peak 5 d · {peak_win['mm']:.0f} mm", ha="center",
                va="top", fontsize=7.6, color="#9b2226", fontweight="bold",
                bbox=dict(boxstyle="round,pad=0.2", fc="white", ec="none", alpha=0.85), zorder=8)
    ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO, interval=2))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    ax.set_xlim(dates.min() - pd.Timedelta(days=1), dates.max() + pd.Timedelta(days=1))
    handles = [Patch(facecolor="#6fa3d8", label="Precipitation"),
               Line2D([0], [0], color="#6b7785", lw=1.5, label="Modelled cloud cover"),
               Line2D([0], [0], marker="o", color="none", mfc="#2f9e60", mec="white", ms=7, label=f"S2 scene ≤ {thr:.0f} % cloud"),
               Line2D([0], [0], marker="o", color="none", mfc="#d1495b", mec="white", ms=7, label=f"S2 scene > {thr:.0f} %"),
               Line2D([0], [0], marker="|", color="#08519c", lw=0, ms=10, mew=1.4, label="S1 SAR acquisition")]
    ax.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, -0.13), ncol=3, frameon=False, fontsize=7.8)


def plot_class_shares(ax, df):
    style_chart(ax, "E  Complementarity by phase", "share of analytical cells")
    for i, (pk, tag) in enumerate(TAG.items()):
        bottom = 0.0
        for c in (0, 1, 2):
            sh = float((df[f"cls_{tag}"] == c).mean() * 100)
            ax.bar(i, sh, bottom=bottom, width=0.62, color=CLS_COLORS[c], lw=0.8,
                   edgecolor="#7f1d1d" if c == 2 else "white", hatch="////" if c == 2 else None)
            if sh >= 6:
                ax.text(i, bottom + sh / 2, f"{sh:.0f} %", ha="center", va="center", fontsize=8.5,
                        fontweight="bold", color=INK, path_effects=HALO)
            bottom += sh
    ax.set_xticks(range(len(TAG)))
    ax.set_xticklabels([f"{CONFIG['phase_labels'][pk][0]}\n{CONFIG['phase_labels'][pk][1]}" for pk in TAG], fontsize=8)
    ax.set_ylim(0, 100)
    ax.set_ylabel("% of cells", fontsize=8.5)


def plot_elevation(ax, df):
    col = f"opt_usable_pct_{EV}"
    d = df[["elev_mean_m", col, f"cls_{EV}"]].dropna()
    style_chart(ax, "F  Does altitude explain the clouds?", "optical usability vs. mean cell elevation")
    if len(d) < 6:
        ax.text(0.5, 0.5, "elevation API unavailable", transform=ax.transAxes, ha="center", color=MUTED)
        return None
    ax.scatter(d["elev_mean_m"], d[col], c=[CLS_COLORS[c] for c in d[f"cls_{EV}"]], s=34, edgecolors="white",
               linewidths=0.6, zorder=3, alpha=0.95)
    k, b = np.polyfit(d["elev_mean_m"], d[col], 1)
    xs = np.linspace(d["elev_mean_m"].min(), d["elev_mean_m"].max(), 20)
    ax.plot(xs, k * xs + b, color=INK, lw=1.3, ls=(0, (5, 3)), zorder=4)
    r = float(np.corrcoef(d["elev_mean_m"], d[col])[0, 1])
    ax.text(0.04, 0.95, f"r = {r:+.2f}   (n = {len(d)})", transform=ax.transAxes, va="top", fontsize=9,
            fontweight="bold", color=INK, bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=GRID))
    ax.axhline(CONFIG["opt_threshold_pct"], color="#c0392b", lw=0.9, ls=":", zorder=2)
    ax.set_xlabel("Mean elevation (m)", fontsize=8.5)
    ax.set_ylabel("Usable optical (%)", fontsize=8.5)
    ax.grid(color=GRID, lw=0.5, alpha=0.7)
    return r


def plot_sensitivity(ax, df):
    style_chart(ax, "G  Threshold sensitivity", "% of cells that are SAR-recoverable gaps")
    opt = df[f"opt_usable_pct_{EV}"].fillna(0).to_numpy(float)
    sar = df[f"sar_usable_cnt_{EV}"].to_numpy(float)
    o_grid = sorted(set([20, 25, 30, 35, 40, 50, int(CONFIG["opt_threshold_pct"])]))
    s_grid = sorted(set(range(CONFIG["sar_min_passes"] - 4, CONFIG["sar_min_passes"] + 4, 1)))
    z = np.array([[float(np.mean((opt <= o) & (sar >= s)) * 100) for s in s_grid] for o in o_grid])
    ax.imshow(z, cmap="Blues", vmin=0, vmax=max(60, z.max()), aspect="auto", origin="lower")
    for i in range(z.shape[0]):
        for j in range(z.shape[1]):
            ax.text(j, i, f"{z[i, j]:.0f}", ha="center", va="center", fontsize=7.6,
                    color="white" if z[i, j] > 0.55 * max(60, z.max()) else INK)
    ci, cj = o_grid.index(int(CONFIG["opt_threshold_pct"])), s_grid.index(CONFIG["sar_min_passes"])
    ax.add_patch(Rectangle((cj - 0.5, ci - 0.5), 1, 1, fill=False, ec="#c0392b", lw=2.0))
    ax.set_xticks(range(len(s_grid)))
    ax.set_xticklabels([f"≥{s}" for s in s_grid], fontsize=7.6)
    ax.set_yticks(range(len(o_grid)))
    ax.set_yticklabels([f"≤{o}" for o in o_grid], fontsize=7.6)
    ax.set_xlabel("SAR passes required", fontsize=8.5)
    ax.set_ylabel("Optical threshold (%)", fontsize=8.5)
    for s in ax.spines.values():
        s.set_visible(False)


def kpi_card(ax, x, w, label, value, caption, accent):
    ax.add_patch(Rectangle((x, 0.04), w, 0.90, transform=ax.transAxes, fc="white", ec=GRID, lw=1.0, zorder=1))
    ax.add_patch(Rectangle((x, 0.04), 0.0045, 0.90, transform=ax.transAxes, fc=accent, ec="none", zorder=2))
    ax.text(x + 0.014, 0.80, label, transform=ax.transAxes, fontsize=7.8, color=MUTED, fontweight="bold", va="center")
    ax.text(x + 0.014, 0.47, value, transform=ax.transAxes, fontsize=24, color=INK, fontweight="bold", va="center")
    ax.text(x + 0.014, 0.15, caption, transform=ax.transAxes, fontsize=8, color=MUTED, va="center")


def footer(fig, extra=""):
    t = (f"Sources: Copernicus Sentinel-1 GRD & Sentinel-2 L2A (Earth Search STAC) · Open-Meteo Archive & Elevation APIs · "
         f"OpenStreetMap (Overpass) · {CONFIG['basemap']['credit']} · {CONFIG['grid_size_m'] // 1000} km grid ({CONFIG['metric_epsg']}). "
         f"Usable S2 scene = cloud ≤ {CONFIG['max_cloud_pct']:.0f} %; a scene observes a cell if it covers ≥ "
         f"{CONFIG['min_footprint_overlap'] * 100:.0f} % of it.  {extra}")
    fig.text(0.03, 0.012, t, fontsize=7.6, color=MUTED, ha="left", va="bottom")


# ---- poster 1 : dashboard ----------------------------------------------------
def make_dashboard(df, meteo, scenes, ctx, wx, kpi, peak_win, out_stem):
    fig = plt.figure(figsize=(22, 14), facecolor=PAPER)
    s_min = CONFIG["sar_min_passes"]
    ax_h = fig.add_axes([0.03, 0.885, 0.94, 0.105])
    ax_h.axis("off")
    ax_h.text(0, 0.80, "Seeing through the storm", fontsize=29, fontweight="bold", color=INK, va="center")
    ax_h.text(0, 0.42, f"Sentinel-2 optical vs Sentinel-1 C-band SAR observability  ·  {CONFIG['region_label']}  ·  "
                       f"{CONFIG['phase_labels'][CONFIG['event_phase']][1]} crisis window", fontsize=12.5, color=INK, va="center")
    ax_h.text(0, 0.12, wx, fontsize=10.5, color=MUTED, va="center")
    cards = [("OPTICAL USABLE · CRISIS", f"{kpi['opt_ev']:.0f} %", f"{kpi['opt_delta']:+.0f} pts vs {CONFIG['phase_labels'][CONFIG['reference_phase']][1]}", "#ef6548"),
             ("SAR PASSES PER CELL", f"{kpi['sar_ev']:.1f}", f"{kpi['n_s1']} Sentinel-1 scenes ingested", "#3b82c4"),
             ("SAR-RECOVERABLE GAPS", f"{kpi['n_rec']}", f"{kpi['pct_rec']:.0f} % of {kpi['n_cells']} cells · {kpi['km2_rec']:,.0f} km²", "#3b82c4"),
             ("DOUBLE BLIND-SPOTS", f"{kpi['n_dbl']}", f"{kpi['pct_dbl']:.0f} % of cells · {kpi['km2_dbl']:,.0f} km²", "#c0392b")]
    for k, (a, b, c, d) in enumerate(cards):
        kpi_card(ax_h, 0.555 + k * 0.1125, 0.105, a, b, c, d)

    gs = fig.add_gridspec(2, 3, left=0.03, right=0.97, top=0.835, bottom=0.385, hspace=0.13, wspace=0.05,
                          height_ratios=[1, 0.11])
    ax_a, ax_b, ax_c = (fig.add_subplot(gs[0, i]) for i in range(3))
    draw_optical(ax_a, df, EV, ctx, north=False)
    panel_title(ax_a, "A  Sentinel-2 optical usability", "share of cloud-free acquisitions per 10 km cell")
    draw_sar(ax_b, df, EV, ctx, s_min)
    panel_title(ax_b, "B  Sentinel-1 SAR continuity", "usable all-weather passes per 10 km cell")
    draw_classes(ax_c, df, EV, ctx, north=True)
    panel_title(ax_c, "C  Multi-sensor synthesis",
                f"optical ≤ {CONFIG['opt_threshold_pct']:.0f} %  ×  SAR ≥ {s_min} passes")
    legend_strip(fig.add_subplot(gs[1, 0]), optical_handles(), f"Usable optical rate (S2 scenes with ≤ {CONFIG['max_cloud_pct']:.0f} % cloud)", 5)
    legend_strip(fig.add_subplot(gs[1, 1]), sar_handles(s_min), "Usable Sentinel-1 passes in the crisis window", 4)
    legend_strip(fig.add_subplot(gs[1, 2]), class_handles(), "Observability class", 3, fs=8.2)

    gb = fig.add_gridspec(1, 4, left=0.03, right=0.97, top=0.325, bottom=0.105, wspace=0.30,
                          width_ratios=[2.2, 1.0, 1.05, 1.05])
    plot_timeline(fig.add_subplot(gb[0, 0]), meteo, scenes, peak_win, "daily precipitation, modelled cloud cover and satellite passes")
    plot_class_shares(fig.add_subplot(gb[0, 1]), df)
    r = plot_elevation(fig.add_subplot(gb[0, 2]), df)
    plot_sensitivity(fig.add_subplot(gb[0, 3]), df)
    footer(fig, "Datetimes UTC.")
    fig.savefig(f"{out_stem}.png", dpi=CONFIG["dpi"], facecolor=fig.get_facecolor())
    fig.savefig(f"{out_stem}.pdf", facecolor=fig.get_facecolor())
    plt.close(fig)
    return r


# ---- poster 2 : phase atlas ---------------------------------------------------
def make_atlas(df, ctx, scene_counts, out_stem):
    s_min = CONFIG["sar_min_passes"]
    cmap_s, norm_s, _ = sar_scheme(s_min)
    fig = plt.figure(figsize=(21, 11.8), facecolor=PAPER)
    ax_h = fig.add_axes([0.03, 0.93, 0.94, 0.055])
    ax_h.axis("off")
    ax_h.text(0, 0.72, "Phase atlas — how the storm changed what satellites could see", fontsize=22,
              fontweight="bold", color=INK, va="center")
    ax_h.text(0, 0.18, f"{CONFIG['region_label']}  ·  automatically generated for every phase defined in the pipeline configuration",
              fontsize=11, color=MUTED, va="center")
    gs = fig.add_gridspec(4, 4, left=0.045, right=0.975, top=0.86, bottom=0.045, hspace=0.30, wspace=0.05,
                          height_ratios=[1, 0.17, 1, 0.17])
    d_bins = [-100, -40, -20, -5, 5, 20, 40, 100]
    d_norm = BoundaryNorm(d_bins, 7)
    ds_bins = [-30, -4, -2, -0.5, 0.5, 2, 4, 30]
    ds_norm = BoundaryNorm(ds_bins, 7)
    first = True
    for c, (pk, tag) in enumerate(TAG.items()):
        lab, sub = CONFIG["phase_labels"][pk]
        n2, n1 = scene_counts.get((pk, "Optical_Sentinel2"), 0), scene_counts.get((pk, "SAR_Sentinel1"), 0)
        ax = fig.add_subplot(gs[0, c])
        draw_optical(ax, df, tag, ctx, ticks=False, scalebar=(c == 0), north=(c == 0), labels=(c == 0))
        panel_title(ax, f"{lab} · {sub}", f"{n2} Sentinel-2 scenes", size=12)
        ax.text(0.03, 0.965, f"mean {np.nanmean(df[f'opt_usable_pct_{tag}']):.0f} %", transform=ax.transAxes, va="top",
                fontsize=9.5, fontweight="bold", color=INK, bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=GRID, alpha=0.92), zorder=14)
        if c == 0:
            ax.text(-0.035, 0.5, "SENTINEL-2 OPTICAL", transform=ax.transAxes, rotation=90, va="center", ha="right",
                    fontsize=11, fontweight="bold", color=MUTED)
        ax = fig.add_subplot(gs[2, c])
        draw_sar(ax, df, tag, ctx, s_min, ticks=False, scalebar=False, labels=(c == 0))
        panel_title(ax, f"{lab} · {sub}", f"{n1} Sentinel-1 scenes", size=12)
        ax.text(0.03, 0.965, f"mean {df[f'sar_usable_cnt_{tag}'].mean():.1f} passes", transform=ax.transAxes, va="top",
                fontsize=9.5, fontweight="bold", color=INK, bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=GRID, alpha=0.92), zorder=14)
        if c == 0:
            ax.text(-0.035, 0.5, "SENTINEL-1 C-BAND SAR", transform=ax.transAxes, rotation=90, va="center", ha="right",
                    fontsize=11, fontweight="bold", color=MUTED)
    # delta column
    lab_ref = CONFIG["phase_labels"][CONFIG["reference_phase"]][0]
    ax = fig.add_subplot(gs[0, 3])
    map_frame(ax, ctx, ticks=False, scalebar=False, labels=False)
    draw_cells(ax, df["ring"].tolist(), colors_for(df["opt_delta_pts"].to_numpy(float), DELTA_CMAP, d_norm, 0.85))
    panel_title(ax, f"Δ Crisis vs {lab_ref}", "change in usable optical share (points)", size=12)
    ax.text(0.03, 0.965, f"mean {np.nanmean(df['opt_delta_pts']):+.0f} pts", transform=ax.transAxes, va="top",
            fontsize=9.5, fontweight="bold", color=INK, bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=GRID, alpha=0.92), zorder=14)
    ax = fig.add_subplot(gs[2, 3])
    map_frame(ax, ctx, ticks=False, scalebar=False, labels=False)
    draw_cells(ax, df["ring"].tolist(), colors_for(df["sar_delta_cnt"].to_numpy(float), DELTA_CMAP, ds_norm, 0.85))
    panel_title(ax, f"Δ Crisis vs {lab_ref}", "change in usable SAR passes", size=12)
    ax.text(0.03, 0.965, f"mean {df['sar_delta_cnt'].mean():+.1f} passes", transform=ax.transAxes, va="top",
            fontsize=9.5, fontweight="bold", color=INK, bbox=dict(boxstyle="round,pad=0.3", fc="white", ec=GRID, alpha=0.92), zorder=14)
    # legends
    legend_strip(fig.add_subplot(gs[1, 0:3]), optical_handles(), f"Usable optical rate (≤ {CONFIG['max_cloud_pct']:.0f} % cloud)", 5)
    legend_strip(fig.add_subplot(gs[3, 0:3]), sar_handles(s_min), "Usable Sentinel-1 passes per phase", 4)
    dl = ["< −40", "−40…−20", "−20…−5", "±5", "+5…+20", "+20…+40", "> +40"]
    legend_strip(fig.add_subplot(gs[1, 3]), [patch(DELTA_CMAP(i), l) for i, l in enumerate(dl)], "Δ points", 4, fs=7.6)
    dl2 = ["< −4", "−4…−2", "−2…−0.5", "±0.5", "+0.5…+2", "+2…+4", "> +4"]
    legend_strip(fig.add_subplot(gs[3, 3]), [patch(DELTA_CMAP(i), l) for i, l in enumerate(dl2)], "Δ passes", 4, fs=7.6)
    footer(fig)
    fig.savefig(f"{out_stem}.png", dpi=CONFIG["dpi"], facecolor=fig.get_facecolor())
    fig.savefig(f"{out_stem}.pdf", facecolor=fig.get_facecolor())
    plt.close(fig)
# === VIZ-END ================================================================


# ---- feed the cartographic engine ------------------------------------------
basemap = None
if CONFIG["basemap"]["enabled"]:
    basemap = fetch_basemap(session, BBOX, CONFIG["basemap"]["zoom"], CONFIG["basemap"]["url"])
    log("Block 5", "Esri shaded-relief basemap " + ("mosaicked." if basemap else "unavailable -> flat background."))

ctx = {"bbox": BBOX, "lat_mid": lat_c, "basemap": basemap, "places": places, "peaks": peaks}
pe_row = df_meteo_phase[df_meteo_phase["phase"] == CONFIG["event_phase"]].iloc[0]
wx_txt = (f"{CONFIG['phase_labels'][CONFIG['event_phase']][1]}  ({lat_c}°N, {lon_c}°E):  "
          f"{pe_row['total_precip_mm']:.0f} mm precipitation  ·  {int(pe_row['rainy_days'])} rainy days  ·  "
          f"{pe_row['mean_cloud_pct']:.0f} % mean cloud cover")

n_cells = len(df_all)
rec = df_all[df_all[f"cls_{EV}"] == 1]
dbl = df_all[df_all[f"cls_{EV}"] == 2]
kpi = {"opt_ev": float(df_all[f"opt_usable_pct_{EV}"].mean()), "opt_delta": float(df_all["opt_delta_pts"].mean()),
       "sar_ev": float(df_all[f"sar_usable_cnt_{EV}"].mean()), "n_cells": n_cells,
       "n_s1": int(((df_scenes["sensor"] == "SAR_Sentinel1")).sum()),
       "n_rec": len(rec), "pct_rec": 100 * len(rec) / n_cells, "km2_rec": float(rec["area_km2"].sum()),
       "n_dbl": len(dbl), "pct_dbl": 100 * len(dbl) / n_cells, "km2_dbl": float(dbl["area_km2"].sum())}

scene_counts = df_scenes.groupby(["phase", "sensor"]).size().to_dict()
stem1 = dirs["maps"] / "01_EO_Observability_Dashboard"
stem2 = dirs["maps"] / "02_EO_Phase_Atlas"
r_elev = make_dashboard(df_all, df_meteo, df_scenes, ctx, wx_txt, kpi, peak, stem1)
make_atlas(df_all, ctx, scene_counts, stem2)
log("Block 5", f"Figures exported -> {stem1.name}.png/.pdf  &  {stem2.name}.png/.pdf")

# ============================================================================
# BLOCK 6 - STYLED QGIS PROJECT (open the .qgz in QGIS desktop)
# ============================================================================
try:
    def fill(hex_color, alpha=0.85):
        s = QgsFillSymbol.createSimple({"color": hex_color, "outline_color": "#ffffff", "outline_width": "0.2"})
        s.setOpacity(alpha)
        return s

    def graduated(layer, field, bins, colors, labels):
        rng = [QgsRendererRange(bins[i], bins[i + 1], fill(colors[i]), labels[i]) for i in range(len(colors))]
        layer.setRenderer(QgsGraduatedSymbolRenderer(field, rng))

    prj = QgsProject.instance()
    prj.clear()
    prj.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    tile_url = urllib.parse.quote(CONFIG["basemap"]["url"], safe=":/").replace("%7B", "%7B")
    tiles = QgsRasterLayer(f"type=xyz&url={tile_url}&zmax=13&zmin=0", CONFIG["basemap"]["credit"], "wms")
    if tiles.isValid():
        prj.addMapLayer(tiles)

    l_opt = QgsVectorLayer(str(final_grid_path), "Optical usability (crisis)", "ogr")
    graduated(l_opt, f"opt_usable_pct_{EV}", OPT_BINS, OPT_COLORS, OPT_LABELS)
    _, _, sar_labels = sar_scheme(CONFIG["sar_min_passes"])
    s_min = CONFIG["sar_min_passes"]
    l_sar = QgsVectorLayer(str(final_grid_path), "SAR passes (crisis)", "ogr")
    graduated(l_sar, f"sar_usable_cnt_{EV}", [-0.5, s_min - 0.5, s_min + 1.5, s_min + 3.5, 999], SAR_COLORS, sar_labels)
    l_cls = QgsVectorLayer(str(zones_gpkg), "Observability classes (crisis)", "ogr")
    l_cls.setRenderer(QgsCategorizedSymbolRenderer(f"cls_{EV}", [
        QgsRendererCategory(c, fill(CLS_COLORS[c], 0.8), CLS_LABELS[c]) for c in (0, 1, 2)]))
    for lyr in (l_opt, l_sar, l_cls):
        prj.addMapLayer(lyr)
    root = prj.layerTreeRoot()
    for lyr in (l_opt, l_sar):
        root.findLayer(lyr.id()).setItemVisibilityChecked(False)
    qgz = dirs["gis"] / "EO_Observability_Project.qgz"
    prj.write(str(qgz))
    log("Block 6", f"Styled QGIS project saved: {qgz.name}")
except Exception as exc:
    log("Block 6", f"[WARN] QGIS project export skipped ({exc}).")

# ============================================================================
# RUN REPORT
# ============================================================================
report = {"generated": datetime.now().isoformat(timespec="seconds"), "config": CONFIG,
          "weather_event_phase": {k: (v.item() if hasattr(v, "item") else v) for k, v in pe_row.to_dict().items()},
          "peak_5day_rain": peak, "kpi": kpi, "elevation_correlation_r": r_elev,
          "scenes": {f"{k[0]}|{k[1]}": int(v) for k, v in scene_counts.items()},
          "class_summary": df_classes_sql.to_dict(orient="records"), "outputs": str(project_dir)}
with open(project_dir / "run_report.json", "w", encoding="utf-8") as f:
    json.dump(report, f, indent=2, default=str)

print("\n" + "=" * 72)
print(f"DONE -> {project_dir}")
print(f"  optical usable {kpi['opt_ev']:.0f} % ({kpi['opt_delta']:+.0f} pts) | SAR {kpi['sar_ev']:.1f} passes/cell | "
      f"recoverable {kpi['n_rec']} | double blind {kpi['n_dbl']}")
print("=" * 72)
qgs.exitQgis()
