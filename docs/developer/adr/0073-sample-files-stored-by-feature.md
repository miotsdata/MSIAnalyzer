# 73 — Per-sample `.h5ad` stored by feature; float32 `localMoranI`; metadata cache

**Status:** Accepted

## Context

A 45-sample analysis on the lab share (about 115 MB/s) opened every tab
slowly. The database queries took milliseconds; the time went into the
`.h5ad` files:

- Every matrix was stored by pixel (CSR). Visual Inspection draws one
  feature per sample, so `LightSample` read the whole layer of every sample
  and converted it to CSC: about 14 GB for the TIC layer alone, roughly
  2 minutes cold, again after each eviction from the 30 GB cache.
- The per-pixel `localMoranI` layer was dense float64: 43 GB of the
  ~120 GB. The GUI never reads it once `uns["localMoranSummary"]` exists
  (heatmaps recompute local Moran's I from the TIC column).
- The tabs' loaders opened all 45 files each time (var m/z, layer names,
  `uns` entries), about 2–3 s per pass, several passes per tab.

## Decision

- **Per-sample files are stored by feature.** A last run stage,
  `store_by_feature` (after feature correlation, before the report),
  rewrites each sample file: `.X` and sparse layers CSC, dense float
  layers float32 chunked one feature column per chunk
  (`h5ad_io.store_by_feature`). It writes a temporary file next to the
  original, checks shapes and stored-value counts, then renames it over the
  original. It's idempotent and best effort: if it fails, the file stays
  stored by pixel, which still works. `merged.h5ad` is built earlier from
  the CSR files and stays CSR: it is the scanpy entry point, and scanpy's
  per-pixel steps prefer CSR.
- **`LightSample` reads one column.** For a CSC file it loads nothing and
  puts a `_DiskColumn` reader in `uns[ON_DISK_COLUMNS_UNS_KEY]`;
  `heatmap._layer_column` (the one place column values are read) uses it.
  The file is opened per read: a handle kept open read-only would make
  HDF5 refuse the GUI's own `r+` writes. Old CSR files keep the
  load-and-convert path.
- **Layers added after the run follow `.X`'s format** (`h5ad_io.write_layer`):
  CSC in a sample file, CSR in `merged.h5ad`. Fill blanks, normalize to
  a feature and local Moran's I use it. `count_detected_per_row`
  (nFeatures backfill) handles CSC.
- **`localMoranI` is float32**, one feature column per chunk: half the
  size, and float32 precision is more than enough for display or
  thresholds. It stays in the files for downstream use.
- **Metadata cache.** `h5ad_io.cached_by_file` caches a reader's result
  per file until the file's modification time or size changes:
  `read_var_mz` (index and `mz` only, no annotation columns),
  `read_layer_names`, `read_uns_from_path`, `load_local_moran_summary`.
  The GUI loaders use these.
- **Existing analyses:** `msianalyzer store-by-feature <analysis folder>`
  converts them. Opening an analysis does not do it automatically, because
  that would rewrite tens of GB.

## Consequences

- Visual Inspection reads a few KB per sample and feature instead of whole
  layers, and the 30 GB cache no longer matters for it.
- scanpy reads CSC transparently. Pixel-wise steps (`normalize_total`,
  pixel subsetting, PCA) on a per-sample file are slower; start from
  `merged.h5ad`, or call `adata.X = adata.X.tocsr()` first.
- In-app per-pixel reads of sample files (ROI means, statistics) still
  work on CSC; scipy handles the row access.
- A write that leaves a file's size and mtime both unchanged would serve
  stale cached metadata (marked `ponytail:` in `cached_by_file`).
