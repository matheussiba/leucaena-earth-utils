"""
Stage a limited batch of LAZ and optical GeoTIFF tiles from an external disk.

The external disk holds the full archive (tens of thousands of ``.laz`` and
``.tif`` files). This script copies a slice of that archive into a local
folder so a processing run has something to work on, without copying tiles
that are already there or already finished.

Filters, applied before the quota
----------------------------------
1. Tipos de arquivo: ``--transfer-lidar`` / ``--no-transfer-lidar`` (``.laz``)
   e ``--transfer-tif`` / ``--no-transfer-tif`` (``.tif``, ``.tiff``).
2. ``--bloco COD`` (opcional, ex.: ``--bloco EF`` ou ``--bloco ES_23,2024``)
   filtra pelo campo ``BLOCO`` da articulacao IGC (lendo ``NOMENC_2K``,
   ``NOMENC_5K`` e ``NOMENC_10K`` via SQLite somente leitura).
3. Destino: arquivos ja presentes com tamanho > 0 sao pulados.
4. API ``leucaena.earth``: tiles com ``lidar_proc=1`` (ou ``rgbnir_proc=1``)
   sao pulados, salvo se ``--ignore-api`` estiver ativo.

Examples
--------
::

    python stage_RONDON_data.py --source F:\\laz --dest E:\\laz --transfer-lidar --no-transfer-tif --ignore-api
    python stage_RONDON_data.py --source F:\\laz --dest E:\\laz --bloco EF --ignore-api --dry-run
    python stage_RONDON_data.py --source F:\\laz --list-blocos --ignore-api
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_NAME = "stage_RONDON_data.py"
DEFAULT_API_URL = "https://leucaena.earth"
DEFAULT_ARTIC_LAYER = "articulacao-igc-merged-spatialindex-sirgas2000"
LIDAR_EXTENSIONS = {".laz"}
TIF_EXTENSIONS = {".tif", ".tiff"}
EXTENSIONS = LIDAR_EXTENSIONS | TIF_EXTENSIONS
GB = 1024**3
COPY_BUFFER = 16 * 1024 * 1024
PROGRESS_EVERY = 256 * 1024 * 1024
PARTIAL_SUFFIX = ".partial"
TEMP_CLEANUP_SUFFIXES = (".partial", ".tmp", ".temp")
MAX_CONSECUTIVE_ERRORS = 5
LOCK_NAME = ".stage_external_laz_tif.lock"
MANIFEST_NAME = "stage_external_laz_tif_manifest.csv"
SKIP_DIRS = {
    "$recycle.bin",
    "system volume information",
    ".git",
    "__pycache__",
}
MANIFEST_COLUMNS = (
    "copied_utc",
    "hostname",
    "user",
    "rel_path",
    "file_name",
    "tile_id",
    "bloco",
    "bytes",
    "dest_path",
)

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_AWAYMODE_REQUIRED = 0x00000040


def log(message: str) -> None:
    print(message, flush=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def human_bytes(n: int) -> str:
    value = float(max(0, n))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{n} B"


def format_seconds(seconds: float) -> str:
    total = int(max(0.0, seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes:02d}m {secs:02d}s"


def free_space(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def drive_label(path: Path) -> str:
    drive, _ = os.path.splitdrive(os.path.abspath(os.fspath(path)))
    return drive or os.fspath(path)


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def positive_gb(text: str) -> float:
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a number of gigabytes") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def parse_blocos(text: str) -> set[str]:
    if not text or not text.strip():
        return set()
    return {part.strip().upper() for part in text.split(",") if part.strip()}


def active_extensions(transfer_lidar: bool, transfer_tif: bool) -> set[str]:
    exts: set[str] = set()
    if transfer_lidar:
        exts |= LIDAR_EXTENSIONS
    if transfer_tif:
        exts |= TIF_EXTENSIONS
    return exts


def default_articulacao_path() -> str:
    nome = "articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
    cur = Path(__file__).resolve().parent
    for _ in range(8):
        candidate = cur / "data" / "articulacao_igc_sp" / nome
        if candidate.exists():
            return os.fspath(candidate)
        if cur.parent == cur:
            break
        cur = cur.parent
    local = Path(r"D:\_articulacao_igc_sp") / nome
    if local.exists():
        return os.fspath(local)
    return os.fspath(Path(__file__).resolve().parent / ".." / ".." / "data" / "articulacao_igc_sp" / nome)


def load_bloco_index(artic_path: str, layer: str) -> dict[str, str]:
    """Lê NOMENC_2K / NOMENC_5K / NOMENC_10K -> BLOCO do GPKG via SQLite (RO)."""
    path_abs = os.path.abspath(artic_path)
    if not os.path.isfile(path_abs):
        raise FileNotFoundError(f"Articulacao nao encontrada: {path_abs}")

    gpkg_uri = "file:" + urllib.parse.quote(path_abs.replace("\\", "/")) + "?mode=ro"
    con = sqlite3.connect(gpkg_uri, uri=True)
    try:
        cur = con.cursor()
        cur.execute(f'PRAGMA table_info("{layer}")')
        cols_info = cur.fetchall()
        if not cols_info:
            raise RuntimeError(f"Camada '{layer}' nao encontrada em {path_abs}")

        col_map = {c[1].casefold(): c[1] for c in cols_info}
        col_bloco = col_map.get("bloco")
        if not col_bloco:
            raise RuntimeError(f"Coluna BLOCO nao encontrada na camada '{layer}'.")

        nomenc_cols = [
            col_map[c] for c in ("nomenc_2k", "nomenc_5k", "nomenc_10k") if c in col_map
        ]
        if not nomenc_cols:
            raise RuntimeError("Nenhuma coluna NOMENC_2K/5K/10K encontrada na articulacao.")

        select_sql = ", ".join(f'"{c}"' for c in [*nomenc_cols, col_bloco])
        cur.execute(f'SELECT {select_sql} FROM "{layer}"')
        rows = cur.fetchall()
    finally:
        con.close()

    bloco_by_id: dict[str, str] = {}
    n_nomenc = len(nomenc_cols)
    for col_idx in range(n_nomenc):
        for row in rows:
            raw_id = row[col_idx]
            if raw_id is None:
                continue
            tid = str(raw_id).strip().upper()
            if not tid or tid in bloco_by_id:
                continue
            raw_bloco = row[n_nomenc]
            bloco_by_id[tid] = "" if raw_bloco is None else str(raw_bloco).strip().upper()
    return bloco_by_id


def resolve_bloco(tile_ids: frozenset[str], bloco_by_id: dict[str, str]) -> str:
    if not bloco_by_id or not tile_ids:
        return ""
    for tid in sorted(tile_ids, key=len):
        if tid in bloco_by_id:
            return bloco_by_id[tid]
    return ""


def optical_tile_key(filename: str) -> str:
    """Strip IGC RGB/IR wrappers so an optical name matches the LAZ tile id."""
    stem = Path(filename).stem
    stem = re.sub(r"(?i)^ORTM_(?:RGB|IR|RGBNIR)_", "", stem)
    stem = re.sub(r"(?i)^ORTO[_-](?:RGB|IR|RGBNIR)_", "", stem)
    previous = None
    while previous != stem:
        previous = stem
        stem = re.sub(r"(?i)_ORTO[_-](?:RGB|IR|RGBNIR)$", "", stem)
        stem = re.sub(r"(?i)_V\d+$", "", stem)
        stem = re.sub(r"(?i)_R\d+$", "", stem)
    return stem.strip()


def tile_ids_for(filename: str) -> frozenset[str]:
    stem = Path(filename).stem.strip()
    ids = {stem.upper()} if stem else set()
    ext = Path(filename).suffix.casefold()
    if ext in TIF_EXTENSIONS:
        cleaned = optical_tile_key(filename).strip()
        if cleaned:
            ids.add(cleaned.upper())
    return frozenset(ids)


def extended_path(path: str) -> str:
    """Win32 long-path form. No effect on other platforms."""
    absolute = os.path.abspath(path)
    if os.name != "nt" or absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


def strip_extended(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def same_or_inside(child: str, parent: str) -> bool:
    child_n = os.path.normcase(os.path.normpath(strip_extended(child)))
    parent_n = os.path.normcase(os.path.normpath(strip_extended(parent)))
    return child_n == parent_n or child_n.startswith(parent_n + os.sep)


@dataclass(frozen=True)
class SourceFile:
    rel: str
    name: str
    size: int
    tile_ids: frozenset[str]
    name_key: str
    src_extended: str
    bloco: str = ""

    @property
    def primary_tile_id(self) -> str:
        if not self.tile_ids:
            return ""
        return sorted(self.tile_ids, key=len)[0]


@dataclass
class Partition:
    eligible: list[SourceFile]
    seen: int = 0
    unreadable: int = 0
    empty: int = 0
    out_of_bloco: int = 0
    already_in_dest: int = 0
    lidar_done: int = 0
    source_duplicate: int = 0


def partition_files(
    files: list[SourceFile],
    dest_blocking: set[str],
    processed_ids: set[str],
    processed_names: set[str],
    blocos_filter: set[str] | None = None,
) -> Partition:
    """Split an already-sorted inventory into 'copy' vs skip reasons."""
    out = Partition(eligible=[])
    seen_names: set[str] = set()
    out.seen = len(files)
    for item in files:
        if item.size <= 0:
            out.empty += 1
            continue
        if blocos_filter and item.bloco.upper() not in blocos_filter:
            out.out_of_bloco += 1
            continue
        if item.name_key in dest_blocking:
            out.already_in_dest += 1
            continue
        if item.tile_ids & processed_ids or item.name_key in processed_names:
            out.lidar_done += 1
            continue
        if item.name_key in seen_names:
            out.source_duplicate += 1
            continue
        seen_names.add(item.name_key)
        out.eligible.append(item)
    return out


def select_for_quota(
    files: list[SourceFile],
    max_files: int | None,
    max_bytes: int | None,
) -> tuple[list[SourceFile], int]:
    """Pick files until a file cap, a byte cap, or both, run out."""
    if max_files is None and max_bytes is None:
        return list(files), 0
    chosen: list[SourceFile] = []
    total = 0
    did_not_fit = 0
    for item in files:
        if max_files is not None and len(chosen) >= max_files:
            break
        if max_bytes is not None and total + item.size > max_bytes:
            did_not_fit += 1
            continue
        chosen.append(item)
        total += item.size
    return chosen, did_not_fit


def processed_from_csv(payload: bytes) -> tuple[set[str], set[str], int]:
    """Return ``(tile_ids, laz basenames, n_status_1)`` from a registry export."""
    text = payload.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    fields = reader.fieldnames or []
    if "tile_id" not in fields:
        raise RuntimeError("registry CSV has no tile_id column")
    ids: set[str] = set()
    names: set[str] = set()
    for row in reader:
        code = (row.get("status_code") or "").strip()
        status = (row.get("status") or "").strip().lower()
        try:
            done = int(float(code)) == 1
        except ValueError:
            done = status == "processed"
        if not done:
            continue
        tile = (row.get("tile_id") or "").strip().upper()
        if tile:
            ids.add(tile)
        laz = (row.get("laz_nome") or "").strip()
        if laz:
            names.add(Path(laz).name.casefold())
    return ids, names, len(ids)


def summary_counts(payload: bytes) -> dict[str, int]:
    data = json.loads(payload.decode("utf-8"))
    by = data.get("by_status") or {}
    counts: dict[str, int] = {}
    for key, value in by.items():
        counts[str(key)] = int(value)
    counts["total"] = int(data.get("total") or 0)
    return counts


class AlsClient:
    """Minimal leucaena.earth ALS client."""

    def __init__(self, base_url: str, token: str, timeout: float = 180.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def get(self, path: str, query: dict[str, str]) -> bytes:
        url = self.base_url + path
        if query:
            url = url + "?" + urllib.parse.urlencode(query)
        last_error = "request failed"
        for attempt in range(1, 5):
            request = urllib.request.Request(
                url,
                headers={
                    "X-ALS-Token": self.token,
                    "Accept": "application/json, text/csv, */*",
                    "User-Agent": "leucaena-earth-utils/stage_RONDON_data",
                },
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400].strip()
                last_error = f"HTTP {exc.code} {detail}".strip()
                retry = exc.code in (408, 429) or exc.code >= 500
                if not retry:
                    break
            except urllib.error.URLError as exc:
                last_error = f"network error: {exc.reason}"
            if attempt < 4:
                time.sleep(min(2**attempt, 20))
                log(f"API retry {attempt}/3 after: {last_error}")
        raise RuntimeError(last_error)


def load_processed(client: AlsClient, track: str) -> tuple[set[str], set[str]]:
    column = "lidar_proc" if track == "lidar" else "rgbnir_proc"
    log(f"Reading {client.base_url}  track={track}  ({column}=1 means finished).")
    summary_raw = client.get("/api/v1/als/summary", {"track": track})
    counts = summary_counts(summary_raw)
    log(
        "Registry summary: "
        f"total={counts.get('total', 0)}  "
        f"pending={counts.get('0', 0)}  "
        f"ok={counts.get('1', 0)}  "
        f"fail={counts.get('2', 0)}  "
        f"claim={counts.get('3', 0)}  "
        f"skipped={counts.get('4', 0)}"
    )
    csv_raw = client.get("/api/v1/als/export/registry.csv", {"track": track})
    ids, names, n_done = processed_from_csv(csv_raw)
    reported = counts.get("1")
    log(
        f"Registry export: {n_done} tile(s) with {column}=1 "
        f"({len(names)} laz file name(s))."
    )
    if reported is not None and reported != n_done:
        log(
            f"WARNING: summary ok={reported} but the CSV lists {n_done} finished tiles. "
            "The CSV is the skip list."
        )
        if reported > 0 and n_done == 0:
            raise RuntimeError(
                "summary reports finished tiles but the CSV export parsed none; "
                "refusing to copy without a trustworthy skip list"
            )
    return ids, names


def _pid_is_running(pid: int) -> bool:
    if pid <= 0 or os.name != "nt":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return ctypes.get_last_error() == 5


class RunLock:
    """One copier at a time. A lock left by a dead process is removed."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / LOCK_NAME
        self._held = False
        self.blocked = False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            pid = _read_lock_pid(self.path)
            if pid and _pid_is_running(pid):
                self.blocked = True
                log(f"Another copy is already running (PID {pid}). Lock: {self.path}")
                return False
            log(f"Removing a stale lock (PID {pid or '?'} is not running).")
            try:
                self.path.unlink()
            except OSError as exc:
                log(f"Could not remove the stale lock {self.path}: {exc}")
                return False
        try:
            self.path.write_text(
                "\n".join(
                    [
                        f"pid={os.getpid()}",
                        f"hostname={socket.gethostname()}",
                        f"started_utc={utc_now()}",
                        f"script={SCRIPT_NAME}",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            log(f"Could not create the lock {self.path}: {exc}")
            return False
        self._held = True
        return True

    def release(self) -> None:
        if not self._held:
            return
        try:
            self.path.unlink()
        except OSError as exc:
            log(f"WARNING: could not remove the lock {self.path}: {exc}")
        self._held = False


def _read_lock_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("pid="):
            try:
                return int(line.split("=", 1)[1].strip())
            except ValueError:
                return None
    return None


class KeepAwake:
    """Ask Windows not to sleep during a long copy off an external disk."""

    def __enter__(self) -> "KeepAwake":
        self._on = False
        if os.name != "nt":
            return self
        try:
            flags = _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_AWAYMODE_REQUIRED
            self._on = ctypes.windll.kernel32.SetThreadExecutionState(flags) != 0
        except Exception:  # noqa: BLE001
            self._on = False
        return self

    def __exit__(self, *_) -> None:
        if not self._on:
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
        except Exception:  # noqa: BLE001
            pass


def cleanup_temp_files(dest: Path, dry_run: bool) -> int:
    """Remove leftover .partial / .tmp / .temp files in destination tree."""
    if not dest.exists():
        return 0
    removed = 0
    root = extended_path(os.fspath(dest))
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name.casefold() not in SKIP_DIRS]
        for name in filenames:
            if not name.lower().endswith(TEMP_CLEANUP_SUFFIXES):
                continue
            full = os.path.join(dirpath, name)
            plain = strip_extended(full)
            if dry_run:
                log(f"[DRY-RUN] Apagaria temporario antigo: {plain}")
                removed += 1
            else:
                try:
                    os.remove(full)
                    log(f"[LIMPEZA] Temporario antigo apagado: {plain}")
                    removed += 1
                except OSError as exc:
                    log(f"[AVISO] Nao foi possivel apagar temporario {plain}: {exc}")
    return removed


def scan_destination(dest: Path, allowed_exts: set[str]) -> tuple[set[str], list[str]]:
    """Return blocking basenames and a short list of empty files to replace."""
    present: dict[str, int] = {}
    empty: list[str] = []
    if not dest.exists():
        return set(), empty
    root = extended_path(os.fspath(dest))
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name.casefold() not in SKIP_DIRS]
        for name in filenames:
            if name.casefold() in {LOCK_NAME.casefold(), MANIFEST_NAME.casefold()}:
                continue
            if name.lower().endswith(TEMP_CLEANUP_SUFFIXES):
                continue
            ext = os.path.splitext(name)[1].casefold()
            if ext not in allowed_exts:
                continue
            full = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            key = name.casefold()
            if size <= 0:
                empty.append(strip_extended(full))
                continue
            present[key] = present.get(key, 0) + size
    return set(present), empty


def remove_empty_named(empty_paths: list[str], name_key: str) -> int:
    removed = 0
    for path in empty_paths:
        if Path(path).name.casefold() != name_key:
            continue
        try:
            os.remove(extended_path(path))
            removed += 1
        except OSError as exc:
            log(f"WARNING: could not remove empty file {path}: {exc}")
    return removed


def _is_reparse_point(entry: os.DirEntry) -> bool:
    try:
        attrs = entry.stat(follow_symlinks=False).st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attrs & 0x400)


