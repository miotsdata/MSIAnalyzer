# 48 — Spatial hotspot rescue: max-spectrum detection + connected-component validation

**Status:** Accepted

## Context

Centroid detection (`centroid`/`peak`, [`average_spectra.py`](../../../src/msianalyzer/core/spectra/average_spectra.py))
runs only on the pixel-**mean** MS1 spectrum. The user's concern: an ion
that's real but confined to a small, spatially localized tissue region gets
averaged against many pixels with no signal at all, pulling its mean
intensity down toward the noise floor — mean aggregation is exactly the
kind of statistic that suppresses this.

Before building anything, we ran a sandbox comparison swapping the
aggregation statistic wholesale — mean vs. median vs. max — across all DAN
samples (both polarities), same centroid/MAD-0.5 params throughout:

| sample (representative) | mean | median | max |
|---|---|---|---|
| pos 0.4 | 1571→603 | 6→2 | 72→27 |
| neg 0.4 | 2624→1011 | 2→1 | 82→33 |

(centroids detected → peaks surviving MAD 0.5, all 10 samples showed the
same pattern). **Mean won by 20–150× over both alternatives, on every
sample.** Median requires >50% of pixels to hit a bin just to be nonzero at
all — it collapses almost all real, localized signal to zero. Max picks the
single brightest pixel per bin, producing a spiky, bin-to-bin discontinuous
profile that `find_peaks`'s shape-based prominence/baseline logic mostly
fails to recognize as real peaks — it can't distinguish a genuine localized
ion from a single-pixel noise spike, since both look identical in a 1D
spectrum. Replacing mean wholesale was decisively the wrong direction.

## Decision

Keep mean-based centroiding as the only default path, completely unchanged.
Add an **additive, opt-in** second pass — `hotspot.enable` (default
`false`) — that specifically targets what plain max-aggregation got wrong:
it can't tell a real localized ion from a single noisy pixel. The fix is to
not rely on the 1D spectrum shape at all for that distinction, and instead
look at the actual 2D spatial data:

1. **`get_average_ms1_spectra(..., compute_max=True)`** accumulates a
   per-bin max-across-pixels array in the same streaming pass used for the
   mean (`np.maximum.at`, no extra DB read) — `src/msianalyzer/core/spectra/average_spectra.py`.
2. **`hotspot.detect_hotspot_candidates`** (new module,
   `src/msianalyzer/core/spectra/hotspot.py`) runs the existing
   `detect_ms1_centroids`/`filter_intensities_mad` (both array-shape-agnostic,
   reused unchanged) on the max spectrum, drops anything already covered by
   an existing mean-based peak within `hotspot.merge_ppm`, then for each
   surviving candidate:
   - **`build_ion_image`** reads the actual per-pixel intensity in a narrow
     m/z window straight from the sample's raw DB (`spatial_pixels` ⋈
     `pixel_ms1_scans` ⋈ `ms1_scans`) — this runs before `AnnData` exists,
     so it can't reuse the GUI's `heatmap.py` grid code, but mirrors its
     `pixel_grid_indices`/`_reconstruct_grid` logic (`_grid_from_xyv`).
   - **`spatial_coherence`** thresholds the ion image and runs
     `scipy.ndimage.label` (already a dependency in this file), keeping the
     candidate only if its largest 4-connected pixel cluster reaches
     `hotspot.min_component_pixels`. This is the actual noise-vs-signal
     discriminator: a real localized ion lights up a contiguous patch of
     tissue; a noise spike is an isolated pixel.
3. Accepted peaks are consolidated across samples (ppm-merged) and inserted
   into `features` via a new **`analysis_db.append_hotspot_features`**
   (`origin='hotspot'`, `spatial_hotspot=1`) — modeled directly on the
   existing `append_injected_features` (target-list matching), i.e. a
   pure-insert, never touching or replacing the rows
   `align_mz_across_samples`/`save_features` just wrote. `align_mz_across_samples`
   itself needed zero changes — it only ever consumed plain m/z arrays with
   no notion of provenance, so hotspot peaks bypass it entirely rather than
   being threaded through.
4. Config: new `HotspotConfig` (`enable: false` by default), config
   `version` bumped **17 → 18** (hard break on old config files, consistent
   with every prior version bump — no migration shims exist in this
   codebase).

## Validation on real data (DAN project, both polarities)

Ran the full pipeline with `hotspot.enable: true` (all other `HotspotConfig`
fields at default) against DAN's already-parsed raw DBs, output kept
separate from the existing mean-only baseline runs:

| polarity | detected (mean, unchanged) | hotspot (new) | total | increase |
|---|---|---|---|---|
| pos | 681 | 1 | 682 | +0.15% |
| neg | 1214 | 17 | 1231 | +1.4% |

`detected` counts matched the pre-existing mean-only baseline runs exactly
in both polarities — confirms the rescue path is purely additive and never
perturbs normal detection/alignment.

Both counts were small enough to inspect every accepted hotspot's ion image
directly:

- **Pos m/z 314.1488**: a clean, large-scale tissue-morphology pattern (a
  bright ring/border around a darker interior) — a convincing example of
  real signal that mean-aggregation was diluting.
- **Neg — a real gap found by this check, not a false negative.** ~14 of
  the 17 accepted neg m/z (unrelated masses spanning 74–803 Da) all showed
  their strongest signal in the *same* thin strip along the bottom raster
  edge. Seventeen unrelated compounds sharing one identical pixel-row
  footprint isn't a plausible biological signal — it's the signature of a
  systematic acquisition/edge artifact (e.g. the first/last raster line).
  Connected-component contiguity alone doesn't distinguish "real, localized
  tissue feature" from "instrument edge artifact that also happens to be
  contiguous" — both pass the same test. This is now documented as a known
  limitation (`min_component_pixels`'s doc in `config.py` and
  `projects-and-config.md`) rather than silently trusted.

## Consequences

- Opt-in and fully additive — running with the default `hotspot.enable:
  false` is byte-for-byte identical to before this change (verified: the
  existing `_flatfix` baseline feature counts were reproduced exactly).
- Given the edge-artifact finding, **a rescued peak should always be
  spot-checked (ion image) before being trusted**, not accepted on the
  connected-component pass alone — this is called out at the point of use
  (`hotspot.min_component_pixels`'s docstring/doc entry) rather than fixed
  by silently trying to guess and exclude "the edge" here, since what
  counts as an edge artifact vs. a real peripheral tissue feature is
  dataset-dependent and better left for the user's own judgment for now.
- Follow-up ideas *not* implemented here, left for a future pass if this
  proves useful in practice: an explicit border-exclusion zone (drop
  components touching the outermost N raster rows/columns) or a shape
  filter (accept blob-like components, reject long thin strips) — both
  would need validation against more datasets before adding another config
  knob.
