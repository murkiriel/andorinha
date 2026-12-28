"""Os avisos nas issues fixas ("Geração falhando", "Estudo dos pesos falhando", "Publicação parada", "Rotas de referência
fora da faixa" e "Release diferente do catálogo"), abertas, comentadas e fechadas pelos workflows gerar e vigia. Nenhum
teste chama o `gh` de verdade nem a rede."""
import copy
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

GENERATOR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GENERATOR))
from andorinha import alert, config, net, reference_routes as routes  # noqa: E402

RUN = "https://github.com/murkiriel/andorinha/actions/runs/123"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


# Um catálogo com um arquivo de cada tipo, e a release dele no ar, como o gh a mostra.
PUBLISHED = {
    "build_id": "2026-11-29-aaaaaaaa", "built_at": "2026-11-29T17:30:00Z", "release_url": "https://exemplo/",
    "base": {"file": "andorinha-base.tar.zst", "bytes": 10, "sha256": "a1"},
    "states": {"DF": {"file": "andorinha-DF.tar.zst", "bytes": 20, "sha256": "b2"}},
    "municipalities": {"weights": {"sha256": "c3"}, "states": {
        "DF": {"file": "andorinha-municipios-DF.geojson.zst", "bytes": 30, "sha256": "d4"}}}}
RELEASE = {"isDraft": False, "assets": [
    {"name": "andorinha-base.tar.zst", "size": 10, "digest": "sha256:a1"},
    {"name": "andorinha-DF.tar.zst", "size": 20, "digest": "sha256:b2"},
    {"name": "pesos_moto_municipios.csv", "size": 40, "digest": "sha256:c3"},
    {"name": "andorinha-municipios-DF.geojson.zst", "size": 30, "digest": "sha256:d4"},
    {"name": "LICENCA-DADOS.txt", "size": 50, "digest": "sha256:e5"}]}


class FakeGh:
    """Imita o `gh issue list/create/comment/edit/close` e o `gh release view` usados pelos avisos. `now` é o relógio do
    GitHub: o `updatedAt` de uma issue é a última vez em que algo a mudou."""

    def __init__(self):
        self.release = copy.deepcopy(RELEASE)  # None: não existe
        self.issues = {}  # número -> {"title", "state", "body", "comments", "updatedAt", "author"}
        self.commands = []
        self.fixed_error = None  # (código, stderr) para qualquer comando
        self.now = NOW

    def add(self, title, state="OPEN", body="", author="app/github-actions"):
        """Uma issue de `author`: o robô do Actions, como a lista do gh o escreve, ou o login de uma pessoa."""
        number = len(self.issues) + 1
        self.issues[number] = {"title": title, "state": state, "body": body, "comments": [],
                               "author": {"is_bot": author.startswith("app/"), "login": author}}
        self.touch(number)
        return number

    def touch(self, number):
        self.issues[number]["updatedAt"] = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def value(self, args, flag):
        return args[args.index(flag) + 1]

    def __call__(self, args):
        self.commands.append(list(args))
        if self.fixed_error:
            return self.fixed_error[0], "", self.fixed_error[1]
        action = args[1]
        if args[0] == "release":
            return (0, json.dumps(self.release), "") if self.release else (1, "", "release not found")
        if action == "list":
            state = self.value(args, "--state").upper()
            fields = self.value(args, "--json").split(",")
            found = [{f: {"number": n, **i}[f] for f in fields} for n, i in self.issues.items() if i["state"] == state]
            return 0, json.dumps(found[::-1][:int(self.value(args, "--limit"))]), ""  # as mais novas primeiro
        if action == "create":
            number = self.add(self.value(args, "--title"), body=self.value(args, "--body"))
            return 0, f"https://github.com/x/y/issues/{number}\n", ""
        number = int(args[2])
        self.touch(number)
        if action == "edit":
            self.issues[number]["body"] = self.value(args, "--body")
            return 0, "", ""
        if action == "comment":
            self.issues[number]["comments"].append(self.value(args, "--body"))
            return 0, "", ""
        if action == "close":
            self.issues[number]["state"] = "CLOSED"
            self.issues[number]["comments"].append(self.value(args, "--comment"))
            return 0, "", ""
        return 1, "", f"comando inesperado: {args}"