def iter_source_files(source: Path, dest: Path, allowed_exts: set[str]):
    root = extended_path(os.fspath(source))
    stack = [root]
    seen_dirs: set[str] = set()
    while stack:
        current = stack.pop()
        current_plain = strip_extended(current)
        marker = os.path.normcase(current_plain)
        if marker in seen_dirs:
            continue
        seen_dirs.add(marker)
        try:
            iterator = os.scandir(current)
        except OSError as exc:
            log(f"WARNING: cannot read {current_plain}: {exc}")
            continue
        with iterator:
            for entry in iterator:
                try:
                    if entry.is_symlink():
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if entry.name.casefold() in SKIP_DIRS:
                        continue
                    if _is_reparse_point(entry):
                        continue
                    if same_or_inside(entry.path, os.fspath(dest)):
                        continue
                    stack.append(entry.path)
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                ext = os.path.splitext(entry.name)[1].casefold()
                if ext not in allowed_exts:
                    continue
                yield entry


def inventory_source(
    source: Path,
    dest: Path,
    allowed_exts: set[str],
    bloco_by_id: dict[str, str] | None = None,
) -> tuple[list[SourceFile], int]:
    files: list[SourceFile] = []
    unreadable = 0
    root_abs = os.path.abspath(os.fspath(source))
    indexed = 0
    for entry in iter_source_files(source, dest, allowed_exts):
        indexed += 1
        plain = strip_extended(entry.path)
        try:
            size = entry.stat(follow_symlinks=False).st_size
        except OSError as exc:
            unreadable += 1
            log(f"WARNING: cannot stat {plain}: {exc}")
            continue
        rel = os.path.relpath(plain, root_abs)
        tids = tile_ids_for(entry.name)
        bloco = resolve_bloco(tids, bloco_by_id) if bloco_by_id else ""
        files.append(
            SourceFile(
                rel=rel,
                name=entry.name,
                size=size,
                tile_ids=tids,
                name_key=entry.name.casefold(),
                src_extended=entry.path,
                bloco=bloco,
            )
        )
        if indexed % 5000 == 0:
            log(f"Indexed {indexed} tile file(s) on the source disk...")
    files.sort(key=lambda item: item.rel.casefold())
    return files, unreadable


