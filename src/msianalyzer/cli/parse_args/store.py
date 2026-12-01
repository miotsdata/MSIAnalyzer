from __future__ import annotations

import argparse
import logging
from pathlib import Path

from msianalyzer.core.utils import h5ad_io
from msianalyzer.core.utils.logging_utils import configure_logging

logger = logging.getLogger(__name__)


def _add_store_parser(subparsers: argparse._SubParsersAction) -> None:
    store = subparsers.add_parser(
        "store-by-feature",
        help="Rewrite an analysis' per-sample .h5ad files stored by feature (ADR 73).",
        description=(
            "For an analysis run before ADR 73: rewrite every per-sample .h5ad "
            "of the folder with its matrices stored by feature (CSC; the "
            "per-pixel localMoranI as float32), so Visual Inspection reads "
            "one feature instead of whole layers. merged.h5ad is left as is. "
            "Files already stored by feature are skipped."
        ),
    )
    store.add_argument("analysis_dir", type=Path, help="The analysis output folder.")
    store.add_argument(
        "-j", "--n-workers", type=int, default=None,
        help="Files rewritten in parallel. Default: every core, at most 8.",
    )
    store.set_defaults(func=store_command)


def store_command(args: argparse.Namespace) -> None:
    configure_logging(level=logging.INFO)
    paths = sorted(p for p in args.analysis_dir.glob("*.h5ad") if p.name != "merged.h5ad")
    if not paths:
        raise SystemExit(f"no per-sample .h5ad in {args.analysis_dir}")

    def progress(done: int, total: int, path: str) -> None:
        logger.info("%d/%d done (%s)", done, total, Path(path).name)

    rewritten = h5ad_io.store_all_by_feature(paths, args.n_workers, progress)
    logger.info("%d of %d file(s) rewritten", rewritten, len(paths))