class OutcomeTest(unittest.TestCase):
    """Os resultados dos jobs (success, failure, cancelled, skipped) viram falhou, ok ou nada."""

    def test_generation_that_failed(self):
        self.assertEqual("falhou", alert.outcome("success", "failure"))

    def test_interval_that_failed(self):
        self.assertEqual("falhou", alert.outcome("failure", "skipped"))

    def test_generation_that_passed(self):
        self.assertEqual("ok", alert.outcome("success", "success"))

    def test_not_the_time_to_generate(self):
        """O dia a dia: o interval diz "ainda não" e o build é pulado. Não é falha nem sucesso."""
        self.assertEqual("nada", alert.outcome("success", "skipped"))

    def test_cancelled_is_how_a_job_that_ran_out_of_time_ends(self):
        """O aviso só roda em execução agendada: o cancelamento à mão de um disparo à mão nem chega aqui."""
        self.assertEqual("falhou", alert.outcome("success", "cancelled"))
        self.assertEqual("falhou", alert.outcome("cancelled", "skipped"))


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh()

    def sync(self, result):
        return alert.sync(self.gh, result, RUN, NOW)

    def open_ones(self):
        return [i for i in self.gh.issues.values() if i["state"] == "OPEN"]

    def test_first_failure_opens_the_issue(self):
        self.assertEqual("aberta", self.sync("falhou"))
        [issue] = self.open_ones()
        self.assertEqual(alert.GENERATION.title, issue["title"])
        self.assertIn(RUN, issue["body"])
        self.assertIn("2026-11-30 12:00 UTC", issue["body"])

    def test_next_failure_comments_on_the_same_issue(self):
        number = self.gh.add(alert.GENERATION.title)
        self.assertEqual("comentada", self.sync("falhou"))
        self.assertEqual(1, len(self.gh.issues))
        self.assertIn(RUN, self.gh.issues[number]["comments"][0])

    def test_success_closes_the_issue(self):
        number = self.gh.add(alert.GENERATION.title)
        self.assertEqual("fechada", self.sync("ok"))
        self.assertEqual("CLOSED", self.gh.issues[number]["state"])
        self.assertIn(RUN, self.gh.issues[number]["comments"][-1])

    def test_success_without_an_issue_does_nothing(self):
        self.assertEqual("nada", self.sync("ok"))
        self.assertEqual({}, self.gh.issues)

    def test_nothing_to_report_does_not_call_gh(self):
        """Duas vezes por dia o build é pulado: nem a lista de issues é lida."""
        self.gh.add(alert.GENERATION.title)
        self.assertEqual("nada", self.sync("nada"))
        self.assertEqual([], self.gh.commands)

    def test_a_closed_issue_is_not_reused(self):
        self.gh.add(alert.GENERATION.title, state="CLOSED")
        self.assertEqual("aberta", self.sync("falhou"))
        self.assertEqual(1, len(self.open_ones()))

    def test_only_the_exact_title_counts(self):
        other = self.gh.add(alert.GENERATION.title + " no fork")
        self.assertEqual("aberta", self.sync("falhou"))
        self.assertEqual([], self.gh.issues[other]["comments"])
        self.assertEqual(2, len(self.open_ones()))

    def test_an_issue_with_the_same_title_opened_by_someone_else_is_left_alone(self):
        """O repositório é público: qualquer pessoa pode abrir uma issue com este título, e o robô a comentava e fechava em
        vez de abrir a dele."""
        other = self.gh.add(alert.GENERATION.title, author="visitante")
        self.assertEqual(["nada", "aberta", "comentada", "fechada"],
                         [self.sync(result) for result in ("ok", "falhou", "falhou", "ok")])
        self.assertEqual(("OPEN", []), (self.gh.issues[other]["state"], self.gh.issues[other]["comments"]))

    def test_the_issue_of_the_robot_counts_in_both_spellings_and_so_does_the_owners(self):
        """O gh escreve o robô de um jeito na lista e de outro na busca; o dono é quem roda os scripts à mão."""
        for author in ("app/github-actions", "github-actions[bot]", config.GITHUB_REPO.split("/")[0]):
            self.gh = FakeGh()
            self.gh.add(alert.GENERATION.title, author=author)
            self.assertEqual("comentada", self.sync("falhou"), author)

    def test_many_issues_of_other_people_do_not_hide_its_own(self):
        """A lista do gh vem das mais novas para as mais velhas, cortada no limite: a do robô não pode cair fora dela."""
        self.sync("falhou")
        for n in range(300):
            self.gh.add(f"Pergunta {n}", author="visitante")
        self.assertEqual("comentada", self.sync("falhou"))

    def test_gh_error_shows_what_gh_said(self):
        self.gh.fixed_error = (1, "HTTP 403: Resource not accessible by integration")
        with self.assertRaises(alert.AlertError) as ctx:
            self.sync("falhou")
        self.assertIn("403", str(ctx.exception))


