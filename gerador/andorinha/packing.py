"""Divide os tiles do Brasil em pacotes: um pacote base com as rodovias e um por UF com o resto.

- **base**: todos os tiles do nível 0 (motorway, trunk, primary). É pequeno e permite rotas longas entre estados
  mesmo sem os pacotes das UFs do meio do caminho: longe da origem e do destino, o Valhalla só usa esse nível.
- **UF**: os tiles dos níveis 1 e 2 que tocam o polígono da UF (com a margem de config.STATE_MARGIN_DEG). Tile na
  divisa entra nas duas UFs; o arquivo é o mesmo nos dois pacotes.

Os tiles de um pacote apontam para os dos vizinhos, então todos os pacotes instalados juntos precisam ser da mesma
geração (o `build_id` do catálogo). Cada pacote é um .tar.zst (zstd nível 19, janela padrão de 8 MB) com os caminhos
relativos à pasta de tiles: basta extrair todos na mesma pasta e apontar o `mjolnir.tile_dir` do Valhalla para ela.
Até 2026-10-05 era .tar.gz; o zstd é ~15% menor e mais rápido de descompactar, com pouca memória (medido num celular:
o pacote do DF em 0,27 s). Uma geração saiu com os dois formatos e a chave `zstd` no catálogo.
"""
from __future__ import annotations

import io
import json
import math
import multiprocessing
import os
import tarfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import config
from .reference_routes import MEASURES_FILE
from .tiles import Tile, list_tiles
from .util import file_hash, free_memory


def state_polygons(mesh: Path) -> Dict[str, Any]:
    """{UF: geometria shapely} da malha do IBGE."""
    from shapely.geometry import shape

    gj = json.loads(mesh.read_text(encoding="utf-8"))
    out = {}
    for ft in gj["features"]:
        state = config.IBGE_STATE_CODES.get(str(ft["properties"].get("codarea")))
        if state:
            out[state] = shape(ft["geometry"])
    missing = set(config.STATES) - set(out)
    if missing:
        raise RuntimeError(f"malha do IBGE sem as UFs {sorted(missing)}")
    return out


def distribute(tiles: List[Tile], polygons: Dict[str, Any],
               margin: float) -> Tuple[Dict[str, List[Tile]], List[Tile]]:
    """({'base': [...], 'GO': [...], ...}, tiles que não tocam nenhuma UF). O nível 0 vai inteiro para a base."""
    from shapely.geometry import box
    from shapely.prepared import prep

    areas = {state: prep(geom.buffer(margin)) for state, geom in polygons.items()}
    packages: Dict[str, List[Tile]] = {"base": []}
    outside: List[Tile] = []
    for t in tiles:
        if t.level == 0:
            packages["base"].append(t)
            continue
        square = box(*t.bbox())
        states = [state for state, area in areas.items() if area.intersects(square)]
        if not states:
            outside.append(t)
        for state in states:
            packages.setdefault(state, []).append(t)
    return packages, outside


@dataclass
class Package:
    """Retângulos em [lat mín, lon mín, lat máx, lon máx], a ordem do catálogo do Pardal.

    `bbox`: o da área que o pacote atende (o polígono da UF no IBGE; o Brasil, na base): é o que se usa para
    escolher o que baixar. `bbox_tiles`: o dos tiles do pacote. Em geral é maior (os tiles de 1° e 4° passam da
    divisa), mas não sempre: onde a UF não tem via, não há tile (a ilha da Trindade estende o bbox do ES e o da base
    até -29,29 de longitude; o extremo norte de AP, PA e RR também fica além dos tiles)."""
    name: str
    file: str
    size: int  # bytes do .tar.zst (no catálogo, a chave `bytes`)
    sha256: str
    tiles: int
    bytes_tiles: int
    bbox: List[float] = field(default_factory=list)
    bbox_tiles: List[float] = field(default_factory=list)


def _bbox_tiles(tiles: List[Tile]) -> List[float]:
    boxes = [t.bbox() for t in tiles]
    return [round(min(c[1] for c in boxes), 2), round(min(c[0] for c in boxes), 2),
            round(max(c[3] for c in boxes), 2), round(max(c[2] for c in boxes), 2)]


def polygon_bbox(geometry) -> List[float]:
    """Retângulo de uma geometria shapely, arredondado para fora em 2 casas (nunca menor que a geometria)."""
    lon0, lat0, lon1, lat1 = geometry.bounds
    return [math.floor(lat0 * 100) / 100, math.floor(lon0 * 100) / 100,
            math.ceil(lat1 * 100) / 100, math.ceil(lon1 * 100) / 100]