def copy_verified(src_extended: str, dest_file: Path) -> None:
    os.makedirs(extended_path(os.fspath(dest_file.parent)), exist_ok=True)
    partial = Path(str(dest_file) + PARTIAL_SUFFIX)
    partial_ext = extended_path(os.fspath(partial))
    dest_ext = extended_path(os.fspath(dest_file))
    if os.path.exists(partial_ext):
        os.remove(partial_ext)
    expected = os.path.getsize(src_extended)
    try:
        shutil.copy2(src_extended, partial_ext)
        if os.path.getsize(partial_ext) != expected:
            raise OSError(f"size mismatch after copy ({os.path.getsize(partial_ext)} vs {expected})")
        os.replace(partial_ext, dest_ext)
    except BaseException:
        if os.path.exists(partial_ext):
            try:
                os.remove(partial_ext)
            except OSError:
                pass
        raise

def append_manifest(dest: Path, rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    path = dest / MANIFEST_NAME
    new_file = not path.exists() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MANIFEST_COLUMNS, lineterminator="\n")
        if new_file:
            writer.writeheader()
        writer.writerows(rows)


def quota_text(max_files: int | None, max_gb: float | None) -> str:
    parts = []
    if max_files is not None:
        parts.append(f"{max_files} file(s)")
    if max_gb is not None:
        parts.append(f"{max_gb:g} GB")
    if not parts:
        return "no cap (every file that is still pending)"
    if len(parts) == 2:
        return parts[0] + " or " + parts[1] + ", whichever comes first"
    return parts[0]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Copy a quota of .laz and/or .tif tiles from an external disk into a "
            "local folder, with optional BLOCO filtering, rich progress/ETA, "
            "and leucaena.earth API skip list."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--source", help="Folder on the external disk to read.")
    parser.add_argument("--dest", help="Local folder to receive the new files.")
    parser.add_argument(
        "--transfer-lidar",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Inclui arquivos LiDAR (.laz). Use --no-transfer-lidar para ignorar.",
    )
    parser.add_argument(
        "--transfer-tif",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Inclui arquivos opticos (.tif/.tiff). Use --no-transfer-tif para ignorar.",
    )
    parser.add_argument(
        "--bloco",
        default="",
        help="Filtro pelo campo BLOCO da articulacao (ex.: EF ou ES_23,2024). Vazio = todos.",
    )
    parser.add_argument(
        "--list-blocos",
        action="store_true",
        help="Lista a contagem de arquivos por BLOCO na origem e sai (sem copiar).",
    )
    parser.add_argument(
        "--articulacao",
        default="",
        help="Caminho do GPKG de articulacao IGC (usado com --bloco ou --list-blocos).",
    )
    parser.add_argument(
        "--articulacao-layer",
        default=DEFAULT_ARTIC_LAYER,
        help="Nome da camada no GPKG de articulacao.",
    )
    parser.add_argument(
        "--max-files",
        type=positive_int,
        default=None,
        help="How many new files to copy. Omit to leave this cap unset.",
    )
    parser.add_argument(
        "--max-gb",
        type=positive_gb,
        default=None,
        help="How many GB to copy (1024^3 bytes). Omit to leave this cap unset.",
    )
    parser.add_argument(
        "--als-api-url",
        default=os.environ.get("ALS_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL,
        help="Registry base URL. Env: ALS_API_URL.",
    )
    parser.add_argument(
        "--als-api-token",
        default="",
        help="Machine token. Prefer the ALS_MACHINE_TOKEN environment variable.",
    )
    parser.add_argument(
        "--track",
        choices=("lidar", "rgbnir"),
        default="lidar",
        help="Which registry column status_code=1 refers to. lidar means lidar_proc.",
    )
    parser.add_argument(
        "--ignore-api",
        action="store_true",
        help="Do not call leucaena.earth. Finished tiles are not filtered out.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan. Do not create the destination and do not copy.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the built-in checks and exit.",
    )
    return parser


def run_self_test() -> int:
    assert active_extensions(True, False) == {".laz"}
    assert active_extensions(False, True) == {".tif", ".tiff"}
    assert active_extensions(True, True) == {".laz", ".tif", ".tiff"}
    assert active_extensions(False, False) == set()

    assert optical_tile_key("ORTM_RGB_SF-22-V-B-III-3-SE-A-I_V1.tif") == "SF-22-V-B-III-3-SE-A-I"
    assert optical_tile_key("SF-22-V-B-III-3-SE-A-I_ORTO_IR.tif") == "SF-22-V-B-III-3-SE-A-I"
    laz_ids = tile_ids_for("SF-22-V-B-III-3-SE-A-I.laz")
    assert laz_ids == frozenset({"SF-22-V-B-III-3-SE-A-I"})
    tif_ids = tile_ids_for("ORTM_RGB_SF-22-V-B-III-3-SE-A-I_V1.tif")
    assert "SF-22-V-B-III-3-SE-A-I" in tif_ids

    def fake(name: str, size: int, bloco: str = "EF") -> SourceFile:
        return SourceFile(name, name, size, tile_ids_for(name), name.casefold(), name, bloco)

    files = [
        fake("a.laz", 10, "EF"),
        fake("b.tif", 50, "EF"),
        fake("c.laz", 5, "EF"),
        fake("d.laz", 12, "2024"),
        fake("a.laz", 10, "EF"),
        fake("done.laz", 7, "EF"),
        fake("empty.laz", 0, "EF"),
        fake("ORTM_RGB_done_V1.tif", 3, "EF"),
    ]
    part = partition_files(
        files,
        dest_blocking={"b.tif"},
        processed_ids={"DONE"},
        processed_names=set(),
        blocos_filter={"EF"},
    )
    assert [item.name for item in part.eligible] == ["a.laz", "c.laz"]
    assert part.out_of_bloco == 1
    assert part.already_in_dest == 1
    assert part.lidar_done == 2
    assert part.source_duplicate == 1
    assert part.empty == 1

    chosen, skipped = select_for_quota(part.eligible, None, None)
    assert len(chosen) == 2 and skipped == 0
    chosen, skipped = select_for_quota(part.eligible, 1, None)
    assert [item.name for item in chosen] == ["a.laz"] and skipped == 0
    pool = [fake("big.laz", 100), fake("small.laz", 40), fake("tiny.laz", 30)]
    chosen, skipped = select_for_quota(pool, None, 80)
    assert [item.name for item in chosen] == ["small.laz", "tiny.laz"] and skipped == 1
    chosen, skipped = select_for_quota(pool, 1, 80)
    assert [item.name for item in chosen] == ["small.laz"]

    payload = (
        "tile_id,laz_nome,status,status_code\n"
        "ABC,ABC.laz,processed,1\n"
        "DEF,DEF.laz,erro,2\n"
    ).encode("utf-8")
    ids, names, n_done = processed_from_csv(payload)
    assert ids == {"ABC"} and names == {"abc.laz"} and n_done == 1
    counts = summary_counts(b'{"total": 3, "by_status": {"0": 1, "1": 2}}')
    assert counts["1"] == 2 and counts["total"] == 3
    log("self-test ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.source or (not args.dest and not args.list_blocos):
        log("Pass --source and --dest (or --source with --list-blocos, or --self-test).")
        return 2

    allowed_exts = active_extensions(args.transfer_lidar, args.transfer_tif)
    if not allowed_exts:
        log("[ERRO] --no-transfer-lidar e --no-transfer-tif estao ambos desligados. Ligue pelo menos um.")
        return 2

    source = Path(args.source)
    if not source.is_dir():
        log(f"Source folder does not exist: {source}")
        return 2

    dest = Path(args.dest) if args.dest else source / "__nonexistent_dest__"
    source_abs = os.path.abspath(os.fspath(source))
    dest_abs = os.path.abspath(os.fspath(dest))
    if not args.list_blocos and (
        os.path.normcase(source_abs) == os.path.normcase(dest_abs)
        or same_or_inside(source_abs, dest_abs)
    ):
        log("The source folder is the destination, or is inside it. Pick two different folders.")
        return 2

    blocos_filter = parse_blocos(args.bloco)
    need_artic = bool(blocos_filter or args.list_blocos)
    artic_path = args.articulacao.strip() or default_articulacao_path()
    bloco_by_id: dict[str, str] = {}

    if need_artic:
        log(f"Lendo articulacao (SQLite RO): {artic_path}")
        try:
            bloco_by_id = load_bloco_index(artic_path, args.articulacao_layer)
        except Exception as exc:
            log(f"[ERRO] Falha ao ler articulacao: {exc}")
            return 2
        log(f"Articulacao indexada: {len(bloco_by_id)} tile_id(s).")

    if args.list_blocos:
        log(f"Indexando {source_abs} ({', '.join(sorted(allowed_exts))}) para listar BLOCOs...")
        files, unreadable = inventory_source(source, dest, allowed_exts, bloco_by_id=bloco_by_id)
        counts = Counter(item.bloco or "(sem ficha)" for item in files)
        log(f"\nTotal de arquivos na origem: {len(files)} (ilegíveis: {unreadable})")
        log("\nBLOCO na origem:")
        for bloco_nome, qtd in counts.most_common():
            log(f"  {bloco_nome:<20} {qtd}")
        return 0

    token = (args.als_api_token or os.environ.get("ALS_MACHINE_TOKEN", "")).strip()
    if not args.ignore_api and not token:
        log(
            "ALS_MACHINE_TOKEN is empty. Set ALS_MACHINE_TOKEN, pass --als-api-token, "
            "or pass --ignore-api."
        )
        return 2

    max_bytes = None if args.max_gb is None else int(args.max_gb * GB)
    log("=" * 65)
    log("Stage RONDON - LAZ + optical GeoTIFF")
    log(f"Source : {source_abs}")
    log(f"Dest   : {dest_abs}")
    log(
        f"Types  : lidar={args.transfer_lidar} | tif={args.transfer_tif} "
        f"({', '.join(sorted(allowed_exts))})"
    )
    log(f"BLOCO  : {', '.join(sorted(blocos_filter)) if blocos_filter else '(todos)'}")
    log(f"Quota  : {quota_text(args.max_files, args.max_gb)}")
    log(f"API    : {'off (--ignore-api)' if args.ignore_api else args.als_api_url}")
    log(f"Track  : {args.track}")
    log(f"Mode   : {'dry-run' if args.dry_run else 'copy'}")
    log("=" * 65)

    if args.dry_run and not dest.exists():
        log("Destination does not exist yet. A real run would create it.")

    processed_ids: set[str] = set()
    processed_names: set[str] = set()
    if not args.ignore_api:
        client = AlsClient(args.als_api_url.strip(), token)
        try:
            processed_ids, processed_names = load_processed(client, args.track)
        except (RuntimeError, json.JSONDecodeError, OSError, UnicodeError) as exc:
            log(f"Registry request failed: {exc}")
            log("Nothing was copied. Fix the token, the URL, or the network, then run again.")
            return 2

    lock: RunLock | None = None
    try:
        if not args.dry_run:
            dest.mkdir(parents=True, exist_ok=True)
            lock = RunLock(dest)
            if not lock.acquire():
                return 3 if lock.blocked else 2

        n_cleaned = cleanup_temp_files(dest, args.dry_run)
        if n_cleaned:
            log(f"Temporarios limpos: {n_cleaned}.")

        log("Scanning the destination for names already copied...")
        dest_blocking, empty_paths = (
            scan_destination(dest, allowed_exts) if dest.exists() else (set(), [])
        )
        log(
            f"Destination already has {len(dest_blocking)} non-empty tile file name(s). "
            f"Empty leftovers: {len(empty_paths)}."
        )

        log(f"Indexing {', '.join(sorted(allowed_exts))} on the source...")
        started = time.monotonic()
        files, unreadable = inventory_source(source, dest, allowed_exts, bloco_by_id=bloco_by_id)
        part = partition_files(
            files,
            dest_blocking,
            processed_ids,
            processed_names,
            blocos_filter=blocos_filter or None,
        )
        part.unreadable = unreadable
        chosen, did_not_fit = select_for_quota(part.eligible, args.max_files, max_bytes)
        chosen_bytes = sum(item.size for item in chosen)

        total_escopo = part.already_in_dest + len(chosen)
        disco_rotulo = drive_label(dest)
        livre_inicio = free_space(dest)

        log(
            f"Source tile files: {part.seen}  |  "
            f"out of bloco: {part.out_of_bloco}  |  "
            f"already in dest: {part.already_in_dest}  |  "
            f"{args.track} finished: {part.lidar_done}  |  "
            f"duplicate name: {part.source_duplicate}  |  "
            f"empty: {part.empty}  |  "
            f"unreadable: {part.unreadable}"
        )
        log(
            f"Eligible: {len(part.eligible)}  |  "
            f"this run: {len(chosen)} file(s), {human_bytes(chosen_bytes)}"
        )
        log(
            f"Espaco em {disco_rotulo}: {human_bytes(livre_inicio)} livre  |  "
            f"Necessario: {human_bytes(chosen_bytes)}"
            f"{'  [AVISO: livre < necessario]' if chosen_bytes > livre_inicio > 0 else ''}"
        )
        if did_not_fit:
            log(f"{did_not_fit} eligible file(s) did not fit in the remaining GB budget.")
        if not chosen:
            log("Nothing to copy.")
            return 0

        if args.dry_run:
            for index, item in enumerate(chosen, start=1):
                bloco_tag = f" [BLOCO {item.bloco}]" if item.bloco else ""
                log(
                    f"[dry-run {index}/{len(chosen)}] {human_bytes(item.size):>10}  "
                    f"{item.rel}{bloco_tag}"
                )
            log("Dry-run finished. No file was written.")
            return 0

        hostname = socket.gethostname()
        user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
        copied = 0
        copied_bytes = 0
        bytes_remaining = chosen_bytes
        failed = 0
        consecutive_errors = 0
        manifest_rows: list[dict[str, str]] = []
        copy_started = time.monotonic()

        try:
            with KeepAwake():
                for index, item in enumerate(chosen, start=1):
                    target = dest / item.rel
                    removed = remove_empty_named(empty_paths, item.name_key)
                    if removed:
                        log(f"Removed {removed} empty leftover(s) named {item.name}.")

                    pct_sessao = (index / len(chosen)) * 100.0
                    atual_geral = part.already_in_dest + index
                    pct_geral = (atual_geral / total_escopo * 100.0) if total_escopo else 100.0

                    if copied > 0:
                        elapsed_now = time.monotonic() - copy_started
                        rate_now = copied_bytes / elapsed_now if elapsed_now > 0 else 0.0
                        eta_sec = (bytes_remaining / rate_now) if rate_now > 0 else 0.0
                        eta_str = (
                            f" | {human_bytes(int(rate_now))}/s"
                            f" | Restam: {format_seconds(eta_sec)}"
                        )
                    else:
                        eta_str = " | Restam: calculando..."

                    bloco_tag = f" [BLOCO {item.bloco}]" if item.bloco else ""
                    log(
                        f"[{index}/{len(chosen)} ({pct_sessao:4.1f}%) | "
                        f"Total: {atual_geral}/{total_escopo} ({pct_geral:4.1f}%)]"
                        f"{bloco_tag} COPIANDO: {item.rel} ({human_bytes(item.size)}){eta_str}"
                    )

                    try:
                        copy_verified(item.src_extended, target)
                    except OSError as exc:
                        failed += 1
                        consecutive_errors += 1
                        log(
                            f"  FAILED ({consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}) "
                            f"{item.rel}: {exc}"
                        )
                        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                            append_manifest(dest, manifest_rows)
                            log(
                                f"\n[ABORTADO] {MAX_CONSECUTIVE_ERRORS} erros seguidos. "
                                "Verifique se o HD desconectou ou ficou sem espaco."
                            )
                            return 1
                        continue

                    consecutive_errors = 0
                    copied += 1
                    copied_bytes += item.size
                    bytes_remaining = max(0, bytes_remaining - item.size)
                    log(
                        f"  OK | Espaco {disco_rotulo}: {human_bytes(free_space(dest))} livre | "
                        f"Restante ({len(chosen) - index} arq): {human_bytes(bytes_remaining)}"
                    )

                    manifest_rows.append(
                        {
                            "copied_utc": utc_now(),
                            "hostname": hostname,
                            "user": user,
                            "rel_path": item.rel,
                            "file_name": item.name,
                            "tile_id": item.primary_tile_id,
                            "bloco": item.bloco,
                            "bytes": str(item.size),
                            "dest_path": os.fspath(target),
                        }
                    )
                    if len(manifest_rows) >= 25:
                        append_manifest(dest, manifest_rows)
                        manifest_rows.clear()
            append_manifest(dest, manifest_rows)
        except KeyboardInterrupt:
            append_manifest(dest, manifest_rows)
            log("\n[INTERROMPIDO PELO USUARIO] Temporario em andamento removido; arquivos ja renomeados ficam salvos.")
            log(f"  Copiados nesta sessao: {copied}/{len(chosen)} ({human_bytes(copied_bytes)})")
            return 130

        elapsed = time.monotonic() - copy_started
        rate = copied_bytes / elapsed if elapsed > 0 else 0.0
        log("-" * 65)
        log(
            f"Copied {copied} file(s), {human_bytes(copied_bytes)} "
            f"in {format_seconds(elapsed)} ({human_bytes(int(rate))}/s)."
        )
        log(
            f"Failed: {failed}. "
            f"Index: {format_seconds(copy_started - started)}. "
            f"Copy: {format_seconds(elapsed)}."
        )
        log(f"Espaco livre em {disco_rotulo}: {human_bytes(free_space(dest))}")
        log(f"Manifest: {dest / MANIFEST_NAME}")
        if failed:
            log("Re-run the same command. Names already copied are skipped.")
            return 1
        return 0
    except KeyboardInterrupt:
        log("\nStopped by the user before the copy finished.")
        return 130
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())