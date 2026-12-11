from __future__ import annotations

import argparse
import math
import os
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
import zipfile

# =============================================================================
# PADRÕES
# =============================================================================
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", ".."))
_BUNDLED_ARTICULACAO = os.path.join(
    _REPO_ROOT,
    "data",
    "articulacao_igc_sp",
    "articulacao-igc-merged-spatialindex-sirgas2000.gpkg",
)
_LOCAL_ARTICULACAO = (
    r"D:\_articulacao_igc_sp\articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)
DEFAULT_ARTICULACAO = (
    _BUNDLED_ARTICULACAO
    if os.path.exists(_BUNDLED_ARTICULACAO)
    else _LOCAL_ARTICULACAO
)
DEFAULT_ARTIC_LAYER = "articulacao-igc-merged-spatialindex-sirgas2000"

DEFAULT_SRC_LAZ = r"D:\laz"
DEFAULT_SRC_RGB = r"E:\RGB"
DEFAULT_SRC_IR = r"F:\IR"
DEFAULT_DEST = r"G:"

ID_COLUMN_BY_LAYER = {
    "Articulacao_Laser_Fehidro": "NOMENC_2K",
    "Articulacao_Laser_Lote4": "NOMENC_5K",
    "Articulacao_Laser_Voo22": "NOMENC_5K",
}
AUTO_ID_COLUMNS = ("NOMENC_2K", "NOMENC_5K", "NOMENC_10K")
VALID_EXTS = {".tif", ".tiff", ".laz", ".las", ".copc"}
_STATUS_RANK = {"unknown": 0, "fail": 1, "pass": 2}


# =============================================================================
# Utilitários
# =============================================================================
def formatar_tempo(segundos: float) -> str:
    segundos = int(max(0.0, segundos))
    d, rem = divmod(segundos, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h {m:02d}m"
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def formatar_tamanho(bytes_size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if bytes_size < 1024.0:
            return f"{bytes_size:.2f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.2f} PB"


def espaco_livre(path: str) -> int:
    try:
        return int(shutil.disk_usage(path).free)
    except OSError:
        return 0


def rotulo_disco(path: str) -> str:
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    return drive or path


def _fmt_num(value: float) -> str:
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _ausente(value) -> bool:
    if value is None:
        return True
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(bytes(value)) == 0
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, str) and value.strip() == "":
        return True
    return False


def _numero(value) -> float | None:
    try:
        num = float(value)
        return None if math.isnan(num) else num
    except (TypeError, ValueError):
        return None


def sp_inside_valor(value) -> bool | None:
    if _ausente(value):
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if raw in (b"\x01", b"1", b"true", b"True", b"TRUE", b"t", b"T"):
            return True
        if raw in (b"\x00", b"0", b"false", b"False", b"FALSE", b"f", b"F"):
            return False
        return raw[0] != 0 if len(raw) == 1 else None
    if isinstance(value, bool):
        return value
    num = _numero(value)
    if num is not None:
        return num != 0.0
    text = str(value).strip().lower()
    if text in ("1", "true", "t", "yes", "y", "sim"):
        return True
    if text in ("0", "false", "f", "no", "n", "nao", "não"):
        return False
    return None


def percent_valor(value) -> float | None:
    if _ausente(value):
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            value = bytes(value).decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
    return _numero(value)


def classificar_grid(
    sp_val,
    sp_percent_val,
    water_val,
    agri_val,
    sp_out: bool,
    min_sp_percent: float | None,
    max_water: float | None,
    max_agri: float | None,
):
    motivos = []
    fail = False
    unknown = False
    if not sp_out:
        if sp_val is False:
            fail = True
            motivos.append("fora de SP")
        elif sp_val is None:
            unknown = True
            motivos.append("sp_inside ausente")
    if min_sp_percent is not None:
        if sp_percent_val is None:
            unknown = True
            motivos.append("sp_percent ausente")
        elif sp_percent_val <= min_sp_percent:
            fail = True
            motivos.append(
                f"dentro de SP={_fmt_num(sp_percent_val)}% <= "
                f"{_fmt_num(min_sp_percent)}%"
            )
    if max_water is not None:
        if water_val is None:
            unknown = True
            motivos.append("water_percent ausente")
        elif water_val >= max_water:
            fail = True
            motivos.append(f"agua={_fmt_num(water_val)}% >= {_fmt_num(max_water)}%")
    if max_agri is not None:
        if agri_val is None:
            unknown = True
            motivos.append("agri_percent ausente")
        elif agri_val >= max_agri:
            fail = True
            motivos.append(f"agricultura={_fmt_num(agri_val)}% >= {_fmt_num(max_agri)}%")
    if fail:
        return "fail", "; ".join(motivos)
    if unknown:
        return "unknown", "; ".join(motivos)
    return "pass", ""


def _extrair_id(row_dict: dict) -> str | None:
    layer = row_dict.get("layer")
    col = ID_COLUMN_BY_LAYER.get(layer)
    if col and row_dict.get(col):
        return str(row_dict[col]).strip()
    for c in AUTO_ID_COLUMNS:
        v = row_dict.get(c)
        if v:
            return str(v).strip()
    return None


# =============================================================================
# Índice rápido por Trie
# =============================================================================
class _IdTrie:
    """Casa o nome do arquivo com o id de tile mais longo."""

    def __init__(self):
        self.root: dict = {}

    def add(self, tile_id: str) -> None:
        node = self.root
        for ch in tile_id.casefold():
            node = node.setdefault(ch, {})
        node["$"] = tile_id

    def longest_match(self, filename: str) -> str | None:
        stem = os.path.splitext(filename)[0]
        node = self.root
        found = None
        folded = stem.casefold()
        for i, ch in enumerate(folded):
            nxt = node.get(ch)
            if nxt is None:
                break
            node = nxt
            if "$" in node:
                rest = stem[i + 1 : i + 2]
                if rest == "" or not rest.isalnum():
                    found = node["$"]
        return found


def indexar_arquivos_origem(pasta: str, tile_ids: list[str], cascata: bool) -> dict[str, list[str]]:
    if not os.path.isdir(pasta):
        print(f"  [AVISO] Pasta de origem não existe: {pasta}", flush=True)
        return {}

    t0 = time.time()
    print(f"  Indexando origem {pasta} com scandir...", flush=True)
    trie = _IdTrie()
    if cascata:
        for tid in tile_ids:
            partes = tid.split("-")
            while partes:
                trie.add("-".join(partes))
                partes.pop()
    else:
        for tid in tile_ids:
            trie.add(tid)

    indice: dict[str, list[str]] = {}
    lidos = 0
    with os.scandir(pasta) as it:
        for entry in it:
            lidos += 1
            nome = entry.name
            ext = os.path.splitext(nome)[1].lower()
            if ext in VALID_EXTS:
                match = trie.longest_match(nome)
                if match:
                    indice.setdefault(match.casefold(), []).append(nome)
            if lidos % 10000 == 0:
                print(f"    -> {lidos} arquivos lidos na origem...", flush=True)

    print(
        f"  Origem indexada em {time.time() - t0:.2f}s "
        f"({lidos} arquivos lidos | {len(indice)} tiles encontrados).",
        flush=True,
    )
    return indice


def buscar_no_indice(indice: dict[str, list[str]], tile_id: str, cascata: bool) -> list[str]:
    if not cascata:
        return indice.get(tile_id.casefold(), [])
    partes = tile_id.split("-")
    while partes:
        chave = "-".join(partes).casefold()
        if chave in indice:
            return indice[chave]
        partes.pop()
    return []


# =============================================================================
# ETAPA 0 (RÁPIDA): Leitura do GPKG direto via SQLite (sem geometrias)
# =============================================================================
def selecionar_grids_sqlite(
    articulacao_path: str,
    artic_layer: str,
    sp_out: bool,
    min_sp_percent: float | None,
    max_water: float | None,
    max_agri: float | None,
):
    print("\n[ETAPA 0] Lendo GPKG direto via SQLite (modo ultra-rápido, sem geometrias)...", flush=True)
    t0 = time.time()

    gpkg_uri = (
        "file:"
        + urllib.parse.quote(os.path.abspath(articulacao_path).replace("\\", "/"))
        + "?mode=ro"
    )
    con = sqlite3.connect(gpkg_uri, uri=True)
    try:
        cur = con.cursor()
        cur.execute(f'PRAGMA table_info("{artic_layer}")')
        cols_info = cur.fetchall()
        if not cols_info:
            raise SystemExit(f"[ABORTA] Camada '{artic_layer}' não encontrada em {articulacao_path}")

        col_map = {c[1].casefold(): c[1] for c in cols_info}
        col_sp = col_map.get("sp_inside")
        col_sp_percent = col_map.get("sp_percent")
        col_water = col_map.get("water_percent")
        col_agri = col_map.get("agri_percent")

        if not sp_out and col_sp is None:
            raise SystemExit("[ABORTA] Coluna sp_inside não encontrada no GPKG.")
        if min_sp_percent is not None and col_sp_percent is None:
            raise SystemExit("[ABORTA] Coluna sp_percent não encontrada no GPKG.")
        if max_water is not None and col_water is None:
            raise SystemExit("[ABORTA] Coluna water_percent não encontrada no GPKG.")
        if max_agri is not None and col_agri is None:
            raise SystemExit("[ABORTA] Coluna agri_percent não encontrada no GPKG.")

        desejadas = [
            "layer", "NOMENC_2K", "NOMENC_5K", "NOMENC_10K",
            "sp_inside", "sp_percent", "water_percent", "agri_percent",
        ]
        selecionadas = []
        chaves = []
        for nome in desejadas:
            real = col_map.get(nome.casefold())
            if real:
                selecionadas.append(f'"{real}"')
                chaves.append(nome)

        query = f'SELECT {", ".join(selecionadas)} FROM "{artic_layer}"'
        cur.execute(query)

        tile_status = {}
        tiles = []
        seen = set()
        n_pass = n_fail = n_unknown = total_rows = 0

        for row in cur:
            total_rows += 1
            d = dict(zip(chaves, row))
            sp_val = sp_inside_valor(d.get("sp_inside")) if col_sp else None
            sp_percent_val = percent_valor(d.get("sp_percent")) if col_sp_percent else None
            water_val = percent_valor(d.get("water_percent")) if col_water else None
            agri_val = percent_valor(d.get("agri_percent")) if col_agri else None
            status, motivo = classificar_grid(
                sp_val, sp_percent_val, water_val, agri_val, sp_out,
                min_sp_percent, max_water, max_agri
            )

            if status == "pass":
                n_pass += 1
            elif status == "fail":
                n_fail += 1
            else:
                n_unknown += 1

            tid = _extrair_id(d)
            if not tid:
                continue

            key = tid.casefold()
            prev = tile_status.get(key)
            if prev is None or _STATUS_RANK[status] > _STATUS_RANK[prev["status"]]:
                tile_status[key] = {"id": tid, "status": status, "motivo": motivo}
            elif status == "fail" and prev["status"] == "fail" and motivo and motivo not in prev["motivo"]:
                tile_status[key]["motivo"] = f"{prev['motivo']}; {motivo}"

            if status == "pass" and tid not in seen:
                seen.add(tid)
                tiles.append({"tile": tid, "origem": d.get("layer", "?")})
    finally:
        con.close()

    print(
        f"  Lido em {time.time() - t0:.2f}s | Feições: {total_rows} | "
        f"PASS: {n_pass} | FAIL: {n_fail} | UNKNOWN: {n_unknown}",
        flush=True,
    )
    print(f"  Tiles únicos válidos para transferência: {len(tiles)}", flush=True)
    return tiles, None, tile_status


# =============================================================================
# ETAPA 0 (FALLBACK): GeoPandas (usado apenas se houver AOI real ou cobertura)
# =============================================================================
def selecionar_grids_geopandas(
    articulacao_path,
    artic_layer,
    aoi_path,
    aoi_layer,
    sp_out,
    min_sp_percent,
    max_water,
    max_agri,
):
    import geopandas as gpd

    print("\n[ETAPA 0] Lendo GPKG via GeoPandas (AOI ou cobertura ativa)...", flush=True)
    t0 = time.time()
    artic = gpd.read_file(articulacao_path, layer=artic_layer)
    print(f"  Lido em {time.time() - t0:.1f}s | Feições: {len(artic)}", flush=True)

    col_map = {str(c).casefold(): c for c in artic.columns}
    col_sp = col_map.get("sp_inside")
    col_sp_percent = col_map.get("sp_percent")
    col_water = col_map.get("water_percent")
    col_agri = col_map.get("agri_percent")
    if not sp_out and col_sp is None:
        raise SystemExit("[ABORTA] Coluna sp_inside não encontrada no GPKG.")
    if min_sp_percent is not None and col_sp_percent is None:
        raise SystemExit("[ABORTA] Coluna sp_percent não encontrada no GPKG.")
    if max_water is not None and col_water is None:
        raise SystemExit("[ABORTA] Coluna water_percent não encontrada no GPKG.")
    if max_agri is not None and col_agri is None:
        raise SystemExit("[ABORTA] Coluna agri_percent não encontrada no GPKG.")

    sp_vals = artic[col_sp].map(sp_inside_valor).tolist() if col_sp else [None] * len(artic)
    sp_percent_vals = (
        artic[col_sp_percent].map(percent_valor).tolist()
        if col_sp_percent else [None] * len(artic)
    )
    water_vals = artic[col_water].map(percent_valor).tolist() if col_water else [None] * len(artic)
    agri_vals = artic[col_agri].map(percent_valor).tolist() if col_agri else [None] * len(artic)

    statuses, motivos = [], []
    for sp_v, sp_pct_v, w_v, a_v in zip(
        sp_vals, sp_percent_vals, water_vals, agri_vals
    ):
        st, mot = classificar_grid(
            sp_v, sp_pct_v, w_v, a_v, sp_out,
            min_sp_percent, max_water, max_agri
        )
        statuses.append(st)
        motivos.append(mot)

    artic = artic.copy()
    artic["__param_status"] = statuses
    artic["__param_motivo"] = motivos
    artic["__tile_id"] = [_extrair_id(r) for r in artic.to_dict("records")]

    tile_status = {}
    for tid, status, motivo in zip(artic["__tile_id"], statuses, motivos):
        if not tid:
            continue
        key = tid.casefold()
        prev = tile_status.get(key)
        if prev is None or _STATUS_RANK[status] > _STATUS_RANK[prev["status"]]:
            tile_status[key] = {"id": tid, "status": status, "motivo": motivo}

    keep = artic[artic["__param_status"] == "pass"].copy()
    if aoi_path and not keep.empty:
        print(f"  Cruzando com AOI: {aoi_path} ...", flush=True)
        ext = os.path.splitext(aoi_path)[1].lower()
        if ext == ".kmz":
            with zipfile.ZipFile(aoi_path) as zf:
                kml = [n for n in zf.namelist() if n.lower().endswith(".kml")][0]
                aoi_path = zf.extract(kml, tempfile.mkdtemp(prefix="aoi_kmz_"))
                aoi_layer = None
        aoi = gpd.read_file(aoi_path, layer=aoi_layer) if aoi_layer else gpd.read_file(aoi_path)
        aoi = aoi[aoi.geometry.notna()].copy()
        if artic.crs is not None and aoi.crs != artic.crs:
            aoi = aoi.to_crs(artic.crs)
        sel = gpd.sjoin(keep, aoi[["geometry"]], predicate="intersects", how="inner")
        sel = sel[~sel.index.duplicated(keep="first")].copy()
    else:
        sel = keep

    sel = sel[sel["__tile_id"].notna()].copy()
    tiles, seen = [], set()
    for _, r in sel.iterrows():
        tid = r["__tile_id"]
        if tid not in seen:
            seen.add(tid)
            tiles.append({"tile": tid, "origem": r.get("layer", "?")})
    print(f"  Tiles únicos válidos: {len(tiles)}", flush=True)
    return tiles, sel, tile_status


# =============================================================================
# ETAPA 1: Passar 1 a 1 nos tiles já gravados em DEST\laz
# =============================================================================
def limpar_laz_um_a_um(args, tile_status: dict) -> None:
    print("\n" + "=" * 65)
    print("[ETAPA 1] VERIFICANDO 1 A 1 OS .LAZ JÁ GRAVADOS NO DESTINO")
    print("=" * 65, flush=True)

    if (
        args.sp_out
        and args.min_sp_percent is None
        and args.max_water_percent is None
        and args.max_agri_percent is None
    ):
        print("  SP_OUT=true e sem limites percentuais: nada a apagar.", flush=True)
        return

    dest_laz = os.path.abspath(os.path.join(args.dest, "laz"))
    if not os.path.isdir(dest_laz):
        print(f"  Pasta {dest_laz} ainda não existe. Nada para verificar.", flush=True)
        return

    trie = _IdTrie()
    for info in tile_status.values():
        trie.add(info["id"])

    print(f"  Varrendo {dest_laz} (resumo a cada 500 arquivos; apagados saem na hora)...\n", flush=True)

    mantidos = apagados = sem_grid = incertos = erros = lidos = 0
    log_path = os.path.join(dest_laz, "_delete_laz_out_of_parameters.log")
    log_file = None if args.dry_run else open(log_path, "a", encoding="utf-8")
    if log_file:
        log_file.write(
            f"\n# {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"sp_out={args.sp_out} min_sp={args.min_sp_percent} "
            f"max_water={args.max_water_percent} "
            f"max_agri={args.max_agri_percent}\n"
        )

    try:
        with os.scandir(dest_laz) as it:
            for entry in it:
                name = entry.name
                if not name.lower().endswith(".laz") or not entry.is_file():
                    continue

                lidos += 1
                tid = trie.longest_match(name)

                if tid is None:
                    sem_grid += 1
                else:
                    info = tile_status.get(tid.casefold())
                    if info is None or info["status"] == "pass":
                        mantidos += 1
                    elif info["status"] == "unknown":
                        incertos += 1
                    else:
                        if args.dry_run:
                            apagados += 1
                            print(f"  [{lidos}] [DRY-RUN] APAGARIA ({info['motivo']}): {name}", flush=True)
                        else:
                            try:
                                os.remove(entry.path)
                                apagados += 1
                                print(f"  [{lidos}] APAGADO ({info['motivo']}): {name}", flush=True)
                                if log_file:
                                    log_file.write(f"{name}\t{info['motivo']}\n")
                            except OSError as exc:
                                erros += 1
                                print(f"  [{lidos}] ERRO AO APAGAR {name}: {exc}", flush=True)
                                if log_file:
                                    log_file.write(f"ERRO\t{name}\t{exc}\n")

                if lidos % 500 == 0:
                    print(
                        f"  ... Verificados: {lidos} | Mantidos: {mantidos} | "
                        f"Apagados: {apagados} | Sem grid: {sem_grid}",
                        flush=True,
                    )
    finally:
        if log_file:
            log_file.close()

    print("\n--- Resumo Etapa 1 (Limpeza) ---", flush=True)
    print(f"  Total verificados  : {lidos}")
    print(f"  Mantidos (OK)      : {mantidos}")
    print(f"  Apagados           : {apagados}")
    print(f"  Sem grid (mantidos): {sem_grid}")
    print(f"  Incertos (mantidos): {incertos}")
    if erros:
        print(f"  Erros              : {erros}")


# =============================================================================
# ETAPA 2: Transferir 1 a 1 os tiles válidos
# =============================================================================
def transferir(args) -> None:
    tipos = []
    if args.laz:
        tipos.append("LAZ")
    if args.rgb:
        tipos.append("RGB")
    if args.ir:
        tipos.append("IR")
    if not tipos:
        print("[ABORTA] Nenhum tipo selecionado.")
        return

    args.dest = os.path.abspath(args.dest)
    sources = {"LAZ": args.source_laz, "RGB": args.source_rgb, "IR": args.source_ir}
    dests = {
        "LAZ": os.path.join(args.dest, "laz"),
        "RGB": os.path.join(args.dest, "rgb"),
        "IR": os.path.join(args.dest, "ir"),
    }

    aoi_path = (args.aoi or "").strip() or None
    if aoi_path and os.path.abspath(aoi_path).casefold() == os.path.abspath(args.articulacao).casefold():
        print("[AVISO] AOI é o próprio arquivo de articulação -> ignorando recorte espacial.", flush=True)
        aoi_path = None

    if aoi_path is None and not args.cobertura_out:
        tiles, sel, tile_status = selecionar_grids_sqlite(
            args.articulacao, args.articulacao_layer, args.sp_out,
            args.min_sp_percent, args.max_water_percent, args.max_agri_percent
        )
    else:
        tiles, sel, tile_status = selecionar_grids_geopandas(
            args.articulacao, args.articulacao_layer, aoi_path, args.aoi_layer,
            args.sp_out, args.min_sp_percent,
            args.max_water_percent, args.max_agri_percent
        )

    if args.delete_laz_out_of_parameters:
        limpar_laz_um_a_um(args, tile_status)

    if not tiles:
        print("\n[FIM] Nenhum tile válido para transferir.")
        return

    print("\n" + "=" * 65)
    print("[ETAPA 2] TRANSFERINDO TILES 1 A 1")
    print("=" * 65, flush=True)

    if not args.dry_run:
        for t in tipos:
            os.makedirs(dests[t], exist_ok=True)

    tile_ids = [item["tile"] for item in tiles]
    indices_origem = {}
    arq_dest = {}
    for t in tipos:
        indices_origem[t] = indexar_arquivos_origem(sources[t], tile_ids, cascata=(t != "LAZ"))
        if os.path.isdir(dests[t]):
            with os.scandir(dests[t]) as it:
                arq_dest[t] = {e.name for e in it if not e.name.lower().endswith(".partial")}
        else:
            arq_dest[t] = set()

    total = len(tiles)
    copiados = {t: 0 for t in tipos}
    pulados = {t: 0 for t in tipos}
    faltantes = {t: 0 for t in tipos}
    cobertura_flags = {}

    # Conta em memória pendentes vs. já existentes + bytes a copiar
    total_a_copiar = 0
    ja_existentes_validos = 0
    bytes_necessarios = 0
    for item in tiles:
        for t in tipos:
            for arq in buscar_no_indice(indices_origem[t], item["tile"], cascata=(t != "LAZ")):
                if args.overwrite or (arq not in arq_dest[t]):
                    total_a_copiar += 1
                    src_probe = os.path.join(sources[t], arq)
                    try:
                        bytes_necessarios += os.path.getsize(src_probe)
                    except OSError:
                        pass
                else:
                    ja_existentes_validos += 1

    total_geral_arq = ja_existentes_validos + total_a_copiar
    disco_rotulo = rotulo_disco(args.dest)
    livre_inicio = espaco_livre(args.dest)
    bytes_restantes = bytes_necessarios

    t_inicio_copia = time.time()
    bytes_copiados = 0
    feitos_copia = 0
    erros_seguidos = 0
    MAX_ERROS_SEGUIDOS = 5

    print(
        f"\nIniciando cópia: {total_a_copiar} pendentes | "
        f"Total geral: {ja_existentes_validos}/{total_geral_arq} já no destino...",
        flush=True,
    )
    print(
        f"Espaco no disco {disco_rotulo}: {formatar_tamanho(livre_inicio)} livre | "
        f"TOTAL restante para {total_a_copiar} arquivo(s): "
        f"{formatar_tamanho(bytes_necessarios)}"
        f"{'  [AVISO: livre < necessario]' if bytes_necessarios > livre_inicio > 0 else ''}\n",
        flush=True,
    )

    for i, item in enumerate(tiles, 1):
        tile = item["tile"]
        flags = {"LAZ": False, "RGB": False, "IR": False}

        for t in tipos:
            encontrados = buscar_no_indice(indices_origem[t], tile, cascata=(t != "LAZ"))
            if not encontrados:
                faltantes[t] += 1
                continue

            flags[t] = True
            for arq in encontrados:
                if (arq in arq_dest[t]) and not args.overwrite:
                    pulados[t] += 1
                    continue

                src_path = os.path.join(sources[t], arq)
                dst_path = os.path.join(dests[t], arq)

                atual_sessao = feitos_copia + 1
                pct_sessao = (atual_sessao / total_a_copiar * 100) if total_a_copiar else 100.0
                atual_geral = ja_existentes_validos + atual_sessao
                pct_geral = (atual_geral / total_geral_arq * 100) if total_geral_arq else 100.0
                progresso_str = (
                    f"[{atual_sessao}/{total_a_copiar} ({pct_sessao:4.1f}%) | "
                    f"Total: {atual_geral}/{total_geral_arq} ({pct_geral:4.1f}%)]"
                )

                if feitos_copia > 0:
                    media = (time.time() - t_inicio_copia) / feitos_copia
                    restam_arq = max(0, total_a_copiar - feitos_copia)
                    eta_str = f" | Restam: {formatar_tempo(media * restam_arq)}"
                else:
                    eta_str = " | Restam: calculando..."

                tam = 0
                try:
                    tam = os.path.getsize(src_path) if os.path.exists(src_path) else 0
                except OSError:
                    tam = 0

                if args.dry_run:
                    copiados[t] += 1
                    feitos_copia += 1
                    bytes_copiados += tam
                    bytes_restantes = max(0, bytes_restantes - tam)
                    livre_agora = espaco_livre(args.dest)
                    print(f"{progresso_str} [{t}] [DRY-RUN] COPIARIA: {arq}{eta_str}", flush=True)
                    print(
                        f"  Espaco no disco {disco_rotulo}: {formatar_tamanho(livre_agora)} livre | "
                        f"TOTAL restante para {max(0, total_a_copiar - feitos_copia)} arquivo(s): "
                        f"{formatar_tamanho(bytes_restantes)}",
                        flush=True,
                    )
                else:
                    try:
                        print(
                            f"{progresso_str} [{t}] COPIANDO: {arq}{eta_str}",
                            flush=True,
                        )
                        # Depois (mesma velocidade, mas atômico com .partial):
                        tmp_path = dst_path + ".partial"
                        try:
                            shutil.copy2(src_path, tmp_path)
                            os.replace(tmp_path, dst_path)
                        except BaseException:
                            if os.path.exists(tmp_path):
                                try:
                                    os.remove(tmp_path)
                                except OSError:
                                    pass
                            raise
                        arq_dest[t].add(arq)
                        copiados[t] += 1
                        feitos_copia += 1
                        bytes_copiados += tam
                        bytes_restantes = max(0, bytes_restantes - tam)
                        erros_seguidos = 0
                        livre_agora = espaco_livre(args.dest)
                        print(
                            f"  Espaco no disco {disco_rotulo}: {formatar_tamanho(livre_agora)} livre | "
                            f"TOTAL restante para {max(0, total_a_copiar - feitos_copia)} arquivo(s): "
                            f"{formatar_tamanho(bytes_restantes)}",
                            flush=True,
                        )
                    except Exception as exc:
                        erros_seguidos += 1
                        print(
                            f"{progresso_str} [{t}] ERRO ({erros_seguidos}/{MAX_ERROS_SEGUIDOS}) "
                            f"ao copiar {arq}: {exc}",
                            flush=True,
                        )
                        if erros_seguidos >= MAX_ERROS_SEGUIDOS:
                            print(
                                f"\n[ABORTADO] {MAX_ERROS_SEGUIDOS} erros seguidos! "
                                "Verifique se o HD desconectou ou ficou sem espaço.",
                                flush=True,
                            )
                            raise SystemExit(1)

        cobertura_flags[tile] = flags

        if i % 500 == 0 or i == total:
            pct_sessao = (feitos_copia / total_a_copiar * 100) if total_a_copiar else 100.0
            atual_geral = ja_existentes_validos + feitos_copia
            pct_geral = (atual_geral / total_geral_arq * 100) if total_geral_arq else 100.0
            if feitos_copia > 0:
                media = (time.time() - t_inicio_copia) / feitos_copia
                restam_arq = max(0, total_a_copiar - feitos_copia)
                eta_resumo = f" | Restam: {formatar_tempo(media * restam_arq)}"
            else:
                eta_resumo = ""
            print(
                f"  ... Varredura [{i}/{total}] | "
                f"Sessão: {feitos_copia}/{total_a_copiar} ({pct_sessao:4.1f}%) | "
                f"Total: {atual_geral}/{total_geral_arq} ({pct_geral:4.1f}%){eta_resumo}",
                flush=True,
            )
            print(
                f"  Espaco no disco {disco_rotulo}: {formatar_tamanho(espaco_livre(args.dest))} livre | "
                f"TOTAL restante para {max(0, total_a_copiar - feitos_copia)} arquivo(s): "
                f"{formatar_tamanho(bytes_restantes)}",
                flush=True,
            )

    print("\n--- Resumo Etapa 2 (Transferencia) ---", flush=True)
    for t in tipos:
        print(
            f"  {t}: copiados={copiados[t]} | pulados={pulados[t]} | faltantes={faltantes[t]}",
            flush=True,
        )
    print(f"  Bytes transferidos: {formatar_tamanho(bytes_copiados)}", flush=True)
    print(
        f"  Espaco no disco {disco_rotulo}: {formatar_tamanho(espaco_livre(args.dest))} livre | "
        f"TOTAL restante para {max(0, total_a_copiar - feitos_copia)} arquivo(s): "
        f"{formatar_tamanho(bytes_restantes)}",
        flush=True,
    )

    if args.cobertura_out and sel is not None:
        escrever_cobertura(sel, cobertura_flags, args)


def escrever_cobertura(sel, cobertura_flags, args) -> None:
    print(f"\nGravando cobertura em {args.cobertura_out}...", flush=True)
    cov = sel.copy()
    cov["has_laz"] = [int(bool(cobertura_flags.get(tid, {}).get("LAZ"))) for tid in cov["__tile_id"]]
    cov["has_rgb"] = [int(bool(cobertura_flags.get(tid, {}).get("RGB"))) for tid in cov["__tile_id"]]
    cov["has_ir"] = [int(bool(cobertura_flags.get(tid, {}).get("IR"))) for tid in cov["__tile_id"]]
    cov = cov[(cov["has_laz"] == 1) | (cov["has_rgb"] == 1) | (cov["has_ir"] == 1)].copy()
    keep_cols = [c for c in ["layer", "NOMENC_2K", "NOMENC_5K", "NOMENC_10K",
                             "has_laz", "has_rgb", "has_ir", "geometry"] if c in cov.columns]
    cov = cov[keep_cols]
    ext = os.path.splitext(args.cobertura_out)[1].lower()
    driver = {".gpkg": "GPKG", ".geojson": "GeoJSON", ".json": "GeoJSON", ".shp": "ESRI Shapefile"}.get(ext, "GPKG")
    os.makedirs(os.path.dirname(os.path.abspath(args.cobertura_out)) or ".", exist_ok=True)
    if driver == "GPKG":
        cov.to_file(args.cobertura_out, layer="cobertura", driver="GPKG")
    else:
        cov.to_file(args.cobertura_out, driver=driver)
    print("  Cobertura gravada.", flush=True)


# =============================================================================
# CLI (100% compatível com o .bat)
# =============================================================================
def _float_ou_vazio(value: str):
    texto = str(value).strip()
    if texto == "":
        return None
    try:
        number = float(texto.replace(",", "."))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("percentual deve ser um número entre 0 e 100") from exc
    if not math.isfinite(number) or number < 0 or number > 100:
        raise argparse.ArgumentTypeError("percentual deve ficar entre 0 e 100")
    return number


def parse_args():
    p = argparse.ArgumentParser(formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    p.add_argument("--aoi", default=None)
    p.add_argument(
        "--sp-out",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Ignore binary sp_inside (default). "
            "Pass --no-sp-out to require sp_inside=true."
        ),
    )
    p.add_argument(
        "--min-sp-percent",
        type=_float_ou_vazio,
        default=None,
        help="Só transfere sp_percent > limite; ausente não entra. Omitido ignora.",
    )
    p.add_argument(
        "--max-water-percent",
        type=_float_ou_vazio,
        default=None,
        help="Só transfere water_percent < limite; ausente não entra. Omitido ignora.",
    )
    p.add_argument(
        "--max-agri-percent",
        type=_float_ou_vazio,
        default=None,
        help="Só transfere agri_percent < limite; ausente não entra. Omitido ignora.",
    )
    p.add_argument("--delete-laz-out-of-parameters", action="store_true")
    p.add_argument("--aoi-layer", default=None)
    p.add_argument("--articulacao", default=DEFAULT_ARTICULACAO)
    p.add_argument("--articulacao-layer", default=DEFAULT_ARTIC_LAYER)
    p.add_argument("--source-laz", default=DEFAULT_SRC_LAZ)
    p.add_argument("--source-rgb", default=DEFAULT_SRC_RGB)
    p.add_argument("--source-ir", default=DEFAULT_SRC_IR)
    p.add_argument("--dest", default=DEFAULT_DEST)
    p.add_argument("--laz", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--rgb", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--ir", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--cobertura-out", default=None)
    p.add_argument("--cobertura-append", action="store_true")
    return p.parse_args()


def main():
    args = parse_args()
    t_ini = time.time()
    transferir(args)
    print(f"\nTempo total: {formatar_tempo(time.time() - t_ini)}")
    print("CONCLUÍDO.")


if __name__ == "__main__":
    main()