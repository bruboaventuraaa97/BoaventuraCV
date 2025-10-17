# -*- coding: utf-8 -*-
# Anel_Oring_PLC.py
# Mostra presença de peça, processa imagem e mostra pulso no PLC.
# Lê Matrícula, TipoMotor (INT) e DesenhoMotor (STRING) no ciclo
# Registra tudo em CSV + LOG (13 colunas fixas)
#
# >>> Mudanças principais para evitar processar foto errada:
# - CAPTURE_TIMEOUT_SEC / NOT_BEFORE_SLACK_SEC
# - get_nova_imagem_apos_evento(): espera uma imagem NOVA após o trigger do PLC
# - Uso de last_change_ts (borda de subida) como referência temporal
# - wait_until_complete() antes de processar
# - Nome de destino com prefixo único (timestamp) para evitar overwrite

import time
import csv
import hashlib
import os
from pathlib import Path
from datetime import datetime
from typing import Optional

import cv2
from ultralytics import YOLO
import pandas as pd

# Importa biblioteca de comunicação com PLC
from libs import (
    PLC_IP,
    PLC_RACK,
    PLC_SLOT,
    DB,
    BYTE,
    BIT_PECA_PRESENTE,
    BIT_SAIDA_KO,
    conectar_plc,
    ler_bit,
    escrever_bit,
    ler_matricula,
    ler_tipo_motor,
    ler_desenho_motor,
)

# ===================== CONFIG =====================

MODO_PULSO = True
PULSO_MS = 200

MODEL_PATH = "mod_ute3225_op290_anelor_V6.pt"
CONF = 0.65
IMGSZ = 640

IMAGENS_DIR = Path(r"D:\Sistemas de Visao - IA\Savision Anel Oring-290 GSE\backend\imagens_entrada")
PROCESSADAS_OK = IMAGENS_DIR.parent / "imagens_processadas" / "OK"
PROCESSADAS_KO = IMAGENS_DIR.parent / "imagens_processadas" / "KO"
CSV_PATH = IMAGENS_DIR.parent / "results.csv"

LOG_DIR = IMAGENS_DIR.parent / "log"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_PATH = LOG_DIR / "ciclos.log"

SEARCH_RECURSIVE = True
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".dib", ".bitmap", ".webp", ".tif", ".tiff", ".jfif"}
MIN_SIZE_BYTES = 1024
MAX_WAIT_COPY_SEC = 10

DEBOUNCE_MS = 30
CICLO_IDLE_MS = 20

# Evitar foto errada
CAPTURE_TIMEOUT_SEC = 5.0  # quanto tempo esperar uma foto NOVA depois da borda de subida do PLC
NOT_BEFORE_SLACK_SEC = 0.15  # tolerância para offsets de relógio/latências (segundos)

# Cabeçalho fixo (13 colunas)
CSV_HEADER = [
    "timestamp",
    "arquivo_original",
    "arquivo_destino",
    "classe",
    "confianca",
    "matricula",
    "tipo_motor",
    "desenho_motor",
    "infer_ms",
    "plc_ms",
    "move_ms",
    "annotate_ms",
    "cycle_ms",
]

# ===================== HELPERS =====================

def ns_to_ms(ns: int) -> float:
    return ns / 1_000_000.0


def wait_until_complete(path: Path, max_wait: int = MAX_WAIT_COPY_SEC) -> bool:
    t0 = time.time()
    last_size = -1
    last_hash = ""
    while time.time() - t0 < max_wait:
        if not path.exists():
            return False
        size = path.stat().st_size
        if size == last_size:
            try:
                with path.open("rb") as f:
                    data = f.read()
                import hashlib as _hashlib

                md5 = _hashlib.md5(data).hexdigest()
            except Exception:
                md5 = ""
            if md5 and md5 == last_hash and size >= MIN_SIZE_BYTES:
                return True
            last_hash = md5
        last_size = size
        time.sleep(0.25)
    return False


def safe_imwrite(out_path: Path, img) -> Path:
    ok = cv2.imwrite(str(out_path), img)
    if ok:
        return out_path
    jpg_path = out_path.with_suffix(".jpg")
    if not cv2.imwrite(str(jpg_path), img):
        raise RuntimeError(f"Falha ao salvar em {jpg_path}")
    return jpg_path


def get_ultima_imagem(pasta: Path) -> Optional[Path]:
    """(Não usada no fluxo novo; mantida para referência)"""
    if not pasta.exists():
        return None
    iterator = pasta.rglob("*") if SEARCH_RECURSIVE else pasta.iterdir()
    candidatos = []
    for p in iterator:
        if not p.is_file():
            continue
        if p.stat().st_size < MIN_SIZE_BYTES:
            continue
        if p.suffix.lower() in IMG_EXT:
            candidatos.append(p)
    if not candidatos:
        return None
    return max(candidatos, key=lambda f: f.stat().st_mtime)


