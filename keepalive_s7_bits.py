#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import time
import threading
from datetime import datetime, timedelta

import snap7

# Exceção compatível com diferentes wheels
try:
    from snap7.exceptions import Snap7Exception
except Exception:
    try:
        from snap7.snap7exceptions import Snap7Exception
    except Exception:
        class Snap7Exception(Exception): ...

from snap7.util import get_bool, set_bool

# ================== CONFIGURAÇÃO ==================
# PLC
PLC_IP = "192.168.0.1"   # <<< AJUSTE para o IP do seu PLC
RACK   = 0                # S7-1200/1500: 0
SLOT   = 1                # S7-1200/1500: 1  (S7-300: 2)

# Seu DB20 (apenas 1 byte com 3 bits usados)
DBK       = 20  # número do DB
DBBYTE    = 0   # byte base (DBB0)
BIT_SYNC  = 0   # DB20.DBX0.0 -> KeepAliveSinc (pulso antes de cada I/O)
BIT_AUTO  = 1   # DB20.DBX0.1 -> KeepAliveAuto (escrita)
BIT_EXT   = 2   # DB20.DBX0.2 -> SinalExterno (somente leitura)

# KeepAlive / pulsos
PING_INTERVAL_S = 10.0
IDLE_MAX_S      = 5.0
RECONNECT_WAIT_S = 2.0
MAX_RETRIES      = 3
SYNC_PULSE_MS    = 80     # largura do pulso KA_Sinc
AUTO_PULSE_MS    = 200    # largura do pulso do KA_Auto quando detectar KO

# Monitoramento de arquivo HTML (onde aparecerá a classe contendo "KO")
WATCH_HTML_PATH = os.environ.get("KO_WATCH_HTML", "/workspace/index.html")
CHECK_INTERVAL_S = 0.5
# ==================================================


class S7KeepAlive:
    """Mantém conexão viva e pulsa KA_Sinc antes de cada I/O."""
    def __init__(self, ip, rack=0, slot=1, tcpport=102,
                 ping_interval=10.0, idle_max=5.0,
                 timeout_reconnect=2.0, max_retries=3,
                 ping_db=(DBK, DBBYTE, 1)):
        self.ip = ip
        self.rack = rack
        self.slot = slot
        self.tcpport = tcpport
        self.ping_interval = ping_interval
        self.idle_max = idle_max
        self.timeout_reconnect = timeout_reconnect
        self.max_retries = max_retries
        self.ping_db = ping_db
        self._client = snap7.client.Client()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._last_io = datetime.min
        self._auto_thread = None

    # ---------- conexão ----------
    def connect(self):
        with self._lock:
            if self._client.get_connected():
                return True
            for _ in range(self.max_retries):
                try:
                    self._client.connect(self.ip, self.rack, self.slot, self.tcpport)
                    self._last_io = datetime.utcnow()
                    return True
                except Exception:
                    time.sleep(self.timeout_reconnect)
            return False

    def disconnect(self):
        with self._lock:
            try:
                if self._client.get_connected():
                    self._client.disconnect()
            except Exception:
                pass

    def is_connected(self):
        with self._lock:
            try:
                return self._client.get_connected()
            except Exception:
                return False

    # ---------- ping leve ----------
    def _ping(self):
        db, start, size = self.ping_db
        with self._lock:
            if not self._client.get_connected():
                return False
            try:
                _ = self._client.db_read(db, start, size)
                self._last_io = datetime.utcnow()
                return True
            except Exception:
                return False

    # ---------- thread keepalive ----------
    def start_auto(self):
        if self._auto_thread and self._auto_thread.is_alive():
            return
        self._stop.clear()
        self._auto_thread = threading.Thread(target=self._auto_loop, daemon=True)
        self._auto_thread.start()

    def stop_auto(self):
        self._stop.set()
        if self._auto_thread:
            self._auto_thread.join(timeout=2)

    def _auto_loop(self):
        self.connect()
        while not self._stop.is_set():
            if not self.is_connected():
                self.connect()
            else:
                if not self._ping():
                    self.disconnect()
                    self.connect()
            self._stop.wait(self.ping_interval)

    # ---------- sync + pulso ----------
    def _ensure_alive_sync(self):
        if not self.is_connected():
            self.connect()
            return
        if datetime.utcnow() - self._last_io > timedelta(seconds=self.idle_max):
            if not self._ping():
                self.disconnect()
                self.connect()

    def _pulse_sync(self, width_ms=SYNC_PULSE_MS):
        with self._lock:
            if not self._client.get_connected():
                return
            raw_on = self._client.db_read(DBK, DBBYTE, 1)
            buf_on = bytearray(raw_on)
            set_bool(buf_on, 0, BIT_SYNC, True)
            self._client.db_write(DBK, DBBYTE, bytes(buf_on))
        time.sleep(width_ms / 1000.0)
        with self._lock:
            raw_off = self._client.db_read(DBK, DBBYTE, 1)
            buf_off = bytearray(raw_off)
            set_bool(buf_off, 0, BIT_SYNC, False)
            self._client.db_write(DBK, DBBYTE, bytes(buf_off))

    # ---------- operações ----------
    def read_db(self, db, start, size):
        self._ensure_alive_sync()
        self._pulse_sync()
        with self._lock:
            data = self._client.db_read(db, start, size)
            self._last_io = datetime.utcnow()
            return data

    def write_db(self, db, start, data: bytes):
        self._ensure_alive_sync()
        self._pulse_sync()
        with self._lock:
            self._client.db_write(db, start, data)
            self._last_io = datetime.utcnow()

    def set_dbx(self, db, byte_index, bit_index, value: bool):
        """RMW: lê 1 byte, altera 1 bit, grava 1 byte."""
        raw = self.read_db(db, byte_index, 1)
        buf = bytearray(raw)
        set_bool(buf, 0, bit_index, bool(value))
        self.write_db(db, byte_index, bytes(buf))


