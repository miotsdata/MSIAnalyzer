"""
h5ad_io.py
Element-level reads and writes on an `.h5ad` file, without loading the
AnnData (ADR 50).

An `.h5ad` stores each `obs` column, and each `uns` entry, as its own
HDF5 element, and `obs.attrs["column-order"]` lists the columns. So
adding, replacing or dropping one ROI column plus its `uns/rois` entry
touches only those elements. Loading and rewriting the whole object
(`ad.read_h5ad` + `write_h5ad`) costs seconds on a multi-GB file and is
what froze ROI saves, including the `merged.h5ad` sync.

Every function takes an open `h5py.File` (or group), so a caller can
batch several edits into one open.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import h5py
import numpy as np
import pandas as pd
from scipy.sparse import issparse

from msianalyzer.core.utils import in_use
from msianalyzer.core.utils.lazy_import import lazy_module

ad = lazy_module("anndata")

logger = logging.getLogger(__name__)

#: Held by every in-app `.h5ad` write. Two handles writing one HDF5 file at
#: once can corrupt it, and writes now run on several threads (the GUI
#: thread, `.var` refreshes, normalization, Moran's I).
write_lock = threading.RLock()


@contextmanager
def open_for_write(path):
    """`h5py.File(path, "r+")`, one writer at a time across threads."""
    in_use.check_writable(path)  # ADR 69: not into a read-only analysis
    with write_lock, h5py.File(path, "r+") as f:
        yield f


def _column_order(obs: h5py.Group) -> list[str]:
    order = obs.attrs.get("column-order", [])
    return [c.decode() if isinstance(c, bytes) else str(c) for c in order]


def _set_column_order(obs: h5py.Group, order: list[str]) -> None:
    obs.attrs["column-order"] = np.array(order, dtype=h5py.string_dtype())


def read_obs_column(f: h5py.File, name: str) -> Any:
    return ad.io.read_elem(f["obs"][name])


def read_obs_index(f: h5py.File) -> pd.Index:
    obs = f["obs"]
    index_key = obs.attrs.get("_index", "_index")
    if isinstance(index_key, bytes):
        index_key = index_key.decode()
    return pd.Index(ad.io.read_elem(obs[index_key]))


def has_obs_column(f: h5py.File, name: str) -> bool:
    return name in _column_order(f["obs"])


def set_obs_column(f: h5py.File, name: str, values: np.ndarray) -> None:
    """Add or replace one obs column in place."""
    obs = f["obs"]
    if name in obs:
        del obs[name]
    ad.io.write_elem(obs, name, np.asarray(values))
    order = _column_order(obs)
    if name not in order:
        _set_column_order(obs, order + [name])


def drop_obs_column(f: h5py.File, name: str) -> bool:
    obs = f["obs"]
    order = _column_order(obs)
    if name not in order and name not in obs:
        return False
    if name in obs:
        del obs[name]
    _set_column_order(obs, [c for c in order if c != name])
    return True


def read_uns(f: h5py.File, key: str, default: Any = None) -> Any:
    if "uns" in f and key in f["uns"]:
        return ad.io.read_elem(f["uns"][key])
    return default


def write_uns(f: h5py.File, key: str, value: Any) -> None:
    """Replace `uns[key]`. A `None` or empty dict removes it."""
    uns = f.require_group("uns")
    if key in uns:
        del uns[key]
    if value is None or (isinstance(value, dict) and not value):
        return
    ad.io.write_elem(uns, key, value)


#: Per-pixel count of features with a value above 0 (detected), from `.X`
#: (raw intensities; normalization only rescales a pixel, zeros stay zeros).
N_FEATURES_COLUMN = "nFeatures"


def count_detected_per_row(X, chunk_rows: int = 50_000) -> np.ndarray:
    """Values > 0 per row of an on-disk `.X` (CSR or CSC group, or dense
    dataset), read `chunk_rows` rows (CSC: that many stored values) at a
    time so a multi-GB `merged.h5ad` never has to fit in memory."""
    if isinstance(X, h5py.Group) and encoding_type(X) == "csc_matrix":
        n_rows = int(X.attrs["shape"][0])
        counts = np.zeros(n_rows, dtype=np.int64)
        n_values = X["data"].shape[0]
        for start in range(0, n_values, chunk_rows):
            stop = min(start + chunk_rows, n_values)
            detected_rows = X["indices"][start:stop][X["data"][start:stop] > 0]
            counts += np.bincount(detected_rows, minlength=n_rows)
        return counts
    if isinstance(X, h5py.Group):  # CSR: indptr + data
        indptr = X["indptr"][:]
        n_rows = len(indptr) - 1
        counts = np.zeros(n_rows, dtype=np.int64)
        for start in range(0, n_rows, chunk_rows):
            stop = min(start + chunk_rows, n_rows)
            bounds = indptr[start:stop + 1] - indptr[start]
            # Running count of detected values; a row's count is the
            # difference at its two bounds (works for empty rows too).
            running = np.concatenate([[0], np.cumsum(X["data"][indptr[start]:indptr[stop]] > 0)])
            counts[start:stop] = np.diff(running[bounds])
        return counts
    return np.concatenate([
        (X[start:start + chunk_rows] > 0).sum(axis=1) for start in range(0, X.shape[0], chunk_rows)
    ]).astype(np.int64)


def ensure_n_features(path, chunk_rows: int = 50_000) -> bool:
    """Add `obs[N_FEATURES_COLUMN]` to an `.h5ad` made before the pipeline
    wrote it. Returns True if it was added, False if already there."""
    with open_for_write(path) as f:
        if has_obs_column(f, N_FEATURES_COLUMN):
            return False
        set_obs_column(f, N_FEATURES_COLUMN, count_detected_per_row(f["X"], chunk_rows))
    return True


def encoding_type(elem) -> str:
    """An element's AnnData `encoding-type` (`"csr_matrix"`, `"array"`, ...)."""
    encoding = elem.attrs.get("encoding-type", "")
    return encoding.decode() if isinstance(encoding, bytes) else str(encoding)


