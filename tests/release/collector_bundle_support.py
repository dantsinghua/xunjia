"""Build an offline wheel fixture whose declared protocol files match its source tree."""
import hashlib
import json
import zipfile

from scripts.build_collector_runtime import FILES, VERSION


def collector_fixture(root, dist):
    dist.mkdir(parents=True, exist_ok=True)
    members = {}
    for name in FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text("# Fixture protocol module\n", encoding="utf8")
        members[name] = path.read_bytes()
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in members.items()}
    members["server/_collector_build.py"] = f"VERSION = {VERSION!r}\nSOURCE_HASHES = {hashes!r}\n".encode()
    metadata = f"xunjia_collector_runtime-{VERSION}.dist-info/METADATA"
    members[metadata] = f"Metadata-Version: 2.1\nName: xunjia-collector-runtime\nVersion: {VERSION}\n".encode()
    wheel = dist / f"xunjia_collector_runtime-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in sorted(members.items()):
            archive.writestr(zipfile.ZipInfo(name), data)
    evidence = {"wheel": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "source_hashes": hashes}
    (dist / "collector-runtime-manifest.json").write_text(json.dumps(evidence, sort_keys=True), encoding="utf8")
    return wheel


def stage_collector_patch(root):
    """The distributable patch is accompanied by its baseline declaration and two handoff documents."""
    directory = root / "deploy/collector-qtrade-v22"
    directory.mkdir(parents=True, exist_ok=True)
    patch = directory / "collector-current.patch"
    patch.write_bytes(b"fixture patch payload\n")
    for name in ("README.md", "ORGANIZATION-INTEGRATION.md"):
        (directory / name).write_text("Offline merge instructions", encoding="utf8")
    evidence = {"format_version": 3, "delivery_kind": "upstream_git_patch",
                "patch": {"path": patch.name, "sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}}
    (directory / "manifest.json").write_text(json.dumps(evidence, sort_keys=True), encoding="utf8")
