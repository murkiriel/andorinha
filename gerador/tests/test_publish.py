import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha.publishing import drops  # noqa: E402
from andorinha import config, publishing  # noqa: E402


def cat(base=64, **states):
    return {"base": {"tiles": base}, "states": {state: {"tiles": n} for state, n in states.items()}}


class DropsTest(unittest.TestCase):
    def test_no_change(self):
        self.assertEqual([], drops(cat(GO=605, DF=23), cat(GO=605, DF=23)))

    def test_small_variation_passes(self):
        self.assertEqual([], drops(cat(GO=605), cat(GO=590)))

    def test_large_drop_blocks(self):
        self.assertEqual(["GO: 605 -> 500 tiles"], drops(cat(GO=605), cat(GO=500)))

    def test_missing_state_blocks(self):
        self.assertEqual(["DF: sumiu do catálogo"], drops(cat(GO=605, DF=23), cat(GO=605)))

    def test_base_also_counts(self):
        self.assertEqual(["base: 64 -> 40 tiles"], drops(cat(base=64), cat(base=40)))

    def test_new_state_is_not_a_problem(self):
        self.assertEqual([], drops(cat(GO=605), cat(GO=605, DF=23)))


def with_bytes(size, valhalla="3.9.1", url="https://download.openstreetmap.fr/brazil.osm.pbf"):
    """Um catálogo com 540 tiles em SP e a base, os dois de `size` bytes abertos."""
    return {"valhalla_version": valhalla, "osm": {"url": url}, "base": {"tiles": 64, "bytes_tiles": 200_000_000},
            "states": {"SP": {"tiles": 540, "bytes_tiles": size}}}


class ContentDropsTest(unittest.TestCase):
    """As ruas de uma região apagadas no mapa não tiram tile nenhum, só os deixam menores: a contagem não vê."""

    def test_a_package_that_keeps_the_tiles_and_loses_what_is_in_them_blocks(self):
        self.assertEqual(["SP: 500 -> 400 MB de tiles"], drops(with_bytes(500_000_000), with_bytes(400_000_000)))

    def test_the_usual_variation_passes(self):
        """Nas 11 trocas de geração até 2026-12-27, a maior queda de um pacote foi de 0,01%."""
        self.assertEqual([], drops(with_bytes(500_000_000), with_bytes(480_000_000)))
        self.assertEqual([], drops(with_bytes(500_000_000), with_bytes(520_000_000)))

    def test_another_valhalla_or_another_source_is_not_comparable(self):
        """Outro Valhalla grava os mesmos dados em outro tamanho, e o recorte de cada fonte traz mais ou menos ruas do país
        vizinho nos mesmos tiles: aí só vale a contagem."""
        before, after = with_bytes(500_000_000), 300_000_000
        self.assertEqual([], drops(before, with_bytes(after, valhalla="3.9.3")))
        self.assertEqual([], drops(before, with_bytes(after, url=GEOFABRIK)))

    def test_a_package_that_lost_tiles_is_said_once(self):
        after = with_bytes(300_000_000)
        after["states"]["SP"]["tiles"] = 300
        self.assertEqual(["SP: 540 -> 300 tiles"], drops(with_bytes(500_000_000), after))



