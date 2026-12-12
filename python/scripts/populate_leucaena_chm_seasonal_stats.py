"""
Populate leucaena polygons GPKG with seasonal CHM height stats.

For each of Fehidro / Lote04 / Voo22, finds ``chm_lspikefree.tif`` under
``O:\\ALS_IGC\\<season>``, intersects with
``261022-leucena_polygons-leucaena-earth``, and writes per-polygon:

    chm_<season>_mean / median / q75 / max / min / std / n

Only finite CHM pixels > 0 are used (canopy; zeros treated as empty).
"""

from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
from rasterio.mask import mask
from rasterio.warp import transform_bounds
from shapely import STRtree
from shapely.geometry import box

DEFAULT_GPKG = Path(r"G:\My Drive\PHD\02-Tese\04-Processamento\msb-phd-leucaena-sp.gpkg")
DEFAULT_LAYER = "261022-leucena_polygons-leucaena-earth"
SEASON_ROOTS = {
    "fehidro": Path(r"O:\ALS_IGC\Fehidro"),
    "lote04": Path(r"O:\ALS_IGC\Lote04"),
    "voo22": Path(r"O:\ALS_IGC\Voo22"),
}
STAT_KEYS = ("mean", "median", "q75", "max", "min", "std", "n")
INDEX_NAME = "_chm_poly_index.json"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def col(season: str, key: str) -> str:
    return f"chm_{season}_{key}"