# ================== DETECÇÃO DE CLASSE "KO" ==================
_KO_CLASS_REGEX = re.compile(r"class\s*=\s*([\'\"])((?:(?!\\1).)*?KO.*?)(\\1)", re.IGNORECASE | re.DOTALL)


def html_has_ko_class(file_path: str) -> bool:
    """Retorna True se o arquivo HTML conter alguma classe com substring 'KO'.

    A busca é case-insensitive e considera atributos class com aspas simples ou duplas.
    """
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return _KO_CLASS_REGEX.search(content) is not None
    except FileNotFoundError:
        return False
    except Exception:
        return False


# ================== EXECUÇÃO ==================
if __name__ == "__main__":
    s7 = S7KeepAlive(
        PLC_IP, RACK, SLOT,
        ping_interval=PING_INTERVAL_S,
        idle_max=IDLE_MAX_S,
        ping_db=(DBK, DBBYTE, 1)
    )

    s7.start_auto()
    if not s7.connect():
        print("Falha ao conectar ao PLC")
        raise SystemExit(1)

    print("Conectado. KeepAlive ativo.")

    # teste mínimo: ler 1 byte
    try:
        first = s7.read_db(DBK, DBBYTE, 1)
        print(f"[OK] Leitura inicial DB{DBK}.DBB{DBBYTE} =", list(first))
    except Exception as e:
        print("[FALHA] Não consigo ler DB20.DBB0:", e)
        raise SystemExit(1)

    # Estado para detecção de borda de subida (aparecimento de KO)
    prev_has_ko = None
    prev_mtime = None

    print(f"Monitorando '{WATCH_HTML_PATH}' por classes que contenham 'KO'...")

    while True:
        try:
            # Checa modificação do arquivo para evitar leituras desnecessárias
            try:
                stat = os.stat(WATCH_HTML_PATH)
                mtime = stat.st_mtime
            except FileNotFoundError:
                mtime = None

            has_ko = html_has_ko_class(WATCH_HTML_PATH) if mtime else False

            # Detecta aparecimento (rising edge): False -> True
            if prev_has_ko is not None and (not prev_has_ko) and has_ko:
                print("[EVENT] Classe contendo 'KO' detectada. Pulso KA_Auto.")
                # Pulsa KA_Auto
                s7.set_dbx(DBK, DBBYTE, BIT_AUTO, True)
                # confirma no PLC imediatamente
                raw_chk = s7.read_db(DBK, DBBYTE, 1)
                ka_auto_chk = get_bool(raw_chk, 0, BIT_AUTO)
                print(f"[WRITE] KA_Auto -> True | Confirmado no PLC -> {ka_auto_chk}")
                time.sleep(AUTO_PULSE_MS / 1000.0)
                s7.set_dbx(DBK, DBBYTE, BIT_AUTO, False)

            # Atualiza estado anterior
            prev_has_ko = has_ko if prev_has_ko is not None or mtime is not None else None
            prev_mtime = mtime

            # Leitura para exibir estado atual
            raw = s7.read_db(DBK, DBBYTE, 1)
            ka_sinc  = get_bool(raw, 0, BIT_SYNC)
            ka_auto  = get_bool(raw, 0, BIT_AUTO)
            externo  = get_bool(raw, 0, BIT_EXT)

            print(f"KA_Sinc={ka_sinc}  KA_Auto={ka_auto}  SinalExterno={externo}  KO_detectado={bool(has_ko)}")

        except Snap7Exception as e:
            print("Erro S7:", e)
        except Exception as e:
            print("Erro:", e)

        time.sleep(CHECK_INTERVAL_S)