class LicenseFileTest(unittest.TestCase):
    """LICENCA-DADOS.txt sobe em cada release, ao lado dos pacotes, para quem baixa só os arquivos receber a licença e
    a atribuição. Fica fora dos .tar.zst: quem lê os pacotes recusa um caminho que não seja de tile."""

    CAT = {"build_id": "2026-11-15-0e2e0e2e", "valhalla_version": "3.6.3",
           "osm": {"timestamp": "2026-11-15T00:33:49Z", "md5": "0" * 32,
                   "url": "https://download.openstreetmap.fr/extracts/south-america/brazil-latest.osm.pbf"},
           "base": {"file": "andorinha-base.tar.zst"}, "states": {"GO": {"file": "andorinha-GO.tar.zst"}}}

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.dist = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_release_takes_the_packages_the_license_and_the_catalog(self):
        (self.dist / "catalogo.json").write_text("{}", encoding="utf-8")
        files = publishing.release_files(self.CAT, self.dist)
        self.assertEqual(["andorinha-base.tar.zst", "andorinha-GO.tar.zst", publishing.LICENSE_FILE, "catalogo.json"],
                         [f.name for f in files])
        self.assertTrue((self.dist / publishing.LICENSE_FILE).exists())
        self.assertEqual(self.dist / "catalogo.json", files[-1])  # o da geração, o mesmo que vai para a raiz

    def test_the_measured_routes_go_along_before_the_license(self):
        """A geração seguinte se compara com elas. Uma pasta sem elas (validate pulado) publica do mesmo jeito."""
        for name in ("catalogo.json", "rotas_medidas.json"):
            (self.dist / name).write_text("{}", encoding="utf-8")
        self.assertEqual(["andorinha-base.tar.zst", "andorinha-GO.tar.zst", "rotas_medidas.json",
                          publishing.LICENSE_FILE, "catalogo.json"],
                         [f.name for f in publishing.release_files(self.CAT, self.dist)])

    def test_release_without_the_catalog_is_refused(self):
        """Sem o catálogo da geração não há release: ele é o índice dela depois que a raiz passa para outra."""
        with self.assertRaises(FileNotFoundError):
            publishing.release_files(self.CAT, self.dist)

    def test_catalog_is_not_a_package(self):
        self.assertNotIn(publishing.CATALOG_FILE, publishing.package_files(self.CAT))

    def test_license_says_who_to_credit_and_where_the_data_came_from(self):
        text = publishing.license_text(self.CAT)
        for expected in (config.ATTRIBUTION, "ODbL", "2026-11-15-0e2e0e2e", "2026-11-15T00:33:49Z",
                         self.CAT["osm"]["url"], "IBGE", "openstreetmap.org/copyright"):
            self.assertIn(expected, text)

    def test_license_carries_the_full_odbl_text(self):
        """Sozinho, sem o repositório: o texto inteiro da licença vai junto."""
        odbl = (config.REPO / "LICENSE").read_text(encoding="utf-8")
        self.assertIn(odbl.strip(), publishing.license_text(self.CAT))

    def test_license_is_not_a_package(self):
        """O catálogo e a conferência continuam só com os pacotes: quem lê o catálogo não vê o arquivo."""
        self.assertNotIn(publishing.LICENSE_FILE, publishing.package_files(self.CAT))


if __name__ == "__main__":
    unittest.main()



FR = "https://download.openstreetmap.fr/extracts/south-america/brazil-latest.osm.pbf"
GEOFABRIK = "https://download.geofabrik.de/south-america/brazil-261107.osm.pbf"


def from_source(c, url):
    return {**c, "osm": {"url": url}}


class SourceChangeTest(unittest.TestCase):
    """Os recortes do openstreetmap.fr e da Geofabrik diferem na fronteira: em 2026-11-08, a Geofabrik deu 11 tiles a
    menos no AC (172 -> 161, -6,4%), só de vias do lado peruano e boliviano dentro da margem de 5 km. Na troca de
    fonte, a folga sobe para 10%; um extrato quebrado perde muito mais que isso."""

    def test_same_source_keeps_the_usual_limit(self):
        self.assertEqual(publishing.MAX_DROP, publishing.allowed_drop(from_source(cat(), FR), from_source(cat(), FR)))
        self.assertEqual(["AC: 172 -> 161 tiles"], drops(cat(AC=172), cat(AC=161), publishing.MAX_DROP))

    def test_another_source_gets_more_room(self):
        self.assertEqual(0.10, publishing.allowed_drop(from_source(cat(), FR), from_source(cat(), GEOFABRIK)))
        self.assertEqual(0.10, publishing.allowed_drop(from_source(cat(), GEOFABRIK), from_source(cat(), FR)))

    def test_the_other_dated_file_of_the_same_source_is_the_same_source(self):
        other_day = GEOFABRIK.replace("261107", "261115")
        self.assertEqual(publishing.MAX_DROP,
                         publishing.allowed_drop(from_source(cat(), GEOFABRIK), from_source(cat(), other_day)))

    def test_catalog_without_the_extract_url_keeps_the_usual_limit(self):
        self.assertEqual(publishing.MAX_DROP, publishing.allowed_drop(cat(), from_source(cat(), GEOFABRIK)))

    def check(self, published_url, published_tiles, new_url, new_tiles):
        import tempfile
        from unittest import mock
        from andorinha.util import file_hash
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            entries = {}
            for name, tiles in (("base", 65), ("AC", new_tiles)):
                f = folder / f"andorinha-{name}.tar.zst"
                f.write_bytes(name.encode())
                entries[name] = {"file": f.name, "sha256": file_hash(f), "tiles": tiles}
            new = {"valhalla_version": config.VALHALLA_VERSION, "osm": {"url": new_url, "timestamp": "2"},
                   "base": entries["base"], "states": {"AC": entries["AC"]}}
            published = {"osm": {"url": published_url, "timestamp": "1"}, "base": {"tiles": 65},
                         "states": {"AC": {"tiles": published_tiles}}}
            with mock.patch.object(config, "DIST", folder):
                return publishing.check(new, published, accept_drop=False)

    def test_publishing_from_the_reserve_passes_the_border_difference(self):
        self.assertEqual([], self.check(FR, 172, GEOFABRIK, 161))

    def test_a_broken_extract_from_the_reserve_is_still_blocked(self):
        problems = self.check(FR, 172, GEOFABRIK, 150)  # -12,8%
        self.assertEqual(1, len(problems))
        self.assertIn("AC: 172 -> 150 tiles", problems[0])

    def test_same_source_with_the_border_difference_is_blocked(self):
        self.assertEqual(["AC: 172 -> 161 tiles"], self.check(FR, 172, FR, 161))