def log_ciclo(mensagem: str):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} | {mensagem}\n")


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def get_nova_imagem_apos_evento(
    pasta: Path, not_before_epoch: float, timeout: float = CAPTURE_TIMEOUT_SEC
) -> Optional[Path]:
    """
    Retorna a PRIMEIRA imagem cujo mtime >= not_before_epoch - slack,
    garantindo que o arquivo terminou de copiar (wait_until_complete).
    Evita pegar imagem antiga do ciclo anterior.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        iterator = pasta.rglob("*") if SEARCH_RECURSIVE else pasta.iterdir()
        candidatos = []
        for p in iterator:
            if not p.is_file():
                continue
            if p.suffix.lower() not in IMG_EXT:
                continue
            if p.stat().st_size < MIN_SIZE_BYTES:
                continue
            mtime = p.stat().st_mtime
            if mtime >= (not_before_epoch - NOT_BEFORE_SLACK_SEC):
                candidatos.append((mtime, p))

        if candidatos:
            # Pega a primeira que surgiu após o trigger (menor mtime válido)
            candidatos.sort(key=lambda t: t[0])
            candidato = candidatos[0][1]
            if wait_until_complete(candidato):
                return candidato

        time.sleep(0.05)
    return None


# ===================== CSV =====================

def ensure_csv_schema(path: Path, header: list[str]):
    if not path.exists():
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(header)


# ===================== PREPARO =====================

PROCESSADAS_OK.mkdir(parents=True, exist_ok=True)
PROCESSADAS_KO.mkdir(parents=True, exist_ok=True)
IMAGENS_DIR.mkdir(parents=True, exist_ok=True)

ensure_csv_schema(CSV_PATH, CSV_HEADER)


# ===================== MAIN =====================

def main():
    print(f"[{datetime.now().isoformat(timespec='seconds')}] Iniciando&")
    model = YOLO(MODEL_PATH)
    print("[YOLO] Modelo carregado.")

    print(f"[PLC] Conectando em {PLC_IP}&")
    plc = conectar_plc(PLC_IP, PLC_RACK, PLC_SLOT)
    print("[PLC] Conectado.")

    last_present = None
    last_change_ts = 0.0  # epoch (segundos) da última mudança do bit

    try:
        while True:
            # garante conexão
            if not plc.get_connected():
                try:
                    plc.disconnect()
                except Exception:
                    pass
                time.sleep(0.5)
                try:
                    plc.connect(PLC_IP, PLC_RACK, PLC_SLOT)
                except Exception:
                    pass
                if not plc.get_connected():
                    time.sleep(1)
                    continue

            # lê bit presença
            try:
                presente = ler_bit(plc, DB, BYTE, BIT_PECA_PRESENTE)
            except Exception:
                time.sleep(0.2)
                continue

            now = time.time()

            # debounce
            if last_present is None:
                last_present = presente
                last_change_ts = now
            if presente != last_present:
                if (now - last_change_ts) * 1000.0 >= DEBOUNCE_MS:
                    last_present = presente
                    last_change_ts = now
                else:
                    time.sleep(CICLO_IDLE_MS / 1000.0)
                    continue

            # borda de subida recente => INICIA CICLO
            borda_subida_recente = last_present and (now - last_change_ts) < (
                CICLO_IDLE_MS / 1000.0 + 0.05
            )
            if borda_subida_recente:
                t_cycle0 = time.perf_counter_ns()

                # === Leitura PLC ===
                matricula = ler_matricula(plc)
                tipo_motor = ler_tipo_motor(plc)
                desenho_motor = ler_desenho_motor(plc)

                # Busca imagem NOVA após a borda de subida
                not_before_epoch = last_change_ts
                nova_img = get_nova_imagem_apos_evento(
                    IMAGENS_DIR, not_before_epoch=not_before_epoch, timeout=CAPTURE_TIMEOUT_SEC
                )
                if not nova_img:
                    log_ciclo("ERRO: Nenhuma imagem nova após sinal do PLC dentro do timeout.")
                    time.sleep(CICLO_IDLE_MS / 1000.0)
                    continue

                if not wait_until_complete(nova_img):
                    log_ciclo(f"ERRO: Arquivo instável: {nova_img.name}")
                    time.sleep(CICLO_IDLE_MS / 1000.0)
                    continue

                img = cv2.imread(str(nova_img), cv2.IMREAD_COLOR)
                if img is None:
                    log_ciclo(f"ERRO: Falha ao carregar imagem: {nova_img}")
                    time.sleep(CICLO_IDLE_MS / 1000.0)
                    continue

                # ========= YOLO + ANOTAÇÃO =========
                t0 = time.perf_counter_ns()
                results = model.predict(source=str(nova_img), conf=CONF, imgsz=IMGSZ, verbose=False)
                t1 = time.perf_counter_ns()
                infer_ms = ns_to_ms(t1 - t0)

                r = results[0]
                img_copy = img.copy()
                classe_top = ""
                conf_top = 0.0
                is_ko = False

                if r.boxes and len(r.boxes) > 0:
                    top = max(r.boxes, key=lambda b: float(b.conf[0]))
                    cls = int(top.cls[0])
                    conf_top = float(top.conf[0])
                    classe_top = str(model.names[cls])

                    x1, y1, x2, y2 = map(int, top.xyxy[0])
                    is_ko = "KO" in classe_top.upper()
                    color = (0, 0, 255) if is_ko else (0, 200, 0)  # vermelho KO, verde OK

                    cv2.rectangle(img_copy, (x1, y1), (x2, y2), color, 2)
                    label = f"{classe_top} {conf_top:.2f}"
                    (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
                    cv2.rectangle(img_copy, (x1, y1 - th - 6), (x1 + tw, y1), color, -1)
                    cv2.putText(
                        img_copy,
                        label,
                        (x1, y1 - 5),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.7,
                        (255, 255, 255),
                        2,
                        cv2.LINE_AA,
                    )

                annotated_img = img_copy

                # ===== Sinal PLC de KO =====
                plc_ms = 0.0
                if is_ko and MODO_PULSO:
                    t_plc0 = time.perf_counter_ns()
                    escrever_bit(plc, DB, BYTE, BIT_SAIDA_KO, True)
                    time.sleep(PULSO_MS / 1000.0)
                    escrever_bit(plc, DB, BYTE, BIT_SAIDA_KO, False)
                    t_plc1 = time.perf_counter_ns()
                    plc_ms = ns_to_ms(t_plc1 - t_plc0)
                elif is_ko and not MODO_PULSO:
                    escrever_bit(plc, DB, BYTE, BIT_SAIDA_KO, True)
                elif not is_ko and not MODO_PULSO:
                    escrever_bit(plc, DB, BYTE, BIT_SAIDA_KO, False)

                # ===== Mover com nome único =====
                t_mv0 = time.perf_counter_ns()
                destino_dir = PROCESSADAS_KO if is_ko else PROCESSADAS_OK
                destino_dir.mkdir(parents=True, exist_ok=True)

                unique_prefix = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                destino = destino_dir / f"{unique_prefix}_{nova_img.name}"
                nova_img.replace(destino)
                t_mv1 = time.perf_counter_ns()
                move_ms = ns_to_ms(t_mv1 - t_mv0)

                # ===== Salvar anotada =====
                t_an0 = time.perf_counter_ns()
                anotada_nome = destino.stem + "_annotated" + destino.suffix
                safe_imwrite(destino.parent / anotada_nome, annotated_img)
                t_an1 = time.perf_counter_ns()
                annotate_ms = ns_to_ms(t_an1 - t_an0)

                t_cycle1 = time.perf_counter_ns()
                duracao_ms = ns_to_ms(t_cycle1 - t_cycle0)

                # ========= CSV =========
                row = [
                    datetime.now().isoformat(timespec="seconds"),
                    destino.name,  # arquivo_original (após mover passamos a usar o nome no destino)
                    destino.name,  # arquivo_destino
                    classe_top,
                    f"{conf_top:.4f}" if conf_top else "",
                    matricula,
                    tipo_motor,
                    desenho_motor,
                    f"{infer_ms:.1f}",
                    f"{plc_ms:.1f}",
                    f"{move_ms:.1f}",
                    f"{annotate_ms:.1f}",
                    f"{duracao_ms:.1f}",
                ]
                with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerow(row)

                # ========= LOG =========
                log_ciclo(
                    f"Arquivo={destino.name} | Classe={classe_top} | Conf={conf_top:.2f} | "
                    f"Matrícula={matricula} | TipoMotor={tipo_motor} | Desenho={desenho_motor} | "
                    f"Infer={infer_ms:.1f}ms | PLC={plc_ms:.1f}ms | Move={move_ms:.1f}ms | "
                    f"Annotate={annotate_ms:.1f}ms | Ciclo={duracao_ms:.1f}ms"
                )

                # ========= Console =========
                clear_screen()
                print("=== CICLO PROCESSADO ===")
                print(f"Arquivo     : {destino.name}")
                print(f"Classe      : {classe_top} ({conf_top:.2f})")
                print(f"Matrícula   : {matricula}")
                print(f"Tipo Motor  : {tipo_motor}")
                print(f"DesenhoMot. : {desenho_motor}")
                print(f"Inferência  : {infer_ms:.1f} ms")
                print(f"PLC (KO)    : {plc_ms:.1f} ms")
                print(f"Move Img    : {move_ms:.1f} ms")
                print(f"Annotate    : {annotate_ms:.1f} ms")
                print(f"Ciclo       : {duracao_ms:.1f} ms")
                print(f"Log         : {LOG_PATH}")

            # se não é pulso, derruba o KO quando não presente
            if (not MODO_PULSO) and (not last_present):
                try:
                    escrever_bit(plc, DB, BYTE, BIT_SAIDA_KO, False)
                except Exception:
                    pass

            time.sleep(CICLO_IDLE_MS / 1000.0)

    finally:
        try:
            if plc and plc.get_connected():
                plc.disconnect()
        except Exception:
            pass


# =========================================================
if __name__ == "__main__":
    main()
