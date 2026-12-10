import hashlib

import pytest

from growbridge.literature.store import SourceMissing, SourceStore


def test_put_returns_the_sha256_and_get_returns_the_bytes(tmp_path):
    store = SourceStore(tmp_path / "sources")
    sha = store.put(b"abc")
    assert sha == hashlib.sha256(b"abc").hexdigest()
    assert store.get(sha) == b"abc" and store.has(sha)


def test_putting_the_same_bytes_twice_keeps_one_untouched_file(tmp_path):
    store = SourceStore(tmp_path / "sources")
    sha = store.put(b"abc")
    before = store.path(sha).stat().st_mtime_ns
    assert store.put(b"abc") == sha
    assert store.path(sha).stat().st_mtime_ns == before
    assert len(list((tmp_path / "sources").iterdir())) == 1


def test_a_read_only_store_refuses_to_write(tmp_path):
    store = SourceStore(tmp_path / "sources", writable=False)
    with pytest.raises(PermissionError):
        store.put(b"abc")


def test_a_read_only_store_accepts_bytes_it_already_holds(tmp_path):
    SourceStore(tmp_path / "sources").put(b"abc")
    store = SourceStore(tmp_path / "sources", writable=False)
    assert store.put(b"abc") == hashlib.sha256(b"abc").hexdigest()
    with pytest.raises(PermissionError):
        store.put(b"other")


def test_a_missing_source_names_its_sha256(tmp_path):
    store = SourceStore(tmp_path / "sources")
    sha = hashlib.sha256(b"nothing").hexdigest()
    with pytest.raises(SourceMissing, match=sha) as info:
        store.get(sha)
    assert info.value.sha256 == sha


@pytest.mark.parametrize("bad", ["../etc/passwd", "ABC", "a" * 63, "g" * 64])
def test_a_malformed_id_is_refused(tmp_path, bad):
    store = SourceStore(tmp_path / "sources")
    with pytest.raises(ValueError):
        store.get(bad)
    with pytest.raises(ValueError):
        store.has(bad)
    with pytest.raises(ValueError):
        store.path(bad)
