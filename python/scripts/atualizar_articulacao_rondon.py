"""
Atualiza a articulacao IGC (.gpkg) com duas colunas booleanas:
  - rondon_laz    (true/false)
  - rondon_rgbnir (true/false)

Otimizacoes aplicadas:
  - Varre apenas os nomes dos arquivos com os.scandir (sem stat/tamanho via USB).
  - Extrai 1 radical limpo por arquivo TIFF (removendo sufixos do RGBNIR).
  - Le e atualiza apenas atributos via sqlite3 (sem carregar geometrias).
  - Suspende e restaura os triggers do R-tree dentro de transacao atomica
    (dispensa mod_spatialite/GDAL e evita erro ST_IsEmpty).

Exemplos de uso:
  python atualizar_articulacao_rondon.py --dry-run
  python atualizar_articulacao_rondon.py
  python atualizar_articulacao_rondon.py --drive G
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

# =============================================================================
# CONFIGURACAO RAPIDA
# =============================================================================
RONDON_DRIVE = "F"  # Coloque apenas a letra do HD externo (ex.: "F" ou "G")
DEFAULT_GPKG = (
    r"E:\dados-msb\00-GITHUB\leucaena-earth-utils\data"
    r"\articulacao_igc_sp\articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)
DEFAULT_LAYER = "articulacao-igc-merged-spatialindex-sirgas2000"

LAZ_EXTS = {".laz", ".las"}
TIF_EXTS = {".tif", ".tiff"}
IGNORE_SUFFIXES = (".tmp.tif", ".partial", ".tmp", ".temp", ".ovr")
PROJETION_ASSIGNED_SUFFIX = "-projetion_assigned"
SKIP_DIRS = {"$recycle.bin", "system volume information", ".git", "__pycache__"}


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize_drive_root(drive: str) -> Path:
    """Aceita 'F', 'F:', 'F:\\' ou um caminho completo e devolve a raiz."""
    cleaned = drive.strip()
    if len(cleaned) == 1 and cleaned.isalpha():
        return Path(f"{cleaned.upper()}:\\")
    if len(cleaned) == 2 and cleaned[0].isalpha() and cleaned[1] == ":":
        return Path(f"{cleaned.upper()}\\")
    return Path(cleaned)


# -----------------------------------------------------------------------------
# Extracao de radical unico por arquivo
# -----------------------------------------------------------------------------
def _strip_known_output_suffixes(stem: str) -> str:
    text = stem
    changed = True
    while changed:
        changed = False
        lower = text.casefold()
        for suffix in (PROJETION_ASSIGNED_SUFFIX, "-resampled", "_resampled"):
            if lower.endswith(suffix.casefold()):
                text = text[: -len(suffix)]
                changed = True
                break
    return text


def extract_rgbnir_radical(filename: str) -> str:
    """Extrai o radical unico do tile a partir do nome do TIFF RGBNIR."""
    stem = _strip_known_output_suffixes(Path(filename).stem)

    cen = re.match(r"(?i)^(.+)-CEN[34]-.+$", stem)
    if cen:
        stem = cen.group(1)

    stem = re.sub(r"(?i)^ORTM_(?:RGB|IR|RGBNIR)_", "", stem)
    stem = re.sub(r"(?i)^ORTO[_-](?:RGB|IR|RGBNIR)_", "", stem)

    previous = None
    while previous != stem:
        previous = stem
        stem = re.sub(r"(?i)_ORTO[_-](?:RGB|IR|RGBNIR)$", "", stem)
        stem = re.sub(r"(?i)_(?:ORTM|ORTO)(?:_V\d+)?$", "", stem)
        stem = re.sub(r"(?i)_V\d+$", "", stem)
        stem = re.sub(r"(?i)_R\d+$", "", stem)

    return stem.strip().upper()


def extract_laz_radical(filename: str) -> str:
    """Extrai o ID limpo do arquivo .laz/.las."""
    stem = os.path.splitext(filename)[0].strip().upper()
    if stem.endswith(".COPC"):
        stem = stem[:-5]
    return stem


def iter_filenames_fast(root_dir: Path, valid_exts: set[str], label: str) -> list[str]:
    """Varre apenas os nomes dos arquivos via os.scandir (sem stat no disco)."""
    if not root_dir.is_dir():
        log(f"[AVISO] Pasta {label} nao encontrada: {root_dir}")
        return []

    names: list[str] = []
    stack = [os.fspath(root_dir)]
    lidos = 0
    while stack:
        current = stack.pop()
        try:
            it = os.scandir(current)
        except OSError as exc:
            log(f"[AVISO] Nao consegui abrir {current}: {exc}")
            continue
        with it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.casefold() not in SKIP_DIRS:
                            stack.append(entry.path)
                        continue
                except OSError:
                    continue

                name = entry.name
                lower = name.lower()
                if lower.endswith(IGNORE_SUFFIXES):
                    continue
                if os.path.splitext(lower)[1] not in valid_exts:
                    continue

                names.append(name)
                lidos += 1
                if lidos % 5000 == 0:
                    log(f"  ... {lidos} arquivos lidos em {label}...")
    return names


def scan_laz_ids(laz_dir: Path) -> tuple[set[str], int]:
    names = iter_filenames_fast(laz_dir, LAZ_EXTS, "LAZ")
    ids = {extract_laz_radical(name) for name in names}
    ids.discard("")
    return ids, len(names)


def scan_rgbnir_ids(rgbnir_dir: Path) -> tuple[set[str], int]:
    names = iter_filenames_fast(rgbnir_dir, TIF_EXTS, "RGBNIR")
    ids = {extract_rgbnir_radical(name) for name in names}
    ids.discard("")
    return ids, len(names)


def update_gpkg(
    gpkg_path: Path,
    layer: str,
    laz_ids: set[str],
    rgbnir_ids: set[str],
    dry_run: bool = False,
) -> None:
    if not gpkg_path.is_file():
        raise SystemExit(f"[ERRO] GPKG nao encontrado: {gpkg_path}")

    t_db = time.time()
    con = sqlite3.connect(str(gpkg_path), timeout=30.0, isolation_level=None)
    try:
        cur = con.cursor()
        cur.execute("PRAGMA synchronous = NORMAL")
        cur.execute("PRAGMA temp_store = MEMORY")
        cur.execute("PRAGMA cache_size = -64000")

        cur.execute(f'PRAGMA table_info("{layer}")')
        cols_info = cur.fetchall()
        if not cols_info:
            raise SystemExit(f"[ERRO] Camada '{layer}' nao encontrada em {gpkg_path}")

        col_map = {c[1].casefold(): c[1] for c in cols_info}
        nomenc_keys = [c for c in ("nomenc_2k", "nomenc_5k", "nomenc_10k") if c in col_map]
        if not nomenc_keys:
            raise SystemExit("[ERRO] Nenhuma coluna NOMENC_2K/5K/10K encontrada na camada.")

        cols_sql = ", ".join(f'"{col_map[c]}"' for c in nomenc_keys)
        cur.execute(f'SELECT rowid, {cols_sql} FROM "{layer}"')
        rows = cur.fetchall()

        updates_true: list[tuple[int, int, int]] = []
        n_laz = 0
        n_rgbnir = 0
        n_both = 0
        rgbnir_por_escala = {k: 0 for k in nomenc_keys}

        for row in rows:
            rowid = row[0]
            vals = [
                str(v).strip().upper() if v is not None else ""
                for v in row[1:]
            ]
            has_laz = 1 if any(v and v in laz_ids for v in vals) else 0

            has_rgbnir = 0
            for key, val in zip(nomenc_keys, vals):
                if val and val in rgbnir_ids:
                    has_rgbnir = 1
                    rgbnir_por_escala[key] += 1
                    break

            if has_laz or has_rgbnir:
                n_laz += has_laz
                n_rgbnir += has_rgbnir
                if has_laz and has_rgbnir:
                    n_both += 1
                updates_true.append((has_laz, has_rgbnir, rowid))

        escala_txt = " | ".join(f"{k.upper()}={v}" for k, v in rgbnir_por_escala.items())
        log(f"\n--- Resultado do cruzamento ({time.time() - t_db:.2f}s) ---")
        log(f"  Feicoes na articulacao : {len(rows)}")
        log(f"  rondon_laz = true      : {n_laz}")
        log(f"  rondon_rgbnir = true   : {n_rgbnir} ({escala_txt})")
        log(f"  Ambos = true           : {n_both}")

        if dry_run:
            log("\n[DRY-RUN] Nenhuma alteracao foi gravada no GPKG.")
            return

        t_write = time.time()
        had_laz = "rondon_laz" in col_map
        had_rgbnir = "rondon_rgbnir" in col_map

        # Guarda os triggers (R-tree) da camada para suspender durante o UPDATE
        # de atributos (geometrias nao sao alteradas) e restaurar na mesma transacao.
        cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?",
            (layer,),
        )
        saved_triggers = [(name, sql) for name, sql in cur.fetchall() if sql]

        cur.execute("BEGIN IMMEDIATE")
        try:
            for trig_name, _ in saved_triggers:
                safe_name = trig_name.replace('"', '""')
                cur.execute(f'DROP TRIGGER IF EXISTS "{safe_name}"')

            if not had_laz:
                log('  Criando coluna "rondon_laz" (BOOLEAN)...')
                cur.execute(f'ALTER TABLE "{layer}" ADD COLUMN "rondon_laz" BOOLEAN DEFAULT 0')
            if not had_rgbnir:
                log('  Criando coluna "rondon_rgbnir" (BOOLEAN)...')
                cur.execute(f'ALTER TABLE "{layer}" ADD COLUMN "rondon_rgbnir" BOOLEAN DEFAULT 0')

            if had_laz or had_rgbnir:
                log("  Zerando registros marcados anteriormente...")
                cur.execute(
                    f'UPDATE "{layer}" SET "rondon_laz" = 0, "rondon_rgbnir" = 0 '
                    f'WHERE "rondon_laz" IS NOT 0 OR "rondon_rgbnir" IS NOT 0'
                )

            log(f"  Gravando {len(updates_true)} linha(s) com true...")
            cur.executemany(
                f'UPDATE "{layer}" SET "rondon_laz" = ?, "rondon_rgbnir" = ? WHERE rowid = ?',
                updates_true,
            )

            for _, trig_sql in saved_triggers:
                cur.execute(trig_sql)

            cur.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                cur.execute("ROLLBACK")
            raise

        log(f"\n[OK] Articulacao atualizada em {time.time() - t_write:.2f}s: {gpkg_path}")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            raise SystemExit(
                f"\n[ERRO] O arquivo GPKG esta bloqueado (provavelmente aberto no QGIS): {gpkg_path}\n"
                "Feche a camada/projeto no QGIS e rode novamente."
            ) from exc
        raise
    finally:
        con.close()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Atualiza rondon_laz e rondon_rgbnir (true/false) no GPKG da articulacao."
    )
    p.add_argument(
        "--drive",
        default=RONDON_DRIVE,
        help=f"Letra do HD externo RONDON (padrao: {RONDON_DRIVE}). Ex.: F ou G",
    )
    p.add_argument(
        "--gpkg",
        default=DEFAULT_GPKG,
        help=f"Caminho do GPKG de articulacao (padrao: {DEFAULT_GPKG})",
    )
    p.add_argument(
        "--layer",
        default=DEFAULT_LAYER,
        help=f"Camada do GPKG (padrao: {DEFAULT_LAYER})",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Apenas conta os matches e mostra o resumo sem alterar o GPKG.",
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    t0 = time.time()

    drive_root = normalize_drive_root(args.drive)
    laz_dir = drive_root / "laz"
    rgbnir_dir = drive_root / "RGBNIR"
    gpkg_path = Path(args.gpkg)

    log("=" * 65)
    log("Atualizar Articulacao IGC com dados do RONDON")
    log(f"  HD RONDON    : {drive_root}")
    log(f"  Pasta LAZ    : {laz_dir}")
    log(f"  Pasta RGBNIR : {rgbnir_dir}")
    log(f"  GPKG         : {gpkg_path}")
    log(f"  Camada       : {args.layer}")
    log(f"  Modo         : {'dry-run' if args.dry_run else 'atualizar GPKG'}")
    log("=" * 65)

    t_scan = time.time()
    log("\n[1/3] Lendo nomes na pasta LAZ...")
    laz_ids, n_laz_files = scan_laz_ids(laz_dir)
    log(f"  {n_laz_files} arquivo(s) LAZ -> {len(laz_ids)} id(s) unicos ({time.time() - t_scan:.2f}s).")

    t_scan2 = time.time()
    log("\n[2/3] Lendo nomes na pasta RGBNIR...")
    rgbnir_ids, n_tif_files = scan_rgbnir_ids(rgbnir_dir)
    log(f"  {n_tif_files} arquivo(s) TIFF -> {len(rgbnir_ids)} radical(is) unicos ({time.time() - t_scan2:.2f}s).")

    log("\n[3/3] Cruzando com a tabela da articulacao...")
    update_gpkg(gpkg_path, args.layer, laz_ids, rgbnir_ids, dry_run=args.dry_run)
    log(f"Tempo total: {time.time() - t0:.2f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())