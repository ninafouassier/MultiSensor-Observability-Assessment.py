# EO Observability Monitor — Sentinel-1 SAR vs. Sentinel-2 Optical

Automated Python/PyQGIS pipeline evaluating the complementarity between optical imagery (**Sentinel-2 L2A**) and C-band synthetic aperture radar (**Sentinel-1 GRD**) during an extreme weather event (Western/Central Alps, summer 2024)[span_1](start_span)[span_1](end_span).

## Objective
Quantify across a regular metric grid (10 km)[span_2](start_span)[span_2](end_span):
- the availability of usable optical acquisitions (scene cloud cover <= 20%)[span_3](start_span)[span_3](end_span),
- all-weather radar observation continuity (number of usable Sentinel-1 passes)[span_4](start_span)[span_4](end_span),
- areas where SAR compensates for optical data gaps (*SAR-recoverable gaps*) versus remaining double blind-spots[span_5](start_span)[span_5](end_span).

## Data Sources (100% API-Driven)
- **Copernicus Sentinel-1 GRD & Sentinel-2 L2A**: Earth Search STAC API (paginated queries)[span_6](start_span)[span_6](end_span)
- **Meteorology & Topography**: Open-Meteo Archive API (daily precipitation and cloud cover) and Elevation API (3x3 DEM sampling per cell)[span_7](start_span)[span_7](end_span)
- **Toponymy & Basemap**: OpenStreetMap (Overpass API) and Esri World Shaded Relief XYZ tiles[span_8](start_span)[span_8](end_span)

## Pipeline Architecture
1. **Metric Analytical Grid (PyQGIS)**: reprojection to `EPSG:32632`, 10 km grid generation, clipping, and edge-sliver filtering[span_9](start_span)[span_9](end_span).
2. **Multi-Phase STAC Retrieval**: scene inventory across pre-event, crisis, and post-event windows with reprojected vector footprints[span_10](start_span)[span_10](end_span).
3. **Spatial Intersection**: spatial indexing (`QgsSpatialIndex`) and minimum cell footprint overlap filtering (>= 50%)[span_11](start_span)[span_11](end_span).
4. **Analytical SQLite Database & GIS Outputs**: normalized tables and SQL views (`v_scene_budget`, `v_class_summary`, `v_top_recoverable`), GeoPackage exports, and a styled QGIS project (`.qgz`)[span_12](start_span)[span_12](end_span).
5. **Cartographic Engine**: automated generation of a multi-panel analytical dashboard and a diachronic phase atlas (PNG and PDF)[span_13](start_span)[span_13](end_span).

## Usage
Run inside the QGIS Python/conda environment[span_14](start_span)[span_14](end_span):

    python MultiSensor-Observability-Assessment.py

> **Idempotent Workspace Management:** By default (`"clean_previous_runs": True`), each run automatically removes previous output directories (`EO_Observability_Monitor_*`) in the working directory to maintain a clean workspace[span_15](start_span)[span_15](end_span). Set `"clean_previous_runs": False` in `CONFIG` to retain past runs[span_16](start_span)[span_16](end_span).

## Methodological Limitations
- Optical usability relies on scene-level cloud cover metadata (`eo:cloud_cover`) rather than pixel-level cloud masking within each grid cell[span_17](start_span)[span_17](end_span).
- Observability thresholds (optical usable rate and minimum SAR passes) are user-defined parameters in `CONFIG`[span_18](start_span)[span_18](end_span).