class ZstdFilesTest(unittest.TestCase):
    """O .tar.zst de cada pacote (2026-10-05) sobe na release junto do .tar.gz e é conferido do mesmo jeito: existe,
    cabe no limite do GitHub e o sha256 bate com o catálogo."""

    def _cat(self, folder):
        from andorinha.util import file_hash
        for name in ("andorinha-base.tar.gz", "andorinha-base.tar.zst"):
            (folder / name).write_bytes(name.encode())
        gz, zst = folder / "andorinha-base.tar.gz", folder / "andorinha-base.tar.zst"
        return {"valhalla_version": config.VALHALLA_VERSION, "states": {},
                "base": {"file": gz.name, "sha256": file_hash(gz), "tiles": 1,
                         "zstd": {"file": zst.name, "bytes": zst.stat().st_size, "sha256": file_hash(zst)}}}

    def test_both_files_go_to_the_release(self):
        cat = {"base": {"file": "andorinha-base.tar.gz", "zstd": {"file": "andorinha-base.tar.zst"}},
               "states": {"GO": {"file": "andorinha-GO.tar.gz"}}}  # sem zstd (geração antiga): só o gz
        self.assertEqual(["andorinha-base.tar.gz", "andorinha-base.tar.zst", "andorinha-GO.tar.gz"],
                         publishing.package_files(cat))

    def test_missing_or_wrong_zstd_blocks(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cat = self._cat(folder)
            with mock.patch.object(config, "DIST", folder):
                self.assertEqual([], publishing.check(cat, None, accept_drop=True, accept_older=True))
                (folder / "andorinha-base.tar.zst").write_bytes(b"outro")
                self.assertEqual(["base: sha256 de andorinha-base.tar.zst não bate com o catálogo"],
                                 publishing.check(cat, None, accept_drop=True, accept_older=True))
                (folder / "andorinha-base.tar.zst").unlink()
                self.assertEqual(["base: falta andorinha-base.tar.zst"],
                                 publishing.check(cat, None, accept_drop=True, accept_older=True))


class MunicipalityFilesTest(unittest.TestCase):
    """Os arquivos de apoio dos municípios sobem na release ao lado dos pacotes e são conferidos como eles: existem e
    o sha256 bate com o catálogo. Um catálogo de antes deles segue publicável."""

    def setUp(self):
        import tempfile
        from unittest import mock
        from andorinha.util import file_hash
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dist = Path(self._tmp.name)
        patcher = mock.patch.object(config, "DIST", self.dist)
        patcher.start()
        self.addCleanup(patcher.stop)
        entries = {}
        for name in ("andorinha-base.tar.zst", "andorinha-DF.tar.zst", "andorinha-GO.tar.zst",
                     "andorinha-municipios-DF.geojson.zst", "andorinha-municipios-GO.geojson.zst"):
            (self.dist / name).write_bytes(name.encode())
            entries[name] = {"file": name, "sha256": file_hash(self.dist / name), "tiles": 1}
        self.cat = {"build_id": "2026-11-15-0e2e0e2e", "valhalla_version": config.VALHALLA_VERSION,
                    "osm": {"timestamp": "2026-11-15T00:33:49Z", "md5": "0" * 32, "url": FR},
                    "base": entries["andorinha-base.tar.zst"],
                    "states": {"DF": entries["andorinha-DF.tar.zst"], "GO": entries["andorinha-GO.tar.zst"]},
                    "municipalities": {"states": {"GO": entries["andorinha-municipios-GO.geojson.zst"],
                                                  "DF": entries["andorinha-municipios-DF.geojson.zst"]}}}

    def check(self, cat=None, published=None):
        return publishing.check(cat or self.cat, published, accept_drop=True, accept_older=True)

    def test_they_go_to_the_release_after_the_packages(self):
        (self.dist / "catalogo.json").write_text("{}", encoding="utf-8")
        self.assertEqual(["andorinha-base.tar.zst", "andorinha-DF.tar.zst", "andorinha-GO.tar.zst",
                          "andorinha-municipios-DF.geojson.zst", "andorinha-municipios-GO.geojson.zst",
                          publishing.LICENSE_FILE, "catalogo.json"],
                         [f.name for f in publishing.release_files(self.cat, self.dist)])

    def test_they_are_not_tile_packages(self):
        """A trava de queda de tiles e a tabela do README continuam só com os pacotes."""
        self.assertEqual(["andorinha-base.tar.zst", "andorinha-DF.tar.zst", "andorinha-GO.tar.zst"],
                         publishing.package_files(self.cat))
        self.assertEqual({"base", "DF", "GO"}, set(publishing.entries(self.cat)))
        self.assertNotIn("municipios", publishing.downloads_table({**self.cat, "release_url": "https://x/",
                                                                   "base": {**self.cat["base"], "bytes": 1},
                                                                   "states": {}}))

    def test_a_good_generation_passes(self):
        self.assertEqual([], self.check())

    def add_tables(self):
        """As tabelas de pesos que a geração usou, na pasta e no catálogo."""
        from andorinha.util import file_hash
        for name in ("pesos_moto_municipios.csv", "pesos_moto_estados.csv"):
            (self.dist / name).write_text(f"tabela {name}\n", encoding="utf-8")
        self.cat["municipalities"]["weights"] = {"sha256": file_hash(self.dist / "pesos_moto_municipios.csv")}
        self.cat["municipalities"]["state_weights"] = {"sha256": file_hash(self.dist / "pesos_moto_estados.csv")}

    def test_the_weights_tables_go_to_the_release_before_the_license_and_the_catalog(self):
        self.add_tables()
        (self.dist / "catalogo.json").write_text("{}", encoding="utf-8")
        self.assertEqual(["andorinha-base.tar.zst", "andorinha-DF.tar.zst", "andorinha-GO.tar.zst",
                          "andorinha-municipios-DF.geojson.zst", "andorinha-municipios-GO.geojson.zst",
                          "pesos_moto_estados.csv", "pesos_moto_municipios.csv",
                          publishing.LICENSE_FILE, "catalogo.json"],
                         [f.name for f in publishing.release_files(self.cat, self.dist)])
        self.assertEqual({"pesos_moto_estados.csv", "pesos_moto_municipios.csv"},
                         set(publishing.weights_tables(self.cat)))

    def test_a_good_generation_with_the_tables_passes(self):
        self.add_tables()
        self.assertEqual([], self.check())

    def test_a_weights_table_that_is_missing_or_does_not_match_the_catalog_blocks(self):
        """A geração seguinte parte desses arquivos da release: o sha256 do catálogo tem de ser o deles."""
        self.add_tables()
        (self.dist / "pesos_moto_municipios.csv").write_text("outra tabela\n", encoding="utf-8")
        self.assertEqual(["pesos: sha256 de pesos_moto_municipios.csv não bate com o catálogo"], self.check())
        (self.dist / "pesos_moto_municipios.csv").unlink()
        (self.dist / "pesos_moto_estados.csv").unlink()
        self.assertEqual(["pesos: falta pesos_moto_estados.csv", "pesos: falta pesos_moto_municipios.csv"],
                         self.check())

    def test_a_catalog_without_weights_needs_no_tables(self):
        self.assertEqual({}, publishing.weights_tables(self.cat))
        self.assertEqual({}, publishing.weights_tables({}))

    def test_missing_or_changed_file_blocks(self):
        (self.dist / "andorinha-municipios-GO.geojson.zst").write_bytes(b"outro")
        self.assertEqual(["municípios de GO: sha256 de andorinha-municipios-GO.geojson.zst não bate com o catálogo"],
                         self.check())
        (self.dist / "andorinha-municipios-GO.geojson.zst").unlink()
        self.assertEqual(["municípios de GO: falta andorinha-municipios-GO.geojson.zst"], self.check())

    def test_a_catalog_from_before_them_is_still_publishable(self):
        old = {k: v for k, v in self.cat.items() if k != "municipalities"}
        self.assertEqual([], self.check(old))
        self.assertEqual([], publishing.municipality_files(old))

    def test_losing_them_after_they_were_published_blocks(self):
        new = {**self.cat, "municipalities": {"states": {"DF": self.cat["municipalities"]["states"]["DF"]}}}
        published = {**self.cat, "osm": {**self.cat["osm"], "timestamp": "2026-11-08T00:00:00Z"}}
        self.assertEqual(["municípios de GO: o arquivo de apoio sumiu do catálogo"], self.check(new, published))

    def test_license_names_the_municipal_data(self):
        text = publishing.license_text(self.cat)
        self.assertIn(f"sob CC BY 4.0 ({config.IBGE_MESH_LICENSE_URL})", text)
        self.assertIn("andorinha-municipios-<UF>.geojson.zst", text)
        self.assertIn("municípios", config.ATTRIBUTION)
