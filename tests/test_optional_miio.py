"""Cloud startup and the optional MiIO dependency boundary."""

import json
import subprocess
import sys
import tomllib
from pathlib import Path


def test_miio_is_only_in_the_legacy_extra():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    manifest = root / "custom_components/dreame_lawn_mower/manifest.json"
    requirements = json.loads(manifest.read_text())["requirements"]
    for dependency in requirements + project["dependencies"]:
        assert not dependency.lower().startswith("python-miio")
    assert any(
        dep.startswith("python-miio==")
        for dep in project["optional-dependencies"]["miio"]
    )


def test_cloud_protocol_does_not_import_miio():
    # A fresh process prevents another test's module cache from hiding an import.
    subprocess.run(
        [sys.executable, "-B", "-c", """
import sys
from importlib.abc import MetaPathFinder


class NoMiio(MetaPathFinder):
    attempts = 0

    def find_spec(self, fullname, path, target=None):
        if fullname == "miio":
            self.attempts += 1
            raise ModuleNotFoundError("blocked for test", name="miio")


guard = NoMiio()
sys.meta_path.insert(0, guard)
from dreame_lawn_mower_client._loader import load_internal_module
protocol = load_internal_module("protocol")

for account in ("dreame", "mova"):
    owner = protocol.DreameMowerProtocol(account_type=account)
    owner.set_credentials("192.0.2.1", "01" * 16, "original", account)
    assert owner.device is None and owner.dreame_cloud
assert guard.attempts == 0
try:
    owner.set_credentials("192.0.2.2", "02" * 16, "replacement")
except ModuleNotFoundError as exc:
    assert exc.name == "miio" and "[miio]" in str(exc)
else:
    raise AssertionError("Missing extra was accepted")
assert owner.device is None and owner._account_type == account
assert owner._mac == "original"
"""],
        check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
