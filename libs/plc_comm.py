# -*- coding: utf-8 -*-
"""
PLC communication utilities extracted from Anel_Oring_PLC.
Expose connect/read/write helpers and data accessors.
"""
from __future__ import annotations

from typing import Optional, Union, Iterable
import re

import snap7
from snap7.util import get_bool, set_bool, get_int

# ===== Defaults (can be overridden by caller when calling functions) =====
PLC_IP: str = "10.147.185.1"
PLC_RACK: int = 0
PLC_SLOT: int = 2

DB: int = 3701
BYTE: int = 0
BIT_PECA_PRESENTE: int = 1
BIT_SAIDA_KO: int = 3


def conectar_plc(ip: str = PLC_IP, rack: int = PLC_RACK, slot: int = PLC_SLOT) -> snap7.client.Client:
    plc = snap7.client.Client()
    plc.connect(ip, rack, slot)
    if not plc.get_connected():
        raise RuntimeError("Não conectou ao PLC")
    return plc


def ler_bit(plc: snap7.client.Client, db: int, byte: int, bit: int) -> bool:
    buf = plc.db_read(db, byte, 1)
    return get_bool(buf, 0, bit)


def escrever_bit(plc: snap7.client.Client, db: int, byte: int, bit: int, valor: bool) -> None:
    buf = bytearray(plc.db_read(db, byte, 1))
    set_bool(buf, 0, bit, valor)
    plc.db_write(db, byte, buf)


def ler_matricula(plc: snap7.client.Client, db: int = DB) -> str:
    try:
        data = plc.db_read(db, 2, 4)
        digits = []
        for b in data:
            digits.append(str((b >> 4) & 0xF))
            digits.append(str(b & 0xF))
        out = "".join(digits).lstrip("0") or "0"
        return out
    except Exception as e:  # pragma: no cover - hardware dependent
        return f"ERRO: {e}"


def ler_tipo_motor(plc: snap7.client.Client, db: int = DB) -> Union[int, str]:
    try:
        data = plc.db_read(db, 6, 2)
        return get_int(data, 0)
    except Exception as e:  # pragma: no cover - hardware dependent
        return f"ERRO: {e}"


_def_texto_regex = re.compile(r"texto='([^']+)'")


def _extrair_valor(msg: str) -> str:
    m = _def_texto_regex.search(msg)
    if m:
        return m.group(1).strip()
    return "NÃO DISPONÍVEL"


def ler_desenho_motor(
    plc: snap7.client.Client,
    db: int = DB,
    max_len_testes: Iterable[int] | None = None,
) -> str:
    if max_len_testes is None:
        max_len_testes = (10, 20, 30, 40, 50)
    for ml in max_len_testes:
        try:
            data = plc.db_read(db, 8, ml + 2)
            real_len = data[1]
            raw = data[2 : 2 + real_len]
            texto = raw.decode("utf-8", errors="ignore")
            return texto.strip()
        except Exception as e:  # pragma: no cover - hardware dependent
            msg = str(e)
            if "texto=" in msg:
                return _extrair_valor(msg)
    return "NÃO DISPONÍVEL"


__all__ = [
    "PLC_IP",
    "PLC_RACK",
    "PLC_SLOT",
    "DB",
    "BYTE",
    "BIT_PECA_PRESENTE",
    "BIT_SAIDA_KO",
    "conectar_plc",
    "ler_bit",
    "escrever_bit",
    "ler_matricula",
    "ler_tipo_motor",
    "ler_desenho_motor",
]
