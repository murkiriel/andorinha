"""Os arquivos de apoio por UF: o contorno de cada município e os pesos do perfil de moto do município e do estado.

Para um leitor escolher o peso do costing `motorcycle`: o do município quando a viagem começa e termina no mesmo
município; o do estado quando todos os pontos estão no mesmo estado, em municípios diferentes. Cada UF
ganha um arquivo, `andorinha-municipios-<UF>.geojson.zst`, publicado ao lado dos pacotes de tiles e descrito no
catálogo. Fica FORA do `.tar.zst` da UF: quem lê os pacotes recusa um caminho que não seja de tile e confere a contagem
e o tamanho dos tiles, e um arquivo a mais quebraria a instalação de um leitor que já existe.

Três entradas, conferidas antes do extrato e dos tiles:
- a malha municipal do IBGE (config.IBGE_MUNICIPAL_MESH_COPY), cópia versionada no repositório: sha256 do conteúdo e a
  contagem de municípios;
- a tabela de pesos (config.MOTORCYCLE_WEIGHTS_COPY): sha256, contagem, valores no intervalo e códigos que existem na
  malha. A cópia do repositório é a SEMENTE: o gerador atualiza a tabela aos poucos (andorinha/weights_study.py e
  andorinha/weights_tables.py), e a de cada geração segue na release dela; a geração seguinte parte dessa, conferida
  pelo sha256 do catálogo publicado (andorinha/weights_tables.py), e só cai na semente quando a release não tem tabela;
- a tabela de pesos por estado (config.MOTORCYCLE_STATE_WEIGHTS_COPY): o mesmo, com uma linha para cada UF da malha.

Cada linha das tabelas diz com que geração de tiles, com que Valhalla e em que dia aquele município (ou estado) foi
calculado: as tabelas são refeitas aos pedaços, e o normal é um peso vir de tiles de uma geração anterior. O catálogo
resume isso por UF (`generations`), o log diz em uma linha (`weights_summary`), e só o que foge disso é aviso
(`weights_warnings`), sem parar a geração.

O arquivo de uma UF (GeoJSON, longitude primeiro, como manda o formato):

    {"type": "FeatureCollection",
     "andorinha": {"format_version": 1, "state": "GO",
                   "weights": {"costing": "motorcycle", "use_tolls": 1.0, "count": 246, "generations": [...]},
                   "state_weights": {"use_highways": 0.8, "use_trails": 0.4,
                                     "tiles_build_id": "2026-11-09-c17dff60", "valhalla_version": "3.9.1",
                                     "date": "2026-11-14"}},
     "features": [{"type": "Feature",
                   "properties": {"codarea": "5208707", "use_highways": 0.6, "use_trails": 0.4,
                                  "tiles_build_id": "2026-11-09-c17dff60", "valhalla_version": "3.9.1",
                                  "date": "2026-11-14"},
                   "geometry": {...}}, ...]}

`state_weights` é o peso do estado, com o mesmo costing e o mesmo `use_tolls` de `weights` (`null` só se a UF não
tiver peso, o que a conferência das cópias não deixa acontecer numa geração).
Município sem peso (sem amostra no estudo): as cinco chaves do peso vêm `null`, e o leitor usa o peso padrão dele. O
arquivo não leva o `build_id` da geração: com a mesma malha e a mesma tabela ele sai igual, byte a byte, de uma geração
para outra.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

from . import config
from .util import file_hash

FORMAT_VERSION = 1
FILE_NAME = "andorinha-municipios-{state}.geojson.zst"
FILE_GLOB = "andorinha-municipios-*.geojson.zst"
STALE_DAYS = 21  # toda semana um lote é refeito e entra na geração seguinte (7 dias): com 21, dois se perderam
INDEX_FILE = "municipios.json"  # o que a etapa `packages` gravou, para --from validate e --from catalog
WEIGHTS_FILE = config.MOTORCYCLE_WEIGHTS_COPY.name              # as tabelas de pesos que a geração usou, na release
STATE_WEIGHTS_FILE = config.MOTORCYCLE_STATE_WEIGHTS_COPY.name  # ao lado dos arquivos de apoio
# O que o estudo dos pesos devolve depois da publicação (job `weights`), como assets extras da MESMA release: as duas
# tabelas com o lote da semana refeito e um json pequeno que as descreve. A geração seguinte parte delas, se passarem
# nas conferências (andorinha/weights_tables.py).
NEXT_WEIGHTS_FILE = "pesos_moto_municipios.proximo.csv"
NEXT_STATE_WEIGHTS_FILE = "pesos_moto_estados.proximo.csv"
NEXT_MANIFEST_FILE = "pesos_proximo.json"
WEIGHTS_HEADER = ["codigo_ibge", "use_highways", "use_trails", "geracao_tiles", "versao_valhalla", "data_calculo"]
STATE_WEIGHTS_HEADER = ["codigo_ibge", "uf", "use_highways", "use_trails", "geracao_tiles", "versao_valhalla",
                        "data_calculo"]

_CODE = re.compile(r"^[0-9]{7}$")
_WEIGHT = re.compile(r"^(0\.[0-9]|1\.0)$")  # uma casa decimal, de 0.0 a 1.0: o que o estudo grava
_BUILD_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9a-f]{8}$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


@dataclass(frozen=True)
class Weight:
    """O peso de um município e com o que ele foi calculado."""
    use_highways: float
    use_trails: float
    tiles_build_id: str
    valhalla_version: str
    date: str


@dataclass(frozen=True)
class TableTexts:
    """O texto exato das duas tabelas de pesos que a geração usou e de onde vieram (para o log e o `geracao.json`).
    O sha256 que o catálogo publica é o destes bytes."""
    weights: str
    state_weights: str
    origin: str

    def digests(self) -> Tuple[str, str]:
        """(sha256 da tabela dos municípios, sha256 da dos estados)."""
        return (hashlib.sha256(self.weights.encode("utf-8")).hexdigest(),
                hashlib.sha256(self.state_weights.encode("utf-8")).hexdigest())


@dataclass
class Inputs:
    """As entradas, já conferidas."""
    mesh: Dict[str, dict]        # {código do município: geometria GeoJSON}
    weights: Dict[str, Weight]   # {código do município: peso}; os sem amostra ficam de fora
    state_weights: Dict[str, Weight] = field(default_factory=dict)  # {UF: peso do estado}
    tables: Optional[TableTexts] = None  # o texto das tabelas; com ele, a geração as grava em data/dist/


@dataclass
class MunicipalityFile:
    """O arquivo de apoio de uma UF, como vai para o catálogo."""
    state: str
    file: str
    size: int            # bytes do .geojson.zst (no catálogo, a chave `bytes`)
    sha256: str
    bytes_unpacked: int  # bytes do GeoJSON aberto
    municipalities: int
    weights: int         # quantos municípios da UF têm peso
    generations: List[dict] = field(default_factory=list)  # de que gerações de tiles vieram os pesos da UF
    state_weights: Optional[dict] = None  # o peso do estado e a origem dele, como no cabeçalho do arquivo


def state_of(code: str) -> Optional[str]:
    """A UF de um código de município do IBGE (os dois primeiros dígitos), ou None."""
    return config.IBGE_STATE_CODES.get(code[:2])


def states_of(codes: Iterable[str]) -> Set[str]:
    """As UFs dos municípios de uma malha já conferida (`mesh_problem`: todo código tem UF)."""
    return {config.IBGE_STATE_CODES[code[:2]] for code in codes}


def mesh_problem(body: bytes) -> Optional[str]:
    """O que há de errado com a malha municipal (o GeoJSON aberto), ou None se ela tem os config.MUNICIPALITY_COUNT
    municípios, cada um com código de 7 dígitos de uma UF conhecida e um polígono, e nenhuma UF vazia.

    Uma API pode responder 200 com uma página de erro, ou com a malha de outro recorte: ao trocar a cópia, isto barra."""
    try:
        gj = json.loads(body.decode("utf-8"))
    except ValueError as e:
        return f"não é JSON ({e.__class__.__name__})"
    features = gj.get("features") if isinstance(gj, dict) else None
    if not isinstance(features, list):
        return "sem a lista `features`"
    codes = set()
    for f in features:
        code = str(((f.get("properties") or {}) if isinstance(f, dict) else {}).get("codarea"))
        if not _CODE.match(code) or state_of(code) is None:
            return f"código de município inesperado: {code}"
        if code in codes:
            return f"município repetido: {code}"
        geometry = f.get("geometry")
        if not isinstance(geometry, dict) or geometry.get("type") not in ("Polygon", "MultiPolygon") \
                or not geometry.get("coordinates"):
            return f"município {code} sem polígono"
        codes.add(code)
    if len(codes) != config.MUNICIPALITY_COUNT:
        return f"{len(codes)} municípios; o config espera {config.MUNICIPALITY_COUNT}"
    missing = sorted(set(config.STATES) - states_of(codes))
    return f"faltam as UFs {', '.join(missing)}" if missing else None


def load_mesh() -> Dict[str, dict]:
    """{código: geometria} da cópia versionada da malha municipal, conferida pelo sha256 do conteúdo e por
    `mesh_problem`. Nada é baixado: a API do IBGE não responde aos executores do Actions."""
    copy = config.IBGE_MUNICIPAL_MESH_COPY
    try:
        body = gzip.decompress(copy.read_bytes())
    except (OSError, EOFError) as e:
        raise RuntimeError(f"a malha municipal em {copy.name} não abre ({e.__class__.__name__}: {e})") from e
    sha256 = hashlib.sha256(body).hexdigest()
    if sha256 != config.IBGE_MUNICIPAL_MESH_COPY_SHA256:
        raise RuntimeError(f"{copy.name} mudou (sha256 do conteúdo {sha256}, o config espera "
                           f"{config.IBGE_MUNICIPAL_MESH_COPY_SHA256}): confira a malha nova e atualize o "
                           "IBGE_MUNICIPAL_MESH_COPY_SHA256")
    problem = mesh_problem(body)
    if problem is not None:
        raise RuntimeError(f"a malha municipal em {copy.name} não serve ({problem})")
    return {f["properties"]["codarea"]: f["geometry"] for f in json.loads(body.decode("utf-8"))["features"]}


def parse_weights(text: str, known_codes) -> Dict[str, Weight]:
    """A tabela de pesos (`;`, uma linha por município). Levanta ValueError no primeiro problema: cabeçalho, linha
    malformada, código repetido ou que não está na malha, peso fora de 0 a 1 (use_trails acima do teto do estudo),
    geração, versão ou data fora do formato."""
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    if not rows or rows[0] != WEIGHTS_HEADER:
        raise ValueError(f"cabeçalho inesperado: {rows[0] if rows else '(vazio)'}")
    out: Dict[str, Weight] = {}
    for number, row in enumerate(rows[1:], start=2):
        if len(row) != len(WEIGHTS_HEADER):
            raise ValueError(f"linha {number}: {len(row)} colunas")
        code, highways, trails, tiles, version, date = row
        if code in out:
            raise ValueError(f"linha {number}: município repetido ({code})")
        if code not in known_codes:
            raise ValueError(f"linha {number}: o município {code} não está na malha")
        out[code] = _checked_weight(number, highways, trails, tiles, version, date)
    return out


def load_weights(known_codes) -> Dict[str, Weight]:
    """{código: peso} da cópia versionada da tabela, conferida pelo sha256, pela contagem e por `parse_weights`."""
    copy = config.MOTORCYCLE_WEIGHTS_COPY
    try:
        sha256 = file_hash(copy, "sha256")
        text = copy.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise RuntimeError(f"a tabela de pesos em {copy.name} não abre ({e.__class__.__name__}: {e})") from e
    if sha256 != config.MOTORCYCLE_WEIGHTS_SHA256:
        raise RuntimeError(f"{copy.name} mudou (sha256 {sha256}, o config espera {config.MOTORCYCLE_WEIGHTS_SHA256}): "
                           "confira a tabela nova e atualize o MOTORCYCLE_WEIGHTS_SHA256 e o MOTORCYCLE_WEIGHTS_ROWS")
    try:
        weights = parse_weights(text, known_codes)
    except ValueError as e:
        raise RuntimeError(f"a tabela de pesos em {copy.name} não serve ({e})") from e
    if len(weights) != config.MOTORCYCLE_WEIGHTS_ROWS:
        raise RuntimeError(f"a tabela de pesos em {copy.name} tem {len(weights)} municípios; o config espera "
                           f"{config.MOTORCYCLE_WEIGHTS_ROWS}")
    return weights


def _is_day(text: str) -> bool:
    """AAAA-MM-DD de um dia que existe: o formato sozinho deixa passar 2026-11-31."""
    try:
        return bool(_DATE.match(text) and date.fromisoformat(text))
    except ValueError:
        return False


def _checked_weight(number: int, highways: str, trails: str, tiles: str, version: str, day: str) -> Weight:
    if not _WEIGHT.match(highways) or not _WEIGHT.match(trails):
        raise ValueError(f"linha {number}: peso fora de 0.0 a 1.0 com uma casa ({highways}, {trails})")
    if float(trails) > config.MOTORCYCLE_WEIGHTS_MAX_USE_TRAILS:
        raise ValueError(f"linha {number}: use_trails {trails} acima do teto "
                         f"{config.MOTORCYCLE_WEIGHTS_MAX_USE_TRAILS}")
    if not _BUILD_ID.match(tiles) or not _VERSION.match(version) or not _is_day(day):
        raise ValueError(f"linha {number}: geração, versão ou data fora do formato ({tiles}, {version}, {day})")
    return Weight(float(highways), float(trails), tiles, version, day)


def parse_state_weights(text: str) -> Dict[str, Weight]:
    """A tabela de pesos por estado (`;`, uma linha por UF) -> {UF: peso}. Levanta ValueError no primeiro problema:
    cabeçalho, linha malformada, código que não é o da sigla, UF repetida, peso, geração, versão ou data inválidos."""
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    if not rows or rows[0] != STATE_WEIGHTS_HEADER:
        raise ValueError(f"cabeçalho inesperado: {rows[0] if rows else '(vazio)'}")
    out: Dict[str, Weight] = {}
    for number, row in enumerate(rows[1:], start=2):
        if len(row) != len(STATE_WEIGHTS_HEADER):
            raise ValueError(f"linha {number}: {len(row)} colunas")
        code, state, highways, trails, tiles, version, date = row
        if config.IBGE_STATE_CODES.get(code) != state:
            raise ValueError(f"linha {number}: o código {code} não é o da UF {state}")
        if state in out:
            raise ValueError(f"linha {number}: UF repetida ({state})")
        out[state] = _checked_weight(number, highways, trails, tiles, version, date)
    return out


def load_state_weights(states) -> Dict[str, Weight]:
    """{UF: peso} da cópia versionada da tabela por estado, conferida pelo sha256, pela contagem e por ter uma linha
    para cada UF de `states` (as da malha), nem mais nem menos."""
    copy = config.MOTORCYCLE_STATE_WEIGHTS_COPY
    try:
        sha256 = file_hash(copy, "sha256")
        text = copy.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise RuntimeError(f"a tabela de pesos por estado em {copy.name} não abre ({e.__class__.__name__}: {e})") from e
    if sha256 != config.MOTORCYCLE_STATE_WEIGHTS_SHA256:
        raise RuntimeError(f"{copy.name} mudou (sha256 {sha256}, o config espera "
                           f"{config.MOTORCYCLE_STATE_WEIGHTS_SHA256}): confira a tabela nova e atualize o "
                           "MOTORCYCLE_STATE_WEIGHTS_SHA256")
    try:
        weights = parse_state_weights(text)
    except ValueError as e:
        raise RuntimeError(f"a tabela de pesos por estado em {copy.name} não serve ({e})") from e
    if len(weights) != config.MOTORCYCLE_STATE_WEIGHTS_ROWS:
        raise RuntimeError(f"a tabela de pesos por estado em {copy.name} tem {len(weights)} UFs; o config espera "
                           f"{config.MOTORCYCLE_STATE_WEIGHTS_ROWS}")
    if set(weights) != set(states):
        different = sorted(set(weights) ^ set(states))
        raise RuntimeError(f"a tabela de pesos por estado em {copy.name} não tem uma linha para cada UF da malha "
                           f"({', '.join(different)})")
    return weights


def check() -> Inputs:
    """Confere as cópias e devolve o conteúdo. Vem antes do extrato e dos tiles: uma cópia que não serve para a
    geração em segundos."""
    mesh = load_mesh()
    print(f"[ibge] malha municipal: {config.IBGE_MUNICIPAL_MESH_COPY.name}, {len(mesh)} municípios, sha256 confere")
    weights = load_weights(mesh)
    print(f"[pesos] {config.MOTORCYCLE_WEIGHTS_COPY.name}: {len(weights)} municípios com peso, "
          f"{len(mesh) - len(weights)} sem, sha256 confere")
    state_weights = load_state_weights(states_of(mesh))
    print(f"[pesos] {config.MOTORCYCLE_STATE_WEIGHTS_COPY.name}: {len(state_weights)} UFs com peso, sha256 confere")
    return Inputs(mesh, weights, state_weights)


def generations(weights) -> List[dict]:
    """De que gerações de tiles vieram os pesos dados: uma entrada por (geração, Valhalla, dia), com a contagem, em
    ordem."""
    counts: Dict[tuple, int] = {}
    for w in weights:
        key = (w.tiles_build_id, w.valhalla_version, w.date)
        counts[key] = counts.get(key, 0) + 1
    return [{"tiles_build_id": tiles, "valhalla_version": version, "date": date, "count": count}
            for (tiles, version, date), count in sorted(counts.items())]


def by_state(inputs: Inputs) -> Dict[str, List[str]]:
    """{UF: códigos dos municípios dela, em ordem}, pelos dois primeiros dígitos do código do IBGE."""
    out: Dict[str, List[str]] = {state: [] for state in sorted(config.STATES)}
    for code in sorted(inputs.mesh):
        out[config.IBGE_STATE_CODES[code[:2]]].append(code)
    return out


def _feature(code: str, geometry: dict, weight: Optional[Weight]) -> dict:
    properties = {"codarea": code,
                  "use_highways": weight.use_highways if weight else None,
                  "use_trails": weight.use_trails if weight else None,
                  "tiles_build_id": weight.tiles_build_id if weight else None,
                  "valhalla_version": weight.valhalla_version if weight else None,
                  "date": weight.date if weight else None}
    return {"type": "Feature", "properties": properties, "geometry": geometry}


def state_weights_entry(weight: Optional[Weight]) -> Optional[dict]:
    """O peso de um estado como vai no cabeçalho do arquivo e no catálogo; None se a UF não tem."""
    if weight is None:
        return None
    return {"use_highways": weight.use_highways, "use_trails": weight.use_trails,
            "tiles_build_id": weight.tiles_build_id, "valhalla_version": weight.valhalla_version, "date": weight.date}


def state_document(state: str, codes: List[str], inputs: Inputs) -> dict:
    """O GeoJSON de uma UF: o peso do estado no cabeçalho e os municípios dela em ordem de código, cada um com o peso
    e a origem do peso."""
    with_weight = [inputs.weights[code] for code in codes if code in inputs.weights]
    return {
        "type": "FeatureCollection",
        "andorinha": {
            "format_version": FORMAT_VERSION,
            "state": state,
            "weights": {"costing": config.MOTORCYCLE_WEIGHTS_COSTING, "use_tolls": config.MOTORCYCLE_WEIGHTS_USE_TOLLS,
                        "count": len(with_weight), "generations": generations(with_weight)},
            "state_weights": state_weights_entry(inputs.state_weights.get(state)),
        },
        "features": [_feature(code, inputs.mesh[code], inputs.weights.get(code)) for code in codes],
    }


def encode(document: dict) -> bytes:
    """O GeoJSON em bytes, sempre igual para o mesmo conteúdo (sem espaços, na ordem das chaves do documento)."""
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_state_file(state: str, codes: List[str], inputs: Inputs, output: Path) -> MunicipalityFile:
    """Grava o arquivo de uma UF em `output` (zstd no nível dos pacotes, um quadro só com o tamanho no cabeçalho) e
    lê de volta o que gravou."""
    import zstandard

    document = state_document(state, codes, inputs)
    body = encode(document)
    dest = output / FILE_NAME.format(state=state)
    dest.write_bytes(zstandard.ZstdCompressor(level=config.ZSTD_LEVEL).compress(body))
    if zstandard.ZstdDecompressor().decompress(dest.read_bytes()) != body:
        raise RuntimeError(f"{dest.name} não abre de volta igual ao que foi gravado")
    weights = document["andorinha"]["weights"]
    return MunicipalityFile(state, dest.name, dest.stat().st_size, file_hash(dest), len(body), len(codes),
                            weights["count"], weights["generations"], document["andorinha"]["state_weights"])


def clean_output(output: Path) -> None:
    """Apaga os arquivos de apoio, as tabelas de pesos e o índice da geração anterior."""
    for old in [*output.glob(FILE_GLOB), output / INDEX_FILE, output / WEIGHTS_FILE, output / STATE_WEIGHTS_FILE]:
        if old.exists():
            old.unlink()


def write_tables(tables: TableTexts, output: Path) -> None:
    """Grava as duas tabelas de pesos em `output`, byte a byte como foram lidas (LF): o sha256 do catálogo é o delas."""
    (output / WEIGHTS_FILE).write_bytes(tables.weights.encode("utf-8"))
    (output / STATE_WEIGHTS_FILE).write_bytes(tables.state_weights.encode("utf-8"))


def table_digests(output: Path) -> Optional[Tuple[str, str]]:
    """(sha256 da tabela dos municípios, sha256 da dos estados) das cópias gravadas em `output`, ou None se a geração
    não as gravou (então valem as da semente, config.MOTORCYCLE_WEIGHTS_SHA256)."""
    files = (output / WEIGHTS_FILE, output / STATE_WEIGHTS_FILE)
    if not all(f.is_file() for f in files):
        return None
    return file_hash(files[0]), file_hash(files[1])


def generate(inputs: Inputs, output: Path) -> Dict[str, MunicipalityFile]:
    """Grava o arquivo de apoio de cada UF em `output`, o índice deles (INDEX_FILE) e, quando as entradas trazem o
    texto delas, as duas tabelas de pesos (vão para a release: a geração seguinte parte delas)."""
    output.mkdir(parents=True, exist_ok=True)
    clean_output(output)
    if inputs.tables is not None:
        write_tables(inputs.tables, output)
    out: Dict[str, MunicipalityFile] = {}
    for state, codes in by_state(inputs).items():
        f = write_state_file(state, codes, inputs, output)
        print(f"[municípios] {state}: {f.municipalities:4d} municípios, {f.weights:4d} com peso, "
              f"{f.bytes_unpacked / 1e3:7.1f} kB -> {f.size / 1e3:6.1f} kB")
        out[state] = f
    save_index(out, output)
    total = sum(f.size for f in out.values())
    print(f"[municípios] {len(out)} arquivos, {sum(f.municipalities for f in out.values())} municípios, "
          f"{total / 1e6:.2f} MB compactados")
    return out


def save_index(files: Dict[str, MunicipalityFile], output: Path) -> None:
    (output / INDEX_FILE).write_text(json.dumps({k: vars(v) for k, v in files.items()}, indent=2), encoding="utf-8")


def load_index(output: Path) -> Dict[str, MunicipalityFile]:
    data = json.loads((output / INDEX_FILE).read_text(encoding="utf-8"))
    return {k: MunicipalityFile(**v) for k, v in data.items()}


def all_generations(files: Dict[str, MunicipalityFile]) -> List[dict]:
    """O resumo do país: as gerações dos pesos de todas as UFs, somadas."""
    counts: Dict[tuple, int] = {}
    for f in files.values():
        for g in f.generations:
            key = (g["tiles_build_id"], g["valhalla_version"], g["date"])
            counts[key] = counts.get(key, 0) + g["count"]
    return [{"tiles_build_id": tiles, "valhalla_version": version, "date": date, "count": count}
            for (tiles, version, date), count in sorted(counts.items())]


def all_state_generations(files: Dict[str, MunicipalityFile]) -> List[dict]:
    """O resumo do país para os pesos por estado: uma entrada por (geração, Valhalla, dia), com quantas UFs."""
    counts: Dict[tuple, int] = {}
    for f in files.values():
        if f.state_weights:
            w = f.state_weights
            key = (w["tiles_build_id"], w["valhalla_version"], w["date"])
            counts[key] = counts.get(key, 0) + 1
    return [{"tiles_build_id": tiles, "valhalla_version": version, "date": date, "count": count}
            for (tiles, version, date), count in sorted(counts.items())]


def same_generation(generations_: List[dict], build_id: str) -> bool:
    """Todos os pesos foram calculados com os tiles da geração `build_id`? (Sem peso nenhum: sim.)"""
    return all(g["tiles_build_id"] == build_id for g in generations_)


def _span(generations_: List[dict]) -> str:
    """"5.565 de 2026-11-14 a 2026-12-13": quantos pesos, e do dia mais velho ao mais novo."""
    count = f"{sum(g['count'] for g in generations_):,}".replace(",", ".")
    dates = sorted(g["date"] for g in generations_)
    return f"{count} de {dates[0]}" + (f" a {dates[-1]}" if dates[-1] != dates[0] else "") if dates else "0"


def weights_summary(files: Dict[str, MunicipalityFile]) -> str:
    """Os pesos desta geração em uma linha, para o log. O normal é virem de tiles de gerações anteriores (cada uma refaz
    um lote, que só entra na seguinte): não é aviso, e o detalhe, por UF, fica no catálogo."""
    return (f"pesos da moto calculados em gerações anteriores: municípios, {_span(all_generations(files))}; estados, "
            f"{_span(all_state_generations(files))}")


def weights_warnings(files: Dict[str, MunicipalityFile], valhalla_version: str, today: str) -> List[str]:
    """O que não é normal nos pesos em `today` (AAAA-MM-DD): calculados com outro Valhalla que o dos tiles, ou sem
    nenhum lote novo há `STALE_DAYS` dias ou mais. Não é motivo para parar."""
    notes = []
    for what, generations_ in (("municípios", all_generations(files)), ("estados", all_state_generations(files))):
        for version in sorted({g["valhalla_version"] for g in generations_} - {valhalla_version}):
            count = sum(g["count"] for g in generations_ if g["valhalla_version"] == version)
            notes.append(f"pesos de {count} {what} calculados com o Valhalla {version}; os tiles desta geração são do "
                         f"{valhalla_version}")
        newest = max((g["date"] for g in generations_), default=today)
        if date.fromisoformat(today) - date.fromisoformat(newest) >= timedelta(days=STALE_DAYS):
            notes.append(f"os pesos dos {what} não são refeitos desde {newest}: o estudo semanal deixou de entrar nas "
                         "gerações (ver a issue \"Estudo dos pesos falhando\" e as tabelas .proximo da release)")
    return notes