class WeightsOutcomeTest(unittest.TestCase):
    def test_study_that_failed(self):
        self.assertEqual("falhou", alert.weights_outcome("failure"))

    def test_study_that_passed(self):
        self.assertEqual("ok", alert.weights_outcome("success"))

    def test_study_that_ran_out_of_time(self):
        self.assertEqual("falhou", alert.weights_outcome("cancelled"))

    def test_study_that_did_not_run_says_nothing(self):
        """Pulado (nada foi publicado): a issue fica como está."""
        self.assertEqual("nada", alert.weights_outcome("skipped"))


class WeightsSyncTest(unittest.TestCase):
    """A issue "Estudo dos pesos falhando" é outra: não mexe na "Geração falhando" nem o contrário."""

    def setUp(self):
        self.gh = FakeGh()

    def sync(self, result):
        return alert.sync(self.gh, result, RUN, NOW, alert.WEIGHTS)

    def test_failure_opens_the_issue(self):
        self.assertEqual("aberta", self.sync("falhou"))
        [issue] = self.gh.issues.values()
        self.assertEqual("Estudo dos pesos falhando", issue["title"])
        self.assertIn(RUN, issue["body"])
        self.assertIn("2026-11-30", issue["body"])

    def test_next_failure_comments(self):
        number = self.gh.add(alert.WEIGHTS.title)
        self.assertEqual("comentada", self.sync("falhou"))
        self.assertEqual(1, len(self.gh.issues))
        self.assertIn(RUN, self.gh.issues[number]["comments"][0])

    def test_first_pass_closes(self):
        number = self.gh.add(alert.WEIGHTS.title)
        self.assertEqual("fechada", self.sync("ok"))
        self.assertEqual("CLOSED", self.gh.issues[number]["state"])

    def test_skipped_study_does_nothing_and_does_not_call_gh(self):
        self.gh.add(alert.WEIGHTS.title)
        self.assertEqual("nada", self.sync(alert.weights_outcome("skipped")))
        self.assertEqual([], self.gh.commands)

    def test_does_not_touch_the_generation_issue(self):
        generation = self.gh.add(alert.GENERATION.title)
        self.assertEqual("aberta", self.sync("falhou"))
        self.assertEqual([], self.gh.issues[generation]["comments"])
        self.assertEqual("OPEN", self.gh.issues[generation]["state"])
        self.assertEqual("fechada", self.sync("ok"))
        self.assertEqual("OPEN", self.gh.issues[generation]["state"])


class StaleOutcomeTest(unittest.TestCase):
    """A idade da geração publicada contra o limite de 9 dias, com datas fixas."""

    def at(self, built_at):
        return alert.stale_outcome(built_at, NOW)[0]

    def test_limit_is_nine_days(self):
        self.assertEqual(9, alert.STALE_DAYS)

    def test_fresh_generation_is_ok(self):
        self.assertEqual("ok", self.at("2026-11-22T17:30:00Z"))  # 7 dias e meio: a semanal ainda vem aí

    def test_exactly_nine_days_is_still_ok(self):
        self.assertEqual("ok", self.at("2026-11-21T12:00:00Z"))

    def test_one_second_past_nine_days_is_stale(self):
        self.assertEqual("falhou", self.at("2026-11-21T11:59:59Z"))

    def test_missed_week_is_stale(self):
        result, detail = alert.stale_outcome("2026-11-15T17:30:00Z", NOW)
        self.assertEqual("falhou", result)
        self.assertIn("2026-11-15T17:30:00Z", detail)
        self.assertIn("14,8 dias", detail)

    def test_missing_or_broken_date_is_reported(self):
        """Quem baixa os pacotes lê o mesmo catálogo: sem ele, ou sem a data, a publicação não está boa."""
        for built_at in (None, "", "ontem", "2026-11-22"):
            result, detail = alert.stale_outcome(built_at, NOW)
            self.assertEqual("falhou", result, built_at)
            self.assertIn("catalogo.json", detail)

    def test_says_the_day_github_turns_the_schedules_off(self):
        """60 dias depois do último commit, e só quando há o que avisar."""
        commit = datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc)
        self.assertIn("até 2027-01-14 (60 dias depois do último)", alert.stale_outcome("2026-11-15T17:30:00Z", NOW, commit)[1])
        self.assertIn("até 2027-01-14", alert.stale_outcome(None, NOW, commit)[1])
        self.assertNotIn("60 dias", alert.stale_outcome("2026-11-29T17:30:00Z", NOW, commit)[1])


class StaleSyncTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh()

    def sync(self, built_at, days=0.0):
        """A conferência de `days` dias depois de NOW."""
        self.gh.now = NOW + timedelta(days=days)
        result, detail = alert.stale_outcome(built_at, self.gh.now)
        return alert.sync(self.gh, result, RUN, self.gh.now, alert.STALE, detail)

    def test_opens_reminds_every_week_and_closes_when_the_generation_returns(self):
        old = "2026-11-15T17:30:00Z"
        self.assertEqual("aberta", self.sync(old))
        [issue] = self.gh.issues.values()
        self.assertEqual("Publicação parada", issue["title"])
        self.assertIn("14,8 dias", issue["body"])
        self.assertEqual(["avisada há pouco"] * 6, [self.sync(old, day) for day in range(1, 7)])
        self.assertEqual([], issue["comments"])
        self.assertEqual("comentada", self.sync(old, 6.7))  # o agendamento atrasa horas: 7 dias cravados perderiam a vez
        self.assertEqual(["avisada há pouco"] * 6, [self.sync(old, 6.7 + day) for day in range(1, 7)])
        self.assertEqual("comentada", self.sync(old, 13.7))
        self.assertEqual("fechada", self.sync("2026-12-13T17:30:00Z", 14))
        self.assertEqual("CLOSED", issue["state"])
        self.assertIn("2026-12-13T17:30:00Z", issue["comments"][-1])
        self.assertEqual(3, len(issue["comments"]))

    def test_someone_else_cannot_silence_the_notice(self):
        """Uma issue alheia com este título, mexida há menos de uma semana, fazia a conferência dizer "avisada há pouco"."""
        self.gh.add(alert.STALE.title, author="visitante")
        self.assertEqual("aberta", self.sync("2026-11-15T17:30:00Z", 1))

    def test_the_issue_says_what_to_check_and_where(self):
        self.sync("2026-11-15T17:30:00Z")
        [issue] = self.gh.issues.values()
        for text in ("/actions/workflows/gerar.yml", "Enable workflow", "Geração falhando", "Run workflow", RUN):
            self.assertIn(text, issue["body"])

    def test_fresh_generation_without_an_issue_does_nothing(self):
        self.assertEqual("nada", self.sync("2026-11-29T17:30:00Z"))
        self.assertEqual({}, self.gh.issues)


BEFORE = routes.Measure(638.73, 391.1, 8.8, 0, 0)  # Foz do Iguaçu -> Curitiba em 2026-12-13
AFTER = routes.Measure(638.73, 445.4, 8.8, 0, 0)  # e em 2026-12-20, com os limites da BR-277 em 80 km/h


