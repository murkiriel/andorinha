"""As rotas de referência: o arquivo do repositório, o pedido, a medição com um motor de mentira, as faixas, o que avisa
e o que para, as medidas na release e a linha de comando. Sem tiles nem Valhalla."""
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock

GENERATOR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GENERATOR))
from andorinha import config, net, reference_routes as routes  # noqa: E402
from andorinha.reference_routes import Measure  # noqa: E402

PROFILE = {"costing": "motorcycle", "options": {"use_highways": 0.8, "use_tolls": 1.0, "use_trails": 0.4},
           "time": "2026-12-28T10:00"}

# Medidos nos pacotes publicados: Santarém -> Cuiabá em 2026-11-15 e, com a pista em obra em Sinop, em 2026-12-20.
SINOP_BEFORE = Measure(1770.41, 1358.6, 38.76, 0, 25.71)
SINOP_AFTER = Measure(2599.61, 2183.2, 10.35, 4.54, 130.79)
# Foz do Iguaçu -> Curitiba em 2026-12-13 e em 2026-12-20, com os limites da BR-277 em 80 km/h no lugar de 110.
FOZ_BEFORE = Measure(638.73, 391.1, 8.8, 0, 0)
FOZ_AFTER = Measure(638.73, 445.4, 8.8, 0, 0)


def pair(id, *expected, **extra):
    """Um par com os valores esperados na ida e na volta (um só vale para as duas)."""
    there, back = expected if len(expected) == 2 else expected * 2
    return routes.Pair(id, extra.pop("name", id), ("GO",), "teste", ((-16.0, -49.0), (-15.0, -48.0)),
                       expected={"there": there, "back": back}, **extra)


def book(*pairs):
    return routes.Book(PROFILE, "2026-12-20-85163dba", pairs)


def measured_as(reference, **changes):
    """As medidas iguais à referência, menos as de `changes` ({id do par: resultado da ida})."""
    out = {p.id: dict(p.expected) for p in reference.pairs}
    for id, there in changes.items():
        out[id]["there"] = there
    return out


class ReferenceFileTest(unittest.TestCase):
    """O gerador/rotas_referencia.json do repositório."""

    @classmethod
    def setUpClass(cls):
        cls.book = routes.load()
        cls.pairs = {p.id: p for p in cls.book.pairs}

    def test_about_forty_pairs_with_values_in_every_direction(self):
        self.assertEqual(41, len(self.book.pairs))
        for p in self.book.pairs:
            self.assertEqual(set(p.directions()), set(p.expected), p.id)
            self.assertTrue(p.why, p.id)
            for m in p.expected.values():
                self.assertNotIn(None, (m.toll_km, m.ferry_km, m.unpaved_km), p.id)
                self.assertEqual(p.street is None, m.street_km is None, p.id)

    def test_the_profile_is_the_motorcycle_one_with_the_published_weights_limits(self):
        self.assertEqual(config.MOTORCYCLE_WEIGHTS_COSTING, self.book.profile["costing"])
        self.assertEqual(PROFILE["options"], self.book.profile["options"])
        self.assertEqual(config.MOTORCYCLE_WEIGHTS_USE_TOLLS, self.book.profile["options"]["use_tolls"])
        self.assertLessEqual(self.book.profile["options"]["use_trails"], config.MOTORCYCLE_WEIGHTS_MAX_USE_TRAILS)
        self.assertEqual(0, datetime.strptime(self.book.profile["time"], "%Y-%m-%dT%H:%M").weekday())  # segunda-feira

    def test_every_state_is_crossed(self):
        self.assertEqual(set(config.STATES), {state for p in self.book.pairs for state in p.states})

    def test_the_points_are_in_the_first_and_last_states(self):
        try:
            from shapely.geometry import Point

            from andorinha.packing import state_polygons
        except ImportError:
            self.skipTest("shapely não instalado")
        polygons = state_polygons(config.IBGE_MESH_COPY)
        for p in self.book.pairs:
            for (lat, lon), state in zip(p.points, (p.states[0], p.states[-1])):
                self.assertTrue(polygons[state].buffer(0.01).contains(Point(lon, lat)), f"{p.id}: {lat}, {lon}")

    def test_what_already_went_wrong_is_covered(self):
        day, night = self.pairs["tiete-dia"].expected, self.pairs["tiete-noite"].expected
        self.assertGreater(day["there"].street_km, 5)  # de dia, a pista central
        self.assertEqual(0, night["there"].street_km)  # das 22h às 5h ela é proibida para motos
        self.assertLess(night["back"].street_km, 1)
        # À noite o parque fecha a estrada entre Cunha e Paraty.
        self.assertGreater(self.pairs["cunha-paraty-noite"].expected["there"].km,
                           3 * self.pairs["cunha-paraty-dia"].expected["there"].km)
        north = self.pairs["porto-velho-manaus"].expected["there"]
        self.assertGreater(north.ferry_km, 10)
        self.assertGreater(north.unpaved_km, 400)
        self.assertEqual(("RN", "PB", "PE"), self.pairs["natal-recife"].states)
        # A praça da ponte cobra só no sentido de Niterói.
        bridge = self.pairs["rio-niteroi"].expected
        self.assertGreater(bridge["there"].toll_km, 0)
        self.assertEqual(0, bridge["back"].toll_km)

    def test_the_file_is_written_the_way_the_tool_writes_it(self):
        """Senão o primeiro `accept` misturaria a mudança de valor com a de formato."""
        self.assertEqual(routes.dump(self.book), routes.REFERENCE_FILE.read_text(encoding="utf-8"))

    def test_the_reference_agrees_with_itself(self):
        verdict = routes.judge(self.book, {p.id: dict(p.expected) for p in self.book.pairs})
        self.assertEqual(routes.Verdict(), verdict)

    def test_repeated_id_and_other_format_are_refused(self):
        data = json.loads(routes.REFERENCE_FILE.read_text(encoding="utf-8"))
        with self.assertRaisesRegex(ValueError, "repetido"):
            routes.parse(json.dumps({**data, "pairs": data["pairs"] + data["pairs"][:1]}))
        with self.assertRaisesRegex(ValueError, "formato 2"):
            routes.parse(json.dumps({**data, "format_version": 2}))


