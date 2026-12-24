import sys
import tempfile
import threading
import unittest
from pathlib import Path

GENERATOR_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(GENERATOR_DIR))
if (GENERATOR_DIR / ".pylib").exists():
    sys.path.insert(0, str(GENERATOR_DIR / ".pylib"))
from andorinha import config, engine  # noqa: E402


class VersionTest(unittest.TestCase):
    def test_pinned_version_passes(self):
        engine.check_version(config.VALHALLA_VERSION)
        engine.check_version(config.VALHALLA_VERSION + ".post1")  # sufixo de empacotamento do PyPI

    def test_other_version_is_rejected(self):
        with self.assertRaises(RuntimeError) as ctx:
            engine.check_version("3.8.3")
        self.assertIn(config.VALHALLA_VERSION, str(ctx.exception))

    def test_unknown_version_is_rejected(self):
        with self.assertRaises(RuntimeError):
            engine.check_version("?")

    def test_similar_version_does_not_pass(self):
        # "3.6.30" começa com "3.6.3", mas é outra versão.
        with self.assertRaises(RuntimeError):
            engine.check_version(config.VALHALLA_VERSION + "0")


class RoutingConfigTest(unittest.TestCase):
    def test_config_for_package_users(self):
        with tempfile.TemporaryDirectory() as tmp:  # o get_config do pyvalhalla exige que a pasta exista
            folder = Path(tmp) / "tiles"
            folder.mkdir()
            try:
                cfg = engine.routing_config(folder)
            except ImportError:
                self.skipTest("pyvalhalla não instalado")
        self.assertIs(False, cfg["loki"]["use_connectivity"])
        self.assertEqual(5_000_000, cfg["service_limits"]["motorcycle"]["max_distance"])
        self.assertEqual("", cfg["mjolnir"]["tile_extract"])
        self.assertTrue(cfg["mjolnir"]["tile_dir"].endswith("tiles"))

    def test_the_measuring_limits_are_extra(self):
        """Quem usa os pacotes não precisa dos limites do rastro: eles não entram na config publicada, nem na config
        feita depois no mesmo processo (o `get_config` do pyvalhalla partilha os níveis de dentro)."""
        self.assertFalse(set(engine.TRACE_CONFIG) & set(engine.REQUIRED_CONFIG))
        with tempfile.TemporaryDirectory() as tmp:
            try:
                measuring = engine.routing_config(Path(tmp), engine.TRACE_CONFIG)
                plain = engine.routing_config(Path(tmp))
            except ImportError:
                self.skipTest("pyvalhalla não instalado")
        self.assertEqual(5_000_000, measuring["service_limits"]["trace"]["max_distance"])
        self.assertIs(False, measuring["loki"]["use_connectivity"])
        self.assertEqual(200_000, plain["service_limits"]["trace"]["max_distance"])

    def test_the_build_config_does_not_leak_into_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                build = engine.config_build(Path(tmp), Path(tmp) / "admins.sqlite", Path(tmp) / "fusos.sqlite")
                cfg = engine.routing_config(Path(tmp))
            except ImportError:
                self.skipTest("pyvalhalla não instalado")
        self.assertTrue(build["mjolnir"]["timezone"].endswith("fusos.sqlite"))
        self.assertNotIn("fusos.sqlite", str(cfg))


class TraceStackTest(unittest.TestCase):
    """O rastro exato do Valhalla é recursivo e derruba o processo numa pilha curta."""

    def test_the_task_runs_with_the_deep_stack_and_the_size_goes_back(self):
        before = threading.stack_size()
        self.assertEqual((engine.TRACE_STACK_BYTES, False), engine.with_trace_stack(
            lambda: (threading.stack_size(), threading.current_thread() is threading.main_thread())))
        self.assertEqual(before, threading.stack_size())

    def test_an_error_comes_out_and_the_size_goes_back(self):
        before = threading.stack_size()
        with self.assertRaises(ZeroDivisionError):
            engine.with_trace_stack(lambda: 1 // 0)
        self.assertEqual(before, threading.stack_size())


if __name__ == "__main__":
    unittest.main()
