import contextlib
import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from andorinha import config, packing, util  # noqa: E402
from andorinha.packing import distribute, write_package  # noqa: E402
from andorinha.tiles import Tile, at_point  # noqa: E402

try:
    from shapely.geometry import box
except ImportError:  # pragma: no cover
    box = None


@unittest.skipIf(box is None, "shapely não instalado")
class DistributeTest(unittest.TestCase):
    def setUp(self):
        # Duas "UFs" vizinhas, com a divisa em lon -47.5. BB acaba 0,02 grau antes da linha de tiles de -47.0.
        self.states = {"AA": box(-48.0, -16.0, -47.5, -15.0), "BB": box(-47.5, -16.0, -47.02, -15.0)}

    def test_level_0_goes_entirely_to_base(self):
        packages, _ = distribute([Tile(0, 1653)], self.states, 0.05)
        self.assertEqual([Tile(0, 1653)], packages["base"])
        self.assertNotIn("AA", packages)

    def test_tile_inside_one_state(self):
        t = at_point(2, -15.5, -47.9)  # quadrado -48.0..-47.75: só em AA
        packages, outside = distribute([t], self.states, 0.05)
        self.assertEqual([t], packages["AA"])
        self.assertNotIn("BB", packages)
        self.assertEqual([], outside)

    def test_border_tile_goes_to_both(self):
        t = at_point(1, -15.5, -47.5)  # quadrado de 1 grau que cobre as duas
        packages, _ = distribute([t], self.states, 0.05)
        self.assertIn(t, packages["AA"])
        self.assertIn(t, packages["BB"])

    def test_margin_catches_neighbor_tile(self):
        t = at_point(2, -15.5, -46.9)  # quadrado -47.0..-46.75: a 0,02 grau de BB, dentro da margem
        self.assertEqual({"base": []}, distribute([t], self.states, 0.0)[0])
        self.assertEqual([t], distribute([t], self.states, 0.05)[0]["BB"])

    def test_far_tile_is_left_out(self):
        t = at_point(2, 10.0, 10.0)
        _, outside = distribute([t], self.states, 0.05)
        self.assertEqual([t], outside)


