"""As rotas de referência (andorinha/reference_routes.py) pela linha de comando.

    python scripts/routes.py measure                       # mede os tiles de data/build/ e compara; sai com 1 se quebrou
    python scripts/routes.py measure --tiles <pasta>       # o mesmo, sobre pacotes extraídos (a base e as 27 UFs)
    python scripts/routes.py compare                       # compara as medidas da release publicada, sem o Valhalla
    python scripts/routes.py table                         # as medidas da release publicada numa tabela em Markdown
    python scripts/routes.py accept --only foz-curitiba    # a mudança é do mapa: o valor publicado vira a referência
    python scripts/routes.py accept                        # idem, em todos os pares

`compare`, `table` e `accept` leem as medidas da release do catalogo.json da raiz, ou de `--measures <arquivo>` (o que o
`measure --out` e a geração gravam). `accept` reescreve gerador/rotas_referencia.json: confira o mapa antes e faça o
commit. Para um par novo, escreva no arquivo o id, o nome, as UFs, o motivo e os pontos, e rode `measure --out` e
`accept --only <id> --measures`.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Callable, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha import config, net, reference_routes  # noqa: E402


def main(argv: Optional[Sequence[str]] = None, fetch: Callable[[str], str] = net.fetch_text) -> None:
    for stream in (sys.stdout, sys.stderr):  # acentos certos também com a saída redirecionada para arquivo
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=["measure", "compare", "table", "accept"])
    ap.add_argument("--tiles", type=Path, default=config.BUILD / "valhalla_tiles", help="measure: a pasta dos tiles")
    ap.add_argument("--out", type=Path, help="measure: grava as medidas neste arquivo")
    ap.add_argument("--measures", type=Path, help="lê as medidas deste arquivo, não da release publicada")
    ap.add_argument("--only", nargs="+", metavar="ID", help="accept: só estes pares")
    ap.add_argument("--reference", type=Path, default=reference_routes.REFERENCE_FILE, help="o arquivo de referência")
    args = ap.parse_args(argv)

    book = reference_routes.load(args.reference)
    catalog = json.loads((config.REPO / "catalogo.json").read_text(encoding="utf-8"))
    if args.action == "measure":
        measured = reference_routes.measure_all(args.tiles, book)
        if args.out:
            args.out.write_text(reference_routes.measures_json(book, measured, ""), encoding="utf-8")
    else:
        text = (args.measures.read_text(encoding="utf-8") if args.measures
                else fetch(catalog["release_url"] + reference_routes.MEASURES_FILE))
        measured = reference_routes.read_measures(text, book)
        if not measured:
            sys.exit("As medidas são de outro motor, de outro perfil ou de outros pontos: não dá para comparar.")

    if args.action == "accept":
        args.reference.write_text(reference_routes.dump(reference_routes.accept(
            book, measured, catalog["build_id"], args.only)), encoding="utf-8")
        print(f"{args.reference} regravado")
    elif args.action == "table":
        print(reference_routes.table(book, measured), end="")
    else:
        verdict = reference_routes.judge(book, measured)
        for text in [f"QUEBRA: {b}" for b in verdict.breaks] + [f"AVISO: {w}" for w in verdict.warnings]:
            print(text)
        print(f"{len(book.pairs)} pares, {len(verdict.breaks)} quebras, {len(verdict.warnings)} avisos")
        if verdict.pairs:
            print(f"Se foi o mapa que mudou: python scripts/routes.py accept --only {' '.join(verdict.pairs)}")
        if verdict.breaks:
            sys.exit(1)


if __name__ == "__main__":
    main()
