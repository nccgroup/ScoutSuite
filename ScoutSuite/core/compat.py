"""Runtime compatibility shims for legacy third-party dependencies."""

import collections
import collections.abc
import importlib.metadata
import re
import sys
import types


class _ShimDistribution:
    """Minimal pkg_resources.Distribution-compatible metadata wrapper."""

    def __init__(self, project_name: str, version: str):
        self.project_name = project_name
        self.version = version


def ensure_collections_callable() -> None:
    """Restore collections.Callable removed in Python 3.10 for legacy libraries."""
    if not hasattr(collections, "Callable"):
        collections.Callable = collections.abc.Callable


def ensure_pkg_resources() -> None:
    """Install a minimal pkg_resources shim if setuptools removed it (>= 82).

    Pinned Google Cloud GAPIC clients (google-cloud-kms==1.3.0 and
    google-cloud-monitoring==1.1.0) import pkg_resources at import time solely
    to resolve their installed package version via get_distribution().
    """
    if "pkg_resources" in sys.modules:
        return
    try:
        import pkg_resources  # noqa: F401
        return
    except ImportError:
        pass

    class DistributionNotFound(Exception):
        """Fallback exception raised when distribution metadata is missing."""

    def get_distribution(dist):
        raw_name = str(dist)
        pkg_name = re.split(r"[<>=!~;\s\[]", raw_name, maxsplit=1)[0].strip()
        try:
            meta = importlib.metadata.distribution(pkg_name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise DistributionNotFound(raw_name) from exc
        return _ShimDistribution(
            project_name=meta.metadata.get("Name", pkg_name),
            version=meta.version,
        )

    shim = types.ModuleType("pkg_resources")
    shim.DistributionNotFound = DistributionNotFound
    shim.get_distribution = get_distribution
    sys.modules["pkg_resources"] = shim


def ensure_runtime_compat() -> None:
    """Apply all runtime compatibility shims."""
    ensure_collections_callable()
    ensure_pkg_resources()
