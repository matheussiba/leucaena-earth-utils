#!/usr/bin/env python3
"""OR-sync processed LiDAR flags between articulacao GPKG and leucaena.earth.

Rule: (GPKG lidar_proc == 1) OR (API status_code == 1) => both become 1.
Does not demote other codes (2/3/4). API success reports require pasta_saida.

Usage:
  set ALS_MACHINE_TOKEN=...
  python python/scripts/sync_lidar_proc_or.py --dry-run
  python python/scripts/sync_lidar_proc_or.py
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_GPKG = (
    REPO
    / "data"
    / "articulacao_igc_sp"
    / "articulacao-igc-merged-spatialindex-sirgas2000.gpkg"
)
LAYER = "articulacao-igc-merged-spatialindex-sirgas2000"
DEFAULT_API = os.environ.get("ALS_API_URL", "https://leucaena.earth").rstrip("/")


def log(msg: str) -> None:
    print(msg, flush=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_get(url: str, token: str, timeout: float = 180.0) -> bytes:
    last = "request failed"
    for attempt in range(1, 5):
        req = urllib.request.Request(
            url,
            headers={
                "X-ALS-Token": token,
                "Accept": "text/csv, application/json, */*",
                "User-Agent": "leucaena-earth-utils/sync_lidar_proc_or",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400].strip()
            last = f"HTTP {exc.code} {detail}".strip()
            if exc.code not in (408, 429) and exc.code < 500:
                break
        except urllib.error.URLError as exc:
            last = f"network error: {exc.reason}"
        if attempt < 4:
            time.sleep(min(2**attempt, 20))
            log(f"retry {attempt}/3 after: {last}")
    raise RuntimeError(last)


def http_post_json(url: str, token: str, body: dict, timeout: float = 180.0) -> tuple[int, str]:
    payload = json.dumps(body).encode("utf-8")
    last = "request failed"
    last_code = 0
    for attempt in range(1, 5):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "X-ALS-Token": token,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "leucaena-earth-utils/sync_lidar_proc_or",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return int(resp.status), resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800].strip()
            last = f"HTTP {exc.code} {detail}".strip()
            last_code = int(exc.code)
            if exc.code not in (408, 429) and exc.code < 500:
                return last_code, detail
        except urllib.error.URLError as exc:
            last = f"network error: {exc.reason}"
            last_code = 0
        if attempt < 4:
            time.sleep(min(2**attempt, 20))
            log(f"POST retry {attempt}/3 after: {last}")
    return last_code, last


def load_api_status(api: str, token: str) -> dict[str, int]:
    url = api + "/api/v1/als/export/registry.csv?" + urllib.parse.urlencode(
        {"track": "lidar"}
    )
    raw = http_get(url, token)
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "tile_id" not in reader.fieldnames:
        raise RuntimeError("registry CSV missing tile_id")
    out: dict[str, int] = {}
    for row in reader:
        tile = (row.get("tile_id") or "").strip().upper()
        if not tile:
            continue
        code = (row.get("status_code") or "").strip()
        status = (row.get("status") or "").strip().lower()
        try:
            val = int(float(code))
        except ValueError:
            if status in ("processed", "ok", "done", "1"):
                val = 1
            elif status in ("erro", "error", "failed", "2"):
                val = 2
            elif status in ("em_andamento", "claimed", "3"):
                val = 3
            elif status in ("pulado", "skipped", "4"):
                val = 4
            else:
                val = 0
        out[tile] = val
    return out


def load_gpkg_rows(con: sqlite3.Connection) -> list[tuple]:
    return con.execute(
        f'''
        SELECT fid,
               UPPER(TRIM(COALESCE(NOMENC_2K, ""))),
               UPPER(TRIM(COALESCE(NOMENC_5K, ""))),
               UPPER(TRIM(COALESCE(NOMENC_10K, ""))),
               COALESCE(lidar_proc, 0),
               TRIM(COALESCE(layer, "")),
               TRIM(COALESCE(BLOCO, ""))
        FROM "{LAYER}"
        '''
    ).fetchall()


def tile_id_for_row(n2: str, n5: str, n10: str) -> str:
    for cand in (n2, n5, n10):
        if cand:
            return cand
    return ""


def match_api_code(n2: str, n5: str, n10: str, status_map: dict[str, int]) -> tuple[str | None, int | None]:
    for cand in (n2, n5, n10):
        if cand and cand in status_map:
            return cand, int(status_map[cand])
    return None, None


def ensure_columns(con: sqlite3.Connection) -> None:
    cols = {r[1] for r in con.execute(f'PRAGMA table_info("{LAYER}")')}
    if "lidar_proc" not in cols:
        con.execute(f'ALTER TABLE "{LAYER}" ADD COLUMN lidar_proc INTEGER DEFAULT 0')


def counts(con: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for code, n in con.execute(
        f'SELECT COALESCE(lidar_proc, 0), COUNT(*) FROM "{LAYER}" GROUP BY COALESCE(lidar_proc, 0)'
    ):
        out[str(int(code))] = int(n)
    out["total"] = con.execute(f'SELECT COUNT(*) FROM "{LAYER}"').fetchone()[0]
    return out


def _rtree_update_any_triggers(con: sqlite3.Connection) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for name, sql in con.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
        (LAYER,),
    ):
        if name.endswith("_geom_update4") or name.endswith("_geom_update5"):
            out.append((name, sql))
    return out


def chunked(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gpkg", type=Path, default=DEFAULT_GPKG)
    ap.add_argument("--api-url", default=DEFAULT_API)
    ap.add_argument("--token", default=os.environ.get("ALS_MACHINE_TOKEN", ""))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-api-write", action="store_true")
    ap.add_argument("--skip-gpkg-write", action="store_true")
    args = ap.parse_args()

    token = (args.token or "").strip()
    if not token:
        log("ALS_MACHINE_TOKEN required (env or --token).")
        return 1
    if not args.gpkg.is_file():
        log(f"GPKG not found: {args.gpkg}")
        return 1

    log(f"API : {args.api_url}")
    log(f"GPKG: {args.gpkg}")
    log(f"Mode: {'DRY-RUN' if args.dry_run else 'LIVE'}")

    status_map = load_api_status(args.api_url, token)
    api_by = Counter(status_map.values())
    api_ok = {tid for tid, code in status_map.items() if int(code) == 1}
    log(f"API tiles: {len(status_map)}")
    log(f"API status counts: {dict(sorted(api_by.items()))}")
    log(f"API status_code=1: {len(api_ok)}")

    con = sqlite3.connect(str(args.gpkg))
    dropped: list[tuple[str, str]] = []
    try:
        ensure_columns(con)
        before = counts(con)
        log(f"GPKG before lidar_proc: {before}")

        rows = load_gpkg_rows(con)

        gpkg_ok_fids: list[tuple[int, str, str]] = []  # fid, tile_id, bloco
        gpkg_ok_ids: set[str] = set()
        gpkg_promote: list[tuple[int, str]] = []  # fid, tile_id  (API=1, GPKG!=1)
        api_promote: list[tuple[str, str]] = []  # tile_id, bloco (GPKG=1, API!=1)

        matched_api_ids: set[str] = set()
        for fid, n2, n5, n10, cur, layer_name, bloco in rows:
            tid = tile_id_for_row(n2, n5, n10)
            hit, api_code = match_api_code(n2, n5, n10, status_map)
            if hit:
                matched_api_ids.add(hit)

            cur_i = int(cur)
            if cur_i == 1 and tid:
                gpkg_ok_ids.add(tid)
                gpkg_ok_fids.append((int(fid), tid, bloco or ""))

            # OR promote on GPKG: API says 1, GPKG is not 1
            if hit and api_code == 1 and cur_i != 1:
                gpkg_promote.append((int(fid), hit))

            # OR promote on API: GPKG says 1, API is not 1 (or missing)
            if cur_i == 1 and tid:
                check_id = hit if hit else tid
                api_cur = status_map.get(check_id)
                if api_cur != 1:
                    api_promote.append((check_id, bloco or ""))

        # Deduplicate api_promote by tile_id
        seen_api: set[str] = set()
        api_promote_unique: list[tuple[str, str]] = []
        for tid, bloco in api_promote:
            if tid in seen_api:
                continue
            seen_api.add(tid)
            api_promote_unique.append((tid, bloco))
        api_promote = api_promote_unique

        # Also: API=1 with no GPKG match (can't update GPKG geometry row)
        api_only = sorted(api_ok - matched_api_ids)

        # GPKG=1 whose tile_id is already 1 on API — no action
        both = gpkg_ok_ids & api_ok

        log("--- OR diff ---")
        log(f"GPKG lidar_proc=1 unique tile_ids: {len(gpkg_ok_ids)}")
        log(f"Both already =1: {len(both)}")
        log(f"GPKG rows to set lidar_proc=1 (API=1, GPKG!=1): {len(gpkg_promote)}")
        log(f"API tiles to report status=1 (GPKG=1, API!=1): {len(api_promote)}")
        log(f"API=1 with no GPKG match: {len(api_only)}")
        if gpkg_promote[:10]:
            log("sample GPKG promote: " + ", ".join(t for _, t in gpkg_promote[:10]))
        if api_promote[:10]:
            log("sample API promote: " + ", ".join(t for t, _ in api_promote[:10]))
        if api_only[:10]:
            log("sample API-only: " + ", ".join(api_only[:10]))

        if args.dry_run:
            log("Dry-run — no write.")
            return 0

        # 1) Update GPKG
        if gpkg_promote and not args.skip_gpkg_write:
            dropped = _rtree_update_any_triggers(con)
            for name, _sql in dropped:
                con.execute(f'DROP TRIGGER IF EXISTS "{name}"')
                log(f"temporarily dropped trigger {name}")

            con.execute("BEGIN")
            con.executemany(
                f'UPDATE "{LAYER}" SET lidar_proc = 1 WHERE fid = ?',
                [(fid,) for fid, _tid in gpkg_promote],
            )
            con.commit()

            for name, sql in dropped:
                con.execute(sql)
                log(f"restored trigger {name}")
            con.commit()
            dropped = []
            log(f"GPKG updated {len(gpkg_promote)} row(s) to lidar_proc=1.")
        elif args.skip_gpkg_write:
            log("skip-gpkg-write: no GPKG changes.")
        else:
            log("GPKG already has lidar_proc=1 for all API=1 matches.")

        after = counts(con)
        log(f"GPKG after lidar_proc: {after}")

        # 2) Report to API
        if api_promote and not args.skip_api_write:
            host = socket.gethostname() or "or-sync"
            rodada = f"or-sync-{datetime.now().strftime('%Y%m%d')}"
            # API rejects status_code=1 without pasta_saida
            # (reason: success_requires_pasta_saida).
            results = [
                {
                    "tile_id": tid,
                    "status_code": 1,
                    "hostname": host,
                    "pipeline": "sync_lidar_proc_or",
                    "bloco": bloco,
                    "pasta_saida": (
                        f"OR_SYNC/{bloco}/{tid}" if bloco else f"OR_SYNC/{tid}"
                    ),
                    "out_dir": "OR_SYNC",
                    "rodada_id": rodada,
                    "erro": "",
                }
                for tid, bloco in api_promote
            ]
            url = args.api_url.rstrip("/") + "/api/v1/als/tiles/report"
            ok_n = 0
            fail_n = 0
            for batch in chunked(results, 100):
                code, body = http_post_json(
                    url, token, {"track": "lidar", "results": batch}
                )
                if 200 <= code < 300:
                    ok_n += len(batch)
                    log(f"ALS report: {len(batch)} tile(s) enviados (HTTP {code}).")
                else:
                    fail_n += len(batch)
                    log(f"ALS report FALHOU ({len(batch)}): HTTP {code} {body[:300]}")
            log(f"API report done: ok={ok_n} fail={fail_n}")
            if fail_n:
                return 2
        elif args.skip_api_write:
            log("skip-api-write: no API reports.")
        else:
            log("API already has status=1 for all GPKG=1 tiles.")

        # 3) Re-fetch API and verify OR equality for matched tiles
        status_map2 = load_api_status(args.api_url, token)
        api_ok2 = {tid for tid, code in status_map2.items() if int(code) == 1}
        rows2 = load_gpkg_rows(con)
        still_gpkg_need: list[str] = []
        still_api_need: list[str] = []
        for fid, n2, n5, n10, cur, layer_name, bloco in rows2:
            tid = tile_id_for_row(n2, n5, n10)
            hit, api_code = match_api_code(n2, n5, n10, status_map2)
            check = hit if hit else tid
            if not check:
                continue
            gpkg1 = int(cur) == 1
            api1 = (api_code == 1) if api_code is not None else (check in api_ok2)
            if api1 and not gpkg1:
                still_gpkg_need.append(check)
            if gpkg1 and not api1:
                still_api_need.append(check)

        log("--- verify ---")
        log(f"API status_code=1 now: {len(api_ok2)}")
        log(f"Still need GPKG=1: {len(still_gpkg_need)}")
        log(f"Still need API=1: {len(still_api_need)}")
        if still_gpkg_need[:20]:
            log("sample still GPKG: " + ", ".join(still_gpkg_need[:20]))
        if still_api_need[:20]:
            log("sample still API: " + ", ".join(still_api_need[:20]))
        log(f"Done at {utc_now()}")
        return 0 if not still_gpkg_need and not still_api_need else 2
    except Exception:
        for name, sql in dropped:
            try:
                con.execute(sql)
            except Exception:
                pass
        raise
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
