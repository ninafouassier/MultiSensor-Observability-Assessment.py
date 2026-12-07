# EO Observability Monitor: Sentinel-1 SAR vs Sentinel-2 Optical

## Key Results & Visual Outputs

### 1. Multi-Sensor Observability Dashboard
![Seeing through the storm – Multi-sensor observability dashboard](assets/01_EO_Observability_Dashboard.png)

### 2. Temporal Phase Atlas
![Temporal phase atlas](assets/02_EO_Phase_Atlas.png)


A Python / PyQGIS pipeline that measures how well **optical (Sentinel-2 L2A)** and **C-band radar (Sentinel-1 GRD)** observe the ground during an extreme weather event, and where radar fills the gaps left by clouds.

The default case study is the **Western/Central Alps, June–August 2024**, with July 2024 as the crisis window. Everything is retrieved from open APIs, so **no input file is required**.

## Question

Over a regular 10 km grid, for each period (before / during / after the event):

- How many **usable optical** acquisitions are there? (scene cloud cover <= 20 %)
- How many **Sentinel-1 passes** are available, whatever the weather?
- Which cells are **optically poor but SAR-capable** (*SAR-recoverable gaps*), and which stay blind to both sensors (*double blind-spots*)?

## Cell classification

Each grid cell is assigned one class per phase:

| Class | Label | Rule (defaults) |
|---|---|---|
| 0 | Optical-sufficient | usable optical share > 35 % |
| 1 | SAR-recoverable gap | usable optical share <= 35 % **and** >= 10 SAR passes |
| 2 | Double blind-spot | usable optical share <= 35 % **and** < 10 SAR passes |

Cells with no optical scene at all count as optically poor. All thresholds are set in CONFIG and are the single source of truth for maps, SQL views and legends.

## Pipeline

1. **Analytical grid (PyQGIS):** reproject the study extent to EPSG:32632, create a 10 km grid, clip it, and drop edge slivers (area ratio < 0.5).
2. **Scene inventory:** paginated queries to the [Earth Search STAC API](https://earth-search.aws.element84.com/v1) for Sentinel-2 L2A and Sentinel-1 GRD in each phase window, keeping scene footprints and cloud cover metadata.
3. **Spatial intersection:** a scene counts for a cell if it covers at least 50 % of the cell (QgsSpatialIndex for speed).
4. **Ancillary data:** daily precipitation and cloud cover (Open-Meteo Archive), mean elevation per cell from a 3x3 DEM sample (Open-Meteo Elevation), town and peak labels (OpenStreetMap Overpass), basemap (Esri World Shaded Relief tiles).
5. **Database and GIS outputs:** SQLite database with SQL views, GeoPackages and a styled QGIS project.
6. **Cartography:** a multi-panel dashboard and a before/during/after atlas (PNG and PDF).

## Requirements

The script uses **standalone PyQGIS**, so run it in a conda environment that includes QGIS:

    conda create -n eo-obs -c conda-forge python=3.11 qgis numpy pandas requests matplotlib pillow urllib3
    conda activate eo-obs

An internet connection is required (all data comes from public APIs; no API key needed).

## Usage

    python MultiSensor-Observability-Assessment.py

To analyse another area or event, edit the CONFIG block: bbox_wgs84, metric_epsg (a UTM zone suited to your area), phases, event_phase and reference_phase.

### Main parameters

| Key | Default | Meaning |
|---|---|---|
| bbox_wgs84 | [6.75, 45.75, 8.05, 46.55] | Study extent |
| grid_size_m | 10000 | Grid cell size |
| min_footprint_overlap | 0.5 | Minimum share of a cell a scene must cover |
| max_cloud_pct | 20.0 | A Sentinel-2 scene is "usable" if cloud cover <= this value |
| opt_threshold_pct | 35.0 | Optically poor if usable share <= this value |
| sar_min_passes | 10 | SAR-capable if passes in the phase >= this value |
| phases | June / July / August 2024 | Pre-event, crisis and post-event windows |
| clean_previous_runs | True | See the warning below |

> **Warning:** with clean_previous_runs = True, every run deletes all EO_Observability_Monitor_* folders in the **current working directory**. Set it to False to keep earlier runs.

## Outputs

Each run creates a timestamped folder:

    EO_Observability_Monitor_<timestamp>/
    ├── 01_api_data/        # raw STAC / weather JSON, scene inventory and statistics CSV
    ├── 02_geoprocessing/   # analytical grid, footprints, final grid, critical cells, zones (GeoPackage), QGIS project (.qgz)
    ├── 03_database/        # eo_analytics.sqlite
    ├── 04_output_maps/     # 01_EO_Observability_Dashboard and 02_EO_Phase_Atlas (PNG + PDF)
    └── run_report.json

The SQLite database contains the tables cells, scenes, weather_daily, weather_phase and three views:

| View | Content |
|---|---|
| v_scene_budget | Number and share of usable scenes per phase and sensor |
| v_class_summary | Cells, area, mean optical share, mean SAR passes and mean elevation per class (event phase) |
| v_top_recoverable | The 10 most optically-limited cells that SAR can still observe |

Example:

    sqlite3 03_database/eo_analytics.sqlite "SELECT * FROM v_class_summary;"

## Limitations

- **Metadata-based, not pixel-based.** Optical usability relies on the scene-level cloud cover (eo:cloud_cover), not on a pixel-level cloud mask inside each cell. A scene that is 15 % cloudy may be fully cloudy over a given cell, and vice versa.
- **"Observed" means "covered".** A scene counts if its footprint covers at least 50 % of the cell; the actual image content is not analysed. SAR pass counts measure acquisition opportunities, not information content (e.g. radar shadow and layover in steep terrain are not considered).
- **User-defined thresholds.** The 20 % cloud limit, 35 % optical share and 10 SAR passes are choices, not physical constants. The sensitivity of the classes to these values should be checked for any new study.
- **Coarse spatial scale.** Results are aggregated on a 10 km grid and say little about local conditions in a valley or on a slope.
- **Weather context is approximate.** Precipitation and cloud cover come from a single point (the centre of the extent) in a reanalysis, and are used for context only.
- **One event, one region.** No generalisation beyond the default case study is claimed.

## Data sources

- Sentinel-1 GRD and Sentinel-2 L2A metadata: Earth Search STAC API (Element 84)
- Weather and elevation: Open-Meteo Archive and Elevation APIs
- Place names: OpenStreetMap (Overpass API), © OpenStreetMap contributors
- Basemap: Esri World Shaded Relief

*Contains modified Copernicus Sentinel data.*


