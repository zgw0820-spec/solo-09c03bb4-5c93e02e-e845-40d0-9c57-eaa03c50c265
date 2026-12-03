from __future__ import annotations

import hashlib
import io
import os
import re
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import PackageStore

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples" / "dist"
V1 = SAMPLE_DIR / "demo_pkg-1.0.0-py3-none-any.whl"
V2 = SAMPLE_DIR / "demo_pkg-2.0.0-py3-none-any.whl"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload(
    client: TestClient,
    path: Path,
    *,
    project: str = "demo-pkg",
    version: str | None = None,
    declared: str | None = None,
    filename: str | None = None,
):
    data = path.read_bytes()
    if version is None:
        version = re.search(r"-(\d+\.\d+\.\d+)-py3", path.name).group(1)
    return client.post(
        "/api/upload",
        data={
            "project": project,
            "version": version,
            "sha256": declared or sha256(data),
        },
        files={"file": (filename or path.name, data, "application/octet-stream")},
    )


def anchors(html: str) -> list[tuple[str, str | None]]:
    return re.findall(
        r'<a href="([^"]+)"(?: data-yanked="([^"]*)")?>([^<]+)</a>', html
    )


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(data_dir=tmp_path, token=None))


@pytest.fixture()
def v1_bytes() -> bytes:
    return V1.read_bytes()


def test_simple_index_links_carry_sha256(client, v1_bytes):
    res = upload(client, V1)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["sha256"] == sha256(v1_bytes)

    html = client.get("/simple/demo-pkg/").text
    hrefs = re.findall(r'<a href="([^"]+)"', html)
    assert len(hrefs) == 1
    assert f"#sha256={sha256(v1_bytes)}" in hrefs[0]

    json_body = client.get(
        "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()
    assert json_body["files"][0]["hashes"]["sha256"] == sha256(v1_bytes)


def test_checksum_mismatch_is_not_indexed(client, v1_bytes):
    res = upload(client, V1, declared="0" * 64)
    assert res.status_code == 400
    assert "sha256 mismatch" in res.text
    assert client.get("/simple/demo-pkg/").status_code == 404
    # No blob leaked into the published tree.
    assert not list((client.app.state.store.blobs_dir).rglob("*.whl"))


def test_wheel_identity_must_match_form(client):
    res = upload(client, V1, project="other-pkg")
    assert res.status_code == 400
    assert client.get("/simple/other-pkg/").status_code == 404

    res = upload(client, V1, version="9.9.9")
    assert res.status_code == 400


def test_reupload_same_content_is_idempotent_different_content_conflicts(client, v1_bytes):
    assert upload(client, V1).status_code == 201
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["created"] is False

    # Same filename, different bytes (re-zipped): must be rejected.
    buf = io.BytesIO()
    with zipfile.ZipFile(V1) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
            dst.writestr(info, src.read(name))
    altered = buf.getvalue()
    assert sha256(altered) != sha256(v1_bytes)
    res = upload(client, V1, declared=sha256(altered))
    # Payload still contains the original wheel bytes; simulate by raw call.
    res = client.post(
        "/api/upload",
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(altered)},
        files={"file": (V1.name, altered, "application/octet-stream")},
    )
    assert res.status_code == 409


def test_yank_hides_from_selection_but_exact_pin_works(client):
    assert upload(client, V1).status_code == 201
    assert upload(client, V2).status_code == 201

    yank = client.post("/api/projects/demo-pkg/2.0.0/yank", json={"reason": "bad build"})
    assert yank.status_code == 200
    assert yank.json()["yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    lines = anchors(html)
    assert len(lines) == 2
    yanked = [x for x in lines if x[1]]
    assert len(yanked) == 1
    assert yanked[0][1] == "bad build"
    assert "demo_pkg-2.0.0-py3-none-any.whl" in yanked[0][2]

    # The file itself is still downloadable, with the same checksum.
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())


def test_yank_during_upload_marks_late_arrival(client, monkeypatch, v1_bytes):
    """Simulate a yank that lands while the upload body is still streaming."""
    store = client.app.state.store
    real_commit = store.commit_upload
    seen = {}

    def commit_after_yank(**kwargs):
        # Yank happens "mid-flight", before the upload is published.
        store.yank(
            normalized="demo-pkg",
            display_name="demo-pkg",
            version="1.0.0",
            reason="upload interrupted the release",
        )
        result = real_commit(**kwargs)
        seen.update(result.__dict__)
        return result

    monkeypatch.setattr(store, "commit_upload", commit_after_yank)
    res = upload(client, V1)
    assert res.status_code == 201
    assert res.json()["version_yanked"] is True
    assert seen["version_yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="upload interrupted the release"' in html
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html

    monkeypatch.setattr(store, "commit_upload", real_commit)
    # A re-upload of the same file after the fact reports the yanked state too.
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["version_yanked"] is True


def test_yank_before_any_upload_tombstones_future_version(client):
    res = client.post("/api/projects/demo-pkg/1.0.0/yank", json={"reason": "do not ship"})
    assert res.status_code == 200
    assert res.json()["files"] == []
    assert res.json()["yanked"] is True
    # Empty tombstone is invisible in the public index.
    assert client.get("/simple/demo-pkg/").status_code == 404
    assert client.get("/simple/").text.count("<a href=") == 0

    late = upload(client, V1)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is True
    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="do not ship"' in html


def test_restart_preserves_yank_and_old_links(tmp_path):
    first = TestClient(create_app(data_dir=tmp_path))
    assert upload(first, V1).status_code == 201
    assert upload(first, V2).status_code == 201
    assert first.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200

    second = TestClient(create_app(data_dir=tmp_path))
    html = second.get("/simple/demo-pkg/").text
    assert 'data-yanked' in html
    res = second.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())

    # Same-content re-upload after restart is still idempotent.
    again = upload(second, V2)
    assert again.status_code == 200
    assert again.json()["created"] is False