class RoutesTest(unittest.TestCase):
    """A issue "Rotas de referência fora da faixa", com as medidas que a geração publicada levou na release."""

    def setUp(self):
        self.gh = FakeGh()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalogo.json"
        self.catalog.write_text('{"release_url": "https://exemplo/"}', encoding="utf-8")
        self.book = routes.load()

    def outcome(self, **changes):
        """O resultado com as medidas iguais à referência, menos as de `changes` ({id com _ no lugar de -: medida})."""
        measured = {p.id: dict(p.expected) for p in self.book.pairs}
        for id, measure in changes.items():
            measured[id.replace("_", "-")]["there"] = measure
        text = routes.measures_json(self.book, measured, "")
        return alert.routes_outcome(self.catalog, lambda url: text)

    def sync(self, **changes):
        result, detail = self.outcome(**changes)
        return alert.sync(self.gh, result, RUN, self.gh.now, alert.ROUTES, detail)

    def slower(self, id):
        expected = next(p for p in self.book.pairs if p.id == id).expected["there"]
        return replace(expected, minutes=expected.minutes * 1.5)

    def test_a_generation_like_the_reference_is_ok(self):
        self.assertEqual(("ok", "as 41 rotas de referência da geração publicada estão na faixa"), self.outcome())

    def test_the_detail_lists_the_changes_and_the_command_to_accept_them(self):
        result, detail = self.outcome(foz_curitiba=self.slower("foz-curitiba"))
        self.assertEqual("falhou", result)
        self.assertRegex(detail, r"^- Foz do Iguaçu - Curitiba \(ida\): tempo ")
        self.assertIn("`python scripts/routes.py accept --only foz-curitiba`", detail)

    def test_without_the_measures_there_is_nothing_to_say(self):
        """Uma release de antes das rotas, ou a rede fora: a issue fica como está e o GitHub nem é consultado."""
        def not_found(url):
            raise net.PermanentError("HTTP 404")

        def down(url):
            raise net.DownloadError("fora do ar")
        for fetch in (not_found, down, lambda url: "{"):
            self.assertEqual("nada", alert.routes_outcome(self.catalog, fetch)[0])
        self.assertIn("fora do ar", alert.routes_outcome(self.catalog, down)[1])

    def test_opens_once_follows_the_list_and_only_a_new_route_is_a_comment(self):
        foz, rio = self.slower("foz-curitiba"), self.slower("rio-niteroi")
        self.assertEqual("aberta", self.sync(foz_curitiba=foz))
        [issue] = self.gh.issues.values()
        self.assertEqual("Rotas de referência fora da faixa", issue["title"])
        self.assertEqual("já aberta", self.sync(foz_curitiba=foz))
        self.assertEqual("atualizada", self.sync(foz_curitiba=replace(foz, minutes=foz.minutes + 20)))  # a mesma, outro valor
        self.assertEqual([], issue["comments"])
        self.assertEqual("comentada", self.sync(foz_curitiba=foz, rio_niteroi=rio))
        self.assertIn("- Rio de Janeiro - Niterói (ida)", issue["body"])
        [comment] = issue["comments"]
        self.assertIn("- Rio de Janeiro - Niterói (ida)", comment)
        self.assertNotIn("Foz do Iguaçu", comment)
        self.assertEqual("atualizada", self.sync(rio_niteroi=rio))  # Foz voltou à faixa ou foi aceita
        self.assertNotIn("Foz do Iguaçu", issue["body"])
        self.assertEqual("fechada", self.sync())
        self.assertEqual("CLOSED", issue["state"])

    def test_the_issue_of_someone_else_is_neither_the_notice_nor_rewritten(self):
        """Com a lista de hoje no texto, ela fazia o robô responder "já aberta"; com qualquer outro, ele o trocava."""
        foz = self.slower("foz-curitiba")
        for body in (self.outcome(foz_curitiba=foz)[1], "outro assunto"):
            self.gh = FakeGh()
            other = self.gh.add(alert.ROUTES.title, body=body, author="visitante")
            self.assertEqual("aberta", self.sync(foz_curitiba=foz))
            self.assertEqual(body, self.gh.issues[other]["body"])

    def test_a_body_saved_with_other_line_endings_is_the_same_list(self):
        foz = self.slower("foz-curitiba")
        self.sync(foz_curitiba=foz)
        [issue] = self.gh.issues.values()
        issue["body"] = issue["body"].replace("\n", "\r\n")
        self.assertEqual("já aberta", self.sync(foz_curitiba=foz))