def write_layer(f: h5py.File, name: str, matrix) -> None:
    """Add or replace `layers[name]`. A sparse one is stored the way the
    file's `.X` is: by feature (CSC) in a per-sample file after
    `store_by_feature`, by pixel (CSR) in `merged.h5ad`. A dense float one
    (the per-pixel `localMoranI`) as float32, one feature column per chunk."""
    layers = f.require_group("layers")
    if name in layers:
        del layers[name]
    dataset_kwargs = {}
    if issparse(matrix):
        by_feature = isinstance(f["X"], h5py.Group) and encoding_type(f["X"]) == "csc_matrix"
        matrix = matrix.tocsc() if by_feature else matrix.tocsr()
    elif np.asarray(matrix).dtype.kind == "f":
        matrix = np.asarray(matrix, dtype=np.float32)
        if matrix.ndim == 2 and matrix.size:
            dataset_kwargs = {"chunks": (matrix.shape[0], 1)}
    ad.io.write_elem(layers, name, matrix, dataset_kwargs=dataset_kwargs)


# ---------------------------------------------------------------------------
# Per-sample files stored by feature (ADR 73)
# ---------------------------------------------------------------------------


def _matrix_elements(f: h5py.File) -> dict[str, Any]:
    """`.X` and every layer, by their path in the file."""
    elements = {"X": f["X"]} if "X" in f else {}
    for name in f.get("layers", {}):
        elements[f"layers/{name}"] = f["layers"][name]
    return elements


def _is_stored_by_feature(elem) -> bool:
    if isinstance(elem, h5py.Group):
        return encoding_type(elem) != "csr_matrix"
    if elem.parent.name != "/layers" or elem.ndim != 2 or elem.dtype.kind != "f":
        return True  # a dense `.X` is left as is
    return elem.dtype == np.float32 and elem.chunks == (elem.shape[0], 1)


def is_stored_by_feature(path) -> bool:
    """True when every sparse matrix of the file is CSC and every dense
    float one float32 chunked one feature column at a time."""
    with h5py.File(path, "r") as f:
        return all(_is_stored_by_feature(e) for e in _matrix_elements(f).values())


def _write_by_feature(destination: h5py.Group, name: str, elem) -> None:
    if _is_stored_by_feature(elem):
        elem.parent.copy(elem, destination, name=name)
    elif isinstance(elem, h5py.Group):
        ad.io.write_elem(destination, name, ad.io.read_elem(elem).tocsc())
    else:  # a dense layer: `write_layer`'s float32, one column per chunk
        write_layer(destination.file, name, elem[...])


def _matrix_signature(elem) -> tuple:
    """Shape and stored-value count: equal before and after a lossless
    format change."""
    if isinstance(elem, h5py.Group):
        return tuple(int(n) for n in elem.attrs["shape"]), int(elem["data"].shape[0])
    return tuple(elem.shape), int(elem.size)


