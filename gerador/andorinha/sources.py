"""Fontes: o extrato do Brasil no OpenStreetMap (baixado) e a malha das UFs do IBGE (cópia versionada).

O extrato vem da primeira fonte de `config.OSM_SOURCES` que entregar um arquivo conferido pelo md5 publicado: o
openstreetmap.fr e, se ele falhar (fora do ar, tempo esgotado, md5 que não confere) ou tiver parado de atualizar, a
Geofabrik. Nas duas, o extrato só é baixado de novo quando há versão mais nova que a local.

O openstreetmap.fr troca o extrato uma vez por dia (por volta de 01:00 UTC), sempre na mesma URL. Se a troca acontece
durante o download (~25 min), o arquivo baixado é o novo e o md5 lido antes é o velho: nesse caso o md5 e a data são
lidos de novo e, se mudaram, a versão nova é baixada uma vez. Se não mudaram, o arquivo veio corrompido.

Na Geofabrik, o arquivo datado do dia (brazil-AAMMDD.osm.pbf) não muda depois de publicado e tem o próprio .md5: o
download não corre contra a troca diária. O `-latest` só aponta para ele (dois redirecionamentos, lidos um a um sem
segui-los: em 2026-09, a partir de uma rede doméstica, seguir o `-latest` entrou em redirecionamento sem fim). O datado
do dia aparece na listagem da pasta horas antes de responder, então a geração tenta, em ordem, o que o `-latest` aponta e
os datados mais novos da listagem, e usa o primeiro cujo .md5 responde (uma tentativa só, sem esperar: 404, 502 ou
conexão caída passam ao próximo) e que baixa inteiro.

A hora dos dados é a do cabeçalho do arquivo baixado, nas duas fontes. O state.txt é outro arquivo: serve para saber,
antes de baixar, se há versão nova e se a fonte parou.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import config, net, pbf_header
from .util import file_hash

# Espera base entre tentativas, em segundos (multiplicada pelo número da tentativa). Os testes zeram.
RETRY_DELAY = 10

Extract = Tuple[str, str, str]  # (url do arquivo baixado, a hora dos dados que a fonte anuncia, md5)

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"  # a hora dos dados no catálogo; publishing.older_generation a compara como texto
# Um .md5 de verdade: 32 dígitos hexadecimais no começo. Uma página de erro com status 200 não passa.
MD5_LINE = re.compile(r"^[0-9a-fA-F]{32}(\s|$)")


def _state_timestamp(url: str) -> str:
    """O `timestamp` de um state.txt de replicação (os `:` vêm escapados). Levanta net.DownloadError se a resposta não
    traz a hora no formato de sempre."""
    state = dict(line.split("=", 1) for line in net.fetch_text(url, delay=RETRY_DELAY).splitlines()
                 if "=" in line and not line.startswith("#"))
    timestamp = state.get("timestamp", "").strip().replace("\\:", ":")
    try:
        if datetime.strptime(timestamp, TIMESTAMP_FORMAT).strftime(TIMESTAMP_FORMAT) == timestamp:
            return timestamp
    except ValueError:
        pass
    raise net.DownloadError(f"{url}: resposta sem a hora dos dados")


def _published_md5(url: str, attempts: int = 3, timeout: float = 60) -> str:
    """O md5 de um arquivo `.md5` publicado. Levanta net.DownloadError se ele não responde ou se a resposta não é um md5."""
    text = net.fetch_text(url, attempts=attempts, delay=RETRY_DELAY, timeout=timeout)
    if MD5_LINE.match(text.strip()) is None:
        raise net.DownloadError(f"{url}: resposta que não é um md5")
    return text.split()[0].lower()


def _now() -> datetime:  # os testes trocam
    return datetime.now(timezone.utc)


def _refuse_stopped(timestamp: str) -> None:
    """Levanta net.DownloadError se os dados são de config.OSM_STOPPED_DAYS atrás ou mais: a fonte responde, mas parou.
    Sem isto, o mesmo mapa sairia como geração nova toda semana, com tudo verde e a outra fonte em dia."""
    days = (_now() - datetime.strptime(timestamp, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)).days
    if days >= config.OSM_STOPPED_DAYS:
        raise net.DownloadError(f"fonte parada: os dados são de {timestamp}, {days} dias atrás")


def _published() -> Tuple[str, str]:
    """(timestamp, md5) do extrato publicado agora no openstreetmap.fr."""
    return _state_timestamp(config.OSM_STATE_URL), _published_md5(config.OSM_MD5_URL)


def _download(url: str, pbf: Path, md5: str) -> None:
    net.download(url, pbf, identity=md5, delay=RETRY_DELAY, limit=config.OSM_DOWNLOAD_MINUTES * 60)


def _local_matches(pbf: Path, local_meta: Path, md5: str) -> bool:
    """O extrato local é o publicado? Confia no .meta.json só se o tamanho também bater; senão confere pelo md5."""
    if not pbf.exists():
        return False
    if local_meta.exists():
        meta = json.loads(local_meta.read_text(encoding="utf-8"))
        if meta.get("md5") == md5 and meta.get("size") == pbf.stat().st_size:
            return True
    return file_hash(pbf, "md5") == md5  # extrato copiado à mão, meta antigo ou arquivo mexido


def _from_openstreetmap_fr(pbf: Path, local_meta: Path) -> Extract:
    timestamp, md5 = _published()
    _refuse_stopped(timestamp)
    if _local_matches(pbf, local_meta, md5):
        print(f"[osm] extrato local já é o mais novo ({timestamp})")
        return config.OSM_PBF_URL, timestamp, md5
    for attempt in (1, 2):
        print(f"[osm] baixando o extrato de {timestamp} do openstreetmap.fr...")
        _download(config.OSM_PBF_URL, pbf, md5)
        local = file_hash(pbf, "md5")
        if local == md5:
            break
        timestamp_now, md5_now = _published()
        if attempt == 1 and md5_now != md5:
            print(f"[osm] o extrato foi atualizado durante o download ({timestamp_now}); baixando a versão nova")
            timestamp, md5 = timestamp_now, md5_now
            continue
        pbf.unlink()
        raise RuntimeError(f"md5 do extrato não confere: {local} != {md5_now} publicado")
    return config.OSM_PBF_URL, timestamp, md5


DATED = re.compile(r"/brazil-(\d{6})\.osm\.pbf$")
LISTED = re.compile(r"brazil-(\d{6})\.osm\.pbf(?![\w.])")  # sem o .md5 e o .torrent que a listagem também traz


def _geofabrik_candidates() -> List[str]:
    """Os arquivos datados que valem tentar, do preferido ao último recurso: o que o `-latest` aponta e, depois, até
    `config.GEOFABRIK_LISTED_DATES` datados da listagem da pasta, do mais novo ao mais velho, sem repetir. Se o
    `-latest` não responde, a listagem sozinha basta; só sem os dois a fonte falha."""
    folder = config.GEOFABRIK_LISTING_URL
    urls: List[str] = []
    problems: List[str] = []
    try:
        urls.append(net.redirect_target(config.GEOFABRIK_LATEST_URL, delay=RETRY_DELAY,
                                        stop=lambda u: DATED.search(u) is not None))
        if DATED.search(urls[0]) is None:
            problems.append(f"o -latest aponta um arquivo inesperado: {urls.pop()}")
    except net.DownloadError as e:
        problems.append(f"-latest: {e}")
    try:
        days = sorted(set(LISTED.findall(net.fetch_text(folder, delay=RETRY_DELAY))), reverse=True)
        for day in days[:config.GEOFABRIK_LISTED_DATES]:
            url = f"{folder}brazil-{day}.osm.pbf"
            if url not in urls:
                urls.append(url)
        if not days:
            problems.append("a listagem não tem nenhum brazil-AAMMDD.osm.pbf")
    except net.DownloadError as e:
        problems.append(f"listagem: {e}")
    if problems:
        print(f"[osm] AVISO: Geofabrik: {'; '.join(problems)}")
    if not urls:
        raise RuntimeError("a Geofabrik não indicou nenhum arquivo datado (" + "; ".join(problems) + ")")
    return urls


def _midnight(url: str) -> str:
    """A meia-noite (UTC) do dia no nome de um arquivo datado: o mais cedo que os dados dele podem ser."""
    day = DATED.search(url)
    assert day is not None
    return datetime.strptime(day.group(1), "%y%m%d").strftime(TIMESTAMP_FORMAT)


def _from_geofabrik(pbf: Path, local_meta: Path) -> Extract:
    skipped: List[str] = []
    for url in _geofabrik_candidates():
        name = url.rsplit("/", 1)[-1]
        try:
            announced = _midnight(url)
            _refuse_stopped(announced)
            # uma tentativa: sem resposta, passa ao anterior na hora (nada de esperar 10 e 20 s)
            md5 = _published_md5(url + ".md5", attempts=1, timeout=30)
        except (net.DownloadError, ValueError) as e:  # ValueError: seis dígitos que não são um dia
            skipped.append(f"{name}: {e}")
            print(f"[osm] Geofabrik: {name} não serve ({e}); tentando o anterior")
            continue
        if not _local_matches(pbf, local_meta, md5):
            print(f"[osm] baixando {name} da Geofabrik...")
            try:  # o .md5 saiu e o arquivo ainda não, ou não inteiro: o mesmo caso, passa ao anterior
                _download(url, pbf, md5)
                local = file_hash(pbf, "md5")
                if local != md5:
                    pbf.unlink()
                    raise net.DownloadError(f"md5 do extrato não confere: {local} != {md5} publicado")
            except net.TooSlow:
                raise  # o servidor é o mesmo para os outros dias
            except net.DownloadError as e:
                skipped.append(f"{name}: {e}")
                print(f"[osm] Geofabrik: {name} não baixa ({e}); tentando o anterior")
                continue
        print(f"[osm] Geofabrik: {name}" + (f" (pulados: {'; '.join(skipped)})" if skipped else ""))
        return url, announced, md5
    raise RuntimeError("nenhum arquivo datado da Geofabrik serviu: " + "; ".join(skipped))


SOURCES: Dict[str, Callable[[Path, Path], Extract]] = {
    "openstreetmap.fr": _from_openstreetmap_fr,
    "geofabrik": _from_geofabrik,
}


def _data_timestamp(pbf: Path, announced: str) -> str:
    """A hora dos dados do arquivo baixado: a do cabeçalho do PBF, que vai dentro dele. A que a fonte anuncia (o state.txt,
    ou o dia no nome do arquivo) só se o cabeçalho não a dá, e o log avisa."""
    try:
        return pbf_header.file_timestamp(pbf)
    except (ValueError, OverflowError, OSError) as e:  # PbfHeaderError é um ValueError; um ano impossível dá qualquer um
        print(f"[osm] AVISO: o cabeçalho do extrato não deu a hora dos dados ({e}); usando a que a fonte anuncia, {announced}")
        return announced


def osm_extract() -> Dict[str, Any]:
    """Garante data/raw/brazil-latest.osm.pbf na versão mais nova da primeira fonte que funcionar.
    Devolve {path, url, timestamp, md5, size, failures}; `url` diz de qual fonte (e, na Geofabrik, de qual dia) ele veio,
    e `failures`, as que falharam antes dela."""
    unknown = [s for s in config.OSM_SOURCES if s not in SOURCES]
    if unknown or not config.OSM_SOURCES:
        raise ValueError(f"fonte do extrato desconhecida: {', '.join(unknown) or '(nenhuma)'} "
                         f"(as que existem: {', '.join(SOURCES)})")
    config.RAW.mkdir(parents=True, exist_ok=True)
    pbf = config.RAW / "brazil-latest.osm.pbf"
    local_meta = config.RAW / "brazil-latest.meta.json"

    failures: List[str] = []
    for source in config.OSM_SOURCES:
        try:
            url, announced, md5 = SOURCES[source](pbf, local_meta)
            timestamp = _data_timestamp(pbf, announced)
            _refuse_stopped(timestamp)
            break
        except (RuntimeError, OSError, KeyError, IndexError) as e:  # RuntimeError inclui net.DownloadError
            failures.append(f"{source}: {e.__class__.__name__}: {e}")
            print(f"[osm] AVISO: {source} falhou ({e.__class__.__name__}: {e})")
    else:
        raise RuntimeError("nenhuma fonte entregou o extrato: " + "; ".join(failures))
    if failures:
        print(f"[osm] extrato de {timestamp} veio da reserva: {url}")
    print(f"[osm] {pbf.stat().st_size / 1e9:.2f} GB, dados de {timestamp}, md5 confere")
    meta = {"path": str(pbf), "url": url, "timestamp": timestamp, "md5": md5, "size": pbf.stat().st_size}
    local_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {**meta, "failures": failures}


def old_extract_note(timestamp: str, now: datetime) -> Optional[str]:
    """Uma nota se o extrato (`timestamp`, o do catálogo) é mais velho que `config.OSM_MAX_AGE_HOURS` em `now`; None
    se não. É só um registro: o extrato velho não barra a geração (a trava de publicação só olha o extrato mais velho
    que o publicado)."""
    try:
        taken = datetime.strptime(timestamp, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    hours = int((now - taken).total_seconds() // 3600)
    if hours <= config.OSM_MAX_AGE_HOURS:
        return None
    return f"OSM de {timestamp[:10]}, {hours} h mais velho que o momento da geração"


def mesh_problem(path: Path) -> Optional[str]:
    """O que há de errado com o arquivo da malha das UFs, ou None se é um GeoJSON com as 27 UFs.

    Uma API pode responder 200 com uma página de erro: ao trocar a cópia versionada por uma baixada de novo, esta
    conferência barra uma página de erro ou uma malha sem alguma UF."""
    try:
        gj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"não é JSON ({e.__class__.__name__})"
    features = gj.get("features") if isinstance(gj, dict) else None
    if not isinstance(features, list):
        return "sem a lista `features`"
    codes = {str((f.get("properties") or {}).get("codarea")) for f in features if isinstance(f, dict)}
    missing = sorted(state for code, state in config.IBGE_STATE_CODES.items() if code not in codes)
    return f"faltam as UFs {', '.join(missing)}" if missing else None


def ibge_mesh() -> Path:
    """A malha das UFs (GeoJSON das 27 UFs, código IBGE em `codarea`): a cópia versionada, config.IBGE_MESH_COPY,
    conferida pelas 27 UFs e pelo sha256 do config. Nada é baixado: a mesma malha gera sempre a mesma divisão dos
    pacotes, e a geração não depende da API do IBGE (que deixou de responder ao Actions em 2026-11-03)."""
    copy = config.IBGE_MESH_COPY
    problem = mesh_problem(copy)
    if problem is not None:
        raise RuntimeError(f"a malha do IBGE em {copy.name} não serve ({problem})")
    sha256 = file_hash(copy, "sha256")
    if sha256 != config.IBGE_MESH_COPY_SHA256:
        raise RuntimeError(f"{copy.name} mudou (sha256 {sha256}, o config espera {config.IBGE_MESH_COPY_SHA256}): "
                           "uma malha nova muda a divisão dos pacotes; confira e atualize o IBGE_MESH_COPY_SHA256")
    print(f"[ibge] malha das UFs: {copy.name}, 27 UFs, sha256 confere")
    return copy
