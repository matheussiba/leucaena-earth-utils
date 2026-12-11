from __future__ import annotations

import argparse
import os
import shutil
import time

DEFAULT_SRC = r"F:\laz"
DEFAULT_DEST = r"E:\laz"
TEMP_SUFFIX = ".tmp"
TEMP_EXTS_LIMPEZA = (".tmp", ".temp")
MAX_ERROS_SEGUIDOS = 5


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


def limpar_temps(dest: str, dry_run: bool) -> int:
    if not os.path.isdir(dest):
        return 0
    removidos = 0
    with os.scandir(dest) as it:
        for entry in it:
            if entry.is_file() and entry.name.lower().endswith(TEMP_EXTS_LIMPEZA):
                if dry_run:
                    print(f"[DRY-RUN] Apagaria temporário antigo: {entry.name}", flush=True)
                else:
                    try:
                        os.remove(entry.path)
                        print(f"[LIMPEZA] Temporário antigo apagado: {entry.name}", flush=True)
                        removidos += 1
                    except OSError as exc:
                        print(f"[AVISO] Não foi possível apagar {entry.name}: {exc}", flush=True)
    return removidos


def remover_silencioso(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def copiar_laz(src: str, dest: str, dry_run: bool = False, overwrite: bool = False) -> None:
    if not os.path.isdir(src):
        raise SystemExit(f"[ERRO] Pasta de origem não encontrada: {src}")

    if not dry_run:
        os.makedirs(dest, exist_ok=True)

    limpar_temps(dest, dry_run)

    print(f"Lendo origem: {src} ...", flush=True)
    origem: list[tuple[str, int]] = []
    with os.scandir(src) as it:
        for entry in it:
            if entry.is_file() and entry.name.lower().endswith(".laz"):
                try:
                    tam = entry.stat().st_size
                except OSError:
                    tam = 0
                origem.append((entry.name, tam))
    origem.sort(key=lambda x: x[0].casefold())

    ja_no_dest: set[str] = set()
    if os.path.isdir(dest):
        with os.scandir(dest) as it:
            for entry in it:
                if entry.is_file() and entry.name.lower().endswith(".laz"):
                    ja_no_dest.add(entry.name.casefold())

    pendentes: list[tuple[str, int]] = []
    pulados = 0
    for nome, tam in origem:
        if not overwrite and nome.casefold() in ja_no_dest:
            pulados += 1
        else:
            pendentes.append((nome, tam))

    total_geral = len(origem)
    total_pendentes = len(pendentes)
    bytes_restantes = sum(tam for _, tam in pendentes)
    disco_rotulo = rotulo_disco(dest)
    livre_inicio = espaco_livre(dest)

    print(
        f"\nResumo inicial: {total_pendentes} pendentes | "
        f"{pulados}/{total_geral} já no destino.",
        flush=True,
    )
    print(
        f"Espaço em {disco_rotulo}: {formatar_tamanho(livre_inicio)} livre | "
        f"Necessário: {formatar_tamanho(bytes_restantes)}"
        f"{'  [AVISO: espaço livre < necessário]' if bytes_restantes > livre_inicio > 0 else ''}\n",
        flush=True,
    )

    if not pendentes:
        print("Tudo já está copiado. Nada a fazer.")
        return

    t_ini = time.time()
    feitos = 0
    bytes_copiados = 0
    erros_seguidos = 0
    tmp_atual: str | None = None

    try:
        for nome, tam in pendentes:
            src_path = os.path.join(src, nome)
            dst_path = os.path.join(dest, nome)
            tmp_path = dst_path + TEMP_SUFFIX

            atual_sessao = feitos + 1
            pct_sessao = atual_sessao / total_pendentes * 100
            atual_geral = pulados + atual_sessao
            pct_geral = atual_geral / total_geral * 100

            if feitos > 0:
                media = (time.time() - t_ini) / feitos
                eta_str = f" | Restam: {formatar_tempo(media * (total_pendentes - feitos))}"
            else:
                eta_str = " | Restam: calculando..."

            progresso = (
                f"[{atual_sessao}/{total_pendentes} ({pct_sessao:4.1f}%) | "
                f"Total: {atual_geral}/{total_geral} ({pct_geral:4.1f}%)]"
            )

            if dry_run:
                feitos += 1
                bytes_copiados += tam
                bytes_restantes = max(0, bytes_restantes - tam)
                print(
                    f"{progresso} [DRY-RUN] Copiaria: {nome} ({formatar_tamanho(tam)}){eta_str}",
                    flush=True,
                )
                continue

            try:
                print(
                    f"{progresso} COPIANDO: {nome} ({formatar_tamanho(tam)}){eta_str}",
                    flush=True,
                )
                tmp_atual = tmp_path
                shutil.copy2(src_path, tmp_path)
                os.replace(tmp_path, dst_path)
                tmp_atual = None

                feitos += 1
                bytes_copiados += tam
                bytes_restantes = max(0, bytes_restantes - tam)
                erros_seguidos = 0

                print(
                    f"  Espaço {disco_rotulo}: {formatar_tamanho(espaco_livre(dest))} livre | "
                    f"Restante ({total_pendentes - feitos} arq): {formatar_tamanho(bytes_restantes)}",
                    flush=True,
                )
            except Exception as exc:
                remover_silencioso(tmp_path)
                tmp_atual = None
                erros_seguidos += 1
                print(
                    f"{progresso} ERRO ({erros_seguidos}/{MAX_ERROS_SEGUIDOS}) em {nome}: {exc}",
                    flush=True,
                )
                if erros_seguidos >= MAX_ERROS_SEGUIDOS:
                    print(
                        f"\n[ABORTADO] {MAX_ERROS_SEGUIDOS} erros seguidos. "
                        "Verifique se o HD desconectou ou ficou sem espaço.",
                        flush=True,
                    )
                    raise SystemExit(1)

    except KeyboardInterrupt:
        print("\n\n[INTERROMPIDO PELO USUÁRIO]", flush=True)
        if tmp_atual:
            remover_silencioso(tmp_atual)
            print(f"  Temporário em andamento apagado: {os.path.basename(tmp_atual)}", flush=True)
        print(
            f"  Copiados nesta sessão: {feitos}/{total_pendentes} "
            f"({formatar_tamanho(bytes_copiados)})",
            flush=True,
        )
        raise SystemExit(130)

    print("\n--- Concluído ---", flush=True)
    print(f"  Copiados agora : {feitos}")
    print(f"  Já existentes  : {pulados}")
    print(f"  Transferido    : {formatar_tamanho(bytes_copiados)}")
    print(f"  Tempo total    : {formatar_tempo(time.time() - t_ini)}")


def parse_args():
    p = argparse.ArgumentParser(description="Copia .laz de forma retomável usando .tmp.")
    p.add_argument("--src", default=DEFAULT_SRC, help=f"Pasta origem (padrão: {DEFAULT_SRC})")
    p.add_argument("--dest", default=DEFAULT_DEST, help=f"Pasta destino (padrão: {DEFAULT_DEST})")
    p.add_argument("--dry-run", action="store_true", help="Apenas simula sem copiar nem apagar.")
    p.add_argument("--overwrite", action="store_true", help="Sobrescreve arquivos já existentes.")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    copiar_laz(args.src, args.dest, dry_run=args.dry_run, overwrite=args.overwrite)