"""Audit or delete LAZ/RGBNIR products outside articulation parameters.

Defaults target ``G:\\laz`` (on) and ``G:\\RGBNIR`` (off unless ``--rgbnir``).
The articulation GeoPackage is read directly with sqlite3 (no GeoPandas
dependency). A product is selected for deletion when its tile is known and at
least one enabled rule fails:

* ``sp_percent <= --min-sp-percent``;
* ``water_percent >= --max-water-percent``;
* ``agri_percent >= --max-agri-percent``.

Binary ``sp_inside`` is ignored by default (use ``--no-keep-outside-sp`` to
re-enable it). Percentage rules: SP must be ``>`` the minimum; water/agriculture
must be ``<`` their maxima.
Missing attributes and filenames that cannot be matched are kept for safety.

Safety: dry-run is the default. Nothing is deleted unless ``--apply`` is
passed. With ``--apply``, known raster sidecars (``.ovr`` and ``.aux.xml``)
are deleted with the parent TIFF. Every decision is written to a CSV audit
log under the common parent of the two product folders.
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent.parent
DEFAULT_ARTICULATION = (
    REPO_ROOT
    / "data"
    / "articulacao_igc_sp"
    / "articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)
DEFAULT_LAYER = "articulacao-igc-merged-spatialindex-sirgas2000"
ID_COLUMNS = ("NOMENC_2K", "NOMENC_5K", "NOMENC_10K")
PRODUCT_EXTENSIONS = {".laz", ".tif", ".tiff"}
# Conservative aggregation for ids repeated across articulation rows:
# any passing row keeps the product; otherwise any unknown row also keeps it.
STATUS_RANK = {"fail": 0, "unknown": 1, "pass": 2}
AUDIT_COLUMNS = (
    "timestamp",
    "mode",
    "decision",
    "kind",
    "path",
    "bytes",
    "tile_id",
    "reason",
)


def log(message: str) -> None:
    print(message, flush=True)


def fmt_number(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def fmt_bytes(value: int) -> str:
    amount = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or unit == "TB":
            return f"{amount:.2f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{value} B"


def percent_arg(raw: str) -> float:
    try:
        value = float(str(raw).strip().replace(",", "."))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a percentage from 0 to 100") from exc
    if not math.isfinite(value) or value < 0 or value > 100:
        raise argparse.ArgumentTypeError("percentage must be from 0 to 100")
    return value


def number_or_none(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            value = bytes(value).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if not math.isfinite(number) else number


def bool_or_none(value) -> bool | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if raw in (b"\x01", b"1", b"true", b"True", b"TRUE"):
            return True
        if raw in (b"\x00", b"0", b"false", b"False", b"FALSE"):
            return False
        return raw[0] != 0 if len(raw) == 1 else None
    if isinstance(value, bool):
        return value
    number = number_or_none(value)
    if number is not None:
        return number != 0
    text = str(value).strip().casefold()
    if text in {"true", "t", "yes", "y", "sim"}:
        return True
    if text in {"false", "f", "no", "n", "nao", "não"}:
        return False
    return None


def classify(
    sp_inside,
    sp_percent,
    water,
    agri,
    *,
    keep_outside_sp: bool,
    min_sp: float | None,
    max_water: float | None,
    max_agri: float | None,
) -> tuple[str, str]:
    reasons: list[str] = []
    failed = False
    unknown = False
    if not keep_outside_sp:
        sp_value = bool_or_none(sp_inside)
        if sp_value is False:
            failed = True
            reasons.append("sp_inside=0 (fora de SP)")
        elif sp_value is None:
            unknown = True
            reasons.append("sp_inside ausente")
    if min_sp is not None:
        sp_percent_value = number_or_none(sp_percent)
        if sp_percent_value is None:
            unknown = True
            reasons.append("sp_percent ausente")
        elif sp_percent_value <= min_sp:
            failed = True
            reasons.append(
                f"sp_percent={fmt_number(sp_percent_value)} <= {fmt_number(min_sp)}"
            )
    if max_water is not None:
        water_value = number_or_none(water)
        if water_value is None:
            unknown = True
            reasons.append("water_percent ausente")
        elif water_value >= max_water:
            failed = True
            reasons.append(
                f"water_percent={fmt_number(water_value)} >= {fmt_number(max_water)}"
            )
    if max_agri is not None:
        agri_value = number_or_none(agri)
        if agri_value is None:
            unknown = True
            reasons.append("agri_percent ausente")
        elif agri_value >= max_agri:
            failed = True
            reasons.append(
                f"agri_percent={fmt_number(agri_value)} >= {fmt_number(max_agri)}"
            )
    if failed:
        return "fail", "; ".join(reasons)
    if unknown:
        return "unknown", "; ".join(reasons)
    return "pass", ""


@dataclass
class TileDecision:
    tile_id: str
    status: str
    reason: str


class TileIndex:
    """Longest filename-prefix lookup for articulation ids."""

    def __init__(self) -> None:
        self.root: dict = {}
        self.decisions: dict[str, TileDecision] = {}

    def add(self, tile_id: str, status: str, reason: str) -> None:
        key = tile_id.casefold()
        previous = self.decisions.get(key)
        if previous is None or STATUS_RANK[status] > STATUS_RANK[previous.status]:
            self.decisions[key] = TileDecision(tile_id, status, reason)
        elif status == "fail" and previous.status == "fail" and reason not in previous.reason:
            previous.reason = f"{previous.reason}; {reason}".strip("; ")
        node = self.root
        for character in key:
            node = node.setdefault(character, {})
        node["$"] = key

    def lookup(self, filename: str) -> TileDecision | None:
        stem = normalized_product_stem(filename).casefold()
        node = self.root
        match = None
        for index, character in enumerate(stem):
            node = node.get(character)
            if node is None:
                break
            if "$" in node:
                following = stem[index + 1 : index + 2]
                if not following or not following.isalnum():
                    match = node["$"]
        return self.decisions.get(match) if match else None


def normalized_product_stem(filename: str) -> str:
    stem = Path(filename).stem
    # Defensive support for source-style optical names as well as RGBNIR outputs.
    stem = re.sub(r"(?i)^(?:ORTM|ORTO)[_-](?:RGB|IR|RGBNIR)_", "", stem)
    return stem


def load_index(
    gpkg: Path,
    layer: str,
    *,
    keep_outside_sp: bool,
    min_sp: float | None,
    max_water: float | None,
    max_agri: float | None,
) -> TileIndex:
    if not gpkg.is_file():
        raise FileNotFoundError(f"articulation not found: {gpkg}")
    # Explicit read-only URI: a cleanup audit must never mutate its source GPKG.
    gpkg_uri = "file:" + urllib.parse.quote(str(gpkg.resolve()).replace("\\", "/")) + "?mode=ro"
    connection = sqlite3.connect(gpkg_uri, uri=True)
    try:
        columns = {
            str(row[1]).casefold(): str(row[1])
            for row in connection.execute(f'PRAGMA table_info("{layer}")')
        }
        if not columns:
            raise RuntimeError(f"layer not found in GeoPackage: {layer}")
        required = list(ID_COLUMNS)
        if not keep_outside_sp:
            required.append("sp_inside")
        if min_sp is not None:
            required.append("sp_percent")
        if max_water is not None:
            required.append("water_percent")
        if max_agri is not None:
            required.append("agri_percent")
        missing = [name for name in required if name.casefold() not in columns]
        if missing:
            raise RuntimeError("missing articulation column(s): " + ", ".join(missing))

        selected = [
            name
            for name in (
                *ID_COLUMNS, "sp_inside", "sp_percent",
                "water_percent", "agri_percent",
            )
            if name.casefold() in columns
        ]
        sql_columns = ", ".join(f'"{columns[name.casefold()]}"' for name in selected)
        cursor = connection.execute(f'SELECT {sql_columns} FROM "{layer}"')
        index = TileIndex()
        rows = 0
        for values in cursor:
            rows += 1
            row = dict(zip(selected, values))
            status, reason = classify(
                row.get("sp_inside"),
                row.get("sp_percent"),
                row.get("water_percent"),
                row.get("agri_percent"),
                keep_outside_sp=keep_outside_sp,
                min_sp=min_sp,
                max_water=max_water,
                max_agri=max_agri,
            )
            for column in ID_COLUMNS:
                raw = row.get(column)
                if raw is None:
                    continue
                tile_id = str(raw).strip()
                if tile_id:
                    index.add(tile_id, status, reason)
        log(
            f"Articulation indexed: {rows} row(s), "
            f"{len(index.decisions)} unique NOMENC id(s)."
        )
        return index
    finally:
        connection.close()


def product_files(folder: Path, extensions: set[str]):
    if not folder.is_dir():
        log(f"WARNING: folder does not exist; skipped: {folder}")
        return
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if Path(name).suffix.casefold() in extensions:
                yield Path(root) / name


def remove_with_sidecars(path: Path) -> tuple[int, list[str]]:
    deleted_bytes = 0
    errors: list[str] = []
    targets = [path]
    if path.suffix.casefold() in {".tif", ".tiff"}:
        targets.extend((Path(str(path) + ".ovr"), Path(str(path) + ".aux.xml")))
    for target in targets:
        if not target.is_file():
            continue
        try:
            size = target.stat().st_size
            target.unlink()
            deleted_bytes += size
        except OSError as exc:
            errors.append(f"{target}: {exc}")
    return deleted_bytes, errors


def common_log_parent(laz_dir: Path, rgbnir_dir: Path) -> Path:
    try:
        return Path(os.path.commonpath((str(laz_dir.resolve()), str(rgbnir_dir.resolve()))))
    except ValueError:
        return Path.cwd()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run or delete G:\\laz and G:\\RGBNIR products outside SP or "
            "outside SP percentage and water/agriculture limits."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--laz-dir", default=r"G:\laz")
    parser.add_argument("--rgbnir-dir", default=r"G:\RGBNIR")
    parser.add_argument(
        "--laz",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Scan/delete under --laz-dir (default on). Pass --no-laz to skip.",
    )
    parser.add_argument(
        "--rgbnir",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="Scan/delete under --rgbnir-dir (default off). Pass --rgbnir to enable.",
    )
    parser.add_argument("--articulacao", default=str(DEFAULT_ARTICULATION))
    parser.add_argument("--articulacao-layer", default=DEFAULT_LAYER)
    parser.add_argument(
        "--min-sp-percent",
        type=percent_arg,
        default=None,
        help="Delete known tiles with sp_percent <= this value. Omit to ignore.",
    )
    parser.add_argument(
        "--max-water-percent",
        type=percent_arg,
        default=None,
        help="Delete known tiles with water_percent >= this value. Omit to ignore.",
    )
    parser.add_argument(
        "--max-agri-percent",
        type=percent_arg,
        default=None,
        help="Delete known tiles with agri_percent >= this value. Omit to ignore.",
    )
    parser.add_argument(
        "--keep-outside-sp",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Ignore binary sp_inside (default). "
            "Pass --no-keep-outside-sp to delete when sp_inside != 1."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete. Without this flag the script is always a dry-run.",
    )
    parser.add_argument(
        "--log",
        default="",
        help="Audit CSV path. Empty writes a timestamped file beside laz/RGBNIR.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    laz_dir = Path(args.laz_dir)
    rgbnir_dir = Path(args.rgbnir_dir)
    if not args.laz and not args.rgbnir:
        log("ABORTED: enable at least one of --laz / --rgbnir.")
        return 2
    mode = "APPLY" if args.apply else "DRY-RUN"
    log("=" * 72)
    log(f"Cleanup LAZ + RGBNIR | {mode}")
    log(f"LAZ    : {laz_dir} ({'ON' if args.laz else 'OFF'})")
    log(f"RGBNIR : {rgbnir_dir} ({'ON' if args.rgbnir else 'OFF'})")
    log(
        "Outside SP (sp_inside): ignored"
        if args.keep_outside_sp
        else "Outside SP: DELETE when sp_inside != 1"
    )
    log(
        "SP pct: ignored"
        if args.min_sp_percent is None
        else f"SP pct: delete sp_percent <= {fmt_number(args.min_sp_percent)}"
    )
    log(
        "Water : ignored"
        if args.max_water_percent is None
        else f"Water : delete water_percent >= {fmt_number(args.max_water_percent)}"
    )
    log(
        "Agri  : ignored"
        if args.max_agri_percent is None
        else f"Agri  : delete agri_percent >= {fmt_number(args.max_agri_percent)}"
    )
    if not args.apply:
        log("SAFETY: dry-run only. Add --apply after reviewing the CSV/list.")
    log("=" * 72)

    try:
        index = load_index(
            Path(args.articulacao),
            args.articulacao_layer,
            keep_outside_sp=args.keep_outside_sp,
            min_sp=args.min_sp_percent,
            max_water=args.max_water_percent,
            max_agri=args.max_agri_percent,
        )
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        log(f"ABORTED: {exc}")
        return 2

    stamp = time.strftime("%Y%m%d_%H%M%S")
    if args.log:
        audit_path = Path(args.log)
    elif args.laz and args.rgbnir:
        audit_path = common_log_parent(laz_dir, rgbnir_dir) / f"cleanup_laz_rgbnir_{stamp}.csv"
    elif args.laz:
        audit_path = laz_dir.parent / f"cleanup_laz_rgbnir_{stamp}.csv"
    else:
        audit_path = rgbnir_dir.parent / f"cleanup_laz_rgbnir_{stamp}.csv"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    counts = {"kept": 0, "would_delete": 0, "deleted": 0, "unknown": 0, "error": 0}
    selected_bytes = 0
    deleted_bytes = 0
    selected_by_kind = {"LAZ": 0, "RGBNIR": 0}
    freed_by_kind = {"LAZ": 0, "RGBNIR": 0}

    targets: list[tuple[str, Path, set[str]]] = []
    if args.laz:
        targets.append(("LAZ", laz_dir, {".laz"}))
    if args.rgbnir:
        targets.append(("RGBNIR", rgbnir_dir, {".tif", ".tiff"}))

    with audit_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=AUDIT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for kind, folder, extension in targets:
            log(f"Scanning {kind}: {folder}")
            for path in product_files(folder, extension):
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    counts["error"] += 1
                    writer.writerow(
                        {
                            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "mode": mode,
                            "decision": "error",
                            "kind": kind,
                            "path": str(path),
                            "bytes": "",
                            "tile_id": "",
                            "reason": str(exc),
                        }
                    )
                    continue
                decision = index.lookup(path.name)
                if decision is None:
                    outcome = "unknown"
                    reason = "filename did not match a NOMENC id; kept"
                    counts["unknown"] += 1
                elif decision.status != "fail":
                    outcome = "unknown" if decision.status == "unknown" else "kept"
                    reason = decision.reason or "passes enabled filters"
                    counts[outcome] += 1
                else:
                    selected_bytes += size
                    selected_by_kind[kind] = selected_by_kind.get(kind, 0) + size
                    reason = decision.reason
                    if args.apply:
                        removed, errors = remove_with_sidecars(path)
                        deleted_bytes += removed
                        freed_by_kind[kind] = freed_by_kind.get(kind, 0) + removed
                        if errors:
                            outcome = "error"
                            counts["error"] += 1
                            reason = reason + "; " + "; ".join(errors)
                        else:
                            outcome = "deleted"
                            counts["deleted"] += 1
                    else:
                        outcome = "would_delete"
                        counts["would_delete"] += 1
                    log(f"[{outcome.upper()}] {path.name} | {reason}")
                writer.writerow(
                    {
                        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "mode": mode,
                        "decision": outcome,
                        "kind": kind,
                        "path": str(path),
                        "bytes": size,
                        "tile_id": decision.tile_id if decision else "",
                        "reason": reason,
                    }
                )

    log("-" * 72)
    log(
        f"Kept={counts['kept']} | Unknown kept={counts['unknown']} | "
        f"Would delete={counts['would_delete']} | Deleted={counts['deleted']} | "
        f"Errors={counts['error']}"
    )
    log(f"Selected product bytes: {fmt_bytes(selected_bytes)}")
    if args.apply:
        log(f"Deleted bytes including known sidecars: {fmt_bytes(deleted_bytes)}")
        log(
            f"Espaco liberado LAZ: {fmt_bytes(freed_by_kind.get('LAZ', 0))} | "
            f"RGBNIR: {fmt_bytes(freed_by_kind.get('RGBNIR', 0))} | "
            f"TOTAL: {fmt_bytes(deleted_bytes)}"
        )
    else:
        log(
            f"Espaco que seria liberado LAZ: {fmt_bytes(selected_by_kind.get('LAZ', 0))} | "
            f"RGBNIR: {fmt_bytes(selected_by_kind.get('RGBNIR', 0))} | "
            f"TOTAL: {fmt_bytes(selected_bytes)}"
        )
    log(f"Audit CSV: {audit_path}")
    return 1 if counts["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
