"""Checks that a directory has enough free space before writing a file."""

import shutil
from pathlib import Path

from logzero import logger


def require_space_for_file(directory: Path, file: Path) -> None:
    """Raise when ``directory`` has fewer free bytes than the size of ``file``.

    Free space equal to the size of ``file`` is enough.

    Raises
    ------
        RuntimeError: If ``directory`` has fewer free bytes than ``file``.

    """
    required_bytes = file.stat().st_size
    free_bytes = shutil.disk_usage(directory).free
    logger.info(
        f"Free space in {directory}: {free_bytes} bytes, "
        f"{required_bytes} bytes required"
    )

    if free_bytes < required_bytes:
        raise RuntimeError(
            f"Not enough free space in {directory}: "
            f"{free_bytes} bytes free, {required_bytes} bytes required"
        )
