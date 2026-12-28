"""Confere o que está publicado e põe as issues fixas de acordo. Roda uma vez por dia, pelo workflow vigia.

    python scripts/watch.py --run-url https://github.com/.../runs/123

Três issues: "Publicação parada" (a idade da geração publicada, lida de `--catalog`), "Rotas de referência fora da faixa"
(as medidas que ela levou na release, contra rotas_referencia.json) e "Release diferente do catálogo" (os arquivos que ele
descreve ainda estão na release?). A lógica fica em andorinha/alert.py; o gh precisa de GH_TOKEN com permissão de escrever
issues.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha import alert, config, net, reference_routes, schedule  # noqa: E402
from andorinha.util import utf8_output  # noqa: E402


def last_commit(repo: Path = config.REPO) -> Optional[datetime]:
    """A data do último commit do checkout, ou None (sem git, ou fora de um repositório)."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct"], capture_output=True, text=True)
        return datetime.fromtimestamp(int(r.stdout), timezone.utc)
    except (OSError, ValueError):
        return None


def main(argv: Optional[Sequence[str]] = None, gh: alert.Gh = alert.gh_real, now: Optional[datetime] = None,
         commit_date: Callable[[], Optional[datetime]] = last_commit,
         fetch: reference_routes.Fetch = net.fetch_text) -> None:
    utf8_output()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-url", required=True, help="link da execução")
    ap.add_argument("--catalog", type=Path, default=config.REPO / "catalogo.json",
                    help="catálogo publicado, de onde saem a idade da geração e o endereço da release (padrão: o da raiz)")
    args = ap.parse_args(argv)

    moment = now or datetime.now(timezone.utc)
    stale, age = alert.stale_outcome(schedule.catalog_built_at(args.catalog), moment, commit_date())
    routes, changes = alert.routes_outcome(args.catalog, fetch)
    release, files = alert.release_outcome(gh, args.catalog)
    alert.sync_all(gh, args.run_url, moment, [(alert.STALE, stale, age, age), (alert.ROUTES, routes, changes, changes),
                                              (alert.BROKEN, release, files, files)])


if __name__ == "__main__":
    main()
