"""Funções pequenas usadas em mais de um módulo."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Optional

CHUNK = 1 << 22  # 4 MB por leitura: arquivos de GB sem carregar tudo na memória


def file_hash(path: Path, algorithm: str = "sha256") -> str:
    """Hash hexadecimal do arquivo (sha256 dos pacotes, md5 do extrato do OpenStreetMap)."""
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def free_memory() -> Optional[int]:
    """Bytes de memória que dá para usar agora sem ir para o swap (o MemAvailable do Linux), ou None fora dele."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


def utf8_output() -> None:
    """A saída dos scripts em UTF-8, uma linha por vez. Redirecionada para arquivo, no Windows ela sairia em cp1252 e os
    acentos quebrariam; no Actions, sem a linha por vez, o log inteiro só aparecia no fim, e sumia se a máquina matasse o
    processo."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)  # type: ignore[union-attr]
        except (AttributeError, ValueError):  # um StringIO (nos testes), ou uma saída já fechada
            pass
