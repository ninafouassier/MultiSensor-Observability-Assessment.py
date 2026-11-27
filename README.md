EO Observability Monitor — Sentinel-1 SAR vs. Sentinel-2 Optical
Automated Python/PyQGIS pipeline evaluating the complementarity between optical imagery (Sentinel-2 L2A) and C-band synthetic aperture radar (Sentinel-1 GRD) during an extreme weather event (Western/Central Alps, summer 2024).
Objective
Quantify across a regular metric grid (10 km):
• the availability of usable optical acquisitions (scene cloud cover <= 20%),
• all-weather radar observation continuity (number of usable Sentinel-1 passes),
• areas where SAR compensates for optical data gaps (SAR-recoverable gaps) versus remaining double blind-spots.
Data Sources (100% API-Driven)
• Copernicus Sentinel-1 GRD & Sentinel-2 L2A: Earth Search STAC API (paginated queries)
• Meteorology & Topography: Open-Meteo Archive API (daily precipitation and cloud cover) and Elevation API (3x3 DEM sampling per cell)
• Toponymy & Basemap: OpenStreetMap (Overpass API) and Esri World Shaded Relief XYZ tiles
Pipeline Architecture
1. Metric Analytical Grid (PyQGIS): reprojection to EPSG:32632, 10 km grid generation, clipping, and edge-sliver filtering.
2. Multi-Phase STAC Retrieval: scene inventory across pre-event, crisis, and post-event windows with reprojected vector footprints.
3. Spatial Intersection: spatial indexing (QgsSpatialIndex) and minimum cell footprint overlap filtering (>= 50%).
4. Analytical SQLite Database & GIS Outputs: normalized tables and SQL views (v_scene_budget, v_class_summary, v_top_recoverable), GeoPackage exports, and a styled QGIS project (.qgz).
5. Cartographic Engine: automated generation of a multi-panel analytical dashboard and a diachronic phase atlas (PNG and PDF).
Usage
Run inside the QGIS Python/conda environment:
python MultiSensor-Observability-Assessment.py
Idempotent Workspace Management: By default ("clean_previous_runs": True), each run automatically removes previous output directories (EO_Observability_Monitor_*) in the working directory to maintain a clean workspace. Set "clean_previous_runs": False in CONFIG to retain past runs.
Methodological Limitations
• Optical usability relies on scene-level cloud cover metadata (eo:cloud_cover) rather than pixel-level cloud masking within each grid cell.
• Observability thresholds (optical usable rate and minimum SAR passes) are user-defined parameters in CONFIG.
