"""Load the integrated Windows collector only after checking its source identity."""
import atexit
from hashlib import sha256
from io import BytesIO
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import ModuleType

BUNDLE = Path(__file__).resolve().parents[1] / "deploy/collector-qtrade-v22"
PACKAGE = "_xunjia_collector_test_reference"
# All 242 regular files from git archive 747d894:src/qtrade_agent.
REFERENCE_HASH = "35e1e9714ad50f902891f96e48f618a302fd276c4e14dc89f9c25ab9296cfa64"


def _source():
    reference = Path(os.environ.get("XUNJIA_COLLECTOR_TEST_SOURCE", "/mnt/c/Users/anlin/Desktop/work/src/qtrade_agent"))
    manifest = json.loads((BUNDLE / "manifest.json").read_bytes())
    checkout = reference.parent.parent
    if "XUNJIA_COLLECTOR_TEST_SOURCE" not in os.environ and (checkout / ".git").exists():
        # Use committed source even while another engineer is editing the Windows checkout.
        temp = TemporaryDirectory(prefix="xunjia-collector-test-")
        atexit.register(temp.cleanup)
        data = subprocess.check_output(["git", "archive", manifest["collector_commit"] + ":src/qtrade_agent"], cwd=checkout)
        with tarfile.open(fileobj=BytesIO(data)) as archive:
            archive.extractall(temp.name, filter="data")
        reference = Path(temp.name)
    rows = {f.relative_to(reference).as_posix(): sha256(f.read_bytes()).hexdigest()
            for f in reference.rglob("*") if f.is_file() and "__pycache__" not in f.parts}
    for item in manifest["files"]:
        prefix = "src/qtrade_agent/"
        if item["target_path"].startswith(prefix):
            name = item["target_path"][len(prefix):]
            if rows.get(name) == item["result_sha256"]:
                rows[name] = item["upstream_sha256"]
    digest = sha256("".join(f"{name} {rows[name]}\n" for name in sorted(rows)).encode()).hexdigest()
    if digest != REFERENCE_HASH:
        raise RuntimeError("Set XUNJIA_COLLECTOR_TEST_SOURCE to the collector src/qtrade_agent at 747d894")
    return reference


def collector_module(name):
    if PACKAGE not in sys.modules:
        package = ModuleType(PACKAGE)
        package.__path__ = [str(_source())]
        sys.modules[PACKAGE] = package
        ossbox = import_module(f"{PACKAGE}.ossbox")
        ossbox.__path__.insert(0, str(BUNDLE / "source/src/qtrade_agent/ossbox"))
    return import_module(f"{PACKAGE}.{name}")
