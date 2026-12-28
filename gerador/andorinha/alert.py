"""Avisos em issues fixas do repositório: "Geração falhando", "Estudo dos pesos falhando", "Publicação parada", "Rotas de
referência fora da faixa" e "Release diferente do catálogo".

De 2026-11-03 a 2026-11-08, 11 gerações agendadas falharam (a API do IBGE não respondia ao Actions) sem ninguém
saber: o GitHub só manda e-mail para quem editou o cron por último, e só com as notificações de Actions ligadas. Uma
issue notifica quem acompanha o repositório e fica visível na página dele.

O mesmo desenho para todas: falhou, abre a issue (ou comenta nela, se já estiver aberta) com o link da execução; deu
certo, comenta e fecha, se estiver aberta; não houve o que conferir, não faz nada, nem consulta o GitHub.

O job `alert` do workflow gerar chama scripts/alert.py no fim de toda execução agendada:
- "Geração falhando": o interval ou o generate falhou ou foi cancelado (passar do tempo); passou quando o generate
  gerou e publicou.
- "Estudo dos pesos falhando": o job weights falhou, no todo ou em alguma unidade, ou passou do tempo (ele roda depois
  da publicação, e falhar não muda nada do que foi publicado, mas os pesos deixariam de se renovar sem ninguém ver);
  passou quando o weights passou; pulado não conta.

O workflow vigia, separado, chama scripts/watch.py uma vez por dia, para o que depende só do que está publicado:
- "Publicação parada": a geração publicada (`built_at` do catalogo.json) tem mais de `STALE_DAYS` dias. Pega o silêncio,
  que as outras não veem: o gerar desligado, com erro no arquivo ou sem disparar, o interval que diz "ainda não" por
  engano. Fica fora do gerar porque um aviso que roda dentro dele cala junto com ele. Lembra uma vez por semana.
- "Rotas de referência fora da faixa": as medidas que a geração publicada levou na release contra
  rotas_referencia.json (reference_routes.py). Nada parou, e o conserto é de gente (aceitar o valor novo ou corrigir o
  mapa), então ela não comenta toda semana: o texto acompanha a lista, e só uma rota nova nela vira comentário.
- "Release diferente do catálogo": um arquivo que o catálogo publicado descreve sumiu da release, ou mudou. A publicação
  confere cada um antes de a release ir ao ar; depois, só quem tentasse baixar aquele estado saberia.

Só a stdlib e módulos do gerador que também só usam ela no topo: os dois rodam no python3 da máquina, sem instalar as
dependências.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from . import config, net, publishing, reference_routes, schedule

# A geração é semanal, no domingo: a próxima já devia ter saído 7 dias depois, e mais 2 dias de folga para um
# agendamento atrasado (7 a 10 horas em 2026-11) e para uma falha que o disparo seguinte conserta. Conferido todo dia, o
# silêncio aparece entre o 9º e o 10º dia.
STALE_DAYS = 9

# "In a public repository, scheduled workflows are automatically disabled when no repository activity has occurred in
# 60 days" (docs.github.com, Events that trigger workflows, `schedule`; lido em 2026-12-24): o vigia também.
IDLE_DAYS = 60

LISTED_FILES = 5  # quantos arquivos da release citar pelo nome num aviso

# De quem são as issues fixas: o robô do Actions, que o gh escreve de um jeito na lista e de outro na busca, ou o dono do
# repositório, que roda os scripts à mão. Login de pessoa não tem barra nem colchete: ninguém se passa pelo robô.
AUTHORS = ("app/github-actions", "github-actions[bot]", config.GITHUB_REPO.split("/")[0])

Gh = Callable[[Sequence[str]], Tuple[int, str, str]]


class AlertError(RuntimeError):
    """Um comando do gh falhou; a mensagem traz o comando e o que o gh disse."""


def gh_real(args: Sequence[str]) -> Tuple[int, str, str]:
    """O `gh` de verdade, no repositório do projeto."""
    r = subprocess.run(["gh", *args, "--repo", config.GITHUB_REPO], capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def _run(gh: Gh, args: Sequence[str]) -> str:
    code, output, error = gh(list(args))
    if code != 0:
        raise AlertError(f"gh {' '.join(args[:2])} falhou (código {code}): {error.strip() or output.strip()}")
    return output


@dataclass(frozen=True)
class Notice:
    """Uma issue fixa: o título e os textos de abrir, comentar e fechar, onde entram `{when}`, `{run_url}` e `{detail}`.
    `quiet` é o silêncio mínimo antes de um novo comentário; zero comenta a cada falha. Com `listing`, o detalhe é uma
    lista ("- nome: o que houve"): o texto da issue acompanha a lista, e só uma linha de nome novo vira comentário."""
    title: str
    opening: str
    again: str
    closing: str
    quiet: timedelta = timedelta(0)
    listing: bool = False


GENERATION = Notice(
    "Geração falhando",
    "A geração agendada de {when} falhou: {run_url}\n\n"
    "A release publicada continua valendo. O disparo seguinte tenta de novo; cada nova falha comenta aqui, e esta "
    "issue fecha sozinha na primeira geração agendada que passar.",
    "Falhou de novo em {when}: {run_url}",
    "A geração agendada de {when} passou: {run_url}")

WEIGHTS = Notice(
    "Estudo dos pesos falhando",
    "O estudo dos pesos de {when} falhou: {run_url}\n\n"
    "A geração e a release publicadas não mudam. O passo que reprovou diz o que houve:\n\n"
    "- \"Conferir o que ficou sem estudar\": o resto do lote subiu, e o log diz qual município ou estado falhou e por "
    "quê. Ele fica com o peso velho até deixar de falhar.\n"
    "- Qualquer outro: o lote desta semana se perdeu, e a geração seguinte parte das tabelas da última vez que o "
    "estudo deu certo.\n\n"
    "Cada nova falha comenta aqui, e esta issue fecha sozinha na primeira vez que o estudo passar.",
    "Falhou de novo em {when}: {run_url}",
    "O estudo dos pesos de {when} passou: {run_url}")

STALE = Notice(
    "Publicação parada",
    "Conferido em {when}: {detail}.\n\n"
    "A geração é semanal, no domingo, e a última já devia ter saído. O que conferir, nesta ordem:\n\n"
    f"1. O workflow [gerar]({config.REPOSITORY_URL}/actions/workflows/gerar.yml). Se ele estiver desligado, o botão "
    "\"Enable workflow\" religa o agendamento.\n"
    "2. A última execução agendada dele. Se falhou, o motivo está nela e na issue \"Geração falhando\"; se passou sem "
    "gerar, o job interval diz por quê.\n"
    "3. Se não há execução nos últimos dias, o agendamento do GitHub não disparou. O botão \"Run workflow\", com "
    "\"publish\" marcado, gera e publica na hora.\n\n"
    "Execução que conferiu: {run_url}\n\n"
    "A conferência é diária: enquanto a publicação seguir parada, comenta aqui uma vez por semana, e fecha esta issue "
    "sozinha quando sair uma geração nova.",
    "Segue parada em {when}: {detail} ({run_url})",
    "A geração publicada voltou a ser recente em {when}: {detail} ({run_url})",
    quiet=timedelta(days=6, hours=12))  # uma vez por semana, com folga para o agendamento que atrasa

ROUTES = Notice(
    "Rotas de referência fora da faixa",
    "{detail}\n\n"
    "Nada parou, e os pacotes estão no ar: sair da faixa quer dizer que o mapa mudou naquele caminho, para melhor ou "
    "para pior. Para cada rota:\n\n"
    "1. Ver no openstreetmap.org o que mudou no caminho: uma obra, um limite de velocidade, uma balsa, um acesso.\n"
    "2. Se o mapa está certo, aceitar o valor novo com o comando acima, na pasta `gerador/`, e fazer o commit do "
    "`rotas_referencia.json`.\n"
    "3. Se está errado, o conserto é no próprio OpenStreetMap; a geração seguinte já sai com ele.\n\n"
    "Conferido em {when}: {run_url}\n\n"
    "A conferência é diária, e este texto acompanha a lista; só uma rota nova nela vira comentário. A issue fecha "
    "sozinha quando todas estiverem na faixa.",
    "Nova na lista em {when} ({run_url}):\n\n{detail}",
    "Conferido em {when}: {detail} ({run_url})",
    listing=True)


BROKEN = Notice(
    "Release diferente do catálogo",
    "Em {when}, {detail}.\n\n"
    "O `catalogo.json` publicado aponta para esses arquivos: quem baixa um deles recebe um erro, ou um arquivo que não passa "
    "na conferência do sha256. A geração não troca nem apaga um arquivo desses depois de publicado, e a limpeza das "
    "gerações antigas nunca leva a do catálogo: o que mudou, mudou por fora.\n\n"
    f"O conserto é publicar outra geração: no [gerar]({config.REPOSITORY_URL}/actions/workflows/gerar.yml), o botão "
    "\"Run workflow\", com \"publish\" marcado. No mesmo dia da geração publicada ele pode recusar, por ser o mesmo "
    "`build_id`: aí, no dia seguinte. A de domingo também conserta.\n\n"
    "Execução que conferiu: {run_url}\n\n"
    "A conferência é diária: enquanto seguir assim, comenta aqui uma vez por semana, e fecha esta issue sozinha quando a "
    "release e o catálogo baterem.",
    "Segue assim em {when}: {detail} ({run_url})",
    "Voltou a bater em {when}: {detail} ({run_url})",
    quiet=STALE.quiet)


def outcome(interval: str, generate: str) -> str:
    """'falhou', 'ok' ou 'nada', a partir dos resultados dos jobs (success, failure, cancelled, skipped). O job do aviso só
    roda em execução agendada (o `if` do workflow), e ali 'cancelled' conta como falha: é como termina o job que passa do
    timeout-minutes ("GitHub automatically cancels it"). Pulado (o interval disse "ainda não") não diz nada."""
    if {interval, generate} & {"failure", "cancelled"}:
        return "falhou"
    if generate == "success":
        return "ok"
    return "nada"


def weights_outcome(weights: str) -> str:
    """'falhou', 'ok' ou 'nada' para o job weights. Cancelado conta como falha, como em outcome(): o estudo que passa do
    tempo termina assim. Pulado (não houve publicação) não diz nada: a issue fica como está."""
    return {"failure": "falhou", "cancelled": "falhou", "success": "ok"}.get(weights, "nada")


def stale_outcome(built_at: Optional[str], now: datetime, last_commit: Optional[datetime] = None) -> Tuple[str, str]:
    """('falhou' ou 'ok', detalhe) para a idade da geração publicada. Sem a data (sem catálogo, ou com um que não dá para
    ler) também é 'falhou': quem baixa os pacotes lê o mesmo arquivo. Com a data do último commit, o detalhe de uma
    publicação parada diz quando o GitHub desliga os agendamentos."""
    try:
        days = (now - schedule.parse_utc(built_at)) / timedelta(days=1)
    except ValueError:
        problem = "o `catalogo.json` publicado não existe ou não tem a data da geração"
    else:
        age = f"a geração publicada é de {built_at} (" + f"{days:.1f}".replace(".", ",") + " dias)"
        if days <= STALE_DAYS:
            return "ok", age
        problem = f"{age}, mais velha que o limite de {STALE_DAYS} dias"
    if last_commit is not None:
        off = (last_commit + timedelta(days=IDLE_DAYS)).strftime("%Y-%m-%d")
        problem += (f". Sem nenhum commit no repositório até {off} ({IDLE_DAYS} dias depois do último), o GitHub "
                    "desliga todos os agendamentos, o desta conferência também, e nada mais avisa")
    return "falhou", problem


def routes_outcome(catalog: Path, fetch: reference_routes.Fetch = net.fetch_text) -> Tuple[str, str]:
    """('falhou', 'ok' ou 'nada', detalhe) para as rotas de referência, com as medidas que a geração publicada levou na
    release. Sem elas (uma release de antes, a rede falhou, outro motor), 'nada'."""
    book = reference_routes.load()
    measured, problem = reference_routes.published(catalog, book, fetch)
    if not measured:
        return "nada", problem or "a release publicada não tem medidas das rotas de referência para comparar"
    verdict = reference_routes.judge(book, measured)
    lines = verdict.breaks + verdict.warnings
    if not lines:
        return "ok", f"as {len(measured)} rotas de referência da geração publicada estão na faixa"
    return "falhou", ("\n".join(f"- {line}" for line in lines)
                      + f"\n\nPara aceitar: `python scripts/routes.py accept --only {' '.join(verdict.pairs)}`")


def release_outcome(gh: Gh, catalog: Path) -> Tuple[str, str]:
    """('falhou', 'ok' ou 'nada', detalhe): a release da geração publicada está no ar com todos os arquivos que o catálogo
    descreve? Pelo tamanho e pelo sha256 que o GitHub informa, sem baixar nada. Sem um catálogo que dê para ler (assunto
    de `stale_outcome`), ou sem o GitHub responder, 'nada'."""
    try:
        cat = json.loads(catalog.read_text(encoding="utf-8"))
        tag, described = cat["build_id"], len(publishing.described_files(cat))
        state, assets = publishing.release_state(gh, tag)
    except (OSError, ValueError, KeyError, TypeError, publishing.GhError) as e:
        return "nada", f"não deu para conferir os arquivos da release publicada ({e.__class__.__name__}: {e})"
    if state != "publicada":
        return "falhou", f"a release {tag}, a do catálogo publicado, não está no ar"
    wrong = publishing.mismatches(cat, assets)
    if wrong:
        more = f" e mais {len(wrong) - LISTED_FILES}" if len(wrong) > LISTED_FILES else ""
        return "falhou", (f"a release {tag}, a do catálogo publicado, não tem, ou tem com outro conteúdo: "
                          f"{', '.join(wrong[:LISTED_FILES])}{more}")
    return "ok", f"a release {tag} tem os {described} arquivos que o catálogo descreve"


def open_issue(gh: Gh, title: str) -> Optional[Dict[str, Any]]:
    """A issue aberta com o título exato (`number`, `updatedAt` e `body`) por um de AUTHORS, ou None. O repositório é
    público: a de outra pessoa com o mesmo título calaria o aviso. A lista, e não a busca, que demora a ver issue nova; e
    funda, porque ela vem das mais novas para as mais velhas."""
    issues = json.loads(_run(gh, ["issue", "list", "--state", "open", "--limit", "1000",
                                  "--json", "number,title,updatedAt,body,author"]))
    found = [i for i in issues if i.get("title") == title and (i.get("author") or {}).get("login") in AUTHORS]
    return min(found, key=lambda i: i["number"]) if found else None


def sync(gh: Gh, result: str, run_url: str, now: datetime, notice: Notice = GENERATION, detail: str = "") -> str:
    """Põe a issue de `notice` de acordo com o resultado. Devolve o que fez: aberta, comentada, atualizada (só o texto),
    já aberta (a lista é a mesma), avisada há pouco (dentro do silêncio dela), fechada ou nada."""
    if result not in ("falhou", "ok"):
        return "nada"
    text = dict(when=now.strftime("%Y-%m-%d %H:%M UTC"), run_url=run_url, detail=detail)
    issue = open_issue(gh, notice.title)
    if issue is None:
        if result == "ok":
            return "nada"
        _run(gh, ["issue", "create", "--title", notice.title, "--body", notice.opening.format(**text)])
        return "aberta"
    number = str(issue["number"])
    if result == "ok":
        _run(gh, ["issue", "close", number, "--comment", notice.closing.format(**text)])
        return "fechada"
    if notice.listing:
        body = issue["body"].replace("\r\n", "\n")
        if detail in body:
            return "já aberta"
        _run(gh, ["issue", "edit", number, "--body", notice.opening.format(**text)])
        text["detail"] = "\n".join(line for line in detail.splitlines()
                                   if line.startswith("- ") and line.split(": ")[0] not in body)
        if not text["detail"]:
            return "atualizada"
    elif notice.quiet and now - schedule.parse_utc(issue["updatedAt"]) < notice.quiet:
        return "avisada há pouco"
    _run(gh, ["issue", "comment", number, "--body", notice.again.format(**text)])
    return "comentada"


def sync_all(gh: Gh, run_url: str, now: datetime, checks: Sequence[Tuple[Notice, str, str, str]]) -> None:
    """Cada conferência (`Notice`, resultado, detalhe da issue, texto do log) na issue dela, com uma linha de log. Uma que
    o gh não conseguiu mexer não impede as outras: todas rodam, e o erro derruba o job no fim."""
    failed = False
    for notice, result, detail, shown in checks:
        try:
            done = sync(gh, result, run_url, now, notice, detail)
        except AlertError as e:
            failed = True
            done = f"ERRO ({e})"
        print(f"{shown} -> {result}; issue \"{notice.title}\": {done}")
    if failed:
        raise SystemExit(1)
