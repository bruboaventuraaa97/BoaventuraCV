# Re-export PLC communication helpers for convenience
from .plc_comm import (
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
