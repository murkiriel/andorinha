"""As travas e a subida da publicação: o que precisa estar certo antes de uma geração ir para a release e para o
catálogo, e a própria release.

A linha de comando fica em scripts/publish.py; aqui só a lógica, testável sem o GitHub: o `gh` entra como uma função
`gh(args) -> (código, stdout, stderr)`, e os testes passam uma falsa.

A release é criada como RASCUNHO, sem arquivos; cada arquivo (os pacotes, os arquivos de apoio dos municípios, as
tabelas de pesos, as medidas das rotas de referência, o LICENCA-DADOS.txt e o catalogo.json da geração) que ainda não
está lá (ou está com outro tamanho ou sha256) sobe; só com todos presentes e conferidos ela é publicada. Uma queda no
meio deixa um rascunho que ninguém vê, e rodar de novo retoma do que falta; antes disso, cada passo que se pode repetir
sem mudar o resultado (ler, subir, publicar, enviar o commit) é tentado algumas vezes. Release já publicada com o mesmo tag não é
mexida: se o catálogo da raiz ainda não aponta para ela (a publicação caiu antes do push), o que vai para a raiz é o
catalogo.json dela (published_catalog).

Depois que o catálogo novo está publicado, as releases antigas são apagadas (`prune_releases`): ficam a do catálogo
e as anteriores mais recentes.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import config, municipalities
from .reference_routes import MEASURES_FILE
from .util import file_hash

Gh = Callable[[Sequence[str]], Tuple[int, str, str]]
Git = Callable[..., Tuple[int, str, str]]

ANONYMOUS_SUFFIX = "@users.noreply.github.com"

# O catálogo da geração também sobe na release: o da raiz do repositório sempre aponta para a mais recente, e o de uma
# geração anterior só ficaria no histórico do git.
CATALOG_FILE = "catalogo.json"

# Quantas vezes tentar o que se pode repetir, e a espera em segundos, vezes o número da tentativa: ao todo, 2,5 min, tempo
# de uma queda curta passar. O `gh` repete sozinho um envio que falha, mas só por 0,6 s.
ATTEMPTS = 5
RETRY_DELAY = 15
# O que não passa tentando de novo: os 4xx, menos o tempo esgotado (408) e o excesso de pedidos (429, ou 403 com esse texto).
PERMANENT_ERROR = re.compile(r"not found|HTTP 4(?!08|29)\d\d(?!.*rate limit)", re.IGNORECASE | re.DOTALL)
# O limite de um comando: uma conexão que não cai nem anda seguraria a publicação até o fim do job. Para o maior pacote
# (SP, 199 MB) são 0,1 MB/s.
COMMAND_LIMIT = 30 * 60.0


class GhError(RuntimeError):
    """Um comando do gh falhou; a mensagem traz o comando e o que o gh disse."""


class GitError(RuntimeError):
    """Um comando do git falhou; a mensagem traz o comando e o que o git disse."""


class ReleaseAlreadyPublished(RuntimeError):
    """Já existe uma release publicada (não rascunho) com este tag."""


def _command(command: Sequence[str], limit: float = COMMAND_LIMIT) -> Tuple[int, str, str]:
    """(código, stdout, stderr) de um programa. Passar de `limit` segundos é uma falha como as outras."""
    try:
        r = subprocess.run(command, capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:
        return 124, "", f"passou de {limit / 60:.0f} minutos sem terminar"
    return r.returncode, r.stdout, r.stderr


def gh_real(args: Sequence[str]) -> Tuple[int, str, str]:
    """O `gh` de verdade, no repositório do projeto."""
    return _command(["gh", *args, "--repo", config.GITHUB_REPO])


def git_real(*args: str) -> Tuple[int, str, str]:
    """O `git` de verdade, no repositório do projeto."""
    return _command(["git", "-C", str(config.REPO), *args])


def _branch(git: Git) -> str:
    code, output, _ = git("rev-parse", "--abbrev-ref", "HEAD")
    branch = output.strip() if code == 0 else ""
    if not branch or branch == "HEAD":
        raise GitError("git rev-parse: o checkout está sem branch; não dá para enviar o catálogo")
    return branch


def push_with_retry(git: Git, log: Callable[[str], None] = print, rehearsal: bool = False) -> None:
    """Envia o commit do catálogo. O checkout é da ponta do branch no começo do job, e a geração leva de 20 a 40 minutos:
    um commit que entrou nesse meio tempo (o do Dependabot, por exemplo) faria o push ser recusado, com a release já no
    ar e o catálogo não. Por isso, antes de cada push, `git pull --rebase` do mesmo branch. Um push recusado, ou uma
    queda de rede em qualquer dos dois, é tentado de novo; um conflito, não. Levanta GitError.

    No ensaio (`rehearsal`), o push é o `--dry-run`: fala com o GitHub, com a credencial de escrita, e não envia nada."""
    def run(*args: str) -> Tuple[bool, str]:
        code, output, error = git(*args)
        return code == 0, (error.strip() or output.strip())

    branch = _branch(git)
    pull, push = ["pull", "--rebase", "origin", branch], ["push", *(["--dry-run"] if rehearsal else [])]
    for attempt in range(1, ATTEMPTS + 1):
        log(f"git {' '.join(pull)}")
        failed, conflict = pull, False
        ok, said = run(*pull)
        if ok:
            failed = push
            ok, said = run(*push)
        else:  # não deixa o checkout no meio de um rebase; e só há um para desfazer quando foi conflito
            conflict, _ = run("rebase", "--abort")
        if ok:
            return
        problem = f"git {' '.join(failed)} falhou ({said})"
        if conflict or attempt == ATTEMPTS:
            raise GitError(f"{problem}, na tentativa {attempt}")
        log(f"::warning::{problem}; sincroniza e tenta de novo")
        time.sleep(RETRY_DELAY * attempt)


def rehearse_push(git: Git, root_catalog: Path, log: Callable[[str], None] = print) -> Optional[str]:
    """Por que não publicar agora, ou None. O push do catálogo é o último passo, com a release já no ar, e o que o impede
    tem de aparecer antes de subir o primeiro arquivo: traz para o checkout o que entrou no branch durante a geração e
    ensaia o push. O outro motivo é o catalogo.json do branch ter mudado nesse meio tempo: outra execução publicou, e esta
    geração foi comparada com o catálogo velho."""
    def read() -> Optional[str]:
        return root_catalog.read_text(encoding="utf-8") if root_catalog.exists() else None

    before = read()
    try:
        push_with_retry(git, log, rehearsal=True)
    except GitError as e:
        return f"o catálogo não teria como ser enviado: {e}"
    now = read()
    if now == before:
        return None
    try:
        build_id = json.loads(now or "")["build_id"]
    except (ValueError, KeyError, TypeError):
        build_id = "(ilegível)"
    return f"o {CATALOG_FILE} do branch mudou durante a geração (agora é o da {build_id}): gere de novo"


def _run(gh: Gh, args: Sequence[str], attempts: int = 1) -> str:
    """A saída de um comando do gh, ou GhError. `attempts` é para o que se pode repetir sem mudar o resultado. Criar a
    release não é: a resposta que se perdeu deixaria duas."""
    for attempt in range(1, attempts + 1):
        code, output, error = gh(list(args))
        if code == 0:
            return output
        said = error.strip() or output.strip()
        if attempt == attempts or PERMANENT_ERROR.search(said):
            break
        print(f"[release] gh {' '.join(args[:2])} falhou ({said}); tentando de novo")
        time.sleep(RETRY_DELAY * attempt)
    raise GhError(f"gh {' '.join(args)} falhou (código {code}): {said}")


def release_state(gh: Gh, tag: str) -> Tuple[str, Dict[str, Tuple[int, Optional[str]]]]:
    """('inexistente' | 'rascunho' | 'publicada', {arquivo: (tamanho, sha256 ou None)}). Só 'release not found' conta como inexistente:
    sem rede ou sem login é erro, para nunca tentar criar uma release por engano."""
    try:
        data = json.loads(_run(gh, ["release", "view", tag, "--json", "isDraft,assets"], ATTEMPTS))
    except GhError as e:
        if "release not found" in str(e).lower():
            return "inexistente", {}
        raise
    assets = {}
    for asset in data.get("assets", []):
        digest = str(asset.get("digest") or "")
        assets[asset["name"]] = (int(asset["size"]), digest[7:] if digest.startswith("sha256:") else None)
    return ("rascunho" if data.get("isDraft") else "publicada"), assets


def uploaded(assets: Dict[str, Tuple[int, Optional[str]]], file: Path) -> bool:
    """`file` já está inteiro na release: o mesmo tamanho e, quando o GitHub diz o sha256 do anexo, o mesmo conteúdo."""
    size, sha256 = assets.get(file.name, (None, None))
    return size == file.stat().st_size and sha256 in (None, file_hash(file))


def publish_release(gh: Gh, tag: str, files: List[Path], title: str, notes: str) -> None:
    """Cria (ou retoma) o rascunho, sobe o que falta e publica. Levanta ReleaseAlreadyPublished ou GhError."""
    state, assets = release_state(gh, tag)
    if state == "publicada":
        raise ReleaseAlreadyPublished(f"a release {tag} já está publicada; gere de novo (outro build_id) "
                                      "ou apague-a antes")
    if state == "inexistente":
        _run(gh, ["release", "create", tag, "--draft", "--title", title, "--notes", notes])
        assets = {}
    for file in files:
        size = file.stat().st_size
        # Já subiu inteiro numa tentativa anterior. O catálogo sobe sempre de novo: uma geração refeita com o mesmo
        # build_id (mesmo extrato) dá pacotes idênticos, mas outro built_at, com o mesmo tamanho.
        if uploaded(assets, file) and file.name != CATALOG_FILE:
            continue
        print(f"[release] subindo {file.name} ({size / 1e6:.1f} MB)...")
        # --clobber: um envio que caiu pode ter deixado o arquivo pela metade na release, e o novo o substitui
        _run(gh, ["release", "upload", tag, str(file), "--clobber"], ATTEMPTS)
    _, assets = release_state(gh, tag)
    missing = [a.name for a in files if not uploaded(assets, a)]
    if missing:
        raise GhError(f"a release {tag} continua sem {', '.join(missing)} (ou com outro tamanho ou sha256); rode de novo")
    _run(gh, ["release", "edit", tag, "--draft=false"], ATTEMPTS)


def described_files(cat: dict) -> List[dict]:
    """Os arquivos da release que o catálogo descreve: os pacotes, os arquivos de apoio dos municípios e as tabelas de
    pesos (destas ele só diz o sha256). Cada um com `file`, `sha256` e, menos nas tabelas, `bytes`."""
    described = [item for e in entries(cat).values() for item in [e] + ([e["zstd"]] if e.get("zstd") else [])]
    described += list(municipality_entries(cat).values())
    return described + [{"file": name, "sha256": sha256} for name, sha256 in weights_tables(cat).items()]


def mismatches(cat: dict, assets: Dict[str, Tuple[int, Optional[str]]]) -> List[str]:
    """Os nomes dos arquivos que o catálogo descreve e que `assets` (de `release_state`) não tem, ou tem com outro tamanho
    ou sha256. Um de que o GitHub não diga o sha256 é comparado só pelo tamanho."""
    wrong = []
    for item in described_files(cat):
        size, sha256 = assets.get(item["file"], (None, None))
        if size is None or item.get("bytes", size) != size or sha256 not in (None, item["sha256"]):
            wrong.append(item["file"])
    return wrong


def published_catalog(gh: Gh, tag: str, valhalla_version: str) -> str:
    """O texto do catalogo.json da release publicada `tag`, se ela está inteira segundo ele: cada arquivo que ele
    descreve está nela, do mesmo tamanho e com o mesmo sha256. É o que vai para a raiz quando a publicação anterior caiu
    depois da release e antes do push: o extrato é o mesmo (mesmo build_id), mas os pacotes gerados de novo não precisam
    sair iguais, e a release publicada não é mexida. Levanta ReleaseAlreadyPublished com o motivo, ou GhError."""
    _, assets = release_state(gh, tag)
    if CATALOG_FILE not in assets:
        raise ReleaseAlreadyPublished(f"a release {tag} não traz o {CATALOG_FILE}")
    text = _run(gh, ["release", "download", tag, "--pattern", CATALOG_FILE, "--output", "-"], ATTEMPTS)
    cat = json.loads(text)
    if cat["build_id"] != tag or cat["valhalla_version"] != valhalla_version:
        raise ReleaseAlreadyPublished(f"o catálogo da release {tag} é da geração {cat['build_id']}, com o Valhalla "
                                      f"{cat['valhalla_version']}, e não da que acaba de ser feita")
    wrong = mismatches(cat, assets)
    if wrong:
        raise ReleaseAlreadyPublished(f"a release {tag} não confere com o catálogo dela em {', '.join(wrong[:5])}")
    return text


class PruneRefused(RuntimeError):
    """A limpeza não apaga nada: a release do catálogo publicado não está no ar."""


# Só releases com tag no formato do build_id (data + 8 primeiros do md5 do extrato) são desta automação.
BUILD_ID_TAG = re.compile(r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$")


def _age_key(release: dict) -> Tuple[str, str]:
    """Ordem das gerações: a data do build_id e, no mesmo dia, a hora da publicação."""
    return release["tagName"][:10], release.get("publishedAt") or ""


def releases_to_delete(releases: List[dict], current_tag: str, keep: int) -> List[str]:
    """Tags a apagar, da mais antiga para a mais nova. Ficam a release do catálogo publicado (`current_tag`) e as
    `keep - 1` gerações publicadas mais recentes além dela; saem as demais e os rascunhos órfãos (uma subida que caiu
    deixa um rascunho que a geração seguinte, com outro build_id, nunca retoma). Release com tag fora do formato do
    build_id nunca entra. `keep` 0 (ou menos) desliga a limpeza."""
    if keep <= 0:
        return []
    ours = [r for r in releases if BUILD_ID_TAG.match(r["tagName"]) and r["tagName"] != current_tag]
    published = sorted((r for r in ours if not r.get("isDraft")), key=_age_key, reverse=True)
    doomed = published[keep - 1:] + [r for r in ours if r.get("isDraft")]
    return [r["tagName"] for r in sorted(doomed, key=_age_key)]


def prune_releases(gh: Gh, current_tag: str, keep: int, dry_run: bool = False) -> List[str]:
    """Apaga as releases antigas (e as tags delas) e devolve as tags apagadas; com `dry_run`, só devolve o que
    apagaria. Levanta PruneRefused, sem apagar nada, se a release do catálogo não estiver publicada: é o sinal de
    que o catálogo e as releases não batem."""
    if keep <= 0:
        return []
    releases = json.loads(_run(gh, ["release", "list", "--limit", "1000", "--json", "tagName,isDraft,publishedAt"], ATTEMPTS))
    current = next((r for r in releases if r["tagName"] == current_tag), None)
    if current is None or current.get("isDraft"):
        raise PruneRefused(f"a release {current_tag} do catálogo não está publicada; nenhuma release foi apagada")
    drafts = {r["tagName"] for r in releases if r.get("isDraft")}
    doomed = releases_to_delete(releases, current_tag, keep)
    if not dry_run:
        for tag in doomed:
            print(f"[release] apagando a release antiga {tag}...")
            # um rascunho ainda não tem tag no git
            _run(gh, ["release", "delete", tag, "--yes"] + ([] if tag in drafts else ["--cleanup-tag"]))
    return doomed


def prune_after_publish(gh: Gh, current_tag: str, keep: int) -> Tuple[List[str], Optional[str]]:
    """A limpeza no fim de uma publicação: (tags apagadas, aviso). Nunca levanta: a geração já está publicada, e o
    que falhar aqui a próxima publicação tenta de novo."""
    try:
        return prune_releases(gh, current_tag, keep), None
    except (GhError, PruneRefused, ValueError, KeyError) as e:
        return [], f"releases antigas não apagadas: {e}"


def identity_problem(email: str) -> Optional[str]:
    """Commits do projeto só com o e-mail anônimo do GitHub."""
    if not email.strip().endswith(ANONYMOUS_SUFFIX):
        return f"o git deste repositório está com o e-mail '{email.strip()}', não o anônimo (*{ANONYMOUS_SUFFIX})"
    return None


def older_generation(published: Optional[dict], updated: dict) -> List[str]:
    """Barra publicar por cima uma geração feita de um extrato do OpenStreetMap mais antigo que o publicado."""
    if published and updated["osm"]["timestamp"] < published["osm"]["timestamp"]:
        return [f"a geração {updated['build_id']} usa o OpenStreetMap de {updated['osm']['timestamp']}, "
                f"mais antigo que o da publicada ({published['build_id']}, {published['osm']['timestamp']})"]
    return []


START_MARKER = "<!-- downloads:start -->"
END_MARKER = "<!-- downloads:end -->"


def _strip_accents(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def _mb(n_bytes: int) -> str:
    return f"{n_bytes / 1e6:.1f}".replace(".", ",") + " MB"


def downloads_table(cat: dict) -> str:
    """A tabela "Baixar por estado" do README: a base primeiro, depois as UFs pelo nome, cada uma com o link direto
    para o arquivo na release desta geração."""
    url = cat["release_url"]
    lines = [
        f"Geração **{cat['build_id']}**: OpenStreetMap de {cat['osm']['timestamp'][:10]}, Valhalla "
        f"{cat['valhalla_version']}. Baixe sempre a base e os estados por onde vai rodar; confira o sha256 pelo "
        f"[`catalogo.json`](catalogo.json).",
        "",
        "| Pacote | Arquivo | Tamanho |",
        "|---|---|---:|",
        f"| **Base** (rodovias do Brasil, sempre necessária) | [{cat['base']['file']}]({url}{cat['base']['file']}) "
        f"| {_mb(cat['base']['bytes'])} |",
    ]
    for state, e in sorted(cat["states"].items(), key=lambda item: _strip_accents(item[1]["name"])):
        lines.append(f"| {e['name']} ({state}) | [{e['file']}]({url}{e['file']}) | {_mb(e['bytes'])} |")
    return "\n".join(lines)


def update_readme(text: str, table: str) -> str:
    """Troca só o que está entre os marcadores de downloads do README."""
    start, end = text.find(START_MARKER), text.find(END_MARKER)
    if start < 0 or end < start:
        raise ValueError(f"o README não tem os marcadores {START_MARKER} e {END_MARKER}")
    return text[:start + len(START_MARKER)] + "\n" + table + "\n" + text[end:]


def flags_problem(release: bool, commit: bool, push: bool, prune: bool = False,
                  dry_run: bool = False) -> Optional[str]:
    if prune and (release or commit or push):
        return "--prune roda sozinho: a publicação (--release --commit --push) já faz a limpeza no fim"
    if dry_run and not prune:
        return "--dry-run só faz sentido com --prune"
    if commit and not release:
        return "--commit só faz sentido com --release (o catálogo só muda depois que a release sobe)"
    if push and not commit:
        return "--push só faz sentido com --commit"
    return None


# Queda máxima de um pacote em relação ao catálogo publicado, em número de tiles e no tamanho deles abertos. Uma fonte
# quebrada (extrato truncado, malha errada) aparece no número; as ruas de uma região apagadas no mapa, só no tamanho. O OSM
# de uma semana para a outra varia bem menos: nas 11 trocas de geração até 2026-12-27, o tamanho de um pacote caiu no máximo
# 0,01%.
MAX_DROP = 0.05
# Com o extrato de outra fonte que o da publicada (openstreetmap.fr <-> Geofabrik), a folga é maior: os recortes diferem
# na fronteira. Em 2026-11-08, a Geofabrik deu 11 tiles a menos no AC (172 -> 161, -6,4%), só de vias do lado peruano e
# boliviano dentro da margem de 5 km; RS, AM, MS e RO perderam menos de 1%. Um extrato quebrado perde muito mais.
MAX_DROP_SOURCE_CHANGE = 0.10


def _extract_host(cat: Optional[dict]) -> Optional[str]:
    url = ((cat or {}).get("osm") or {}).get("url")
    return urllib.parse.urlparse(url).netloc or None if isinstance(url, str) else None


def allowed_drop(published: Optional[dict], updated: dict) -> float:
    """A queda tolerada: MAX_DROP_SOURCE_CHANGE quando o extrato vem de outra fonte que o da publicada (o servidor da
    URL; outro arquivo datado da mesma fonte é a mesma fonte), MAX_DROP nos demais casos, inclusive sem a URL."""
    before, after = _extract_host(published), _extract_host(updated)
    return MAX_DROP_SOURCE_CHANGE if before and after and before != after else MAX_DROP


def package_files(cat: dict) -> List[str]:
    """Os pacotes que sobem na release: o `file` de cada um (hoje o .tar.zst) e, numa geração que trazia os dois
    formatos (a chave `zstd`, só em 2026-10-05), também o .tar.zst ao lado do .tar.gz."""
    out = []
    for e in entries(cat).values():
        out.append(e["file"])
        if e.get("zstd"):
            out.append(e["zstd"]["file"])
    return out


def municipality_entries(cat: dict) -> dict:
    """{UF: {...}}: os arquivos de apoio dos municípios do catálogo (vazio num catálogo de antes deles)."""
    return dict((cat.get("municipalities") or {}).get("states") or {})


def municipality_files(cat: dict) -> List[str]:
    """Os arquivos de apoio que sobem na release, em ordem de UF."""
    return [e["file"] for _, e in sorted(municipality_entries(cat).items())]


def weights_tables(cat: dict) -> Dict[str, str]:
    """{arquivo: sha256} das tabelas de pesos que sobem na release (as que a geração usou; a geração seguinte parte
    delas): a dos municípios e a dos estados. Vazio num catálogo sem arquivos de apoio dos municípios."""
    municipal = cat.get("municipalities") or {}
    out = {}
    if municipal.get("weights"):
        out[municipalities.WEIGHTS_FILE] = municipal["weights"]["sha256"]
    if municipal.get("state_weights"):
        out[municipalities.STATE_WEIGHTS_FILE] = municipal["state_weights"]["sha256"]
    return out


LICENSE_FILE = "LICENCA-DADOS.txt"


def license_text(cat: dict) -> str:
    """A licença e a atribuição de uma geração, para ir na release ao lado dos pacotes: quem baixa só os arquivos
    recebe o aviso. O texto da ODbL vai inteiro (o LICENSE da raiz do repositório)."""
    odbl = (config.REPO / "LICENSE").read_text(encoding="utf-8").strip()
    osm = cat["osm"]
    return (f"Andorinha, geração {cat['build_id']}: tiles de roteamento do Valhalla {cat['valhalla_version']} para o "
            f"Brasil.\n\n"
            f"{config.ATTRIBUTION}\n\n"
            "Os pacotes desta release são uma base de dados derivada do OpenStreetMap, distribuída sob a Open "
            "Database License (ODbL) 1.0, cujo texto inteiro segue abaixo. Cite \"© colaboradores do "
            "OpenStreetMap\" (https://www.openstreetmap.org/copyright). Quem publicar uma base derivada destes "
            "pacotes precisa mantê-la sob a ODbL.\n\n"
            f"Dados de origem:\n"
            f"- OpenStreetMap, extrato de {osm['timestamp']}: {osm['url']}\n"
            f"- Limites das UFs (que pacote leva cada tile) e contornos dos municípios (arquivos "
            f"andorinha-municipios-<UF>.geojson.zst, sem mudança na geometria): malhas do IBGE, "
            f"https://servicodados.ibge.gov.br/api/docs/malhas, sob CC BY 4.0 ({config.IBGE_MESH_LICENSE_URL})\n"
            f"- Pesos do perfil de moto por município e por estado (nos mesmos arquivos e nas tabelas "
            f"{municipalities.WEIGHTS_FILE} e {municipalities.STATE_WEIGHTS_FILE}): calculados pelo gerador sobre os "
            f"tiles das gerações que o catalogo.json indica\n\n"
            f"Gerador (código sob MIT): https://github.com/{config.GITHUB_REPO}\n\n"
            f"{'=' * 78}\n\n{odbl}\n")


def release_files(cat: dict, dist: Path) -> List[Path]:
    """Os arquivos da release, na ordem de subida: os pacotes, os arquivos de apoio dos municípios, as tabelas de
    pesos, as medidas das rotas de referência (se a geração as fez; a seguinte se compara com elas), o LICENCA-DADOS.txt
    (gravado em `dist`) e, por último, o catalogo.json da geração (o de `dist`, o mesmo que vai para a raiz do
    repositório). Todos ficam fora dos pacotes: quem lê os .tar.zst recusa um caminho que não seja de tile. Levanta
    FileNotFoundError sem o catálogo."""
    catalog_path = dist / CATALOG_FILE
    if not catalog_path.is_file():
        raise FileNotFoundError(f"falta {catalog_path}: o catálogo da geração sobe na release")
    license_path = dist / LICENSE_FILE
    license_path.write_text(license_text(cat), encoding="utf-8", newline="\n")
    names = package_files(cat) + municipality_files(cat) + sorted(weights_tables(cat))
    names += [MEASURES_FILE] if (dist / MEASURES_FILE).is_file() else []
    return [dist / name for name in names] + [license_path, catalog_path]


def entries(cat: dict) -> dict:
    """{'base': {...}, 'GO': {...}, ...}: todos os pacotes do catálogo."""
    return {"base": cat["base"], **cat["states"]}


def drops(published: dict, updated: dict, max_drop: float = MAX_DROP) -> List[str]:
    """Pacotes do catálogo publicado que sumiram do novo ou perderam mais que `max_drop` dos tiles, ou do tamanho deles.
    O tamanho só se compara com o mesmo Valhalla (outro grava os mesmos dados em outro tamanho) e a mesma fonte (o recorte
    de cada uma traz mais ou menos ruas do país vizinho nos mesmos tiles)."""
    out = []
    same_making = (published.get("valhalla_version"), _extract_host(published)) == \
                  (updated.get("valhalla_version"), _extract_host(updated))
    updated_entries = entries(updated)
    for name, old in sorted(entries(published).items()):
        current = updated_entries.get(name)
        if current is None:
            out.append(f"{name}: sumiu do catálogo")
        elif current["tiles"] < old["tiles"] * (1 - max_drop):
            out.append(f"{name}: {old['tiles']} -> {current['tiles']} tiles")
        elif same_making and current.get("bytes_tiles", 0) < old.get("bytes_tiles", 0) * (1 - max_drop):
            out.append(f"{name}: {old['bytes_tiles'] / 1e6:.0f} -> {current['bytes_tiles'] / 1e6:.0f} MB de tiles")
    return out


def check(cat: dict, published: Optional[dict], accept_drop: bool, accept_older: bool = False) -> List[str]:
    """Tudo o que impede publicar a geração `cat` (vazio = pode publicar)."""
    problems = []
    if (config.DIST / config.IN_PROGRESS_MARKER).exists():
        problems.append("a geração ainda roda ou caiu no meio: rode python generate.py de novo")
    if cat["valhalla_version"] != config.VALHALLA_VERSION:
        problems.append(f"catálogo gerado com o Valhalla {cat['valhalla_version']}, "
                        f"gerador em {config.VALHALLA_VERSION}")
    for name, e in entries(cat).items():
        for item in [e] + ([e["zstd"]] if e.get("zstd") else []):
            file = config.DIST / item["file"]
            if not file.exists():
                problems.append(f"{name}: falta {item['file']}")
            elif file.stat().st_size >= config.MAX_ASSET_BYTES:
                problems.append(f"{name}: {file.stat().st_size / 1e9:.2f} GB, acima do limite do GitHub Releases")
            elif file_hash(file) != item["sha256"]:
                problems.append(f"{name}: sha256 de {item['file']} não bate com o catálogo")
    municipal = municipality_entries(cat)
    for state, e in sorted(municipal.items()):
        file = config.DIST / e["file"]
        if not file.exists():
            problems.append(f"municípios de {state}: falta {e['file']}")
        elif file_hash(file) != e["sha256"]:
            problems.append(f"municípios de {state}: sha256 de {e['file']} não bate com o catálogo")
    # As tabelas de pesos sobem na release e a geração seguinte parte delas: têm de existir e bater com o catálogo.
    for name, sha256 in sorted(weights_tables(cat).items()):
        file = config.DIST / name
        if not file.exists():
            problems.append(f"pesos: falta {name}")
        elif file_hash(file) != sha256:
            problems.append(f"pesos: sha256 de {name} não bate com o catálogo")
    # Um leitor que já usa os arquivos de apoio não pode ficar sem eles numa geração seguinte.
    problems += [f"municípios de {state}: o arquivo de apoio sumiu do catálogo"
                 for state in sorted(municipality_entries(published or {}))
                 if state in cat["states"] and state not in municipal]
    if published and not accept_drop:
        problems += drops(published, cat, allowed_drop(published, cat))
    if not accept_older:
        problems += older_generation(published, cat)
    return problems
