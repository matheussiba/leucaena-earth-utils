from concurrent.futures import ProcessPoolExecutor, as_completed
import os
import shutil
import time
from exactextract import exact_extract
import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio

# --- CONFIGURAÇÕES ---
GPKG_PATH = (
    r"C:\0-GITHUB\leucaena-earth-utils\data\articulacao_igc_sp\articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)
TIF_PATH = r"C:\GDB\mapbiomas_col4_10m_2023_SP_agr.tif"

# Se True, grava como texto com vírgula ("98,01" e "0").
# Se False (recomendado), grava numérico (98.01 e 0.0).
SALVAR_COMO_TEXTO_VIRGULA = False

# Cria backup automático antes de sobrescrever (recomendado)
FAZER_BACKUP = True

MAX_WORKERS = max(1, (os.cpu_count() or 2) - 2)


def _process_chunk(args):
  """Calcula a porcentagem de agricultura (pixels=1) para um lote de tiles."""
  indices, wkb_list, tif_path = args

  with rasterio.open(tif_path) as src:
    gdf_chunk = gpd.GeoDataFrame(
        {"geometry": gpd.GeoSeries.from_wkb(wkb_list)},
        crs=src.crs,
    )
    stats = exact_extract(src, gdf_chunk, ["mean"], output="pandas")

  means = stats["mean"].to_numpy(dtype=np.float64)
  pct = np.where(np.isfinite(means) & (means > 0), means * 100.0, 0.0)
  pct = np.round(pct, 2)
  pct = np.where(pct == 0.0, 0.0, pct)

  return indices, pct


def main():
  t0 = time.time()

  if FAZER_BACKUP:
    backup_path = GPKG_PATH + ".bak"
    shutil.copy2(GPKG_PATH, backup_path)
    print(f"Backup criado em: {backup_path}")

  print("1/4 Lendo GeoPackage com pyogrio...")
  # Descobre o nome da camada principal caso exista mais de uma
  layers = gpd.list_layers(GPKG_PATH)
  layer_name = layers["name"].iloc[0] if len(layers) > 0 else None

  gdf = gpd.read_file(GPKG_PATH, layer=layer_name, engine="pyogrio")
  orig_crs = gdf.crs
  total_tiles = len(gdf)
  print(
      f"    -> Camada '{layer_name}': {total_tiles:,} tiles carregados em"
      f" {time.time() - t0:.1f}s"
  )

  with rasterio.open(TIF_PATH) as src:
    raster_crs = src.crs

  geom_series = gdf.geometry
  if orig_crs != raster_crs:
    print(f"    -> Reprojetando geometrias de {orig_crs} para {raster_crs}...")
    geom_series = geom_series.to_crs(raster_crs)

  valid_mask = geom_series.notna() & (~geom_series.is_empty)
  valid_gdf = gpd.GeoDataFrame(
      {"_orig_idx": gdf.index[valid_mask]},
      geometry=geom_series[valid_mask],
      crs=raster_crs,
  )

  print(
      "2/4 Ordenando tiles espacialmente para otimizar leitura do raster..."
  )
  bounds = valid_gdf.geometry.bounds
  valid_gdf["_sort_x"] = (bounds["minx"] + bounds["maxx"]) * 0.5
  valid_gdf["_sort_y"] = (bounds["miny"] + bounds["maxy"]) * 0.5
  valid_gdf = valid_gdf.sort_values(by=["_sort_y", "_sort_x"])

  valid_indices = valid_gdf["_orig_idx"].to_numpy()
  wkb_list = valid_gdf.geometry.to_wkb().tolist()

  n_chunks = min(len(valid_indices), MAX_WORKERS * 8) if len(valid_indices) else 0
  idx_chunks = np.array_split(valid_indices, n_chunks)
  wkb_chunks = np.array_split(wkb_list, n_chunks)
  tasks = [
      (idxs.tolist(), wkbs.tolist(), TIF_PATH)
      for idxs, wkbs in zip(idx_chunks, wkb_chunks)
  ]

  print(
      f"3/4 Processando {len(valid_indices):,} tiles em {MAX_WORKERS} núcleos "
      f"({n_chunks} lotes)..."
  )
  result = np.zeros(total_tiles, dtype=np.float64)
  pos_map = pd.Series(np.arange(total_tiles), index=gdf.index)

  done_chunks = 0
  with ProcessPoolExecutor(max_workers=MAX_WORKERS) as executor:
    futures = [executor.submit(_process_chunk, task) for task in tasks]
    for fut in as_completed(futures):
      idxs, pcts = fut.result()
      positions = pos_map.loc[idxs].to_numpy()
      result[positions] = pcts
      done_chunks += 1
      if done_chunks % max(1, n_chunks // 10) == 0 or done_chunks == n_chunks:
        print(f"    -> Progresso: {done_chunks}/{n_chunks} lotes concluídos")

  if SALVAR_COMO_TEXTO_VIRGULA:
    gdf["agri_percent"] = [
        "0" if v == 0.0 else f"{v:.2f}".replace(".", ",") for v in result
    ]
  else:
    gdf["agri_percent"] = result

  # Garante que saia exatamente no CRS original do GPKG
  if gdf.crs != orig_crs:
    gdf = gdf.to_crs(orig_crs)

  print(f"4/4 Sobrescrevendo camada em {GPKG_PATH}...")
  gdf.to_file(
      GPKG_PATH,
      layer=layer_name,
      driver="GPKG",
      engine="pyogrio",
      mode="w",
  )
  print(f"Concluído em {time.time() - t0:.1f}s!")


if __name__ == "__main__":
  main()