class FakeActor:
    """O `valhalla.Actor` de mentira: guarda os pedidos e responde o que o teste mandar."""

    def __init__(self, trip=None, edges=(), failing_traces=0):
        self.trip, self.edges, self.failing_traces = trip, list(edges), failing_traces
        self.requests, self.traces = [], []

    def route(self, text):
        self.requests.append(json.loads(text))
        if self.trip is None:
            raise RuntimeError("No path could be found for input")
        return json.dumps({"trip": self.trip})

    def trace_attributes(self, text):
        self.traces.append(json.loads(text))
        if len(self.traces) <= self.failing_traces:
            raise RuntimeError("Exact route match algorithm failed to find path")
        return json.dumps({"edges": self.edges})


def encode(points):
    """O contrário de `routes.decode`."""
    out, last = [], (0, 0)
    for point in ((round(lat * 1e6), round(lon * 1e6)) for lat, lon in points):
        for value in (point[0] - last[0], point[1] - last[1]):
            value = ~(value << 1) if value < 0 else value << 1
            while value >= 32:
                out.append(chr((32 | (value & 31)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last = point
    return "".join(out)


# O começo da rota Fortaleza -> Jijoca, onde o rastro exato falhou nos pacotes de 2026-12-20.
POINTS = [(-3.731876, -38.52678), (-3.731853, -38.526773), (-3.731837, -38.526768)]
SHAPE = encode(POINTS)


class MeasureTest(unittest.TestCase):
    TRIP = {"summary": {"length": 100.004, "time": 3723}, "legs": [{"shape": SHAPE}]}
    EDGES = [{"length": 60.0, "toll": True, "use": "road", "names": ["Marginal Tietê (Central)", "SP-015"]},
             {"length": 30.0, "use": "road", "unpaved": True},
             {"length": 8.5, "use": "ferry", "names": ["Balsa"]},
             {"length": 1.5, "use": "rail_ferry", "names": ["Avenida Central"]}]

    def test_the_request_is_the_one_package_users_make(self):
        p = pair("a", Measure(1, 1), time="2026-12-28T23:30")
        there, back = (routes.request(p, PROFILE, d) for d in ("there", "back"))
        self.assertEqual([{"lat": -16.0, "lon": -49.0}, {"lat": -15.0, "lon": -48.0}], there["locations"])
        self.assertEqual(there["locations"][::-1], back["locations"])
        self.assertEqual("motorcycle", there["costing"])
        self.assertEqual({"motorcycle": PROFILE["options"]}, there["costing_options"])
        self.assertEqual({"type": 3, "value": "2026-12-28T23:30"}, there["date_time"])
        self.assertEqual(PROFILE["time"], routes.request(pair("b", Measure(1, 1)), PROFILE, "there")["date_time"]["value"])

    def test_sums_toll_ferry_unpaved_and_the_watched_street(self):
        actor = FakeActor(self.TRIP, self.EDGES)
        m = routes.measure(actor, pair("a", Measure(1, 1), street="(Central)"), PROFILE, "there")
        self.assertEqual(Measure(100.0, 62.0, 60.0, 10.0, 30.0, 60.0), m)
        self.assertEqual(SHAPE, actor.traces[0]["encoded_polyline"])
        self.assertEqual("edge_walk", actor.traces[0]["shape_match"])

    def test_without_a_watched_street_there_is_no_street_measure(self):
        m = routes.measure(FakeActor(self.TRIP, self.EDGES), pair("a", Measure(1, 1)), PROFILE, "there")
        self.assertIsNone(m.street_km)

    def test_decodes_the_shape(self):
        self.assertEqual([(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)],
                         routes.decode("_izlhA~rlgdF_{geC~ywl@_kwzCn`{nI"))  # o exemplo da documentação do formato
        self.assertEqual(POINTS, routes.decode(SHAPE))

    def test_a_trace_that_fails_is_tried_without_the_first_point(self):
        actor = FakeActor(self.TRIP, self.EDGES, failing_traces=1)
        m = routes.measure(actor, pair("a", Measure(1, 1)), PROFILE, "there")
        self.assertEqual(10.0, m.ferry_km)
        self.assertEqual([{"lat": lat, "lon": lon} for lat, lon in POINTS[1:]], actor.traces[1]["shape"])

    def test_a_trace_that_always_fails_leaves_distance_and_time(self):
        m = routes.measure(FakeActor(self.TRIP, self.EDGES, failing_traces=9), pair("a", Measure(1, 1)), PROFILE, "there")
        self.assertEqual(Measure(100.0, 62.0), m)

    def test_no_route_is_what_the_engine_said(self):
        self.assertEqual("No path could be found for input",
                         routes.measure(FakeActor(), pair("a", Measure(1, 1)), PROFILE, "there"))


class RangesTest(unittest.TestCase):
    BASE = Measure(100, 100, 0, 0, 10, 0)

    def outside(self, **changes):
        return routes.out_of_range(self.BASE, replace(self.BASE, **changes))

    def test_ratio_of_the_expected_value(self):
        self.assertEqual([], self.outside(km=105, minutes=110, unpaved_km=13))
        self.assertEqual(["km"], self.outside(km=105.1))
        self.assertEqual(["km"], self.outside(km=94.9))
        self.assertEqual(["minutes"], self.outside(minutes=89))
        self.assertEqual(["unpaved_km"], self.outside(unpaved_km=6.9))

    def test_short_routes_have_a_minimum_slack(self):
        short = Measure(5.1, 47.5, 0, 0, 0)
        self.assertEqual([], routes.out_of_range(short, Measure(6.0, 50.0, 0, 0, 1.9)))
        self.assertEqual(["km", "unpaved_km"], routes.out_of_range(short, Measure(6.2, 50.0, 0, 0, 2.1)))

    def test_a_toll_or_a_ferry_that_appears_or_disappears_counts_whatever_the_length(self):
        self.assertEqual(["toll_km"], self.outside(toll_km=0.1))
        self.assertEqual(["ferry_km"], self.outside(ferry_km=0.4))  # a balsa do Xingu tem 440 m
        tolled = Measure(100, 100, 5, 5)
        self.assertEqual([], routes.out_of_range(tolled, Measure(100, 100, 50, 5)))  # o que muda é a marcação da via
        self.assertEqual(["toll_km", "ferry_km"], routes.out_of_range(tolled, Measure(100, 100, 0, 0)))

    def test_what_was_not_measured_does_not_count(self):
        self.assertEqual([], routes.out_of_range(self.BASE, Measure(100, 100)))


class JudgeTest(unittest.TestCase):
    def test_nothing_changed(self):
        b = book(pair("a", FOZ_BEFORE), pair("b", SINOP_BEFORE))
        self.assertEqual(routes.Verdict(), routes.judge(b, measured_as(b), measured_as(b)))

    def test_one_route_that_doubles_is_a_warning_with_every_measure_that_moved(self):
        """O caso real de Sinop: um par só, o mapa mudou num lugar. A geração sai, e o aviso diz tudo."""
        b = book(pair("santarem", SINOP_BEFORE, name="Santarém - Cuiabá"), *[pair(str(i), FOZ_BEFORE) for i in range(3)])
        verdict = routes.judge(b, measured_as(b, santarem=SINOP_AFTER))
        self.assertEqual([], verdict.breaks)
        self.assertEqual(["Santarém - Cuiabá (ida): distância 2.599,6 km (referência 1.770,4 km); tempo 36h23 (referência "
                          "22h39); balsa 4,5 km (referência 0,0 km); terra 130,8 km (referência 25,7 km)"],
                         verdict.warnings)

    def test_the_warning_shows_the_published_generation_too(self):
        b = book(pair("foz", FOZ_BEFORE, name="Foz do Iguaçu - Curitiba"), pair("b", SINOP_BEFORE), pair("c", SINOP_BEFORE))
        verdict = routes.judge(b, measured_as(b, foz=FOZ_AFTER), measured_as(b))
        self.assertEqual(["Foz do Iguaçu - Curitiba (ida): tempo 7h25 (referência 6h31, geração publicada 6h31)"],
                         verdict.warnings)

    def test_a_jump_inside_the_reference_range_is_told_against_the_published_generation(self):
        b = book(pair("a", Measure(100, 100, 0, 0, 0)), *[pair(str(i), FOZ_BEFORE) for i in range(3)])
        before = measured_as(b, a=Measure(100, 91, 0, 0, 0))
        verdict = routes.judge(b, measured_as(b, a=Measure(100, 109, 0, 0, 0)), before)
        self.assertEqual(["a (ida): na faixa da referência, mas mudou desde a geração publicada: tempo 1h49 (referência "
                          "1h40, geração publicada 1h31)"], verdict.warnings)
        self.assertEqual([], verdict.breaks)

    def test_a_route_that_disappears_stops_the_generation(self):
        b = book(pair("a", FOZ_BEFORE), pair("b", FOZ_BEFORE), pair("c", FOZ_BEFORE))
        for before in (None, measured_as(b)):
            verdict = routes.judge(b, measured_as(b, a="No path could be found for input"), before)
            self.assertEqual(["a (ida): sem rota (No path could be found for input)"], verdict.breaks)

    def test_a_route_missing_since_the_published_generation_only_warns(self):
        """A quebra foi aceita e publicada: não pode parar todas as gerações seguintes."""
        b = book(pair("a", FOZ_BEFORE), pair("b", FOZ_BEFORE), pair("c", FOZ_BEFORE))
        gone = measured_as(b, a="No path could be found for input")
        verdict = routes.judge(b, gone, gone)
        self.assertEqual([], verdict.breaks)
        self.assertEqual(1, len(verdict.warnings))

    def test_three_pairs_far_off_at_once_stop_it_and_two_do_not(self):
        b = book(*[pair(str(i), SINOP_BEFORE, name=f"par {i}") for i in range(10)])
        two = routes.judge(b, measured_as(b, **{"0": SINOP_AFTER, "1": SINOP_AFTER}))
        self.assertEqual([], two.breaks)
        three = routes.judge(b, measured_as(b, **{"0": SINOP_AFTER, "1": SINOP_AFTER, "2": SINOP_AFTER}))
        self.assertEqual(["3 pares com a distância 30% ou mais fora ao mesmo tempo: par 0, par 1, par 2"], three.breaks)

    def test_the_two_directions_of_a_pair_count_once(self):
        b = book(*[pair(str(i), SINOP_BEFORE) for i in range(10)])
        both = measured_as(b)
        for i in ("0", "1"):
            both[i] = {"there": SINOP_AFTER, "back": SINOP_AFTER}
        self.assertEqual([], routes.judge(b, both).breaks)

    def test_most_pairs_out_of_range_is_the_generation_and_not_the_map(self):
        """Velocidades, pedágios ou superfícies perdidos no build: a distância não muda, mas quase tudo sai da faixa."""
        b = book(*[pair(str(i), FOZ_BEFORE) for i in range(4)])
        slow = {str(i): FOZ_AFTER for i in range(3)}
        self.assertEqual(["3 dos 4 pares de referência fora da faixa ao mesmo tempo"],
                         routes.judge(b, measured_as(b, **slow)).breaks)
        slow.pop("0")
        self.assertEqual([], routes.judge(b, measured_as(b, **slow)).breaks)

    def test_a_reference_that_aged_does_not_stop_a_generation_equal_to_the_published_one(self):
        b = book(*[pair(str(i), FOZ_BEFORE) for i in range(4)])
        now = measured_as(b, **{str(i): FOZ_AFTER for i in range(4)})
        verdict = routes.judge(b, now, now)
        self.assertEqual([], verdict.breaks)
        self.assertEqual(4, len(verdict.warnings))

    def test_a_failed_trace_is_told(self):
        b = book(pair("a", FOZ_BEFORE), pair("b", FOZ_BEFORE))
        verdict = routes.judge(b, measured_as(b, a=Measure(638.7, 391.1)))
        self.assertEqual(["a (ida): o rastro da rota falhou; pedágio, balsa e terra não foram medidos"], verdict.warnings)

    def test_a_new_pair_without_values_asks_for_them(self):
        new = replace(pair("novo", FOZ_BEFORE), expected={})
        verdict = routes.judge(book(new, pair("a", FOZ_BEFORE)), {"novo": {"there": FOZ_BEFORE, "back": FOZ_BEFORE},
                                                                "a": {"there": FOZ_BEFORE, "back": FOZ_BEFORE}})
        self.assertEqual(2, sum("sem valores de referência" in w for w in verdict.warnings))
        self.assertEqual([], verdict.breaks)

    def test_the_ids_to_accept_are_the_ones_with_something_to_say(self):
        b = book(pair("a", SINOP_BEFORE), pair("b", FOZ_BEFORE), pair("c", FOZ_BEFORE), pair("d", FOZ_BEFORE), pair("e", FOZ_BEFORE))
        verdict = routes.judge(b, measured_as(b, a="No path", c=FOZ_AFTER))
        self.assertEqual(["a", "c"], verdict.pairs)

    def test_a_pair_the_published_measures_do_not_have_is_skipped(self):
        b = book(pair("a", FOZ_BEFORE), pair("b", FOZ_BEFORE))
        self.assertEqual(routes.Verdict(), routes.judge(b, {"a": dict(b.pairs[0].expected)}))


class PublishedMeasuresTest(unittest.TestCase):
    def setUp(self):
        self.book = book(pair("a", FOZ_BEFORE), pair("b", SINOP_BEFORE, time="2026-12-28T23:30", street="(Central)"))
        self.measured = measured_as(self.book, a="No path could be found for input")
        self.text = routes.measures_json(self.book, self.measured, "2026-12-20T00:00:00Z")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalogo.json"
        self.catalog.write_text('{"release_url": "https://exemplo/2026-12-20-85163dba/"}', encoding="utf-8")

    def test_round_trip(self):
        self.assertEqual(self.measured, routes.read_measures(self.text, self.book))

    def test_measures_of_another_engine_or_profile_are_not_compared(self):
        other = replace(self.book, profile={**PROFILE, "time": "2026-12-27T10:00"})
        self.assertEqual({}, routes.read_measures(self.text, other))
        with mock.patch.object(config, "VALHALLA_VERSION", "3.9.3"):
            self.assertEqual({}, routes.read_measures(self.text, self.book))

    def test_a_pair_that_changed_points_hour_or_street_is_not_compared(self):
        a, b = self.book.pairs
        for changed in (replace(b, time=None), replace(b, street=None), replace(b, points=((-16.0, -49.0), (-15.0, -48.1)))):
            self.assertEqual(["a"], list(routes.read_measures(self.text, replace(self.book, pairs=(a, changed)))))

    def test_reads_the_release_of_the_published_catalog(self):
        asked = []
        measured, problem = routes.published(self.catalog, self.book, lambda url: asked.append(url) or self.text)
        self.assertEqual((self.measured, None), (measured, problem))
        self.assertEqual(["https://exemplo/2026-12-20-85163dba/rotas_medidas.json"], asked)

    def test_the_first_generation_has_nothing_to_compare_with(self):
        def not_asked(url):
            raise AssertionError(url)
        self.assertEqual(({}, None), routes.published(self.catalog.with_name("nenhum.json"), self.book, not_asked))

    def test_a_failure_a_missing_or_a_broken_file_is_told_and_never_stops(self):
        """O que para uma geração se mede contra a publicada: sem as medidas dela a conferência é outra, e isso não pode
        passar calado, nem quando é a release que não as tem (toda geração as leva desde 2026-12-27)."""
        def down(url):
            raise net.DownloadError("fora do ar")

        def not_found(url):
            raise net.PermanentError(f"{url}: HTTP 404")
        for fetch in (down, not_found, lambda url: "{", lambda url: "[]"):
            measured, problem = routes.published(self.catalog, self.book, fetch)
            self.assertEqual({}, measured)
            self.assertIn("sem as medidas da geração publicada", problem)


class AcceptTest(unittest.TestCase):
    def setUp(self):
        self.book = book(pair("foz", FOZ_BEFORE), pair("b", SINOP_BEFORE))
        self.measured = measured_as(self.book, foz=FOZ_AFTER, b=SINOP_AFTER)

    def test_only_the_asked_pairs_change(self):
        new = routes.accept(self.book, self.measured, "2027-01-03-aaaaaaaa", ["foz"])
        self.assertEqual(FOZ_AFTER, new.pairs[0].expected["there"])
        self.assertEqual(SINOP_BEFORE, new.pairs[1].expected["there"])
        self.assertEqual("2026-12-20-85163dba", new.build_id)

    def test_all_pairs_bring_the_generation(self):
        new = routes.accept(self.book, self.measured, "2027-01-03-aaaaaaaa")
        self.assertEqual("2027-01-03-aaaaaaaa", new.build_id)
        self.assertEqual(SINOP_AFTER, new.pairs[1].expected["there"])
        self.assertEqual(new, routes.parse(routes.dump(new)))

    def test_a_missing_route_is_never_the_reference(self):
        new = routes.accept(self.book, measured_as(self.book, foz="No path could be found for input"), "x")
        self.assertEqual(FOZ_BEFORE, new.pairs[0].expected["there"])

    def test_unknown_pair(self):
        with self.assertRaisesRegex(ValueError, "nenhum"):
            routes.accept(self.book, self.measured, "x", ["nenhum"])


class TableTest(unittest.TestCase):
    def test_one_line_per_pair_with_both_directions_when_they_differ(self):
        b = book(pair("Rio - Niterói", Measure(20.3, 18.8, 11.4, 0, 0), Measure(21.6, 18.5, 0, 0, 0)),
                 pair("Só ida", SINOP_BEFORE, one_way=True), pair("Sem rota", SINOP_AFTER, Measure(2600, 2183)))
        measured = measured_as(b, **{"Sem rota": "No path"})
        self.assertEqual([
            "| Rio - Niterói | GO | 20,3 / 21,6 | 0h19 / 0h18 | sim / não | - | - |",
            "| Só ida (só ida) | GO | 1.770,4 | 22h39 | sim | - | 25,7 |",
            "| Sem rota | GO | sem rota / 2.600,0 | sem rota / 36h23 | sem rota / ? | sem rota / ? | sem rota / ? |"],
            routes.table(b, measured).splitlines()[2:])


class CheckTest(unittest.TestCase):
    """A etapa da geração: mede, grava, compara com a publicada e escreve no log."""

    def run_check(self, measured, published=None, error=None, **options):
        b = book(pair("foz", FOZ_BEFORE), *[pair(str(i), SINOP_BEFORE) for i in range(4)])
        with tempfile.TemporaryDirectory() as tmp:
            catalog, dest = Path(tmp) / "catalogo.json", Path(tmp) / routes.MEASURES_FILE
            catalog.write_text('{"release_url": "https://exemplo/"}', encoding="utf-8")

            def fetch(url):
                if published is None:
                    raise error or net.PermanentError("HTTP 404")
                return routes.measures_json(b, measured_as(b, **published), "")
            out = io.StringIO()
            with mock.patch.object(routes, "measure_all", lambda tiles, reference: measured_as(b, **measured)), \
                    redirect_stdout(out):
                verdict = routes.check(b, Path(tmp), "2026-12-20T00:00:00Z", dest, catalog, fetch, **options)
            saved = routes.read_measures(dest.read_text(encoding="utf-8"), b)
        self.assertEqual(measured_as(b, **measured), saved)
        return verdict, out.getvalue()

    def test_warns_and_goes_on(self):
        verdict, log = self.run_check({"foz": FOZ_AFTER}, published={})
        self.assertEqual([], verdict.breaks)
        self.assertIn("[rotas] AVISO: foz (ida): tempo 7h25 (referência 6h31, geração publicada 6h31)\n", log)
        self.assertIn("comparados com a referência (2026-12-20-85163dba) e com a geração publicada: 1 avisos, 0 quebras", log)

    def test_a_break_can_be_accepted_by_hand(self):
        gone = {"foz": "No path"}
        self.assertEqual(["foz (ida): sem rota (No path)"], self.run_check(gone)[0].breaks)
        verdict, _ = self.run_check(gone, published={}, accepted=True)
        self.assertEqual([], verdict.breaks)
        self.assertEqual(["foz (ida): sem rota (No path) (aceito por ANDORINHA_ACCEPT_ROUTES)"], verdict.warnings)

    def test_without_the_network_it_compares_with_the_reference_and_says_so(self):
        verdict, _ = self.run_check({}, error=net.DownloadError("fora do ar"))
        self.assertEqual((["sem as medidas da geração publicada (DownloadError: fora do ar); a comparação é só com a "
                           "referência"], []), (verdict.warnings, verdict.breaks))

    def test_a_break_already_published_does_not_stop_the_next_generation(self):
        self.assertEqual([], self.run_check({"foz": "No path"}, published={"foz": "No path"})[0].breaks)


class ScriptTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("routes_script", GENERATOR / "scripts" / "routes.py")
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.book = book(pair("foz", FOZ_BEFORE), pair("b", FOZ_BEFORE), pair("c", FOZ_BEFORE))
        self.reference = self.folder / "referencia.json"
        self.reference.write_text(routes.dump(self.book), encoding="utf-8")

    def run_script(self, *args, measured=None, code=None):
        text = routes.measures_json(self.book, measured or measured_as(self.book, foz=FOZ_AFTER), "")
        out = io.StringIO()
        with redirect_stdout(out):
            if code is None:
                self.script.main([*args, "--reference", str(self.reference)], fetch=lambda url: text)
            else:
                with self.assertRaises(SystemExit) as stop:
                    self.script.main([*args, "--reference", str(self.reference)], fetch=lambda url: text)
                self.assertEqual(code, stop.exception.code)
        return out.getvalue()

    def test_compares_the_published_release_without_the_engine(self):
        out = self.run_script("compare")
        self.assertIn("AVISO: foz (ida): tempo 7h25 (referência 6h31)", out)
        self.assertIn("python scripts/routes.py accept --only foz\n", out)  # o id que o accept pede, pronto para copiar

    def test_a_break_ends_with_an_error(self):
        out = self.run_script("compare", measured=measured_as(self.book, foz="No path"), code=1)
        self.assertIn("QUEBRA: foz (ida): sem rota (No path)", out)

    def test_accepting_rewrites_the_reference(self):
        self.run_script("accept", "--only", "foz")
        self.assertEqual(FOZ_AFTER, routes.load(self.reference).pairs[0].expected["there"])

    def test_prints_the_table(self):
        self.assertIn("| foz | GO | 638,7 | 7h25 / 6h31 | sim | - | - |", self.run_script("table"))


if __name__ == "__main__":
    unittest.main()