class ReleaseTest(unittest.TestCase):
    """A issue "Release diferente do catálogo": depois da publicação, ninguém mais olhava se os arquivos seguem lá."""

    def setUp(self):
        self.gh = FakeGh()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalogo.json"
        self.catalog.write_text(json.dumps(PUBLISHED), encoding="utf-8")

    def outcome(self):
        return alert.release_outcome(self.gh, self.catalog)

    def test_a_release_with_every_file_of_the_catalog_is_ok(self):
        self.assertEqual(("ok", "a release 2026-11-29-aaaaaaaa tem os 4 arquivos que o catálogo descreve"), self.outcome())

    def test_a_file_that_is_gone_or_changed_is_told_by_name(self):
        for change in ({"name": "outro"}, {"size": 21}, {"digest": "sha256:ff"}):
            self.gh.release = copy.deepcopy(RELEASE)
            self.gh.release["assets"][1].update(change)
            result, detail = self.outcome()
            self.assertEqual("falhou", result, change)
            self.assertIn("andorinha-DF.tar.zst", detail)
            self.assertNotIn("andorinha-base.tar.zst", detail)

    def test_a_long_list_is_cut(self):
        self.gh.release["assets"] = []
        with mock.patch.object(alert, "LISTED_FILES", 3):
            self.assertRegex(self.outcome()[1], r"andorinha-base\.tar\.zst.* e mais 1$")

    def test_a_release_off_the_air_is_told(self):
        for release in (None, {**RELEASE, "isDraft": True}):
            self.gh.release = release
            result, detail = self.outcome()
            self.assertEqual(("falhou", True), (result, "não está no ar" in detail))

    def test_not_knowing_is_no_reason_for_an_issue(self):
        """O GitHub fora do ar, ou nenhum catálogo que dê para ler (que é assunto da "Publicação parada")."""
        self.gh.fixed_error = (1, "HTTP 401: Bad credentials")
        self.assertEqual("nada", self.outcome()[0])
        self.assertIn("Bad credentials", self.outcome()[1])
        self.gh.fixed_error = None
        for text in ("{", "[]", "{}"):
            self.catalog.write_text(text, encoding="utf-8")
            self.assertEqual("nada", self.outcome()[0], text)
        self.catalog.unlink()
        self.assertEqual("nada", self.outcome()[0])

    def test_the_issue_says_which_file_and_what_to_do(self):
        self.gh.release["assets"].pop(1)
        result, detail = self.outcome()
        self.assertEqual("aberta", alert.sync(self.gh, result, RUN, NOW, alert.BROKEN, detail))
        [issue] = self.gh.issues.values()
        self.assertEqual("Release diferente do catálogo", issue["title"])
        for text in ("andorinha-DF.tar.zst", "/actions/workflows/gerar.yml", "Run workflow", RUN):
            self.assertIn(text, issue["body"])


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"{name}_script", GENERATOR / "scripts" / f"{name}.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


class AlertScriptTest(unittest.TestCase):
    """scripts/alert.py, a linha de comando do job alert do gerar, com o gh falso e o relógio injetados."""

    def setUp(self):
        self.script = load_script("alert")
        self.gh = FakeGh()

    def run_script(self, interval, generate, weights="skipped"):
        out = io.StringIO()
        with redirect_stdout(out):
            self.script.main(["--interval", interval, "--generate", generate, "--weights", weights, "--run-url", RUN],
                             gh=self.gh, now=NOW)
        return out.getvalue()

    def titles(self):
        return sorted(i["title"] for i in self.gh.issues.values() if i["state"] == "OPEN")

    def test_failure_opens_the_issue(self):
        log = self.run_script("success", "failure")
        self.assertIn("aberta", log)
        self.assertEqual(["Geração falhando"], self.titles())

    def test_skipped_build_does_not_call_gh(self):
        """O dia a dia: duas vezes por dia o build é pulado, e nem a lista de issues é lida."""
        self.assertIn("nada", self.run_script("success", "skipped"))
        self.assertEqual([], self.gh.commands)

    def test_failed_study_opens_its_own_issue(self):
        self.run_script("success", "success", "failure")
        self.assertEqual(["Estudo dos pesos falhando"], self.titles())

    def test_study_that_passes_closes_its_issue(self):
        self.gh.add(alert.WEIGHTS.title)
        self.run_script("success", "success", "success")
        self.assertEqual([], self.titles())

    def test_skipped_study_without_publication_does_nothing(self):
        self.gh.add(alert.WEIGHTS.title)
        self.run_script("success", "skipped", "skipped")
        self.assertEqual([alert.WEIGHTS.title], self.titles())

    def test_the_issues_of_the_watch_are_not_touched(self):
        for notice in (alert.STALE, alert.ROUTES):
            self.gh.add(notice.title)
        self.run_script("success", "success", "success")
        self.assertEqual([alert.STALE.title, alert.ROUTES.title], self.titles())

    def test_gh_error_in_one_issue_does_not_stop_the_others(self):
        def broken_for_generation(args):
            if "create" in args and alert.GENERATION.title in args:
                return 1, "", "HTTP 403"
            return self.gh(args)

        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            self.script.main(["--interval", "success", "--generate", "failure", "--weights", "failure", "--run-url", RUN],
                             gh=broken_for_generation, now=NOW)
        self.assertEqual(1, ctx.exception.code)
        self.assertIn("ERRO", out.getvalue())
        self.assertEqual(["Estudo dos pesos falhando"], self.titles())  # rodou mesmo com a primeira quebrada


