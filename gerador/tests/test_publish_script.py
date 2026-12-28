"""scripts/publish.py de ponta a ponta até o push, com um git de verdade em pastas temporárias e um `gh` falso."""
import contextlib
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from andorinha import config, publishing  # noqa: E402

_spec = importlib.util.spec_from_file_location("publish_script", ROOT / "scripts" / "publish.py")
assert _spec is not None and _spec.loader is not None
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

TAG = "2026-11-22-709f550d"
IDENTITY = ("-c", "user.name=robo", "-c", "user.email=1+robo@users.noreply.github.com", "-c", "commit.gpgsign=false")


def git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *IDENTITY, *args], check=True, capture_output=True, text=True).stdout


def catalog(build_id: str, package: bytes, built_at: str = "2026-11-22T10:00:00Z") -> dict:
    item = {"file": "andorinha-base.tar.zst", "bytes": len(package), "sha256": hashlib.sha256(package).hexdigest()}
    return {"build_id": build_id, "built_at": built_at, "valhalla_version": config.VALHALLA_VERSION,
            "osm": {"timestamp": "2026-11-21T00:00:00Z"}, "base": item, "states": {}}


class FakeGh:
    """Uma release publicada guardada em memória: {arquivo: conteúdo}."""

    def __init__(self, published=None):
        self.published = published

    def __call__(self, args):
        action = args[1]
        if action == "view":
            if self.published is None:
                return 1, "", "release not found"
            assets = [{"name": n, "size": len(b), "digest": "sha256:" + hashlib.sha256(b).hexdigest()}
                      for n, b in self.published.items()]
            return 0, json.dumps({"isDraft": False, "assets": assets}), ""
        if action == "download":
            return 0, self.published[args[args.index("--pattern") + 1]].decode(), ""
        return 1, "", f"comando inesperado: {args}"


class PublishScriptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.remote, self.job, self.other, self.dist = (base / n for n in ("remoto.git", "job", "outro", "dist"))
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.job)], check=True, capture_output=True)
        (self.job / "catalogo.json").write_text(json.dumps(catalog("2026-11-15-498f9792", b"antes")), encoding="utf-8")
        (self.job / "README.md").write_text("antes\n", encoding="utf-8")
        git(self.job, "add", ".")
        git(self.job, "commit", "-q", "-m", "inicio")
        git(self.job, "push", "-q", "origin", "HEAD:main")
        git(self.job, "branch", "-q", "--set-upstream-to=origin/main")
        for key, value in (("user.name", "robo"), ("user.email", "1+robo@users.noreply.github.com"),
                           ("commit.gpgsign", "false")):
            git(self.job, "config", key, value)
        self.dist.mkdir()
        self.package = b"tiles" * 10
        self.new = catalog(TAG, self.package)
        (self.dist / "catalogo.json").write_text(json.dumps(self.new), encoding="utf-8")
        (self.dist / "andorinha-base.tar.zst").write_bytes(self.package)

    def run_script(self, gh, release=None, update_readme=lambda text, table: table + "\n"):
        """Roda `publish.py --release --commit --push`; `release`: o que publish_release faz (None: o de verdade)."""
        patches = [mock.patch.object(config, "REPO", self.job), mock.patch.object(config, "DIST", self.dist),
                   mock.patch.object(publishing, "gh_real", gh),
                   mock.patch.object(publishing, "check", lambda *a: []),
                   mock.patch.object(publishing, "release_files", lambda cat, dist: [dist / cat["base"]["file"]]),
                   mock.patch.object(publishing, "downloads_table", lambda cat: cat["build_id"]),
                   mock.patch.object(publishing, "update_readme", update_readme),
                   mock.patch.object(sys, "argv", ["publish.py", "--release", "--commit", "--push"])]
        if release:
            patches.append(mock.patch.object(publishing, "publish_release", release))
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with contextlib.redirect_stdout(out):
                script.main()
        return out.getvalue()

    def remote_file(self, name: str) -> str:
        return git(self.remote, "show", f"main:{name}")

    def test_a_commit_that_arrived_during_the_generation_does_not_lose_the_catalog(self):
        # o Dependabot junta um commit enquanto a geração roda
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.other)], check=True, capture_output=True)
        (self.other / "requirements.txt").write_text("x==2\n", encoding="utf-8")
        git(self.other, "add", ".")
        git(self.other, "commit", "-q", "-m", "Bump x")
        git(self.other, "push", "-q")
        self.run_script(FakeGh(), release=lambda *a: None)
        self.assertEqual(TAG, json.loads(self.remote_file("catalogo.json"))["build_id"])
        self.assertEqual("x==2\n", self.remote_file("requirements.txt"))

    def another_publication(self) -> str:
        """Outra execução publica (muda o catálogo no GitHub) depois do checkout do job; devolve o build_id dela."""
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.other)], check=True, capture_output=True)
        other = "2026-11-20-aaaaaaaa"
        (self.other / "catalogo.json").write_text(json.dumps(catalog(other, b"da outra")), encoding="utf-8")
        (self.other / "README.md").write_text(other + "\n", encoding="utf-8")
        git(self.other, "commit", "-q", "-am", f"Geração {other}")
        git(self.other, "push", "-q")
        return other

    def test_nothing_goes_up_if_another_run_published_after_the_checkout(self):
        """O commit do catálogo daria conflito com o da outra publicação, depois de a release já estar no ar: ficaria uma
        release que nenhum catálogo aponta. Tem de parar antes de criar a release."""
        other = self.another_publication()
        released = []
        with self.assertRaises(SystemExit) as stop:
            self.run_script(FakeGh(), release=lambda *a: released.append(a))
        self.assertEqual([], released)
        self.assertIn(other, str(stop.exception))
        self.assertEqual(other, json.loads(self.remote_file("catalogo.json"))["build_id"])

    def test_nothing_goes_up_if_the_readme_lost_the_markers(self):
        """A tabela do README vai no commit do catálogo: descobrir que ela não entra só depois da release deixaria cada
        disparo com mais uma release sem catálogo."""
        released, real = [], publishing.update_readme
        with self.assertRaises(SystemExit) as stop:
            self.run_script(FakeGh(), release=lambda *a: released.append(a), update_readme=real)  # o README é "antes"
        self.assertEqual([], released)
        self.assertIn("marcadores", str(stop.exception))

    def test_the_shallow_checkout_of_actions_also_takes_a_commit_that_arrived(self):
        """O actions/checkout traz só o último commit (depth 1): o fetch, o rebase e o push têm de funcionar nele."""
        shallow = self.job.parent / "raso"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.remote.as_uri(), str(shallow)], check=True,
                       capture_output=True)
        for key, value in (("user.name", "robo"), ("user.email", "1+robo@users.noreply.github.com"),
                           ("commit.gpgsign", "false")):
            git(shallow, "config", key, value)
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.other)], check=True, capture_output=True)
        for n in ("1", "2"):
            (self.other / "requirements.txt").write_text(f"x=={n}\n", encoding="utf-8")
            git(self.other, "add", ".")
            git(self.other, "commit", "-q", "-m", f"Bump x {n}")
        git(self.other, "push", "-q")
        self.job = shallow
        self.run_script(FakeGh(), release=lambda *a: None)
        self.assertEqual(TAG, json.loads(self.remote_file("catalogo.json"))["build_id"])
        self.assertEqual("x==2\n", self.remote_file("requirements.txt"))

    def test_without_the_network_to_check_the_catalog_the_publication_goes_on_with_a_warning(self):
        """A conferência é um cuidado a mais: um fetch que falha não joga fora uma geração pronta."""
        def fake_git(*args):
            if args[0] == "rev-parse":
                return 0, "main\n", ""
            return (1, "", "could not resolve host") if args[0] == "fetch" else (0, "", "")

        said = []
        self.assertIsNone(publishing.moved_catalog(fake_git, log=said.append))
        self.assertIn("could not resolve host", said[-1])
        self.assertTrue(said[-1].startswith("::warning::"))

    def test_a_published_release_the_root_does_not_point_to_goes_on_with_its_own_catalog(self):
        # a publicação anterior caiu antes do push; os pacotes gerados de novo não saíram iguais
        first = b"tiles da primeira vez"
        released = json.dumps(catalog(TAG, first, built_at="2026-11-22T06:00:00Z")).encode()
        gh = FakeGh({"andorinha-base.tar.zst": first, "catalogo.json": released})
        self.run_script(gh)
        self.assertEqual(released.decode(), self.remote_file("catalogo.json"))
        self.assertEqual(TAG + "\n", self.remote_file("README.md"))

    def assert_refused(self, gh, words):
        before = self.remote_file("catalogo.json")
        with self.assertRaises(SystemExit) as stop:
            self.run_script(gh)
        self.assertIn(words, str(stop.exception))
        self.assertEqual(before, self.remote_file("catalogo.json"))

    def test_a_published_release_that_does_not_match_its_catalog_is_refused(self):
        released = json.dumps(catalog(TAG, b"tiles da primeira vez")).encode()
        self.assert_refused(FakeGh({"andorinha-base.tar.zst": b"outra coisa", "catalogo.json": released}),
                            "não confere com o catálogo dela em andorinha-base.tar.zst")
        self.assert_refused(FakeGh({"andorinha-base.tar.zst": self.package}), "não traz o catalogo.json")

    def test_a_published_release_the_root_already_points_to_is_still_refused(self):
        (self.job / "catalogo.json").write_text(json.dumps(self.new), encoding="utf-8")
        git(self.job, "commit", "-q", "-am", "ja publicada")
        git(self.job, "push", "-q")
        self.assert_refused(FakeGh({"andorinha-base.tar.zst": self.package}), "já está publicada")

    def test_a_refused_push_is_tried_again(self):
        answers = iter([(1, "", "rejected"), (0, "", "")])
        calls = []

        def fake_git(*args):
            calls.append(args[0])
            if args[0] == "rev-parse":
                return 0, "main\n", ""
            return next(answers) if args[0] == "push" else (0, "", "")

        publishing.push_with_retry(fake_git, log=lambda text: None)
        self.assertEqual(["rev-parse", "pull", "push", "pull", "push"], calls)


if __name__ == "__main__":
    unittest.main()
