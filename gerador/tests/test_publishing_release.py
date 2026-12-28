"""Publicação da release com um `gh` falso em memória: NENHUM teste aqui chama o GitHub nem o programa gh."""
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha import publishing  # noqa: E402


class FakeGh:
    """Imita as respostas do `gh release ...` usadas pela publicação. `fail_upload_of`: {nome de arquivo: quantos uploads
    seguidos falham}, como uma conexão que cai no meio."""

    def __init__(self):
        self.releases = {}  # tag -> {"draft": bool, "assets": {nome: tamanho}}
        self.commands = []
        self.fail_upload_of = {}
        self.fixed_error = None  # (código, stderr) devolvido para qualquer comando

    def __call__(self, args):
        self.commands.append(list(args))
        if self.fixed_error:
            return self.fixed_error[0], "", self.fixed_error[1]
        action, tag = args[1], args[2]
        rel = self.releases.get(tag)
        if action == "view":
            if rel is None:
                return 1, "", "release not found"
            digests = rel.get("digests", {})
            assets = [{"name": n, "size": s, **({"digest": "sha256:" + digests[n]} if n in digests else {})}
                      for n, s in rel["assets"].items()]
            return 0, json.dumps({"isDraft": rel["draft"], "assets": assets}), ""
        if action == "create":
            self.releases[tag] = {"draft": "--draft" in args, "assets": {}}
            return 0, "", ""
        if action == "upload":
            path = Path(args[3])
            if self.fail_upload_of.get(path.name):
                self.fail_upload_of[path.name] -= 1
                return 1, "", f"upload of {path.name} failed: connection reset"
            if path.name in rel["assets"] and "--clobber" not in args:
                return 1, "", f"asset {path.name} already exists"
            rel["assets"][path.name] = path.stat().st_size
            rel.setdefault("digests", {})[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
            return 0, "", ""
        if action == "edit":
            rel["draft"] = False
            return 0, "", ""
        return 1, "", f"comando inesperado: {args}"

    def uploads(self):
        return [Path(c[3]).name for c in self.commands if c[1] == "upload"]


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(publishing, "RETRY_DELAY", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        folder = Path(self._tmp.name)
        self.files = []
        for name, size in (("andorinha-base.tar.gz", 300), ("andorinha-DF.tar.gz", 200), ("andorinha-GO.tar.gz", 100)):
            (folder / name).write_bytes(b"x" * size)
            self.files.append(folder / name)
        self.gh = FakeGh()

    def tearDown(self):
        self._tmp.cleanup()

    def publish(self):
        publishing.publish_release(self.gh, "2026-09-30-cb859dc3", self.files, "Andorinha", "notas")

    def test_publishes_from_scratch_as_draft_then_publishes(self):
        self.publish()
        rel = self.gh.releases["2026-09-30-cb859dc3"]
        self.assertFalse(rel["draft"])
        self.assertEqual({p.name: p.stat().st_size for p in self.files}, rel["assets"])
        actions = [c[1] for c in self.gh.commands]
        self.assertEqual("create", actions[1])
        self.assertIn("--draft", self.gh.commands[1])
        self.assertEqual("edit", actions[-1])  # publicar é a última coisa

    def test_an_upload_that_fails_is_tried_again(self):
        """São 63 arquivos: uma queda de rede num deles jogava fora a geração inteira."""
        self.gh.fail_upload_of["andorinha-DF.tar.gz"] = publishing.ATTEMPTS - 1
        self.publish()
        self.assertFalse(self.gh.releases["2026-09-30-cb859dc3"]["draft"])
        self.assertEqual(publishing.ATTEMPTS, self.gh.uploads().count("andorinha-DF.tar.gz"))

    def attempts_at(self, said):
        """Quantas vezes se repete um comando que responde sempre com o erro `said`."""
        self.gh.fixed_error = (1, said)
        self.gh.commands.clear()
        with self.assertRaises(publishing.GhError):
            publishing._run(self.gh, ["release", "view"], publishing.ATTEMPTS)
        return len(self.gh.commands)

    def test_only_an_error_that_may_go_away_is_repeated(self):
        for said in ("HTTP 401: Bad credentials", "HTTP 422: Validation Failed", "HTTP 404: Not Found", "release not found"):
            self.assertEqual(1, self.attempts_at(said), said)
        for said in ("HTTP 502: Bad Gateway", "HTTP 403: You have exceeded a secondary rate limit", "connection reset"):
            self.assertEqual(publishing.ATTEMPTS, self.attempts_at(said), said)

    def test_creating_the_release_is_never_repeated(self):
        """Uma resposta que se perdeu deixaria duas releases com o mesmo nome."""
        def gh(args):
            answer = self.gh(args)
            return (1, "", "connection reset") if args[1] == "create" else answer

        with self.assertRaises(publishing.GhError):
            publishing.publish_release(gh, "2026-09-30-cb859dc3", self.files, "Andorinha", "notas")
        self.assertEqual(1, [c[1] for c in self.gh.commands].count("create"))
        self.publish()  # o rascunho que ficou é retomado
        self.assertFalse(self.gh.releases["2026-09-30-cb859dc3"]["draft"])

    def test_a_command_that_hangs_ends_in_an_error(self):
        code, _, error = publishing._command([sys.executable, "-c", "import time; time.sleep(60)"], limit=0.2)
        self.assertNotEqual(0, code)
        self.assertIn("sem terminar", error)

    def test_interrupted_upload_is_resumed(self):
        self.gh.fail_upload_of["andorinha-DF.tar.gz"] = publishing.ATTEMPTS
        with self.assertRaises(publishing.GhError):
            self.publish()
        rel = self.gh.releases["2026-09-30-cb859dc3"]
        self.assertTrue(rel["draft"])  # nada foi publicado pela metade
        self.gh.commands.clear()
        self.publish()  # rodar de novo retoma em vez de recusar
        self.assertFalse(rel["draft"])
        self.assertEqual(3, len(rel["assets"]))
        self.assertNotIn("andorinha-base.tar.gz", self.gh.uploads())  # o que já tinha subido não sobe de novo

    def test_asset_with_wrong_size_is_reuploaded(self):
        self.gh.releases["2026-09-30-cb859dc3"] = {"draft": True, "assets": {"andorinha-base.tar.gz": 7}}
        self.publish()
        self.assertEqual(300, self.gh.releases["2026-09-30-cb859dc3"]["assets"]["andorinha-base.tar.gz"])
        reupload = [c for c in self.gh.commands if c[1] == "upload" and c[3].endswith("andorinha-base.tar.gz")]
        self.assertIn("--clobber", reupload[0])

    def test_asset_of_the_right_size_and_other_content_is_reuploaded(self):
        tag = "2026-09-30-cb859dc3"
        self.gh.releases[tag] = {"draft": True, "assets": {p.name: p.stat().st_size for p in self.files},
                                 "digests": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.files}}
        self.gh.releases[tag]["digests"]["andorinha-DF.tar.gz"] = hashlib.sha256(b"outra geracao").hexdigest()
        self.publish()
        self.assertEqual(["andorinha-DF.tar.gz"], self.gh.uploads())
        self.assertFalse(self.gh.releases[tag]["draft"])

    def test_catalog_is_an_asset_and_is_always_uploaded_again(self):
        """O catalogo.json sobe na release com os pacotes. Numa retomada, os pacotes que já estão lá com o tamanho
        certo não sobem de novo, mas o catálogo sim: refeita com o mesmo build_id, a geração tem outro built_at no
        mesmo tamanho."""
        catalog = Path(self._tmp.name) / "catalogo.json"
        catalog.write_text('{"built_at": "2026-11-15T03:30:00Z"}', encoding="utf-8")
        self.files.append(catalog)
        tag = "2026-09-30-cb859dc3"
        self.gh.releases[tag] = {"draft": True, "assets": {p.name: p.stat().st_size for p in self.files}}
        self.publish()
        self.assertEqual(["catalogo.json"], self.gh.uploads())
        self.assertIn("--clobber", [c for c in self.gh.commands if c[1] == "upload"][0])
        self.assertIn("catalogo.json", self.gh.releases[tag]["assets"])
        self.assertFalse(self.gh.releases[tag]["draft"])

    def test_already_published_release_is_blocked(self):
        self.gh.releases["2026-09-30-cb859dc3"] = {"draft": False, "assets": {}}
        with self.assertRaises(publishing.ReleaseAlreadyPublished):
            self.publish()
        self.assertEqual(["view"], [c[1] for c in self.gh.commands])

    def test_gh_error_shows_command_and_stderr(self):
        self.gh.fixed_error = (1, "HTTP 401: Bad credentials")
        with self.assertRaises(publishing.GhError) as ctx:
            self.publish()
        message = str(ctx.exception)
        self.assertIn("Bad credentials", message)
        self.assertIn("release view", message)

    def test_no_login_is_not_mistaken_for_missing_release(self):
        self.gh.fixed_error = (1, "HTTP 401: Bad credentials")
        with self.assertRaises(publishing.GhError):
            publishing.release_state(self.gh, "2026-09-30-cb859dc3")
        self.assertEqual(1, len(self.gh.commands))  # não tentou criar nada

    def test_a_404_of_another_address_is_not_mistaken_for_missing_release(self):
        self.gh.fixed_error = (1, "HTTP 404: Not Found (https://api.github.com/repos/x/y/releases/7/assets)")
        with self.assertRaises(publishing.GhError):
            publishing.release_state(self.gh, "2026-09-30-cb859dc3")


class RulesTest(unittest.TestCase):
    def test_anonymous_identity(self):
        self.assertIsNone(publishing.identity_problem("14956419+Murkiriel@users.noreply.github.com"))
        self.assertIsNotNone(publishing.identity_problem("alguem@exemplo.com"))
        self.assertIsNotNone(publishing.identity_problem(""))

    def test_older_generation_is_blocked(self):
        published = {"build_id": "2026-10-01-aaaaaaaa", "osm": {"timestamp": "2026-10-01T00:59:51Z"}}
        older = {"build_id": "2026-09-30-bbbbbbbb", "osm": {"timestamp": "2026-09-29T00:59:51Z"}}
        updated = {"build_id": "2026-10-05-cccccccc", "osm": {"timestamp": "2026-10-04T00:59:51Z"}}
        self.assertEqual(1, len(publishing.older_generation(published, older)))
        self.assertEqual([], publishing.older_generation(published, updated))
        self.assertEqual([], publishing.older_generation(None, older))

    def test_inconsistent_flags(self):
        self.assertIsNone(publishing.flags_problem(release=False, commit=False, push=False))
        self.assertIsNone(publishing.flags_problem(release=True, commit=True, push=True))
        self.assertIsNotNone(publishing.flags_problem(release=False, commit=True, push=False))
        self.assertIsNotNone(publishing.flags_problem(release=True, commit=False, push=True))


if __name__ == "__main__":
    unittest.main()
