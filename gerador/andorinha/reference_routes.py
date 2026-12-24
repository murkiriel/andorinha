"""Rotas de referência: pares fixos pelo Brasil, medidos a cada geração com o perfil de moto de quem usa os pacotes.

A validação (andorinha/validation.py) prova que os pacotes separados dão a mesma rota que o Brasil inteiro. Ela não vê
quando o Brasil inteiro piorou: uma pista marcada como em obra, uma balsa apagada, um limite de velocidade trocado em
500 km de rodovia. Estas rotas veem. `rotas_referencia.json` guarda, para cada par e em cada sentido, a distância, o
tempo, o pedágio, a balsa e a terra medidos numa geração conferida; cada geração nova é medida do mesmo jeito e comparada
com esses valores (as faixas de `RANGES`) e com os da geração publicada, que os traz na release (`MEASURES_FILE`).

O mapa muda de verdade, então sair da faixa só avisa: no log, nas `notes` do geracao.json e, com a geração publicada, na
issue "Rotas de referência fora da faixa" (scripts/watch.py), até alguém conferir o mapa e aceitar o valor novo
(`python scripts/routes.py accept`). A geração só para no que é quebra clara (`judge`): um sentido que tinha rota ficou
sem, ou pares demais mudaram ao mesmo tempo. O que para é a diferença para a geração publicada, quando ela tem as medidas:
uma quebra aceita uma vez (config.ACCEPT_ROUTES) não para as gerações seguintes.

Os dois sentidos são medidos porque o defeito pode ser de um só. Exemplo real, a obra da BR-163 em Sinop: no
OpenStreetMap ora uma pista, ora a outra virou `highway=construction`, com o desvio por uma rua secundária, que em viagem
longa o motor não olha no meio do caminho. Cuiabá -> Santarém saía com 2.600 km em vez de 1.770 nas gerações de
2026-11-15 e 2026-12-13; Santarém -> Cuiabá, nas de 2026-12-13 e 2026-12-20.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from . import config, engine, net

REFERENCE_FILE = config.GENERATOR_DIR / "rotas_referencia.json"
MEASURES_FILE = "rotas_medidas.json"  # as medidas de uma geração, em data/dist/ e na release dela
FORMAT_VERSION = 1
DIRECTIONS = {"there": "ida", "back": "volta"}


@dataclass(frozen=True)
class Range:
    """Quanto uma medida pode se afastar do valor esperado: `ratio` dele, e no mínimo `floor`. Sem `ratio`, qualquer
    valor serve. Com `presence`, aparecer onde não havia ou sumir de onde havia já é fora da faixa."""
    label: str
    ratio: Optional[float]
    floor: float = 0.0
    presence: bool = False


# De 2026-11-15 a 2026-12-20 (cinco semanas), 62 pares medidos em três gerações: a mediana da mudança foi zero, e só
# saíram destas faixas os dois que mudaram de verdade (Sinop, no texto acima, e a BR-277, que ganhou 54 minutos quando
# os limites passaram de 110 para 80 km/h no OpenStreetMap). O pedágio só conta por existir ou não: os quilômetros dele
# são os das vias marcadas com `toll`, uma marcação que muda sem a praça mudar.
RANGES = {
    "km": Range("distância", 0.05, 1.0),
    "minutes": Range("tempo", 0.10, 3.0),
    "toll_km": Range("pedágio", None, presence=True),
    "ferry_km": Range("balsa", 0.30, 1.0, presence=True),
    "unpaved_km": Range("terra", 0.30, 2.0),
    "street_km": Range("via", 0.30, 1.0),
}

# Quebra clara: tantos pares com a distância tão fora ao mesmo tempo (o mapa muda um lugar por vez, e os pares não
# dividem o mesmo trecho), ou mais que esta fração dos pares fora de alguma faixa, que aí é a geração e não o mapa.
BREAK_KM_RATIO = 0.30
BREAK_KM_PAIRS = 3
BREAK_SHARE = 0.5


@dataclass(frozen=True)
class Measure:
    """Um sentido de um par, medido. As quatro últimas vêm do rastro da rota e ficam None se ele falhar; `street_km` só
    existe nos pares que vigiam uma via pelo nome."""
    km: float
    minutes: float
    toll_km: Optional[float] = None
    ferry_km: Optional[float] = None
    unpaved_km: Optional[float] = None
    street_km: Optional[float] = None


Result = Union[Measure, str]  # a medida, ou o que o motor disse ao não achar rota
Measures = Dict[str, Dict[str, Result]]  # {id do par: {sentido: resultado}}


@dataclass(frozen=True)
class Pair:
    """Um par de `rotas_referencia.json`. `states`: da UF do primeiro ponto à do último. `time`: a hora local do pedido,
    para as proibições com horário. `street`: um texto do nome das vias que `street_km` soma. `one_way`: só a ida."""
    id: str
    name: str
    states: Tuple[str, ...]
    why: str
    points: Tuple[Tuple[float, float], ...]
    time: Optional[str] = None
    street: Optional[str] = None
    one_way: bool = False
    expected: Dict[str, Measure] = field(default_factory=dict)

    def directions(self) -> Tuple[str, ...]:
        return ("there",) if self.one_way else tuple(DIRECTIONS)


@dataclass(frozen=True)
class Book:
    """O arquivo de referência: o perfil dos pedidos, a geração em que os valores foram medidos e os pares."""
    profile: Dict[str, Any]
    build_id: str
    pairs: Tuple[Pair, ...]


# ---------------------------------------------------------------------------------------------------------------------
# O arquivo de referência.

def _measure(values: Mapping[str, Any]) -> Measure:
    return Measure(values["km"], values["minutes"], values.get("toll_km"), values.get("ferry_km"),
                   values.get("unpaved_km"), values.get("street_km"))


def _values(measure: Measure) -> Dict[str, float]:
    return {name: value for name, value in asdict(measure).items() if value is not None}


def parse(text: str) -> Book:
    data = json.loads(text)
    if data["format_version"] != FORMAT_VERSION:
        raise ValueError(f"rotas de referência no formato {data['format_version']}; o gerador lê o {FORMAT_VERSION}")
    pairs = tuple(Pair(id=p["id"], name=p["name"], states=tuple(p["states"]), why=p["why"],
                       points=tuple((lat, lon) for lat, lon in p["points"]), time=p.get("time"),
                       street=p.get("street"), one_way=p.get("one_way", False),
                       expected={d: _measure(p[d]) for d in DIRECTIONS if p.get(d)})
                  for p in data["pairs"])
    if len({p.id for p in pairs}) != len(pairs):
        raise ValueError("rotas de referência com id repetido")
    return Book(data["profile"], data["build_id"], pairs)


def load(path: Path = REFERENCE_FILE) -> Book:
    return parse(path.read_text(encoding="utf-8"))


def _pair_json(pair: Pair) -> Dict[str, Any]:
    out: Dict[str, Any] = {"id": pair.id, "name": pair.name, "states": list(pair.states), "why": pair.why,
                           "points": [list(p) for p in pair.points]}
    if pair.time:
        out["time"] = pair.time
    if pair.street:
        out["street"] = pair.street
    if pair.one_way:
        out["one_way"] = True
    out.update({d: _values(pair.expected[d]) for d in pair.directions() if d in pair.expected})
    return out


def dump(book: Book) -> str:
    """O arquivo de referência em texto, com um campo por linha em cada par, para o diff mostrar o que mudou."""
    def line(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    pairs = [",\n".join(f"     {line(key)}: {line(value)}" for key, value in _pair_json(p).items()) for p in book.pairs]
    head = {"format_version": FORMAT_VERSION, "build_id": book.build_id, "profile": book.profile}
    body = ",\n".join("    {" + text.lstrip() + "}" for text in pairs)
    return ("{\n" + "".join(f"  {line(key)}: {line(value)},\n" for key, value in head.items())
            + '  "pairs": [\n' + body + "\n  ]\n}\n")


def accept(book: Book, measured: Measures, build_id: str, only: Optional[Iterable[str]] = None) -> Book:
    """A referência com os valores medidos numa geração no lugar dos antigos, em todos os pares ou só nos de `only`.
    Sentido sem rota fica como estava: não dá para aceitar uma rota que não existe."""
    wanted = {p.id for p in book.pairs} if only is None else set(only)
    unknown = wanted - {p.id for p in book.pairs}
    if unknown:
        raise ValueError(f"par desconhecido: {', '.join(sorted(unknown))}")
    pairs = []
    for pair in book.pairs:
        new = measured.get(pair.id, {}) if pair.id in wanted else {}
        fresh = {d: m for d, m in new.items() if isinstance(m, Measure)}
        pairs.append(replace(pair, expected={**pair.expected, **fresh}))
    return replace(book, pairs=tuple(pairs), build_id=build_id if only is None else book.build_id)


# ---------------------------------------------------------------------------------------------------------------------
# A medição.

def request(pair: Pair, profile: Mapping[str, Any], direction: str) -> Dict[str, Any]:
    """O pedido de rota, como o de quem usa os pacotes: o costing e os pesos do perfil e uma hora fixa em todo o caminho
    (`date_time` do tipo 3), com que o motor respeita as proibições que têm horário."""
    points = pair.points if direction == "there" else pair.points[::-1]
    return {"locations": [{"lat": lat, "lon": lon} for lat, lon in points], **_costing(profile),
            "date_time": {"type": 3, "value": pair.time or profile["time"]}}


def _costing(profile: Mapping[str, Any]) -> Dict[str, Any]:
    return {"costing": profile["costing"], "costing_options": {profile["costing"]: profile["options"]},
            "directions_options": {"units": "kilometers"}}


def decode(shape: str) -> List[Tuple[float, float]]:
    """Os pontos (lat, lon) do traçado que o Valhalla devolve (polyline com seis casas)."""
    points, position, last = [], 0, [0, 0]
    while position < len(shape):
        for axis in (0, 1):
            value = shift = 0
            while True:
                byte = ord(shape[position]) - 63
                position += 1
                value |= (byte & 31) << shift
                shift += 5
                if byte < 32:
                    break
            last[axis] += ~(value >> 1) if value & 1 else value >> 1
        points.append((last[0] / 1e6, last[1] / 1e6))
    return points


def _edges(actor: Any, shape: str, profile: Mapping[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """As vias por onde a rota passa, ou None. O rastro exato falha quando a rota começa ou termina num pedacinho de
    aresta (o centro de Fortaleza, em 2026-12); sem o ponto da ponta, alguns metros a menos, ele passa."""
    points = [{"lat": lat, "lon": lon} for lat, lon in decode(shape)]
    for path in ({"encoded_polyline": shape}, {"shape": points[1:]}, {"shape": points[:-1]}, {"shape": points[1:-1]}):
        try:
            return json.loads(actor.trace_attributes(json.dumps({
                **path, "shape_match": "edge_walk", **_costing(profile),
                "filters": {"action": "include", "attributes": ["edge.length", "edge.toll", "edge.use", "edge.unpaved",
                                                                "edge.names"]}})))["edges"]
        except RuntimeError:
            continue
    return None


def measure(actor: Any, pair: Pair, profile: Mapping[str, Any], direction: str) -> Result:
    try:
        trip = json.loads(actor.route(json.dumps(request(pair, profile, direction))))["trip"]
    except RuntimeError as e:
        return str(e) or e.__class__.__name__
    km, minutes = round(trip["summary"]["length"], 2), round(trip["summary"]["time"] / 60, 1)
    edges = _edges(actor, trip["legs"][0]["shape"], profile)
    if edges is None:
        return Measure(km, minutes)

    def total(wanted: Callable[[Dict[str, Any]], bool]) -> float:
        return round(sum(e["length"] for e in edges if wanted(e)), 2)

    street = pair.street
    return Measure(km, minutes, toll_km=total(lambda e: bool(e.get("toll"))),
                   ferry_km=total(lambda e: e.get("use") in ("ferry", "rail_ferry")),
                   unpaved_km=total(lambda e: bool(e.get("unpaved"))),
                   street_km=total(lambda e: any(street in n for n in e.get("names", []))) if street else None)


def measure_all(tiles_dir: Path, book: Book) -> Measures:
    """Todos os pares, nos sentidos de cada um, sobre os tiles do Brasil."""
    def task() -> Measures:
        actor = engine.actor(tiles_dir, engine.TRACE_CONFIG)
        return {pair.id: {d: measure(actor, pair, book.profile, d) for d in pair.directions()} for pair in book.pairs}
    return engine.with_trace_stack(task)


# ---------------------------------------------------------------------------------------------------------------------
# As medidas de uma geração, em arquivo: sobem na release, e a geração seguinte compara com elas.

def _same_request(pair: Pair) -> Dict[str, Any]:
    """O que tem de ser igual para duas medidas de um par serem comparáveis."""
    return {"points": [list(p) for p in pair.points], "time": pair.time, "street": pair.street}


def measures_json(book: Book, measured: Measures, osm_timestamp: str) -> str:
    pairs = {pair.id: {**_same_request(pair),
                       **{d: r if isinstance(r, str) else _values(r) for d, r in measured[pair.id].items()}}
             for pair in book.pairs}
    return json.dumps({"format_version": FORMAT_VERSION, "valhalla_version": config.VALHALLA_VERSION,
                       "osm_timestamp": osm_timestamp, "profile": book.profile, "pairs": pairs},
                      ensure_ascii=False, indent=1) + "\n"


def read_measures(text: str, book: Book) -> Measures:
    """As medidas de um arquivo de `measures_json` que se comparam com as de agora: do mesmo motor e do mesmo perfil, e
    só os pares que continuam com os mesmos pontos, hora e via vigiada."""
    data = json.loads(text)
    if (data.get("format_version"), data.get("valhalla_version"), data.get("profile")) != (
            FORMAT_VERSION, config.VALHALLA_VERSION, book.profile):
        return {}
    out: Measures = {}
    for pair in book.pairs:
        entry = data["pairs"].get(pair.id)
        if entry and {key: entry.get(key) for key in _same_request(pair)} == _same_request(pair):
            out[pair.id] = {d: entry[d] if isinstance(entry[d], str) else _measure(entry[d])
                            for d in pair.directions() if d in entry}
    return out


Fetch = Callable[[str], str]


def published(catalog: Path, book: Book, fetch: Fetch = net.fetch_text) -> Tuple[Measures, Optional[str]]:
    """(as medidas da geração publicada, aviso). Vazio sem aviso quando a release não as tem (é de antes delas); com
    aviso, quando a rede ou o arquivo falhou. Nunca levanta: sem elas a comparação é só com a referência."""
    try:
        url = json.loads(catalog.read_text(encoding="utf-8"))["release_url"]
        return read_measures(fetch(url + MEASURES_FILE), book), None
    except (FileNotFoundError, net.PermanentError):
        return {}, None
    except (net.DownloadError, ValueError, KeyError, TypeError, AttributeError) as e:
        return {}, f"sem as medidas da geração publicada ({e.__class__.__name__}: {e})"


# ---------------------------------------------------------------------------------------------------------------------
# O julgamento.

def _number(value: float, digits: int = 1) -> str:
    return f"{value:,.{digits}f}".translate(str.maketrans(",.", ".,"))


def show(quantity: str, value: float) -> str:
    """Uma medida para ler: 36h23 ou 1.770,4 km."""
    if quantity == "minutes":
        return f"{round(value) // 60}h{round(value) % 60:02d}"
    return f"{_number(value)} km"


def out_of_range(expected: Measure, now: Measure) -> List[str]:
    """As medidas de `now` fora da faixa em volta de `expected`; as que faltam de um dos lados não contam."""
    out = []
    for quantity, allowed in RANGES.items():
        before, value = getattr(expected, quantity), getattr(now, quantity)
        if before is None or value is None:
            continue
        if allowed.presence and (before > 0) != (value > 0):
            out.append(quantity)
        elif allowed.ratio is not None and abs(value - before) > max(allowed.floor, allowed.ratio * before):
            out.append(quantity)
    return out


@dataclass
class Verdict:
    """`breaks` para a geração; `warnings` só avisa. `pairs`: os ids dos pares com aviso ou sem rota, que o `accept
    --only` pede."""
    breaks: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    pairs: List[str] = field(default_factory=list)


def _changes(pair: Pair, quantities: Sequence[str], now: Measure, reference: Measure,
             before: Optional[Measure]) -> str:
    parts = []
    for quantity in quantities:
        label = RANGES[quantity].label + (f' "{pair.street}"' if quantity == "street_km" else "")
        origin = f"referência {show(quantity, getattr(reference, quantity) or 0)}"
        if before is not None:
            origin += f", geração publicada {show(quantity, getattr(before, quantity) or 0)}"
        parts.append(f"{label} {show(quantity, getattr(now, quantity))} ({origin})")
    return "; ".join(parts)


def judge(book: Book, measured: Measures, before: Optional[Measures] = None) -> Verdict:
    """Compara as medidas com a referência e, se houver, com as da geração publicada (`before`). Fora da faixa de
    qualquer das duas é aviso. É quebra, contra a publicada se ela tem a medida e senão contra a referência: sentido sem
    rota, `BREAK_KM_PAIRS` pares com a distância `BREAK_KM_RATIO` fora, ou mais de `BREAK_SHARE` dos pares fora."""
    verdict = Verdict()
    far, moved = [], []
    for pair in book.pairs:
        found = len(verdict.breaks) + len(verdict.warnings)
        pair_far = pair_moved = False
        for direction in pair.directions():
            name = f"{pair.name} ({DIRECTIONS[direction]})"
            reference = pair.expected.get(direction)
            previous = (before or {}).get(pair.id, {}).get(direction)
            base = reference if previous is None else previous
            now = measured.get(pair.id, {}).get(direction)
            if now is None:
                continue  # medidas de uma geração publicada antes de o par existir
            if isinstance(now, str):
                (verdict.breaks if isinstance(base, Measure) else verdict.warnings).append(f"{name}: sem rota ({now})")
                continue
            if isinstance(base, Measure):
                pair_far |= abs(now.km / base.km - 1) >= BREAK_KM_RATIO
                pair_moved |= bool(out_of_range(base, now))
            if reference is None:
                verdict.warnings.append(f"{name}: sem valores de referência (python scripts/routes.py accept)")
                continue
            if now.ferry_km is None and reference.ferry_km is not None:
                verdict.warnings.append(f"{name}: o rastro da rota falhou; pedágio, balsa e terra não foram medidos")
            old = previous if isinstance(previous, Measure) else None
            outside = out_of_range(reference, now)
            if outside:
                verdict.warnings.append(f"{name}: {_changes(pair, outside, now, reference, old)}")
            elif old is not None and out_of_range(old, now):
                verdict.warnings.append(f"{name}: na faixa da referência, mas mudou desde a geração publicada: "
                                        f"{_changes(pair, out_of_range(old, now), now, reference, old)}")
        verdict.pairs += [pair.id] if len(verdict.breaks) + len(verdict.warnings) > found else []
        far += [pair.name] if pair_far else []
        moved += [pair.name] if pair_moved else []
    if len(far) >= BREAK_KM_PAIRS:
        verdict.breaks.append(f"{len(far)} pares com a distância {BREAK_KM_RATIO:.0%} ou mais fora ao mesmo tempo: "
                              f"{', '.join(far)}")
    if len(moved) > BREAK_SHARE * len(book.pairs):
        verdict.breaks.append(f"{len(moved)} dos {len(book.pairs)} pares de referência fora da faixa ao mesmo tempo")
    return verdict


# ---------------------------------------------------------------------------------------------------------------------
# A etapa da geração, e as medidas em texto.

def _both(pair: Pair, results: Mapping[str, Result], text: Callable[[Measure], str]) -> str:
    """Um texto por sentido do par; um só, se os dois são iguais."""
    texts = []
    for direction in pair.directions():
        result = results.get(direction)
        texts.append(text(result) if isinstance(result, Measure) else "sem rota")
    return texts[0] if len(set(texts)) == 1 else " / ".join(texts)


def _km_or_dash(value: Optional[float]) -> str:
    return "?" if value is None else _number(value) if value else "-"


def table(book: Book, measured: Measures) -> str:
    """As medidas numa tabela em Markdown, uma linha por par (ida / volta, quando diferem). O pedágio é sim ou não."""
    lines = ["| Par | UFs | km | Tempo | Pedágio | Balsa (km) | Terra (km) |", "|---|---|---:|---:|---|---:|---:|"]
    for pair in book.pairs:
        results = measured.get(pair.id, {})
        cells = [_both(pair, results, lambda m: _number(m.km)), _both(pair, results, lambda m: show("minutes", m.minutes)),
                 _both(pair, results, lambda m: "?" if m.toll_km is None else "sim" if m.toll_km else "não"),
                 _both(pair, results, lambda m: _km_or_dash(m.ferry_km)),
                 _both(pair, results, lambda m: _km_or_dash(m.unpaved_km))]
        lines.append(f"| {pair.name}{' (só ida)' if pair.one_way else ''} | {', '.join(pair.states)} | "
                     f"{' | '.join(cells)} |")
    return "\n".join(lines) + "\n"


def check(book: Book, tiles_dir: Path, osm_timestamp: str, dest: Path, catalog: Path = config.REPO / "catalogo.json",
          fetch: Fetch = net.fetch_text, accepted: bool = config.ACCEPT_ROUTES) -> Verdict:
    """A etapa da geração: mede os pares, grava as medidas em `dest`, compara e escreve no log. Com `accepted`, as quebras
    viram avisos."""
    start = time.time()
    measured = measure_all(tiles_dir, book)
    dest.write_text(measures_json(book, measured, osm_timestamp), encoding="utf-8")
    before, problem = published(catalog, book, fetch)
    verdict = judge(book, measured, before)
    if accepted:
        verdict.warnings[:0] = [f"{b} (aceito por ANDORINHA_ACCEPT_ROUTES)" for b in verdict.breaks]
        verdict.breaks = []
    if problem:
        verdict.warnings.append(f"{problem}; a comparação é só com a referência")
    for pair in book.pairs:
        results = measured[pair.id]
        print(f"[rotas] {pair.name}: {_both(pair, results, lambda m: show('km', m.km))} em "
              f"{_both(pair, results, lambda m: show('minutes', m.minutes))}")
    for warning in verdict.warnings:
        print(f"[rotas] AVISO: {warning}")
    print(f"[rotas] {len(book.pairs)} pares de referência em {time.time() - start:.0f} s, comparados com a referência "
          f"({book.build_id}){' e com a geração publicada' if before else ''}: {len(verdict.warnings)} avisos, "
          f"{len(verdict.breaks)} quebras")
    return verdict
