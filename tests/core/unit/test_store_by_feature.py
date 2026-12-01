"""ADR 73: per-sample `.h5ad`s stored by feature (CSC), read one column at a
time by `LightSample`, and the per-file metadata cache."""

from __future__ import annotations

import os

import anndata as ad
import h5py
import numpy as np
import pandas as pd
import pytest
from scipy.sparse import csr_matrix

from msianalyzer.core.plotting.heatmap import (
    ON_DISK_COLUMNS_UNS_KEY,
    feature_value_range,
    render_heatmap_by_target,
)
from msianalyzer.core.plotting.light_sample import LightSample
from msianalyzer.core.utils import h5ad_io


def _write_sample(path):
    coords = [(2 * x, 2 * y) for y in range(4) for x in range(5)]
    n_pixels = len(coords)
    rng = np.random.default_rng(1)
    raw = rng.random((n_pixels, 4)).astype(np.float32) * 100
    raw[raw < 40] = 0  # sparse, with some empty pixels per feature
    obs = pd.DataFrame(
        {"x": [c[0] for c in coords], "y": [c[1] for c in coords]},
        index=[f"px{i}" for i in range(n_pixels)],
    )
    var = pd.DataFrame({"mz": [100.0, 200.0, 300.0, 400.0]}, index=[f"mz{i}" for i in range(4)])
    adata = ad.AnnData(X=csr_matrix(raw), obs=obs, var=var)
    adata.layers["raw"] = csr_matrix(raw)
    adata.layers["TIC"] = csr_matrix(raw / 3)
    adata.layers["localMoranI"] = rng.standard_normal((n_pixels, 4))  # dense float64
    adata.obsm["spatial"] = np.array(coords, dtype=float)
    adata.uns["moranI"] = pd.DataFrame({"I": [0.1, 0.2, 0.3, 0.4]}, index=var.index)
    adata.write_h5ad(path)
    return adata


@pytest.fixture
def stored_pair(tmp_path):
    """The same sample twice: by pixel (as the pipeline used to leave it)
    and stored by feature."""
    by_pixel, by_feature = tmp_path / "a.h5ad", tmp_path / "b.h5ad"
    original = _write_sample(by_pixel)
    _write_sample(by_feature)
    assert h5ad_io.store_by_feature(by_feature) is True
    return original, by_pixel, by_feature


def test_store_by_feature_is_lossless_and_idempotent(stored_pair):
    original, _by_pixel, path = stored_pair
    with h5py.File(path, "r") as f:
        assert h5ad_io.encoding_type(f["X"]) == "csc_matrix"
        assert h5ad_io.encoding_type(f["layers/TIC"]) == "csc_matrix"
        moran = f["layers/localMoranI"]
        assert moran.dtype == np.float32 and moran.chunks == (original.n_obs, 1)
    reread = ad.read_h5ad(path)
    np.testing.assert_array_equal(reread.X.toarray(), original.X.toarray())
    np.testing.assert_array_equal(reread.layers["TIC"].toarray(), original.layers["TIC"].toarray())
    np.testing.assert_allclose(reread.layers["localMoranI"], original.layers["localMoranI"], rtol=1e-6)
    pd.testing.assert_frame_equal(reread.obs, original.obs)
    np.testing.assert_array_equal(reread.uns["moranI"]["I"], original.uns["moranI"]["I"])
    assert h5ad_io.is_stored_by_feature(path)
    assert h5ad_io.store_by_feature(path) is False
    assert not list(path.parent.glob(".*.tmp"))


def test_light_sample_reads_one_column_and_renders_the_same(stored_pair):
    _original, by_pixel, by_feature = stored_pair
    pixel_sample, feature_sample = LightSample(by_pixel), LightSample(by_feature)
    for layer in ("TIC", "raw", "X"):
        parts = ["s", "300.0", layer, "viridis", "auto", "auto"]
        pixel_sample.prepare(parts)
        feature_sample.prepare(parts)
        np.testing.assert_array_equal(
            render_heatmap_by_target(feature_sample.adata, parts[1], parts),
            render_heatmap_by_target(pixel_sample.adata, parts[1], parts),
        )
        assert feature_value_range(feature_sample.adata, 300.0, layer) == feature_value_range(
            pixel_sample.adata, 300.0, layer
        )
    # Nothing loaded: only readers registered.
    assert not feature_sample.adata.layers and feature_sample.adata.X is None
    assert set(feature_sample.adata.uns[ON_DISK_COLUMNS_UNS_KEY]) == {"TIC", "raw", "X"}
    # No handle kept open: a writer can still open the file.
    with h5ad_io.open_for_write(by_feature):
        pass


def test_n_features_and_new_layers_follow_the_file_format(stored_pair):
    original, by_pixel, by_feature = stored_pair
    expected = (original.X.toarray() > 0).sum(axis=1)
    for path in (by_pixel, by_feature):
        with h5py.File(path, "r") as f:
            np.testing.assert_array_equal(h5ad_io.count_detected_per_row(f["X"], chunk_rows=7), expected)
        with h5ad_io.open_for_write(path) as f:
            h5ad_io.write_layer(f, "new", csr_matrix(original.X))
        with h5py.File(path, "r") as f:
            assert h5ad_io.encoding_type(f["layers/new"]) == h5ad_io.encoding_type(f["X"])


def test_metadata_cache_follows_file_changes(stored_pair):
    _original, _by_pixel, path = stored_pair
    assert h5ad_io.read_layer_names(path) == ["TIC", "localMoranI", "raw"]
    assert h5ad_io.read_var_mz(path)["mz2"] == 300.0
    with h5ad_io.open_for_write(path) as f:
        h5ad_io.write_layer(f, "added", csr_matrix((20, 4), dtype=np.float32))
    os.utime(path, ns=(0, os.stat(path).st_mtime_ns + 10**9))  # coarse-mtime shares
    assert "added" in h5ad_io.read_layer_names(path)
