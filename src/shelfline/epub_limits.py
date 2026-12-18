from __future__ import annotations

from pathlib import Path
from zipfile import ZipFile


MAX_EPUB_ENTRIES = 10_000
MAX_EPUB_ENTRY_BYTES = 128 * 1024 * 1024
MAX_EPUB_TOTAL_BYTES = 512 * 1024 * 1024


def validate_epub_archive(path: Path) -> None:
    with ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_EPUB_ENTRIES:
            raise ValueError("EPUB has too many archive entries")
        total = 0
        for entry in entries:
            if entry.file_size > MAX_EPUB_ENTRY_BYTES:
                raise ValueError("EPUB archive entry exceeds the size limit")
            total += entry.file_size
            if total > MAX_EPUB_TOTAL_BYTES:
                raise ValueError("EPUB archive exceeds the expanded size limit")
