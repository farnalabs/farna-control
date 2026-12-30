"""Unit tests for FilesystemConnector."""

import contextlib
from pathlib import Path, PureWindowsPath

import pytest

from farna.connectors.base import ConnectorPayload, ConnectorQuery
from farna.connectors.filesystem import FilesystemConnector, PathTraversalError


@pytest.fixture
def connector(tmp_path):
    return FilesystemConnector(base_path=str(tmp_path))


async def test_health_check_ok(connector):
    result = await connector.health_check()
    assert result.ok is True


async def test_health_check_fail(tmp_path):
    missing = tmp_path / "nonexistent"
    c = FilesystemConnector(base_path=str(missing))
    result = await c.health_check()
    assert result.ok is False
    assert "nonexistent" in result.detail


async def test_read_file(connector, tmp_path):
    (tmp_path / "hello.txt").write_text("world", encoding="utf-8")
    result = await connector.query(ConnectorQuery(resource="file", filters={"path": "hello.txt"}))
    assert len(result.records) == 1
    assert result.records[0]["content"] == "world"


async def test_list_directory(connector, tmp_path):
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    result = await connector.query(ConnectorQuery(resource="directory", filters={"path": "."}))
    names = [r["name"] for r in result.records]
    assert "a.txt" in names
    assert "b.txt" in names
    assert result.total == 2


async def test_write_file(connector, tmp_path):
    await connector.write(ConnectorPayload(resource="file", data={"path": "out.txt", "content": "hello"}))
    assert (tmp_path / "out.txt").read_text() == "hello"


async def test_write_creates_parent_dirs(connector, tmp_path):
    await connector.write(
        ConnectorPayload(
            resource="file",
            data={"path": "sub/dir/file.txt", "content": "nested"},
        )
    )
    assert (tmp_path / "sub" / "dir" / "file.txt").read_text() == "nested"


async def test_path_traversal_blocked(connector):
    with pytest.raises(PathTraversalError):
        await connector.query(ConnectorQuery(resource="file", filters={"path": "../../../etc/passwd"}))


async def test_path_traversal_in_write_blocked(connector):
    with pytest.raises(PathTraversalError):
        await connector.write(
            ConnectorPayload(
                resource="file",
                data={"path": "../../escape.txt", "content": "bad"},
            )
        )


_NETWORK_PATHS = [
    "//",
    r"\\",
    "//server/share/file.txt",
    r"\\server\share\file.txt",
    "//?/UNC/server/share/file.txt",
    r"\\?\UNC\server\share\file.txt",
    r"\\.\pipe\device",
    r"/\server/share/file.txt",
    r"\/server/share/file.txt",
]


def _trap_resolve(monkeypatch):
    def _fail_resolve(self):
        raise AssertionError("Path.resolve must not be called for a network path")

    monkeypatch.setattr(Path, "resolve", _fail_resolve)


def _record_resolve_calls(monkeypatch):
    resolved: list[Path] = []
    real_resolve = Path.resolve

    def _recording_resolve(self):
        resolved.append(self)
        return real_resolve(self)

    monkeypatch.setattr(Path, "resolve", _recording_resolve)
    return resolved


@pytest.mark.parametrize("network_path", _NETWORK_PATHS)
async def test_network_path_refused_before_resolve_in_file_query(connector, network_path, monkeypatch):
    _trap_resolve(monkeypatch)
    with pytest.raises(PathTraversalError):
        await connector.query(ConnectorQuery(resource="file", filters={"path": network_path}))


@pytest.mark.parametrize("network_path", _NETWORK_PATHS)
async def test_network_path_refused_before_resolve_in_directory_query(connector, network_path, monkeypatch):
    _trap_resolve(monkeypatch)
    with pytest.raises(PathTraversalError):
        await connector.query(ConnectorQuery(resource="directory", filters={"path": network_path}))


@pytest.mark.parametrize("network_path", _NETWORK_PATHS)
async def test_network_path_refused_before_resolve_in_write(connector, network_path, monkeypatch):
    _trap_resolve(monkeypatch)
    with pytest.raises(PathTraversalError):
        await connector.write(ConnectorPayload(resource="file", data={"path": network_path, "content": "blocked"}))


