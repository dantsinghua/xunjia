"""Review the release file boundary without creating or signing an upgrade."""
import hashlib

import pytest

from deploy import incremental
from relay import upgrade_package
from scripts.build_verified_update import copy_reference, copy_release_configuration, publish_staged


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_reference_never_copies_mutable_or_mislisted_site_configuration(tmp_path):
    ref = tmp_path / "reference"
    dest = tmp_path / "target"
    (ref / "config").mkdir(parents=True)
    ordinary = ref / "immutable"
    ordinary.write_text("ordinary immutable input")
    artifact_names = ["config/local-note.txt", "config/xunjia.env", "config/xunjia.env.example"]
    for name in artifact_names:
        (ref / name).write_text("synthetic site marker")
    listed = {p: digest(ref / p) for p in ["config/local-note.txt", "config/xunjia.env.example", "immutable"]}
    copy_reference(ref, listed, dest, {})
    assert {p.relative_to(dest).as_posix() for p in dest.rglob("*")} == {"immutable"}
    clean = tmp_path / "xunjia.env.example"
    clean.write_text("XUNJIA_DATABASE_URL=oceanbase://user:REPLACE_DATABASE_PASSWORD@local/xunjia_business\n"
                     "XUNJIA_RUN_BACKGROUND=1\n")
    copy_release_configuration({"config/xunjia.env.example": clean}, dest)
    assert (dest / "config/xunjia.env").read_bytes() == clean.read_bytes()
    assert (dest / "config/xunjia.env").stat().st_mode & 0o777 == 0o600
    assert not (dest / "config/local-note.txt").exists()


def test_standalone_script_and_signature_parser_check_all_file_names():
    assert incremental.RELEASE_CONFIG == upgrade_package._RELEASE_CONFIG
    build_id = "0" * 64
    def source(files, payload):
        meta = {"schema": 1, "build_id": build_id, "baselines": {build_id: build_id}, "files": files}
        return ("CAPSULE = " + repr(meta) + "\nPAYLOAD = " + repr(payload)).encode()
    good = "config/xunjia.env.example"
    local = "config/local-review-note.txt"
    incremental.verify_release_files([good])
    assert upgrade_package.capsule_metadata(source({good: build_id}, {}))["target_build"] == build_id
    with pytest.raises(incremental.IncrementalError, match="SITE_CONFIG_IN_RELEASE"):
        incremental.verify_release_files([local])
    with pytest.raises(upgrade_package.UpgradePackageError, match="UPGRADE_CAPSULE_SITE_CONFIG"):
        upgrade_package.capsule_metadata(source({local: build_id}, {}))
    with pytest.raises(upgrade_package.UpgradePackageError, match="UPGRADE_CAPSULE_INVALID"):
        upgrade_package.capsule_metadata(source({good: build_id}, {local: "ordinary marker"}))


def test_failed_publication_preserves_competing_files(tmp_path):
    stage = tmp_path / "staged"
    stage.mkdir()
    (stage / "proof").write_text("validated")
    private = tmp_path / "private"
    private.mkdir()
    source = private / "upgrade.py"
    source.write_text("# harmless placeholder\n")
    source.with_suffix(".py.sha256").write_text("expected")
    output = tmp_path / "upgrade.py"
    output.write_text("# other process\n")
    target = tmp_path / "target"
    with pytest.raises(FileExistsError):
        publish_staged(stage, source, target, output)
    assert not target.exists() and (stage / "proof").is_file()
    assert output.read_text() == "# other process\n"
    assert not output.with_suffix(".py.sha256").exists()