def test_token_protects_writes(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path, token="s3cret"))
    res = upload(client, V1)
    assert res.status_code == 403
    res = client.post(
        "/api/upload",
        headers={"X-API-Token": "s3cret"},
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(V1.read_bytes())},
        files={"file": (V1.name, V1.read_bytes(), "application/octet-stream")},
    )
    assert res.status_code == 201
    # Reads stay open.
    assert client.get("/simple/demo-pkg/").status_code == 200


def test_rejected_upload_leaves_no_staging_files(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path))
    upload(client, V1, declared="0" * 64)
    store = client.app.state.store
    assert list(store.tmp_dir.iterdir()) == []
    assert list(store.blobs_dir.rglob("*")) == []


def test_missing_project_is_404_and_index_is_well_formed(client):
    assert client.get("/simple/nope/").status_code == 404
    index = client.get("/simple/").text
    assert 'meta name="pypi:repository-version"' in index


def test_download_after_yank_still_served(client):
    assert upload(client, V2).status_code == 201
    assert client.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["etag"] == f'"sha256={sha256(V2.read_bytes())}"'


# ---------------------------------------------------------------------------
# Failed state-file replacement must not leak the yank into memory or later
# uploads / restarts.
# ---------------------------------------------------------------------------


def _fail_replace(monkeypatch, store: PackageStore):
    """Make the atomic state.json replacement fail, like ENOSPC/EIO would."""
    real_replace = os.replace

    def broken_replace(src, dst, *args, **kwargs):
        if Path(dst) == store.state_path:
            raise OSError(28, "No space left on device", str(dst))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", broken_replace)


def _fail_fsync(monkeypatch, store: PackageStore):
    """Fail while flushing the temp state file, before the replacement.

    This is the narrower variant of the bug: the write into state.<tmp> fails
    and os.replace is never reached.
    """
    real_fsync = os.fsync
    armed = {"on": True}

    def broken_fsync(fd):
        if armed["on"]:
            armed["on"] = False
            raise OSError(28, "No space left on device")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", broken_fsync)