def store_by_feature(path) -> bool:
    """Rewrite one per-sample `.h5ad` so a single feature is a small read:
    `.X` and every sparse layer CSC, every dense float layer (the per-pixel
    `localMoranI`) float32 chunked one feature column at a time. Everything
    else is copied as is. Returns False when the file already is.

    Why: Visual Inspection draws one feature per sample. Stored by pixel
    (CSR), that meant reading the whole layer of every sample, about 14 GB
    for 45 samples over a share. `merged.h5ad` is not touched and stays by
    pixel, the layout scanpy's per-pixel steps expect.

    The new file is written next to the old one and checked (same shapes
    and stored values) before it replaces it, so an interrupted rewrite
    leaves the original untouched. HDF5 never shrinks a file in place,
    which is why this is a rewrite and not an element-by-element edit.
    """
    path = Path(path)
    if is_stored_by_feature(path):
        return False
    in_use.check_writable(path)  # ADR 69
    temporary = path.with_name(f".{path.name}.by_feature.tmp")
    try:
        with h5py.File(path, "r") as source, h5py.File(temporary, "w") as destination:
            destination.attrs.update(source.attrs)
            for key in source:
                if key not in ("X", "layers"):
                    source.copy(source[key], destination, name=key)
            if "X" in source:
                _write_by_feature(destination, "X", source["X"])
            if "layers" in source:
                layers = destination.create_group("layers")
                layers.attrs.update(source["layers"].attrs)
                for name in source["layers"]:
                    _write_by_feature(layers, name, source["layers"][name])
            before = {k: _matrix_signature(e) for k, e in _matrix_elements(source).items()}
            after = {k: _matrix_signature(e) for k, e in _matrix_elements(destination).items()}
            if before != after:
                raise ValueError(f"{path.name}: rewritten matrices differ: {before} != {after}")
        with write_lock:
            os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    logger.info("%s: stored by feature", path.name)
    return True


def store_all_by_feature(
    paths, n_workers: int | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> int:
    """`store_by_feature` on every path, in parallel (one process per file,
    `n_workers` at most; `None` = every core, capped at 8 because a share,
    not the CPU, is the limit). `progress(done, total, path)` after each.
    Returns how many files were rewritten."""
    from concurrent.futures import ProcessPoolExecutor, as_completed

    from msianalyzer.core.utils.logging_utils import worker_logging

    paths = [str(p) for p in paths]
    if not paths:
        return 0
    workers = max(1, min(n_workers or min(os.cpu_count() or 1, 8), len(paths)))
    rewritten = 0
    with worker_logging() as (log_queue, initializer):
        with ProcessPoolExecutor(
            max_workers=workers, initializer=initializer, initargs=(log_queue,)
        ) as executor:
            futures = {executor.submit(store_by_feature, p): p for p in paths}
            for done, future in enumerate(as_completed(futures), start=1):
                rewritten += bool(future.result())
                if progress is not None:
                    progress(done, len(paths), futures[future])
    return rewritten


# ---------------------------------------------------------------------------
# Metadata cache (ADR 73)
# ---------------------------------------------------------------------------

_file_cache: dict[tuple, tuple[tuple[int, int], Any]] = {}
_file_cache_lock = threading.Lock()


def cached_by_file(reader: Callable) -> Callable:
    """Memoize `reader(path, *args)` until the file changes (modification
    time or size). The GUI's tabs read the same few small elements of every
    sample file (var m/z, layer names, `uns` entries); over a share each
    open costs ~50 ms, times 45 samples, times every tab switch.

    The cached value is shared: callers must not mutate it.
    """

    @functools.wraps(reader)
    def cached(path, *args):
        status = os.stat(path)
        # ponytail: a write that keeps both size and mtime (same ns tick)
        # would serve stale data; add an explicit invalidate() if it bites.
        stamp = (status.st_mtime_ns, status.st_size)
        key = (reader.__qualname__, str(path), args)
        with _file_cache_lock:
            hit = _file_cache.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
        value = reader(path, *args)
        with _file_cache_lock:
            _file_cache[key] = (stamp, value)
        return value

    return cached


def _read_var_index(var: h5py.Group) -> pd.Index:
    index_key = var.attrs.get("_index", "_index")
    if isinstance(index_key, bytes):
        index_key = index_key.decode()
    return pd.Index(ad.io.read_elem(var[index_key]))


@cached_by_file
def read_var_mz(path) -> pd.Series:
    """`var["mz"]` (float) indexed by var name, without decoding `var`'s
    annotation columns."""
    with h5py.File(path, "r") as f:
        var = f["var"]
        return pd.Series(
            np.asarray(ad.io.read_elem(var["mz"]), dtype=float), index=_read_var_index(var)
        )


@cached_by_file
def read_layer_names(path) -> list[str]:
    with h5py.File(path, "r") as f:
        return sorted(f["layers"].keys()) if "layers" in f else []


@cached_by_file
def read_uns_from_path(path, key: str) -> Any:
    """`read_uns` from a path, cached."""
    with h5py.File(path, "r") as f:
        return read_uns(f, key)