class WritePackageTest(unittest.TestCase):
    def test_reproducible_package_with_tile_paths(self):
        """Desde 2026-10-05 (decisão do dono, depois do teste num celular) o pacote é só o .tar.zst: zstd 19, janela
        padrão (pouca memória para descompactar no celular), reproduzível byte a byte."""
        import zstandard
        from andorinha.util import file_hash
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "tiles"
            tiles = [Tile(2, 426768), Tile(1, 26772)]
            for t in tiles:
                (folder / t.path()).parent.mkdir(parents=True, exist_ok=True)
                (folder / t.path()).write_bytes(b"tile " + t.path().encode())
            a = write_package("AA", tiles, folder, Path(tmp) / "a.tar.zst")
            (Path(tmp) / "b").mkdir()
            b = write_package("AA", list(reversed(tiles)), folder, Path(tmp) / "b" / "a.tar.zst")
            self.assertEqual(a.sha256, b.sha256)  # mesma entrada, mesmo arquivo byte a byte
            self.assertEqual(2, a.tiles)
            zst = Path(tmp) / "a.tar.zst"
            self.assertEqual(("a.tar.zst", zst.stat().st_size, file_hash(zst)), (a.file, a.size, a.sha256))
            with open(zst, "rb") as f, zstandard.ZstdDecompressor().stream_reader(f) as stream:
                with tarfile.open(fileobj=stream, mode="r|") as tar:
                    self.assertEqual(["1/026/772.gph", "2/000/426/768.gph"], [m.name for m in tar])
            self.assertLessEqual(zstandard.get_frame_parameters(zst.read_bytes()).window_size, 8 * 1024 * 1024)

    def test_only_the_zstd_file_is_written(self):
        """Nem .tar.gz ao lado, nem o tar aberto: só o .tar.zst."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "tiles"
            t = Tile(2, 426768)
            (folder / t.path()).parent.mkdir(parents=True, exist_ok=True)
            (folder / t.path()).write_bytes(b"tile")
            write_package("AA", [t], folder, Path(tmp) / "andorinha-AA.tar.zst")
            self.assertEqual(["andorinha-AA.tar.zst", "tiles"], sorted(p.name for p in Path(tmp).iterdir()))

@unittest.skipIf(box is None, "shapely não instalado")
class ParallelTest(unittest.TestCase):
    """Todos os pacotes de uma geração, um processo por pacote, com a malha de verdade e tiles de mentira."""

    # Um ponto em cada uma destas UFs; o do DF cai também em GO, e o nível 0 vai para a base.
    POINTS = {"DF": (-15.79, -47.88), "SE": (-10.95, -37.07), "SP": (-23.55, -46.63), "AC": (-9.97, -67.81)}

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.folder = Path(cls._tmp.name)
        cls.tiles = cls.folder / "tiles"
        for lat, lon in cls.POINTS.values():
            for level in (0, 1, 2):
                t = at_point(level, lat, lon)
                (cls.tiles / t.path()).parent.mkdir(parents=True, exist_ok=True)
                (cls.tiles / t.path()).write_bytes((t.path().encode() + b" tile ") * (2000 + t.index % 997))
        cls.serial = cls.run_with("serie", 1)
        cls.parallel = cls.run_with("paralelo", 3)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @classmethod
    def run_with(cls, name, workers):
        with contextlib.redirect_stdout(io.StringIO()):
            return packing.generate(cls.tiles, config.IBGE_MESH_COPY, cls.folder / name, workers)

    def test_the_bytes_do_not_change_with_the_number_of_processes(self):
        self.assertLessEqual({"base", "DF", "GO", "SE", "SP", "AC"}, set(self.serial))
        self.assertEqual(self.serial, self.parallel)  # nome, tamanho, sha256, contagem e retângulos
        for p in self.serial.values():
            self.assertEqual((self.folder / "serie" / p.file).read_bytes(), (self.folder / "paralelo" / p.file).read_bytes())

    def test_they_are_the_bytes_of_a_package_written_here(self):
        """`write_package` neste processo, como era até 2026-12-24."""
        df = self.parallel["DF"]
        tiles = [at_point(level, *self.POINTS["DF"]) for level in (1, 2)]
        self.assertEqual(df, write_package("DF", tiles, self.tiles, self.folder / df.file, df.bbox))

    def test_the_order_is_fixed_and_not_the_one_they_finish_in(self):
        self.assertEqual(["base"] + sorted(set(self.parallel) - {"base"}), list(self.parallel))

    def test_only_the_packages_are_left_behind(self):
        self.assertEqual(sorted(p.file for p in self.parallel.values()),
                         sorted(f.name for f in (self.folder / "paralelo").iterdir()))

    def test_a_package_over_the_limit_stops_the_generation(self):
        with mock.patch.object(config, "MAX_ASSET_BYTES", 10), self.assertRaisesRegex(RuntimeError, "acima do limite"):
            self.run_with("grande", 2)

    def test_an_error_in_a_process_stops_the_generation(self):
        """Um tile que some entre a divisão e a gravação: o erro do processo sai aqui, e nada fica esperando."""
        gone = self.tiles / at_point(2, 2.82, -60.67).path()  # Boa Vista
        gone.parent.mkdir(parents=True, exist_ok=True)
        gone.write_bytes(b"tile")

        def vanishes(*args):
            gone.unlink()
            return distribute(*args)
        with mock.patch.object(packing, "distribute", vanishes), self.assertRaises(FileNotFoundError):
            self.run_with("falta", 2)


class WorkerCountTest(unittest.TestCase):
    GB = 1_000_000_000

    def test_one_per_core_when_there_is_memory(self):
        self.assertEqual(4, packing.worker_count(28, 4, 14 * self.GB))  # o executor público do Actions

    def test_the_free_memory_rules(self):
        self.assertEqual(2, packing.worker_count(28, 16, self.GB))
        self.assertEqual(1, packing.worker_count(28, 16, 100_000_000))  # pouca, mas um sempre roda

    def test_never_more_than_the_packages_nor_guesses_without_the_memory(self):
        self.assertEqual(3, packing.worker_count(3, 16, None))
        self.assertEqual(8, packing.worker_count(28, 8, None))

    def test_free_memory_of_this_machine(self):
        free = util.free_memory()
        self.assertTrue(free is None or 50_000_000 < free < 10 ** 13, free)


class CleanOutputTest(unittest.TestCase):
    def test_clean_output_also_removes_old_zstd(self):
        from andorinha.packing import clean_output
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in ("andorinha-GO.tar.gz", "andorinha-GO.tar.zst", "catalogo.json", "outro.txt"):
                (out / name).write_text("x")
            clean_output(out)
            self.assertEqual(["outro.txt"], sorted(p.name for p in out.iterdir()))


if __name__ == "__main__":
    unittest.main()
