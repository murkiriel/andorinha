"""Publica a geração de data/dist/: sobe os pacotes numa release do GitHub e grava o catalogo.json na raiz.

    python scripts/publish.py                  # só confere (nada é publicado)
    python scripts/publish.py --release        # confere, sobe a release <build_id> e grava o catálogo
    python scripts/publish.py --release --commit --push   # e ainda faz commit e push do catalogo.json e do README
    python scripts/publish.py --accept-drop    # passa por cima da trava de queda (publishing.drops)
    python scripts/publish.py --accept-older   # publica uma geração de OSM mais antigo que a publicada
    python scripts/publish.py --prune --dry-run   # só lista as releases antigas que a limpeza apagaria
    python scripts/publish.py --prune          # apaga as releases antigas (a publicação com --push já faz isso)

A ordem importa: primeiro os pacotes sobem para a release (com o LICENCA-DADOS.txt e uma cópia do catalogo.json da
geração), só depois o catalogo.json da raiz e a tabela "Baixar por estado" do README mudam (os dois no mesmo commit). Assim ninguém
lê um catálogo que aponta para arquivos que ainda não existem. A release sobe como rascunho e só é publicada
com todos os pacotes presentes, do tamanho certo e com o sha256 do arquivo; se a subida cair no meio, rodar de novo
retoma do que falta. Usa o `gh` (GitHub CLI) já logado.

Não publica se:
- a geração ainda roda ou caiu no meio (marca GERACAO_EM_ANDAMENTO em data/dist/),
- a versão do Valhalla do catálogo não é a do gerador (config.VALHALLA_VERSION),
- algum pacote falta, não bate o sha256 ou passa do limite do GitHub Releases,
- algum arquivo de apoio dos municípios falta, não bate o sha256 ou sumiu de um catálogo que já os tinha,
- alguma das duas tabelas de pesos (pesos_moto_municipios.csv e pesos_moto_estados.csv, que sobem na release e de que a
  geração seguinte parte) falta ou não bate o sha256 do catálogo,
- algum pacote perdeu mais de 5% dos tiles em relação ao catalogo.json publicado, ou mais de 10% quando o extrato vem
  de outra fonte que o da publicada, ou mais de 5% do tamanho dos tiles com a mesma fonte e o mesmo Valhalla
  (--accept-drop),
- a geração usa um OpenStreetMap mais antigo que o da publicada (--accept-older),
- já existe uma release PUBLICADA com o mesmo build_id (um rascunho é retomado), salvo quando o catalogo.json da raiz
  ainda não aponta para ela e ela confere com o catálogo dela: a publicação anterior caiu antes do push, e segue esse
  catálogo para o commit,
- com --commit, o git do repositório não está com o e-mail anônimo do GitHub,
- com --push, o catálogo não teria como ser enviado (ensaiado antes de a release subir, com `git push --dry-run`) ou o
  catalogo.json do branch mudou durante a geração (outra execução publicou),
- o README da raiz está sem os marcadores da tabela "Baixar por estado", que vai no mesmo commit.

O que uma queda de rede interrompe é tentado de novo, por uns 2,5 minutos. Antes do push, o git faz `pull --rebase` do
mesmo branch.

Depois do push do catálogo novo, as releases antigas são apagadas: ficam a do catálogo e as anteriores mais recentes,
config.KEEP_GENERATIONS no total (publishing.releases_to_delete). Só depois do push, porque até ali o catálogo
publicado ainda aponta para a geração anterior. Se a limpeza falhar, vira aviso: a geração já está publicada, e a
próxima publicação tenta de novo.

A lógica fica em andorinha/publishing.py.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha import config, publishing  # noqa: E402
from andorinha.util import utf8_output  # noqa: E402


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(config.REPO), *args], capture_output=True, text=True)


def prune(dry_run: bool) -> None:
    """O modo --prune: a limpeza das releases antigas sozinha, pela geração do catalogo.json da raiz."""
    root_catalog = config.REPO / "catalogo.json"
    if not root_catalog.exists():
        sys.exit("Sem catalogo.json na raiz: nada publicado, nada a apagar.")
    tag = json.loads(root_catalog.read_text(encoding="utf-8"))["build_id"]
    try:
        doomed = publishing.prune_releases(publishing.gh_real, tag, config.KEEP_GENERATIONS, dry_run)
    except (publishing.GhError, publishing.PruneRefused) as e:
        sys.exit(f"Limpeza não feita: {e}")
    kept = f"catálogo em {tag}, ficam {config.KEEP_GENERATIONS} gerações"
    if not doomed:
        print(f"Nenhuma release antiga a apagar ({kept}).")
    elif dry_run:
        print(f"Apagaria ({kept}): {', '.join(doomed)}.")
    else:
        print(f"Releases antigas apagadas ({kept}): {', '.join(doomed)}.")


def main() -> None:
    utf8_output()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--release", action="store_true", help="sobe a release e grava o catalogo.json na raiz")
    ap.add_argument("--commit", action="store_true", help="commit do catalogo.json e do README (exige --release)")
    ap.add_argument("--push", action="store_true", help="push do commit (exige --commit)")
    ap.add_argument("--accept-drop", action="store_true",
                    help="publica mesmo com pacote que perdeu tiles, ou o que há neles")
    ap.add_argument("--accept-older", action="store_true",
                    help="publica mesmo com OpenStreetMap mais antigo que o da geração publicada")
    ap.add_argument("--prune", action="store_true",
                    help=f"só apaga as releases antigas (ficam {config.KEEP_GENERATIONS} gerações); não publica nada")
    ap.add_argument("--dry-run", action="store_true", help="com --prune: lista o que apagaria, sem apagar")
    args = ap.parse_args()
    problem = publishing.flags_problem(args.release, args.commit, args.push, args.prune, args.dry_run)
    if problem:
        ap.error(problem)
    if args.prune:
        prune(args.dry_run)
        return

    cat = json.loads((config.DIST / "catalogo.json").read_text(encoding="utf-8"))
    root_catalog = config.REPO / "catalogo.json"
    published = json.loads(root_catalog.read_text(encoding="utf-8")) if root_catalog.exists() else None

    problems = publishing.check(cat, published, args.accept_drop, args.accept_older)
    if args.commit:
        identity = publishing.identity_problem(_git("config", "user.email").stdout)
        if identity:
            problems.append(identity)
    if problems:
        print("Não publicado:")
        for p in problems:
            print("  -", p)
        sys.exit(1)
    packages = publishing.entries(cat)
    total = sum(e["bytes"] for e in packages.values())
    print(f"Geração {cat['build_id']} conferida: {len(packages)} pacotes, {total / 1e9:.2f} GB, "
          f"Valhalla {cat['valhalla_version']}, OSM de {cat['osm']['timestamp']}")
    if not args.release:
        print("Nada publicado (use --release).")
        return
    if args.push:
        problem = publishing.rehearse_push(publishing.git_real, root_catalog)
        if problem:
            sys.exit(f"Não publicado: {problem}.")
    readme = config.REPO / "README.md"  # lido depois do ensaio: é o da ponta do branch
    try:
        publishing.update_readme(readme.read_text(encoding="utf-8"), publishing.downloads_table(cat))
    except ValueError as e:
        sys.exit(f"Não publicado: {e}.")

    tag = cat["build_id"]
    files = publishing.release_files(cat, config.DIST)  # os pacotes, os arquivos de apoio, as tabelas de pesos, o LICENCA-DADOS.txt e o catalogo.json
    notes = (f"Tiles de roteamento do Valhalla {cat['valhalla_version']} para o Brasil, OpenStreetMap de "
             f"{cat['osm']['timestamp']}. Índice desta geração: {publishing.CATALOG_FILE}, nesta release; o da raiz "
             f"do repositório aponta sempre para a geração mais recente.\n\n{config.ATTRIBUTION}")
    try:
        publishing.publish_release(publishing.gh_real, tag, files, f"Andorinha {tag}", notes)
        print(f"Release {tag} publicada com {len(publishing.package_files(cat))} pacotes, "
              f"{len(publishing.municipality_files(cat))} arquivos de municípios, {len(publishing.weights_tables(cat))} "
              f"tabelas de pesos, o {publishing.LICENSE_FILE} e o {publishing.CATALOG_FILE}.")
        shutil.copyfile(config.DIST / "catalogo.json", root_catalog)
    except publishing.GhError as e:
        sys.exit(f"Release não publicada: {e}")
    except publishing.ReleaseAlreadyPublished as e:
        if (published or {}).get("build_id") == tag:
            sys.exit(f"Release não publicada: {e}")
        try:
            text = publishing.published_catalog(publishing.gh_real, tag, cat["valhalla_version"])
        except (publishing.GhError, publishing.ReleaseAlreadyPublished, ValueError, KeyError) as problem:
            sys.exit(f"Release não publicada: {e} O catálogo dela não serve: {problem}")
        cat = json.loads(text)
        root_catalog.write_text(text, encoding="utf-8", newline="\n")
        print(f"A release {tag} já estava publicada e o catálogo da raiz não apontava para ela: segue o catálogo dela.")

    readme.write_text(publishing.update_readme(readme.read_text(encoding="utf-8"), publishing.downloads_table(cat)),
                      encoding="utf-8")
    print(f"catalogo.json e a tabela de downloads do README gravados ({config.REPO})")
    if args.commit:
        commit_files = ["catalogo.json", "README.md"]
        for command in (["add", *commit_files], ["commit", "-m", f"Geração {tag}", "--", *commit_files]):
            r = _git(*command)
            if r.returncode != 0:
                sys.exit(f"git {' '.join(command)} falhou: {r.stderr.strip() or r.stdout.strip()}")
        if args.push:
            try:
                publishing.push_with_retry(publishing.git_real)
            except publishing.GitError as e:
                sys.exit(f"{e}\nA release {tag} já está no ar, e o catálogo publicado ainda é o anterior: rode de novo (do "
                         "mesmo extrato, a release é aproveitada).")
    if args.push:  # só agora o catálogo publicado aponta para a geração nova
        deleted, warning = publishing.prune_after_publish(publishing.gh_real, tag, config.KEEP_GENERATIONS)
        if deleted:
            print(f"Releases antigas apagadas: {', '.join(deleted)}.")
        if warning:
            print(f"::warning::{warning}")


if __name__ == "__main__":
    main()
