
from concurrent.futures import ProcessPoolExecutor, as_completed
import os
import time
import shutil

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio

from rasterio.features import rasterize
from rasterio.transform import from_origin
from rasterio.windows import Window, transform as window_transform
from exactextract import exact_extract


# ============================================================
# CONFIGURAÇÕES
# ============================================================

# GeoPackage dos tiles
TILE_GPKG_PATH = (
    r"C:\0-GITHUB\leucaena-earth-utils\data\articulacao_igc_sp"
    r"\articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)

# Polígono de São Paulo
SP_GPKG_PATH = (
    r"G:\My Drive\PHD\02-Tese\04-Processamento"
    r"\msb-phd-leucaena-sp.gpkg"
)

SP_LAYER = "sp-limite"

# TIFF temporário
TIF_PATH = r"C:\GDB\sp_limite_10m_temp.tif"

# Campo de saída
OUTPUT_FIELD = "so_percent"

# Resolução do raster
RESOLUTION = 10

# Projeção equivalente
RASTER_CRS = (
    "+proj=aea +lat_1=-5 +lat_2=-42 "
    "+lat_0=-23 +lon_0=-49 "
    "+ellps=GRS80 +units=m +no_defs"
)

# Configurações de processamento
BLOCK_SIZE = 512
MAX_WORKERS = max(1, (os.cpu_count() or 2) - 2)

FAZER_BACKUP = True

# ============================================================
# 1. CRIAR RASTER TEMPORÁRIO DE SÃO PAULO
# ============================================================

def create_sp_raster():

    print("\n1/5 Lendo polígono de São Paulo...")

    sp_gdf = gpd.read_file(
        SP_GPKG_PATH,
        layer=SP_LAYER,
        engine="pyogrio"
    )

    if sp_gdf.empty or sp_gdf.crs is None:
        raise ValueError("Polígono vazio ou sem CRS.")

    sp_gdf = sp_gdf.to_crs(RASTER_CRS)

    sp_geom = (
        sp_gdf.geometry
        .make_valid()
        .union_all()
    )

    # Extensão de TODOS os tiles
    print("\n2/5 Calculando extensão dos tiles...")

    tile_layers = gpd.list_layers(TILE_GPKG_PATH)
    tile_layer = tile_layers["name"].iloc[0]

    tile_gdf = gpd.read_file(
        TILE_GPKG_PATH,
        layer=tile_layer,
        engine="pyogrio",
        columns=[]
    )

    if tile_gdf.crs is None:
        raise ValueError("Tiles sem CRS.")

    tiles = tile_gdf.geometry.to_crs(RASTER_CRS)

    minx, miny, maxx, maxy = tiles.total_bounds

    # Alinhamento da grade em múltiplos de 10 metros
    origin_x = np.floor(minx / RESOLUTION) * RESOLUTION
    origin_y = np.ceil(maxy / RESOLUTION) * RESOLUTION

    width = int(np.ceil((maxx - origin_x) / RESOLUTION))
    height = int(np.ceil((origin_y - miny) / RESOLUTION))

    transform = from_origin(
        origin_x,
        origin_y,
        RESOLUTION,
        RESOLUTION
    )

    print(f"Dimensões: {width:,} x {height:,}")
    print(f"Total de pixels: {width * height:,}")

    # Criar TIFF esparso: áreas sem dados gravados representam zero.
    profile = {
        "driver": "GTiff",
        "height": height,
        "width": width,
        "count": 1,
        "dtype": "uint8",
        "crs": RASTER_CRS,
        "transform": transform,
        "compress": "DEFLATE",
        "tiled": True,
        "blockxsize": BLOCK_SIZE,
        "blockysize": BLOCK_SIZE,
        "BIGTIFF": "IF_SAFER",
        "SPARSE_OK": "TRUE"
    }

    print("\n3/5 Rasterizando polígono em blocos...")

    sp_minx, sp_miny, sp_maxx, sp_maxy = sp_geom.bounds

    # Identificar somente os blocos próximos ao polígono
    col_start = max(
        0,
        int(np.floor((sp_minx - origin_x) /
                     (RESOLUTION * BLOCK_SIZE)))
    )

    col_end = min(
        (width - 1) // BLOCK_SIZE,
        int(np.floor((sp_maxx - origin_x) /
                     (RESOLUTION * BLOCK_SIZE)))
    )

    row_start = max(
        0,
        int(np.floor((origin_y - sp_maxy) /
                     (RESOLUTION * BLOCK_SIZE)))
    )

    row_end = min(
        (height - 1) // BLOCK_SIZE,
        int(np.floor((origin_y - sp_miny) /
                     (RESOLUTION * BLOCK_SIZE)))
    )

    total_blocks = (
        max(0, col_end - col_start + 1)
        * max(0, row_end - row_start + 1)
    )

    print(f"Blocos candidatos: {total_blocks:,}")

    with rasterio.open(TIF_PATH, "w", **profile) as dst:

        processed = 0
        written = 0

        for block_row in range(row_start, row_end + 1):

            for block_col in range(col_start, col_end + 1):

                col = block_col * BLOCK_SIZE
                row = block_row * BLOCK_SIZE

                w = min(BLOCK_SIZE, width - col)
                h = min(BLOCK_SIZE, height - row)

                window = Window(col, row, w, h)

                block_transform = window_transform(
                    window,
                    transform
                )

                arr = rasterize(
                    [(sp_geom, 1)],
                    out_shape=(h, w),
                    transform=block_transform,
                    fill=0,
                    dtype="uint8",
                    all_touched=False
                )

                # Blocos completamente fora de SP permanecem
                # implicitamente zerados no TIFF esparso.
                if np.any(arr):
                    dst.write(arr, 1, window=window)
                    written += 1

                processed += 1

                if processed % 100 == 0 or processed == total_blocks:
                    print(
                        f"    Blocos: {processed:,}/{total_blocks:,}"
                    )

    print(f"Blocos com pixels de SP gravados: {written:,}")
    print(f"TIFF criado: {TIF_PATH}")

    return tile_layer


# ============================================================
# 2. PROCESSAR TILES COM EXACTEXTRACT
# ============================================================

def process_chunk(args):

    positions, wkb_list, tif_path = args

    with rasterio.open(tif_path) as src:

        gdf_chunk = gpd.GeoDataFrame(
            geometry=gpd.GeoSeries.from_wkb(
                wkb_list,
                crs=src.crs
            ),
            crs=src.crs
        )

        stats = exact_extract(
            src,
            gdf_chunk,
            ["mean"],
            output="pandas"
        )

    means = stats["mean"].to_numpy(dtype=np.float64)

    percentages = np.where(
        np.isfinite(means),
        means * 100.0,
        0.0
    )

    percentages = np.round(
        np.clip(percentages, 0, 100),
        2
    )

    return positions, percentages


# ============================================================
# 3. MAIN
# ============================================================

def main():

    t0 = time.time()

    print("=" * 65)
    print("PERCENTUAL DE CADA TILE DENTRO DE SÃO PAULO")
    print("=" * 65)

    # Backup
    if FAZER_BACKUP:

        print("\nCriando backup...")

        shutil.copy2(
            TILE_GPKG_PATH,
            TILE_GPKG_PATH + ".bak"
        )

    # Criar TIFF
    tile_layer = create_sp_raster()

    # Ler tiles
    print("\n4/5 Carregando tiles para processamento...")

    gdf = gpd.read_file(
        TILE_GPKG_PATH,
        layer=tile_layer,
        engine="pyogrio"
    )

    total_tiles = len(gdf)

    print(f"Total de tiles: {total_tiles:,}")

    with rasterio.open(TIF_PATH) as src:
        raster_crs = src.crs

    # Reprojetar tiles para o CRS do raster
    geom_series = gdf.geometry

    if gdf.crs != raster_crs:
        geom_series = geom_series.to_crs(raster_crs)

    valid_mask = (
        geom_series.notna()
        & (~geom_series.is_empty)
    )

    valid_positions = np.flatnonzero(
        valid_mask.to_numpy()
    )

    valid_geometries = geom_series.iloc[valid_positions]

    wkb_list = valid_geometries.to_wkb().tolist()

    # Dividir em lotes
    n_chunks = (
        min(len(valid_positions), MAX_WORKERS * 8)
        if len(valid_positions)
        else 0
    )

    if n_chunks == 0:
        raise ValueError("Nenhum tile válido encontrado.")

    position_chunks = np.array_split(
        valid_positions,
        n_chunks
    )

    wkb_chunks = np.array_split(
        wkb_list,
        n_chunks
    )

    tasks = [
        (positions.tolist(), wkbs.tolist(), TIF_PATH)
        for positions, wkbs in zip(position_chunks, wkb_chunks)
    ]

    print(
        f"\nProcessando {total_tiles:,} tiles "
        f"com {MAX_WORKERS} núcleos e {n_chunks} lotes..."
    )

    result = np.zeros(total_tiles, dtype=np.float64)

    done_chunks = 0

    with ProcessPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = [
            executor.submit(process_chunk, task)
            for task in tasks
        ]

        for future in as_completed(futures):

            positions, percentages = future.result()

            result[positions] = percentages

            done_chunks += 1

            if (
                done_chunks % max(1, n_chunks // 10) == 0
                or done_chunks == n_chunks
            ):

                print(
                    f"    Progresso: {done_chunks}/{n_chunks} lotes"
                )

    # Criar campo
    gdf[OUTPUT_FIELD] = result

    print("\nEstatísticas:")

    print(f"100% dentro de SP: {(result == 100).sum():,}")
    print(f"0% dentro de SP: {(result == 0).sum():,}")

    print(
        f"Parcialmente dentro: "
        f"{((result > 0) & (result < 100)).sum():,}"
    )

    print(f"Média: {result.mean():.2f}%")

    # Salvar GPKG
    print("\n5/5 Salvando GeoPackage...")

    gdf.to_file(
        TILE_GPKG_PATH,
        layer=tile_layer,
        driver="GPKG",
        engine="pyogrio",
        mode="w"
    )

    print("\n" + "=" * 65)
    print("PROCESSAMENTO CONCLUÍDO!")
    print(f"Campo criado: {OUTPUT_FIELD}")
    print(f"Tiles: {total_tiles:,}")
    print(f"Tempo total: {(time.time() - t0) / 60:.2f} minutos")
    print(f"TIFF temporário: {TIF_PATH}")
    print("=" * 65)


if __name__ == "__main__":
    main()