def write_package(name: str, tiles: List[Tile], tiles_dir: Path, dest: Path,
                  bbox: Optional[List[float]] = None) -> Package:
    """Grava o .tar.zst de um pacote em `dest`, de forma reproduzível (ordem fixa, datas zeradas): o mesmo conjunto
    de tiles gera sempre o mesmo arquivo, byte a byte (o zstd não guarda nome nem data). O tar aberto passa por uma
    pasta temporária ao lado e não fica."""
    import tempfile

    import zstandard

    tiles = sorted(tiles)
    bytes_tiles = 0
    with tempfile.TemporaryDirectory(prefix="andorinha-tar-", dir=dest.parent) as tmp:
        plain = Path(tmp) / "pacote.tar"
        with tarfile.open(plain, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for t in tiles:
                data = (tiles_dir / t.path()).read_bytes()
                bytes_tiles += len(data)
                info = tarfile.TarInfo(t.path())
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
        with open(plain, "rb") as src, open(dest, "wb") as out:
            zstandard.ZstdCompressor(level=config.ZSTD_LEVEL).copy_stream(src, out)
    tiles_box = _bbox_tiles(tiles)
    return Package(name, dest.name, dest.stat().st_size, file_hash(dest), len(tiles), bytes_tiles,
                   bbox if bbox is not None else tiles_box, tiles_box)


def extract_package(package: Path, dest: Path) -> None:
    """Extrai um pacote .tar.zst em `dest` (só tiles, com os caminhos relativos à pasta de tiles). Pacotes de uma
    mesma geração extraídos na mesma pasta formam os tiles do Brasil."""
    import zstandard

    with open(package, "rb") as f, zstandard.ZstdDecompressor().stream_reader(f) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            tar.extractall(dest, filter="data")


def clean_output(output: Path) -> None:
    """Apaga os pacotes, o pacotes.json, o catalogo.json e as medidas das rotas de referência da geração anterior: nada
    dela fica misturado com a nova."""
    for old in [*output.glob("andorinha-*.tar.gz"), *output.glob("andorinha-*.tar.zst"), output / "pacotes.json",
                output / "catalogo.json", output / MEASURES_FILE]:
        if old.exists():
            old.unlink()


def worker_count(packages: int, cpus: int, memory: Optional[int]) -> int:
    """Quantos pacotes gravar ao mesmo tempo: um por núcleo, até onde a memória livre dá (`memory`, em bytes; None quando
    não dá para saber) e nunca mais que os pacotes."""
    limits = [packages, cpus]
    if memory is not None:
        limits.append(memory // config.PACKAGE_WORKER_BYTES)
    return max(1, min(limits))


def generate(tiles_dir: Path, mesh: Path, output: Path, workers: int = config.PACKAGE_WORKERS) -> Dict[str, Package]:
    """Divide e grava todos os pacotes em `output`, um processo por pacote, no máximo `workers` ao mesmo tempo (0: o que a
    máquina comporta). Cada pacote é o mesmo `write_package` de sempre, inteiro num processo: os bytes não mudam com o
    número de processos. Falha se algum passar do limite do GitHub Releases."""
    output.mkdir(parents=True, exist_ok=True)
    from shapely.ops import unary_union

    sizes = {t: path.stat().st_size for t, path in list_tiles(tiles_dir)}
    tiles = list(sizes)
    polygons = state_polygons(mesh)
    packages, outside = distribute(tiles, polygons, config.STATE_MARGIN_DEG)
    boxes = {state: polygon_bbox(geom) for state, geom in polygons.items()}
    boxes["base"] = polygon_bbox(unary_union(list(polygons.values())))
    if outside:
        # Sobra do recorte do extrato além da margem (vias de países vizinhos, ilhas oceânicas fora da malha).
        print(f"[pacotes] {len(outside)} tiles fora de todas as UFs ficam de fora (ex.: {outside[0].path()})")
    names = ["base"] + sorted(k for k in packages if k != "base")
    workers = workers or worker_count(len(names), os.cpu_count() or 1, free_memory())
    print(f"[pacotes] {len(names)} pacotes, até {workers} ao mesmo tempo")
    out: Dict[str, Package] = {}
    # `spawn`, e não o `fork` do Linux: a geração já tem uma thread (run_record.py), e um fork com threads pode travar.
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        # Os maiores primeiro: SP e MG são um quarto do trabalho, e no fim da fila deixariam os outros núcleos parados.
        futures = [pool.submit(write_package, name, packages[name], tiles_dir, output / f"andorinha-{name}.tar.zst",
                               boxes[name])
                   for name in sorted(names, key=lambda name: -sum(sizes[t] for t in packages[name]))]
        try:
            for future in as_completed(futures):
                p = future.result()
                if p.size >= config.MAX_ASSET_BYTES:
                    raise RuntimeError(f"pacote {p.name} tem {p.size / 1e9:.2f} GB, acima do limite do GitHub Releases")
                print(f"[pacotes] {p.name:>4}: {p.tiles:5d} tiles, {p.bytes_tiles / 1e6:7.1f} MB -> "
                      f"{p.size / 1e6:7.1f} MB")
                out[p.name] = p
        except BaseException:  # um pacote falhou: os que ainda não começaram nem começam
            pool.shutdown(cancel_futures=True)
            raise
    return {name: out[name] for name in names}  # a ordem de sempre, e não a de quem terminou primeiro