@pytest.mark.parametrize("fail_with", [_fail_replace, _fail_fsync])
def test_yank_write_failure_does_not_mark_version(client, monkeypatch, v1_bytes, fail_with):
    assert upload(client, V1).status_code == 201
    store = client.app.state.store
    fail_with(monkeypatch, store)

    res = client.post("/api/projects/demo-pkg/1.0.0/yank", json={"reason": "should fail"})
    assert res.status_code >= 500

    # No temp state file is left behind, and state.json is still the old one.
    assert len(list(store.root.glob("state.*.tmp"))) == 0

    # HTML and JSON indexes keep the pre-yank markup.
    html = client.get("/simple/demo-pkg/").text
    assert "data-yanked" not in html
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html
    body = client.get(
        "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()
    assert "yanked" not in body["files"][0]

    snapshot = client.get("/api/projects/demo-pkg").json()
    assert snapshot["versions"][0]["yanked"] is False

    # A later upload succeeds (disk is healthy again) and must not persist the
    # phantom yank, neither in the response nor in state.json.
    monkeypatch.undo()
    late = upload(client, V2)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is False

    stored = store.state_path.read_text()
    assert '"yanked": false' in stored
    assert '"yanked": true' not in stored

    # Restart after the successful upload still shows no yank.
    restarted = TestClient(create_app(data_dir=store.root))
    assert "data-yanked" not in restarted.get("/simple/demo-pkg/").text
    resp = restarted.get("/simple/demo-pkg/")
    assert resp.status_code == 200


def test_failed_yank_does_not_create_project(client, monkeypatch, v1_bytes):
    assert upload(client, V1).status_code == 201
    store = client.app.state.store
    _fail_replace(monkeypatch, store)

    res = client.post("/api/projects/other-pkg/1.0.0/yank", json={})
    assert res.status_code >= 500
    assert client.get("/api/projects/other-pkg").status_code == 404
    assert "other-pkg" not in client.get("/simple/").text
    assert not list(store.tmp_dir.iterdir())


def test_failed_tombstone_does_not_mark_later_upload(client, monkeypatch):
    store = client.app.state.store
    _fail_replace(monkeypatch, store)
    res = client.post("/api/projects/demo-pkg/1.0.0/yank", json={"reason": "ghost"})
    assert res.status_code >= 500

    monkeypatch.undo()
    late = upload(client, V1)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is False
    assert "data-yanked" not in client.get("/simple/demo-pkg/").text

    restarted = TestClient(create_app(data_dir=store.root))
    assert "data-yanked" not in restarted.get("/simple/demo-pkg/").text


def test_upload_write_failure_rolls_back_metadata_and_blob(client, monkeypatch):
    store = client.app.state.store
    _fail_replace(monkeypatch, store)
    res = upload(client, V1)
    assert res.status_code >= 500
    assert client.get("/simple/demo-pkg/").status_code == 404
    # The blob was moved into place before the save; it must be rolled back.
    assert not list(store.blobs_dir.rglob("*.whl"))
    assert not store.state_path.exists()

    monkeypatch.undo()
    ok = upload(client, V1)
    assert ok.status_code == 201
    assert ok.json()["created"] is True


def test_yank_success_still_marks_later_same_version_upload(tmp_path):
    """The all-or-nothing path must not weaken the successful-yank guarantee."""
    first = TestClient(create_app(data_dir=tmp_path))
    assert first.post(
        "/api/projects/demo-pkg/2.0.0/yank", json={"reason": "hold"}
    ).status_code == 200
    late = upload(first, V2)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is True

    second = TestClient(create_app(data_dir=tmp_path))
    html = second.get("/simple/demo-pkg/").text
    assert 'data-yanked="hold"' in html


# ---------------------------------------------------------------------------
# A yank blocked on disk I/O must not stall downloads of already-published
# wheels or change their bytes / checksum.
# ---------------------------------------------------------------------------


def test_downloads_while_yank_is_fsyncing(client, monkeypatch):
    assert upload(client, V1).status_code == 201
    assert upload(client, V2).status_code == 201
    store = client.app.state.store
    original = V2.read_bytes()

    fsync_entered = threading.Event()
    release_fsync = threading.Event()
    gate_fsync = threading.Event()
    real_fsync = os.fsync
    gated_once = []

    def slow_fsync(fd):
        # Sync routes run in a threadpool, so gate by a flag rather than by
        # thread name; only the yank's own fsync is held.
        if gate_fsync.is_set() and not gated_once:
            gated_once.append(True)
            fsync_entered.set()
            assert release_fsync.wait(timeout=10)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    yank_result: dict[str, object] = {}

    def do_yank():
        gate_fsync.set()
        yank_result["response"] = client.post(
            "/api/projects/demo-pkg/2.0.0/yank", json={"reason": "slow disk"}
        )

    writer = threading.Thread(target=do_yank, name="yank-writer")
    writer.start()
    try:
        assert fsync_entered.wait(timeout=10), "yank never reached fsync"

        # While state.json is still being fsynced the old index and the old
        # wheel must be served without waiting for the writer.
        started = time.monotonic()
        html = client.get("/simple/demo-pkg/").text
        downloaded = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
        json_index = client.get(
            "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
        )
        elapsed = time.monotonic() - started
        assert elapsed < 5, f"reads blocked behind the yank for {elapsed:.1f}s"

        assert "data-yanked" not in html
        assert downloaded.status_code == 200
        assert downloaded.content == original
        assert downloaded.headers["x-checksum-sha256"] == sha256(original)
        assert downloaded.headers["etag"] == f'"sha256={sha256(original)}"'
        assert all("yanked" not in f for f in json_index.json()["files"])
    finally:
        release_fsync.set()
        writer.join(timeout=10)
    assert not writer.is_alive()
    monkeypatch.undo()

    assert yank_result["response"].status_code == 200
    after = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="slow disk"' in after
    again = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert again.content == original
    assert again.headers["x-checksum-sha256"] == sha256(original)


def test_failed_reyank_keeps_previous_marker_and_late_upload_stays_yanked(
    client, monkeypatch
):
    """A failed yank of an already-yanked version must preserve the old marker."""
    assert upload(client, V1).status_code == 201
    assert client.post(
        "/api/projects/demo-pkg/1.0.0/yank", json={"reason": "original reason"}
    ).status_code == 200
    store = client.app.state.store

    _fail_replace(monkeypatch, store)
    res = client.post(
        "/api/projects/demo-pkg/1.0.0/yank", json={"reason": "new reason"}
    )
    assert res.status_code >= 500

    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="original reason"' in html
    assert "new reason" not in html
    files = client.get(
        "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()["files"]
    assert files[0]["yanked"] == "original reason"

    monkeypatch.undo()
    late = upload(client, V1)
    assert late.status_code == 200
    assert late.json()["version_yanked"] is True

    restarted = TestClient(create_app(data_dir=store.root))
    html = restarted.get("/simple/demo-pkg/").text
    assert 'data-yanked="original reason"' in html
    assert "new reason" not in html
