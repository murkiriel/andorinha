"""O Valhalla (pacote pyvalhalla): o único módulo que o importa.

Toda importação confere a versão contra config.VALHALLA_VERSION, porque o formato do tile muda entre versões: gerar
ou validar com outra versão daria pacotes que o motor de quem os usa não lê, ou uma validação que não prova nada.

Duas configs:
- `config_build`: a do `valhalla_build_tiles` (o que entra no grafo).
- `routing_config`: a de quem USA os pacotes, com os dois ajustes que eles exigem. A validação roteia com ela, e o
  README manda quem usa os pacotes fazer o mesmo.

Os executáveis do pyvalhalla são chamados direto, com as bibliotecas do pacote no PATH: há distribuições do Python
para Windows que ignoram PYTHONPATH, e o `python -m valhalla` do pacote não acharia o módulo.
"""
from __future__ import annotations

import copy
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, TypeVar

from . import config

# Maior rota de moto aceita, em metros. O padrão do Valhalla recusa rota de moto acima de 500 km.
MAX_MOTORCYCLE_DISTANCE_M = 5_000_000

# Ajustes obrigatórios na config do Valhalla de quem roteia sobre os pacotes (chave pontuada -> valor). Fonte única:
# `routing_config` aplica exatamente isto, e o catálogo publica isto em `required_config` para quem usa os pacotes.
# - loki.use_connectivity: a checagem prévia de conectividade olha só as vias locais (nível 2); sem os estados do
#   meio do caminho, declara origem e destino "em regiões desconectadas" e nem tenta a rota. Desligada, base + RS + CE
#   dá exatamente a rota de Porto Alegre a Fortaleza do Brasil inteiro (4.278,5 km no Valhalla 3.9.1).
# - service_limits.motorcycle.max_distance: viagem de moto passa de 500 km.
REQUIRED_CONFIG = {
    "loki.use_connectivity": False,
    "service_limits.motorcycle.max_distance": MAX_MOTORCYCLE_DISTANCE_M,
}

# A mais, só para medir rotas (andorinha/reference_routes.py): o Valhalla recusa rastro (trace_attributes) acima de
# 200 km ou de 16.000 pontos, e a maior rota de referência passa de 4.000 km. Quem usa os pacotes não precisa disto.
TRACE_CONFIG = {
    "service_limits.trace.max_distance": MAX_MOTORCYCLE_DISTANCE_M,
    "service_limits.trace.max_shape": 400_000,
}

# O rastro exato (`edge_walk`) é recursivo no Valhalla: uma chamada dentro da outra por via do caminho, uns 700 bytes de
# pilha cada (`expand_from_node`, em src/thor/route_matcher.cc). Pilha curta não dá erro: derruba o processo. Medido em
# 2026-12-24: 1 MB não chega para São Paulo -> Goiânia (2.168 vias), e os 8 MB da thread principal passam raspando na
# rota mais longa (9.776 vias). É memória virtual, só ocupa o que usar.
TRACE_STACK_BYTES = 512 << 20


def check_version(version: str) -> None:
    """Recusa qualquer versão que não seja config.VALHALLA_VERSION (aceita sufixo de empacotamento, ex. '.post1')."""
    pinned = config.VALHALLA_VERSION
    if version != pinned and not version.startswith(pinned + ".post"):
        raise RuntimeError(f"pyvalhalla {version} instalado, mas o gerador está fixado em {pinned}: "
                           f"pip install pyvalhalla=={pinned}")


def import_valhalla():
    """O módulo `valhalla`, já com a versão conferida."""
    import valhalla

    check_version(str(getattr(valhalla, "__version__", "?")))
    return valhalla


def executables() -> Tuple[Path, Dict[str, str]]:
    """(pasta dos executáveis, ambiente com as bibliotecas do pacote no PATH)."""
    package = Path(import_valhalla().__file__).resolve().parent
    env = dict(os.environ)
    libs = package.parent / "pyvalhalla.libs"
    if libs.exists():
        env["PATH"] = str(libs) + os.pathsep + env.get("PATH", "")
    return package / "bin", env


def exe(bin_dir: Path, name: str) -> str:
    for candidate in (bin_dir / name, bin_dir / (name + ".exe")):
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError(f"{name} não encontrado em {bin_dir}")


def default_config(tiles_dir: Path, verbose: bool = False) -> dict:
    """A config padrão do pyvalhalla, só de quem pediu. O `get_config` copia só o primeiro nível: sem a cópia funda, o
    que uma config muda nos níveis de dentro (o limite do rastro, por exemplo) passa para as seguintes do processo."""
    return copy.deepcopy(import_valhalla().get_config(tile_extract="", tile_dir=str(tiles_dir), verbose=verbose))


def config_build(tiles_dir: Path, admins: Path, timezones: Optional[Path] = None) -> dict:
    """A config do build. Com os fusos horários (`timezones`, o banco de andorinha/timezones.py: cada nó leva o fuso,
    e rota com `date_time` responde com hora e fuso); sem trânsito, transporte público e pontos de referência. Sem `default_speeds_config`: as velocidades vêm do `maxspeed` do OSM e das regras por tipo de via
    do próprio Valhalla (uma tabela de velocidades por densidade deixou a cidade com metade da velocidade real num
    teste no DF, ver gerador/README.md)."""
    cfg = default_config(tiles_dir, verbose=True)
    cfg["mjolnir"].update(traffic_extract="", timezone=str(timezones) if timezones else "", transit_dir="",
                          landmarks="", admin=str(admins),
                          concurrency=config.THREADS)
    return cfg


def routing_config(tiles_dir: Path, extra: Optional[Mapping[str, Any]] = None) -> dict:
    """A config de quem roteia sobre uma pasta com pacotes extraídos (base + UFs): os ajustes de `REQUIRED_CONFIG` e,
    se houver, os de `extra`, no mesmo formato."""
    cfg = default_config(tiles_dir)
    cfg["mjolnir"]["traffic_extract"] = ""
    for key, value in {**REQUIRED_CONFIG, **(extra or {})}.items():
        *path, last = key.split(".")
        target = cfg
        for part in path:
            target = target[part]
        target[last] = value
    return cfg


def actor(tiles_dir: Path, extra: Optional[Mapping[str, Any]] = None):
    """Um `valhalla.Actor` pronto para rotear sobre a pasta, com `routing_config`."""
    return import_valhalla().Actor(routing_config(tiles_dir, extra))


T = TypeVar("T")


def with_trace_stack(task: Callable[[], T]) -> T:
    """O resultado de `task`, rodada numa thread com pilha para os rastros mais longos (TRACE_STACK_BYTES)."""
    before = threading.stack_size(TRACE_STACK_BYTES)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(task).result()
    finally:
        threading.stack_size(before)
