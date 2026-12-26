import secrets
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.gateway.exports.files import ExportFileError, open_artifact, write_csv


@pytest.mark.security
@pytest.mark.req("15:V-23")
def test_csv_bom_formula_neutralization_and_exact_bound(tmp_path: Path) -> None:
    tenant = uuid4()
    artifact = write_csv(
        tmp_path, tenant, ["=header", "value"], [("=1+1", "+2"), ("-3", "@X"), ("\tX", "\rY")]
    )
    path = tmp_path / artifact.relative
    assert path.stat().st_mode & 0o777 == 0o400
    with open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256) as f:
        data = f.read()
    assert data.startswith(b"\xef\xbb\xbf")
    assert data.decode("utf-8-sig") == "'=header,value\r\n'=1+1,'+2\r\n'-3,'@X\r\n'\tX,\"'\rY\"\r\n"
    assert artifact.rows == 3 and not artifact.truncated
    bounded = write_csv(tmp_path, tenant, ["id"], [(1,), (2,)], max_rows=1)
    assert bounded.rows == 1 and bounded.truncated
    bounded = write_csv(tmp_path, tenant, ["id"], [(1,), (2,)], max_bytes=10)
    assert bounded.rows == 1 and bounded.truncated


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_file_integrity_tenant_and_symlink_guards(tmp_path: Path) -> None:
    tenant = uuid4()
    artifact = write_csv(tmp_path, tenant, ["a"], [("b",)])
    path = tmp_path / artifact.relative
    with pytest.raises(ExportFileError):
        open_artifact(tmp_path, uuid4(), artifact.relative, artifact.bytes, artifact.sha256)
    with pytest.raises(ExportFileError):
        open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, "0" * 64)
    path.chmod(0o600)
    with pytest.raises(ExportFileError):
        open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256)
    path.chmod(0o400)
    other = path.with_name("hardlink.csv")
    other.hardlink_to(path)
    with pytest.raises(ExportFileError):
        open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256)
    other.unlink()
    path.unlink()
    path.symlink_to("/etc/passwd")
    with pytest.raises(ExportFileError):
        open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256)
    assert path.is_symlink()


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_partial_cleanup_and_random_collision_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid4()
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, ["a"], [(1, 2)])
    directory = tmp_path / "incoming" / str(tenant) / "exports"
    assert list(directory.iterdir()) == []
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, ["header"], [(1,)], max_bytes=4)
    assert list(directory.iterdir()) == []
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _: "x" * 32)
    first = write_csv(tmp_path, tenant, ["id"], [(1,)])
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, ["id"], [(2,)])
    with open_artifact(tmp_path, tenant, first.relative, first.bytes, first.sha256) as stream:
        assert b"1" in stream.read()


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_directory_traversal_and_invalid_bounds(tmp_path: Path) -> None:
    tenant = uuid4()
    (tmp_path / "incoming").symlink_to(tmp_path)
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, ["a"], [(1,)])
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, ["a"], [(1,)], max_rows=0)
    with pytest.raises(ExportFileError):
        write_csv(tmp_path, tenant, [], [])
