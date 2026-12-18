import os as _os
os = _os
from pathlib import Path as _Path
ROOT = _Path(__file__).resolve().parent.parent
"""Teste: campos do formulário de edição da estação preenchidos.

Verifica (contra o servidor local na porta 8000):
1. GET /api/station/1/profile/edit devolve radio_base_dir e os três
   locais de armazenamento com valores (não "").
2. GET /api/admin/stations/storage-locations devolve as opções
   agrupadas por tipo no formato {value, text}.
3. PUT no profile/edit salva os locais (ida e volta).
4. Criar estação nova já nasce com os campos preenchidos.
"""
import sys

import requests

BASE = "http://127.0.0.1:8000"
s = requests.Session()
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))
    if not cond:
        fails.append(name)


r = s.post(BASE + "/login", data={
    "username": "admin@localhost", "password": os.environ.get("TROCO_TEST_ADMIN_PASSWORD", "")},
    allow_redirects=False)
check("login", r.status_code in (200, 302, 303), f"status={r.status_code}")

p = s.get(BASE + "/api/station/1/profile/edit").json()
check("radio_base_dir preenchido",
      bool(p.get("radio_base_dir")) and "teste" in p["radio_base_dir"],
      str(p.get("radio_base_dir")))
check("media_storage_location preenchido",
      p.get("media_storage_location") not in ("", None),
      str(p.get("media_storage_location")))
check("recordings_storage_location preenchido",
      p.get("recordings_storage_location") not in ("", None),
      str(p.get("recordings_storage_location")))
check("podcasts_storage_location preenchido",
      p.get("podcasts_storage_location") not in ("", None),
      str(p.get("podcasts_storage_location")))
check("max_bitrate 0 = ilimitado (padrão oficial)",
      p.get("max_bitrate") == 0, str(p.get("max_bitrate")))
check("max_mounts 0 = ilimitado", p.get("max_mounts") == 0)
check("max_hls_streams 0 = ilimitado", p.get("max_hls_streams") == 0)

opts = s.get(BASE + "/api/admin/stations/storage-locations").json()
check("opções têm as 3 chaves",
      set(opts) == {"media_storage_location", "recordings_storage_location",
                    "podcasts_storage_location"}, str(opts.keys()))
for key in ("media_storage_location", "recordings_storage_location",
            "podcasts_storage_location"):
    check(f"opções {key} não vazias",
          len(opts.get(key, [])) >= 1, str(opts.get(key)))
    check(f"opções {key} no formato value/text",
          all("value" in o and "text" in o for o in opts.get(key, [])))

# PUT ida e volta: troca o local de mídia para outro id válido e volta.
orig = p["media_storage_location"]
other = next((o["value"] for o in opts["media_storage_location"]
              if o["value"] != orig), None)
if other is not None:
    r = s.put(BASE + "/api/station/1/profile/edit",
              json={"media_storage_location": other})
    check("PUT troca local de mídia", r.status_code == 200,
          f"status={r.status_code}")
    p2 = s.get(BASE + "/api/station/1/profile/edit").json()
    check("GET após PUT mostra o novo local",
          p2.get("media_storage_location") == other,
          str(p2.get("media_storage_location")))
    s.put(BASE + "/api/station/1/profile/edit",
          json={"media_storage_location": orig})
    p3 = s.get(BASE + "/api/station/1/profile/edit").json()
    check("PUT volta o local original",
          p3.get("media_storage_location") == orig)
else:
    check("há outro local de mídia para testar o PUT", False)

# Estação nova já nasce preenchida.
r = s.post(BASE + "/api/stations", json={
    "name": "Teste Campos", "short_name": "testecampos",
    "timezone": "America/Sao_Paulo"})
check("criar estação de teste", r.status_code in (200, 201),
      f"status={r.status_code} {r.text[:120]}")
if r.status_code in (200, 201):
    sid = r.json().get("id")
    p4 = s.get(BASE + f"/api/station/{sid}/profile/edit").json()
    check("estação nova: radio_base_dir preenchido",
          bool(p4.get("radio_base_dir")) and "testecampos" in p4["radio_base_dir"],
          str(p4.get("radio_base_dir")))
    check("estação nova: locais preenchidos",
          all(p4.get(k) not in ("", None) for k in (
              "media_storage_location", "recordings_storage_location",
              "podcasts_storage_location")),
          str({k: p4.get(k) for k in ("media_storage_location",
                                      "recordings_storage_location",
                                      "podcasts_storage_location")}))
    r = s.delete(BASE + f"/api/stations/{sid}")
    check("apagar estação de teste", r.status_code in (200, 204),
          f"status={r.status_code}")

print(f"\n{len(fails)} falha(s)" if fails else "\nTUDO PASSOU")
sys.exit(1 if fails else 0)
