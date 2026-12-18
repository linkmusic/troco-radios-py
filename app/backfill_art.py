"""Backfill da capa embutida nas mídias já upadas (antes do commit 7b555e28,
que passou a extrair a capa na importação). Percorre as mídias da estação
sem art_path, extrai a capa embutida no arquivo (ID3 APIC etc.) e grava
em data/stations/<apelido>/art/<media_id>.jpg, ligando na mídia.

Uso (no servidor, dentro de app/): python3 backfill_art.py [station_id]
Sem argumento, faz todas as estações.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from autodj import extract_cover_art
from database import get_conn

BASE = Path(__file__).resolve().parent.parent


def main():
    station_id = int(sys.argv[1]) if len(sys.argv) > 1 else None
    conn = get_conn()
    sql = ("SELECT m.id, m.path, m.filename, s.short_name FROM media m"
           " JOIN stations s ON s.id = m.station_id"
           " WHERE (m.art_path IS NULL OR m.art_path='')")
    args = []
    if station_id:
        sql += " AND m.station_id=?"
        args.append(station_id)
    rows = conn.execute(sql, args).fetchall()
    done = 0
    sem_capa = 0
    for r in rows:
        p = Path(r["path"]) if r["path"] else None
        if p is None or not p.is_absolute():
            cand = BASE / "data" / "stations" / r["short_name"] / "media" / (r["path"] or "")
            p = cand if cand.exists() else None
        if p is None or not p.exists():
            continue
        art_dir = BASE / "data" / "stations" / r["short_name"] / "art"
        art_dir.mkdir(parents=True, exist_ok=True)
        out = art_dir / f"{r['id']}.jpg"
        if extract_cover_art(p, out):
            conn.execute("UPDATE media SET art_path=? WHERE id=?",
                         (str(out), r["id"]))
            done += 1
        else:
            sem_capa += 1
    conn.commit()
    conn.close()
    print(f"capas extraídas: {done} | sem capa embutida: {sem_capa} | total sem arte: {len(rows)}")


if __name__ == "__main__":
    main()