class WatchScriptTest(unittest.TestCase):
    """scripts/watch.py, a linha de comando do workflow vigia."""

    def setUp(self):
        self.script = load_script("watch")
        self.gh = FakeGh()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalogo.json"
        self.set_built_at("2026-11-29T17:30:00Z")  # recente em NOW
        book = routes.load()
        self.measures = routes.measures_json(book, {p.id: dict(p.expected) for p in book.pairs}, "")

    def set_built_at(self, built_at):
        self.catalog.write_text(json.dumps({**PUBLISHED, "built_at": built_at}), encoding="utf-8")

    def run_script(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.script.main(["--run-url", RUN, "--catalog", str(self.catalog)], gh=self.gh, now=NOW,
                             commit_date=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc), fetch=lambda url: self.measures)
        return out.getvalue()

    def titles(self):
        return sorted(i["title"] for i in self.gh.issues.values() if i["state"] == "OPEN")

    def test_a_good_day_only_reads_the_issue_list(self):
        log = self.run_script()
        self.assertIn("a geração publicada é de 2026-11-29T17:30:00Z (0,8 dias) -> ok", log)
        self.assertIn("tem os 4 arquivos que o catálogo descreve -> ok", log)
        self.assertEqual([["release", "view"]] + [["issue", "list"]] * 3, [c[:2] for c in self.gh.commands])

    def test_a_file_missing_from_the_release_opens_its_own_issue(self):
        self.gh.release["assets"].pop(0)
        self.run_script()
        self.assertEqual(["Release diferente do catálogo"], self.titles())

    def test_a_stale_publication_opens_the_issue_with_the_day_everything_stops(self):
        self.set_built_at("2026-11-15T17:30:00Z")
        self.assertIn("aberta", self.run_script())
        self.assertEqual(["Publicação parada"], self.titles())
        [issue] = self.gh.issues.values()
        self.assertIn("até 2027-01-28", issue["body"])

    def test_a_missing_catalog_is_a_stale_publication(self):
        self.catalog.unlink()
        self.run_script()
        self.assertEqual(["Publicação parada"], self.titles())

    def test_a_publication_that_returns_closes_the_issue(self):
        self.gh.add(alert.STALE.title)
        self.run_script()
        self.assertEqual([], self.titles())

    def test_gh_error_in_one_issue_does_not_stop_the_other(self):
        self.set_built_at("2026-11-15T17:30:00Z")
        self.gh.add(alert.ROUTES.title)

        def broken_for_stale(args):
            return (1, "", "HTTP 403") if "create" in args else self.gh(args)
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            self.script.main(["--run-url", RUN, "--catalog", str(self.catalog)], gh=broken_for_stale, now=NOW,
                             commit_date=lambda: None, fetch=lambda url: self.measures)
        self.assertEqual(1, ctx.exception.code)
        self.assertEqual([], self.titles())  # a das rotas fechou mesmo com a outra quebrada

    def test_the_last_commit_date_comes_from_git(self):
        self.assertIsNone(self.script.last_commit(self.catalog.parent))  # uma pasta que não é repositório
        date = self.script.last_commit()
        if date is None:
            self.skipTest("sem git")
        self.assertGreater(date, datetime(2026, 9, 1, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
