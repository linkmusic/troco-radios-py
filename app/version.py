"""Versão do Troço Rádios.

A versão que identifica o código em execução é o commit do GitHub
(registrado em version.json a cada deploy). O rodapé mostra os dois:
a versão do version.json e o commit curto — ex.: "1.0.0 (be15c15e)".
É o mesmo identificador que a página de Atualizações usa como
installed_commit.
"""
import json
from pathlib import Path


def get_version() -> str:
    """Devolve "versão (commit curto)" do version.json — ex.:
    "1.0.0 (be15c15e)". Se só houver commit, devolve só ele; se só
    houver versão, só ela; se não houver nada, "1.0.0"."""
    try:
        vf = Path(__file__).resolve().parent.parent / "version.json"
        if vf.exists():
            data = json.loads(vf.read_text(encoding="utf-8"))
            commit = (data.get("commit") or "").strip()
            version = (data.get("version") or "").strip()
            if commit and version:
                return f"{version} ({commit[:7]})"
            if commit:
                return commit[:7]
            if version:
                return version
    except Exception:
        pass
    return "1.0.0"
