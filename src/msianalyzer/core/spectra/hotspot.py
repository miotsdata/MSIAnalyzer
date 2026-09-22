import logging
import sqlite3
from pathlib import Path

import numpy as np
from scipy.ndimage import label
from scipy.spatial import cKDTree

from msianalyzer.core.config.config import HotspotConfig
from msianalyzer.core.parser import blob_to_array
from msianalyzer.core.spectra.average_spectra import (
    detect_ms1_centroids,
    filter_intensities_mad,
)
from msianalyzer.core.utils.logging_utils import log_call

logger = logging.getLogger(__name__)


@log_call(source="db_path")
def build_ion_image(
    db_path: str | Path, mz_lo: float, mz_hi: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-pixel max intensity within `[mz_lo, mz_hi]`, read from the raw DB.

    Mirrors `get_average_ms1_spectra`'s pixel join, but scoped to one
    narrow m/z window and keyed by pixel (x, y) instead of binned across
    the whole mass range — used to validate a single hotspot candidate,
    not to build a full spectrum.

    Args:
        db_path: Path to the sample's raw database (parsed + pixel-mapped).
        mz_lo: Lower bound of the m/z window (inclusive).
        mz_hi: Upper bound of the m/z window (inclusive).

    Returns:
        `(x, y, value)` arrays, one entry per pixel that has a mapped MS1
        scan. `value` is 0 for a pixel with no intensity in the window.
    """
    conn = sqlite3.connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT sp.x, sp.y, s.mz_array, s.intensity_array
            FROM spatial_pixels sp
            JOIN pixel_ms1_scans p ON p.pixel_id = sp.pixel_id
            JOIN ms1_scans s ON s.scan_id = p.scan_id
            WHERE s.mz_max >= ? AND s.mz_min <= ?
            """,
            (mz_lo, mz_hi),
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    n = len(rows)
    x = np.empty(n, dtype=np.int64)
    y = np.empty(n, dtype=np.int64)
    value = np.zeros(n, dtype=np.float64)

    for i, (px, py, mz_blob, int_blob) in enumerate(rows):
        x[i] = px
        y[i] = py
        mz_array = blob_to_array(mz_blob)
        int_array = blob_to_array(int_blob)
        mask = (mz_array >= mz_lo) & (mz_array <= mz_hi)
        if mask.any():
            value[i] = int_array[mask].max()

    return x, y, value


def _grid_from_xyv(x: np.ndarray, y: np.ndarray, value: np.ndarray) -> np.ndarray:
    """Scatter per-pixel `(x, y, value)` triples into a dense 2D grid.

    Mirrors `core/plotting/heatmap.py`'s `pixel_grid_indices`/
    `_reconstruct_grid`, but reading raw `(x, y)` arrays straight from the
    DB instead of `adata.obsm["spatial"]`. Cells with no matching pixel
    are 0 (no signal), not NaN — unlike the heatmap's "missing pixel"
    case, an empty cell here is a real, meaningful measurement.
    """
    if x.size == 0:
        return np.zeros((0, 0), dtype=np.float64)

    unique_x = np.unique(x)
    unique_y = np.unique(y)
    x_index = np.searchsorted(unique_x, x)
    y_index = np.searchsorted(unique_y, y)

    grid = np.zeros((unique_y.size, unique_x.size), dtype=np.float64)
    grid[y_index, x_index] = value
    return grid


def spatial_coherence(grid: np.ndarray, *, min_value: float = 0.0) -> int:
    """Size (in pixels) of the largest 4-connected cluster of hit pixels.

    A real, spatially localized ion lights up a contiguous tissue region;
    a single noisy pixel does not. `grid` is thresholded to `> min_value`
    before connected-component labeling.

    Args:
        grid: 2D ion-image intensity grid, e.g. from `_grid_from_xyv`.
        min_value: Intensity floor a pixel must exceed to count as a hit.

    Returns:
        The largest connected component's pixel count, or 0 if there are
        no hits.
    """
    if grid.size == 0:
        return 0

    hits = grid > min_value
    if not hits.any():
        return 0

    labeled, n_components = label(hits)
    if n_components == 0:
        return 0

    counts = np.bincount(labeled.ravel())
    counts[0] = 0  # background label
    return int(counts.max())


def _drop_already_found(
    candidate_mzs: np.ndarray,
    candidate_intensities: np.ndarray,
    known_mzs: np.ndarray,
    *,
    ppm: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Drop candidates within `ppm` of an existing (mean-detected) peak."""
    if candidate_mzs.size == 0 or known_mzs.size == 0:
        return candidate_mzs, candidate_intensities

    tree = cKDTree(known_mzs[:, None])
    tol = candidate_mzs * ppm * 1e-6
    # Query each candidate's own tolerance individually — cKDTree needs a
    # single radius per call, so tolerance varies with m/z (loop is over
    # a small candidate set, not the full spectrum).
    keep = np.array(
        [
            len(tree.query_ball_point([mz], r=t)) == 0
            for mz, t in zip(candidate_mzs, tol)
        ]
    )
    return candidate_mzs[keep], candidate_intensities[keep]


@log_call
def detect_hotspot_candidates(
    bin_centers: np.ndarray,
    max_intensities: np.ndarray,
    mean_peaks_mzs: np.ndarray,
    *,
    db_path: str | Path,
    config: HotspotConfig,
) -> tuple[np.ndarray, np.ndarray]:
    """Find spatially-validated peaks present in the max spectrum but not
    already found by mean-based centroid detection.

    Args:
        bin_centers: Same bin centers used for the sample's mean spectrum.
        max_intensities: Per-bin max-across-pixels intensities (from
            `get_average_ms1_spectra(..., compute_max=True)`).
        mean_peaks_mzs: This sample's already mean-detected, MAD-filtered
            peak m/z values — candidates within `config.merge_ppm` of one
            of these are dropped as redundant.
        db_path: Path to the sample's raw database, used to build each
            surviving candidate's ion image for spatial validation.
        config: Hotspot rescue parameters.

    Returns:
        `(mzs, intensities)` of accepted hotspot peaks, sorted by m/z.
    """
    candidate_mzs, candidate_intensities = detect_ms1_centroids(
        bin_centers,
        max_intensities,
        baseline_factor=config.baseline_factor,
        prominence_factor=config.prominence_factor,
        merge_ppm=config.merge_ppm,
        baseline_method=config.baseline_method,
        baseline_percentile=config.baseline_percentile,
        local_window=config.local_window,
        smooth_sigma=config.smooth_sigma,
    )

    if candidate_mzs.size == 0:
        return candidate_mzs, candidate_intensities

    candidate_mzs, candidate_intensities = filter_intensities_mad(
        candidate_mzs,
        candidate_intensities,
        log=config.filter_mad_log,
        n_mads=config.filter_mad_nmads,
    )

    candidate_mzs, candidate_intensities = _drop_already_found(
        candidate_mzs, candidate_intensities, mean_peaks_mzs, ppm=config.merge_ppm
    )

    accepted_mzs = []
    accepted_intensities = []
    for mz, intensity in zip(candidate_mzs, candidate_intensities):
        x, y, value = build_ion_image(
            db_path,
            mz - config.ion_image_half_window_da,
            mz + config.ion_image_half_window_da,
        )
        grid = _grid_from_xyv(x, y, value)
        largest_component = spatial_coherence(grid)
        if largest_component >= config.min_component_pixels:
            accepted_mzs.append(mz)
            accepted_intensities.append(intensity)
        else:
            logger.debug(
                "hotspot candidate m/z %.4f rejected: largest contiguous "
                "cluster %d px < min_component_pixels %d",
                mz,
                largest_component,
                config.min_component_pixels,
            )

    return np.array(accepted_mzs, dtype=float), np.array(
        accepted_intensities, dtype=float
    )