def build_index(polys: gpd.GeoDataFrame, roots: dict[str, Path]) -> list[dict]:
    geoms = list(polys.geometry.values)
    tree = STRtree(geoms)
    items: list[dict] = []
    for season, root in roots.items():
        if not root.is_dir():
            log(f"AVISO: pasta ausente {root}")
            continue
        scanned = 0
        hits = 0
        for path in root.rglob("chm_lspikefree.tif"):
            scanned += 1
            try:
                with rasterio.open(path) as src:
                    b4326 = transform_bounds(src.crs, "EPSG:4326", *src.bounds, densify_pts=21)
                    footprint = box(*b4326)
                    cand = tree.query(footprint)
                    poly_idx = [int(i) for i in cand if geoms[int(i)].intersects(footprint)]
                    if not poly_idx:
                        continue
                    hits += 1
                    items.append(
                        {
                            "season": season,
                            "path": str(path),
                            "crs": str(src.crs),
                            "bounds4326": list(b4326),
                            "poly_idx": poly_idx,
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                log(f"  AVISO: nao abri {path}: {type(exc).__name__}: {exc}")
            if scanned % 300 == 0:
                log(f"  {season}: scanned {scanned}, hits {hits}")
        log(f"{season}: scanned {scanned}, CHMs com poligono {hits}")
    return items


def load_or_build_index(
    polys: gpd.GeoDataFrame,
    roots: dict[str, Path],
    index_path: Path,
    *,
    rebuild: bool,
) -> list[dict]:
    if index_path.is_file() and not rebuild:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if int(data.get("n_polys", -1)) == len(polys):
            log(f"Reusando indice {index_path} ({len(data['items'])} CHMs)")
            return data["items"]
        log("Indice antigo com outro numero de poligonos; reconstruindo.")
    log("Construindo indice espacial CHM x poligonos (NAS)...")
    items = build_index(polys, roots)
    index_path.write_text(
        json.dumps({"n_polys": len(polys), "items": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    log(f"Indice salvo: {index_path}")
    return items


def empty_stats() -> dict[str, float | None]:
    return {k: None for k in STAT_KEYS}


def summarize(values: np.ndarray) -> dict[str, float | None]:
    if values.size == 0:
        return empty_stats()
    return {
        "mean": float(np.mean(values)),
        "median": float(np.median(values)),
        "q75": float(np.quantile(values, 0.75)),
        "max": float(np.max(values)),
        "min": float(np.min(values)),
        "std": float(np.std(values, ddof=0)),
        "n": float(values.size),
    }


def extract_pixels(chm_path: Path, geom_wgs84, crs_hint: str | None = None) -> np.ndarray:
    with rasterio.open(chm_path) as src:
        gdf = gpd.GeoDataFrame(geometry=[geom_wgs84], crs="EPSG:4326").to_crs(src.crs)
        try:
            data, _ = mask(src, gdf.geometry, crop=True, filled=False, indexes=1)
        except ValueError:
            return np.array([], dtype=np.float64)
    arr = np.asarray(data, dtype=np.float64)
    if np.ma.isMaskedArray(arr):
        vals = arr.compressed()
    else:
        vals = arr.ravel()
    vals = vals[np.isfinite(vals) & (vals > 0)]
    return vals


def compute_seasonal_stats(
    polys: gpd.GeoDataFrame,
    items: list[dict],
) -> dict[str, dict[int, dict[str, float | None]]]:
    """season -> poly_idx -> stats dict."""
    buckets: dict[str, dict[int, list[np.ndarray]]] = defaultdict(lambda: defaultdict(list))
    total = len(items)
    for i, item in enumerate(items, 1):
        season = item["season"]
        path = Path(item["path"])
        idxs = item["poly_idx"]
        log(f"[{i}/{total}] {season} {path.parent.name} -> {len(idxs)} poligono(s)")
        if not path.is_file():
            log(f"  AVISO: arquivo sumiu: {path}")
            continue
        for poly_i in idxs:
            geom = polys.geometry.iloc[poly_i]
            try:
                vals = extract_pixels(path, geom)
            except Exception as exc:  # noqa: BLE001
                log(f"  AVISO: poly {poly_i} em {path.name}: {type(exc).__name__}: {exc}")
                continue
            if vals.size:
                buckets[season][poly_i].append(vals)

    out: dict[str, dict[int, dict[str, float | None]]] = {}
    for season, by_poly in buckets.items():
        out[season] = {}
        for poly_i, chunks in by_poly.items():
            out[season][poly_i] = summarize(np.concatenate(chunks))
        log(f"{season}: poligonos com pixels CHM>0: {len(out[season])}")
    return out


def apply_stats(gdf: gpd.GeoDataFrame, stats: dict[str, dict[int, dict[str, float | None]]]) -> gpd.GeoDataFrame:
    out = gdf.copy()
    for season in SEASON_ROOTS:
        for key in STAT_KEYS:
            out[col(season, key)] = np.nan
    for season, by_poly in stats.items():
        for poly_i, st in by_poly.items():
            for key in STAT_KEYS:
                out.iat[poly_i, out.columns.get_loc(col(season, key))] = st[key]
    return out


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--gpkg", type=Path, default=DEFAULT_GPKG)
    p.add_argument("--layer", default=DEFAULT_LAYER)
    p.add_argument(
        "--out-layer",
        default=None,
        help="Se informado, grava uma camada nova com este nome (nao sobrescreve a original).",
    )
    p.add_argument(
        "--index",
        type=Path,
        default=None,
        help="JSON do indice CHMxpoligono. Padrao: ao lado deste script.",
    )
    p.add_argument("--rebuild-index", action="store_true")
    p.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="CSV de saida (id + stats). Padrao: ao lado do GPKG.",
    )
    p.add_argument("--dry-run", action="store_true", help="So calcula; nao grava GPKG.")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    script_dir = Path(__file__).resolve().parent
    index_path = args.index or (script_dir / INDEX_NAME)
    gpkg = args.gpkg
    if not gpkg.is_file():
        log(f"ABORTADO: GPKG nao encontrado: {gpkg}")
        return 2

    log(f"Lendo {gpkg} | layer={args.layer}")
    gdf = gpd.read_file(gpkg, layer=args.layer)
    if gdf.crs is None:
        log("ABORTADO: camada sem CRS")
        return 2
    if str(gdf.crs).upper() not in {"EPSG:4326", "EPSG:4326"} and gdf.crs.to_epsg() != 4326:
        log(f"Reprojetando poligonos de {gdf.crs} para EPSG:4326")
        gdf = gdf.to_crs(4326)
    log(f"Poligonos: {len(gdf)}")

    items = load_or_build_index(gdf, SEASON_ROOTS, index_path, rebuild=args.rebuild_index)
    if not items:
        log("Nenhum CHM intersecta os poligonos.")
        return 1

    covered = {i for it in items for i in it["poly_idx"]}
    log(f"CHMs uteis: {len(items)} | poligonos candidatos: {len(covered)}")

    t0 = time.time()
    stats = compute_seasonal_stats(gdf, items)
    log(f"Extracao terminou em {time.time() - t0:.1f}s")

    enriched = apply_stats(gdf, stats)
    csv_path = args.csv or gpkg.with_name(gpkg.stem + "_chm_seasonal_stats.csv")
    id_col = "id" if "id" in enriched.columns else None
    export_cols = ([id_col] if id_col else []) + [
        col(season, key) for season in SEASON_ROOTS for key in STAT_KEYS
    ]
    table = enriched[export_cols].copy() if id_col else enriched.drop(columns="geometry")[export_cols]
    table.to_csv(csv_path, index=False)
    log(f"CSV: {csv_path}")

    # Resumo
    for season in SEASON_ROOTS:
        n_ok = int(enriched[col(season, "n")].notna().sum())
        if n_ok:
            med = float(enriched[col(season, "median")].median(skipna=True))
            log(f"  {season}: {n_ok} poligonos com stats | mediana das medianas={med:.2f} m")
        else:
            log(f"  {season}: 0 poligonos com stats")

    if args.dry_run:
        log("DRY-RUN: GPKG nao foi alterado.")
        return 0

    out_layer = args.out_layer or args.layer
    log(f"Gravando camada '{out_layer}' em {gpkg} ...")
    # Replace/create layer inside the same GPKG.
    enriched.to_file(gpkg, layer=out_layer, driver="GPKG")
    log("Pronto.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
