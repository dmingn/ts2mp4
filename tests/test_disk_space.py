"""Tests for the disk space module."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest_mock import MockerFixture

from ts2mp4.disk_space import require_space_for_file


@pytest.mark.unit
@pytest.mark.parametrize(
    "free_bytes",
    [
        pytest.param(100, id="equal"),
        pytest.param(101, id="greater"),
    ],
)
def test_require_space_for_file_returns_when_free_space_covers_file_size(
    mocker: MockerFixture, tmp_path: Path, free_bytes: int
) -> None:
    """Return when the directory has at least as many free bytes as the file."""
    # Arrange
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 100)
    directory = tmp_path / "out"
    directory.mkdir()
    disk_usage = mocker.patch(
        "ts2mp4.disk_space.shutil.disk_usage",
        return_value=SimpleNamespace(free=free_bytes),
    )

    # Act
    require_space_for_file(directory, source)

    # Assert
    disk_usage.assert_called_once_with(directory)


@pytest.mark.unit
def test_require_space_for_file_raises_when_free_space_is_below_file_size(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """Raise RuntimeError naming the directory and the byte counts."""
    # Arrange
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * 100)
    directory = tmp_path / "out"
    directory.mkdir()
    mocker.patch(
        "ts2mp4.disk_space.shutil.disk_usage",
        return_value=SimpleNamespace(free=99),
    )

    # Act & Assert
    with pytest.raises(
        RuntimeError,
        match=(
            f"Not enough free space in {directory}: 99 bytes free, 100 bytes required"
        ),
    ):
        require_space_for_file(directory, source)