async def test_relative_path_with_embedded_double_separator_is_accepted(connector, tmp_path):
    written = await connector.write(ConnectorPayload(resource="file", data={"path": "sub//nested.txt", "content": "ok"}))
    assert (tmp_path / "sub" / "nested.txt").read_text(encoding="utf-8") == "ok"
    assert written["path"].endswith("/sub/nested.txt")
    read = await connector.query(ConnectorQuery(resource="file", filters={"path": "sub//nested.txt"}))
    assert read.records[0]["content"] == "ok"


@pytest.mark.parametrize("single_separator_path", ["/x", "\\x"])
def test_single_leading_separator_is_not_refused_before_resolve(connector, single_separator_path, monkeypatch):
    resolved = _record_resolve_calls(monkeypatch)
    with contextlib.suppress(PathTraversalError):
        connector._safe_path(single_separator_path)
    assert len(resolved) == 1


def test_single_separator_root_path_is_not_refused_before_resolve(connector, monkeypatch):
    resolved = _record_resolve_calls(monkeypatch)
    with pytest.raises(PathTraversalError):
        connector._safe_path("/")
    assert len(resolved) == 1


@pytest.mark.parametrize("drive_path", ["C:/data/file.txt", "C:\\data\\file.txt"])
def test_drive_letter_path_is_not_refused_before_resolve(connector, drive_path, monkeypatch):
    resolved = _record_resolve_calls(monkeypatch)
    with contextlib.suppress(PathTraversalError):
        connector._safe_path(drive_path)
    assert len(resolved) == 1


async def test_unsupported_query_resource(connector):
    with pytest.raises(ValueError, match="Unsupported filesystem resource"):
        await connector.query(ConnectorQuery(resource="unknown"))


async def test_unsupported_write_resource(connector):
    with pytest.raises(ValueError, match="Unsupported filesystem write resource"):
        await connector.write(ConnectorPayload(resource="blob", data={}))


def test_connector_type(connector):
    from farna.connectors.base import ConnectorType

    assert connector.connector_type == ConnectorType.FILESYSTEM


def test_init_rejects_empty_base_path():
    with pytest.raises(ValueError, match="base_path must be a non-empty directory path"):
        FilesystemConnector(base_path="")


async def test_query_file_requires_path_filter(connector):
    with pytest.raises(ValueError, match="requires 'path' filter"):
        await connector.query(ConnectorQuery(resource="file"))


async def test_write_requires_path_key(connector):
    with pytest.raises(ValueError, match="requires 'path' in data"):
        await connector.write(ConnectorPayload(resource="file", data={"content": "x"}))


async def test_write_requires_content(connector):
    with pytest.raises(ValueError, match="requires 'content' in data"):
        await connector.write(ConnectorPayload(resource="file", data={"path": "out.txt"}))


async def test_query_directory_respects_limit(connector, tmp_path):
    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text(str(i), encoding="utf-8")
    result = await connector.query(ConnectorQuery(resource="directory", limit=2))
    assert len(result.records) == 2
    assert result.total == 2


async def test_list_missing_directory_raises(connector):
    with pytest.raises(FileNotFoundError):
        await connector.query(ConnectorQuery(resource="directory", filters={"path": "missing_dir"}))


async def test_read_directory_as_file_raises(connector, tmp_path):
    (tmp_path / "sub").mkdir()
    with pytest.raises(IsADirectoryError, match="Cannot read directory as file"):
        await connector.query(ConnectorQuery(resource="file", filters={"path": "sub"}))


class _WindowsStylePath:
    def __init__(self, real):
        self._real = real

    def __str__(self):
        return str(PureWindowsPath(self._real))

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __lt__(self, other):
        return self._real < other._real

    def as_posix(self):
        return PureWindowsPath(self._real).as_posix()

    @property
    def parent(self):
        return self._real.parent

    def iterdir(self):
        return (_WindowsStylePath(child) for child in self._real.iterdir())


async def test_returned_paths_use_forward_slashes_and_round_trip(connector, tmp_path, monkeypatch):
    safe_path = connector._safe_path
    monkeypatch.setattr(connector, "_safe_path", lambda relative: _WindowsStylePath(safe_path(relative)))
    expected = (tmp_path.resolve() / "sub" / "a.txt").as_posix()

    written = await connector.write(ConnectorPayload(resource="file", data={"path": "sub/a.txt", "content": "x"}))
    listed = await connector.query(ConnectorQuery(resource="directory", filters={"path": "sub"}))
    read = await connector.query(ConnectorQuery(resource="file", filters={"path": written["path"]}))

    assert written["path"] == expected
    assert [record["path"] for record in listed.records] == [expected]
    assert [record["path"] for record in read.records] == [expected]
