import builtins
import collections
import collections.abc
import importlib.metadata
import subprocess
import sys
import types
import unittest
from unittest import mock

from ScoutSuite.core.compat import (
    ensure_collections_callable,
    ensure_pkg_resources,
)


class TestRuntimeCompat(unittest.TestCase):

    def test_ensure_pkg_resources_preserves_existing_module(self):
        fake_pkg_resources = types.ModuleType("pkg_resources")
        with mock.patch.dict(sys.modules, {"pkg_resources": fake_pkg_resources}):
            ensure_pkg_resources()
            self.assertIs(sys.modules["pkg_resources"], fake_pkg_resources)

    def test_ensure_pkg_resources_installs_shim_when_missing(self):
        real_import = builtins.__import__

        def block_pkg_resources(name, *args, **kwargs):
            if name == "pkg_resources":
                raise ModuleNotFoundError("No module named 'pkg_resources'")
            return real_import(name, *args, **kwargs)

        fake_dist = mock.MagicMock()
        fake_dist.version = "1.3.0"
        fake_dist.metadata = {"Name": "google-cloud-kms"}

        saved_pkg_resources = sys.modules.pop("pkg_resources", None)
        try:
            with mock.patch("builtins.__import__", side_effect=block_pkg_resources):
                ensure_pkg_resources()

            self.assertIn("pkg_resources", sys.modules)
            shim = sys.modules["pkg_resources"]

            with mock.patch("importlib.metadata.distribution", return_value=fake_dist) as mock_dist:
                dist = shim.get_distribution("google-cloud-kms>=1.0")
                mock_dist.assert_called_once_with("google-cloud-kms")
                self.assertEqual(dist.version, "1.3.0")
                self.assertEqual(dist.project_name, "google-cloud-kms")

            with mock.patch(
                "importlib.metadata.distribution",
                side_effect=importlib.metadata.PackageNotFoundError("missing-pkg"),
            ):
                with self.assertRaises(shim.DistributionNotFound):
                    shim.get_distribution("missing-pkg")
        finally:
            sys.modules.pop("pkg_resources", None)
            if saved_pkg_resources is not None:
                sys.modules["pkg_resources"] = saved_pkg_resources

    def test_ensure_collections_callable_restores_attribute(self):
        had_callable = hasattr(collections, "Callable")
        original = getattr(collections, "Callable", None)
        if had_callable:
            delattr(collections, "Callable")
        try:
            ensure_collections_callable()
            self.assertIs(collections.Callable, collections.abc.Callable)
        finally:
            if had_callable:
                collections.Callable = original

    def test_gcp_provider_import_succeeds_without_pkg_resources(self):
        script = (
            "import builtins, sys; "
            "sys.modules.pop('pkg_resources', None); "
            "orig = builtins.__import__; "
            "builtins.__import__ = lambda n, *a, **k: (_ for _ in ()).throw(ModuleNotFoundError(n)) if (n == 'pkg_resources' and n not in sys.modules) else orig(n, *a, **k); "
            "from ScoutSuite.providers import get_provider_object; "
            "cls = get_provider_object('gcp'); "
            "assert cls.__name__ == 'GCPProvider', cls"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
