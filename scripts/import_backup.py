#!/usr/bin/env python3
"""Importa um backup do AzuraCast (.zip/.tar.gz) para a versão Python.

Uso:
    python3 scripts/import_backup.py <backup.zip> [nome-curto-da-estacao]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from backup import import_backup  # noqa: E402
from database import init_db  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Uso: python3 scripts/import_backup.py <backup.zip> [nome-curto]")
        sys.exit(1)
    init_db()
    summary = import_backup(
        Path(sys.argv[1]),
        sys.argv[2] if len(sys.argv) > 2 else None,
    )
    print(
        f"Importado: {summary['stations']} estações, "
        f"{summary['playlists']} playlists, {summary['media']} mídias."
    )
