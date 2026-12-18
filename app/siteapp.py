"""Site e App publicáveis por estação (Troço Rádios).

O painel guarda os modelos em `templates/` (modelos locais em templates/). Por estação e por tipo (site/app):

- cópia de trabalho editável:  `data/sites/<apelido>/<tipo>/`
  (o usuário edita os arquivos do modelo no painel, com prévia);
- renderização:               `data/sites/<apelido>/<tipo>-render/`
  (cópia da cópia de trabalho + adaptador VPS + config da estação);
- prévia (build Vite):        `data/sites/<apelido>/<tipo>-preview/`
- repo git da publicação:     `data/sites/<apelido>/<tipo>-repo/`

Backend é só a VPS (decisão do projeto): os modelos usavam Firebase /
Supabase; na renderização o painel gera `src/vps-api.ts` com as MESMAS
funções que o `App.tsx` usa e reescreve os imports. Os dados ao vivo
(tocando agora, ouvintes, pedidos, visitas, presença) vêm da API pública
da VPS (`/api/public/<apelido>/...`); os dados fixos (nome, cores, logo,
agenda) vão assados nos arquivos na publicação e servem de fallback se
a VPS estiver fora. Áudio sempre da VPS (`/listen/<apelido>/<mount>`).

Publicar = empurrar os arquivos renderizados para o repositório GitHub
da estação (link editado no painel, por estação) usando o git da própria
VPS — nenhum token guardado no banco. O Vercel faz o deploy sozinho e o
APK é montado pelo GitHub Actions (Release no repo).
"""
import hashlib
import html as _html
import io
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from database import get_conn

BASE = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE / "templates"
SITES_DIR = BASE / "data" / "sites"

TEXT_EXTS = {".ts", ".tsx", ".js", ".jsx", ".json", ".css", ".html",
            ".md", ".txt", ".xml", ".svg", ".yml", ".yaml", ".toml"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".mp3",
               ".mp4", ".woff", ".woff2", ".ttf", ".apk", ".jar", ".zip"}
SKIP_DIRS = {"node_modules", "dist", "build", ".git", ".gradle", "__pycache__"}
MAX_EDIT_BYTES = 1_000_000


def _safe_short(short: str) -> str:
    short = (short or "").strip().lower()
    short = re.sub(r"[^a-z0-9_\-]+", "-", short).strip("-")
    if not short:
        raise ValueError("apelido inválido")
    return short


def listen_url(station: dict, api_base_url: str = "") -> str:
    """URL de escuta no formato oficial /listen/<apelido>/<mount>
    (mount padrão habilitado da estação; sem mount, /radio.aac, a
    mesma reserva do nowplaying). Antes o site/app publicado tocava
    /stream/<apelido>."""
    short = _safe_short(station["short_name"])
    mount = "/radio.aac"
    try:
        conn = get_conn()
        row = conn.execute(
            "SELECT name FROM mount_points WHERE station_id=?"
            " AND is_enabled=1 ORDER BY is_default DESC, id ASC"
            " LIMIT 1", (station["id"],)).fetchone()
        conn.close()
        if row and row["name"]:
            mount = row["name"]
            if not mount.startswith("/"):
                mount = "/" + mount
    except Exception:
        pass
    mount = urllib.parse.quote(mount, safe="/._-")
    return (f"{(api_base_url or '').rstrip('/')}"
            f"/listen/{urllib.parse.quote(short)}{mount}")


_SECRET_KEY_RE = re.compile(
    r"(password|passwd|secret|token|api[_-]?key|credential|private)",
    re.IGNORECASE)


def _strip_secrets(value):
    """Remove chaves com cara de segredo, recursivamente: a config do
    site vai assada no vps-config.json publicado no GitHub (público)
    e servida na API pública — senha/token que caia nela vazava."""
    if isinstance(value, dict):
        return {k: _strip_secrets(v) for k, v in value.items()
                if not _SECRET_KEY_RE.search(str(k))}
    if isinstance(value, list):
        return [_strip_secrets(v) for v in value]
    return value


def _redact(text) -> str:
    """Tira credencial embutida em URL (https://token@github.com/...)
    e caminhos absolutos do servidor de mensagens devolvidas ao painel
    e gravadas em last_publish_message."""
    text = str(text or "")
    text = re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)
    text = re.sub(r"gh[pousr]_[A-Za-z0-9_]{20,}", "***", text)
    text = text.replace(str(BASE), ".").replace(str(Path.home()), "~")
    return text


_REPO_URL_RE = re.compile(
    r"^(https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(\.git)?"
    r"|git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(\.git)?"
    r"|ssh://git@github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(\.git)?)$")


def _valid_repo_url(repo_url: str) -> bool:
    """Só repositório do GitHub, sem credencial na URL. Antes qualquer
    string ia para o git: "ext::sh -c ..." executa comando no servidor
    e file:///caminho escreve num repo local qualquer."""
    repo_url = (repo_url or "").strip()
    if repo_url.startswith("file://"):
        return os.environ.get("TROCO_ALLOW_FILE_REPO") == "1"
    return bool(_REPO_URL_RE.match(repo_url))


def _check_kind(kind: str) -> str:
    if kind not in ("site", "app"):
        raise ValueError("kind deve ser 'site' ou 'app'")
    return kind


# ------------------------- modelos -------------------------

def list_templates():
    """Modelos disponíveis (lê os template.json)."""
    out = []
    if not TEMPLATES_DIR.exists():
        return out
    for d in sorted(TEMPLATES_DIR.iterdir()):
        manifest = d / "template.json"
        if d.is_dir() and manifest.exists():
            try:
                out.append(json.loads(manifest.read_text(encoding="utf-8")))
            except Exception:
                continue
    return out


def get_template(model_id: str):
    for t in list_templates():
        if t.get("id") == model_id:
            return t
    return None


def template_dir(model_id: str) -> Path:
    # model_id vem do banco (editável no painel): sem validar, um
    # "../../app" fazia revert/render lerem arquivos fora dos modelos
    # (e a cópia de trabalho expunha o conteúdo ao editor da estação).
    if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]*", model_id or ""):
        raise ValueError(f"modelo inválido: {model_id!r}")
    target = (TEMPLATES_DIR / model_id).resolve()
    if TEMPLATES_DIR.resolve() not in target.parents:
        raise ValueError(f"modelo inválido: {model_id!r}")
    return target


# ------------------------- station_site (banco) -------------------------

def get_station_site(station_id: int) -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM station_site WHERE station_id=?", (station_id,)
    ).fetchone()
    conn.close()
    if not row:
        return {"station_id": station_id, "site_model": "site-b",
                "app_model": "app", "site_config": {}}
    out = dict(row)
    try:
        out["site_config"] = json.loads(out.get("site_config") or "{}")
    except Exception:
        out["site_config"] = {}
    return out


def upsert_station_site(station_id: int, fields: dict) -> dict:
    allowed = ("site_model", "app_model", "repo_url_site", "repo_url_app",
               "site_url", "app_url", "apk_url", "apk_filename",
               "apk_uploaded_at", "apk_size", "site_config",
               "custom_head", "custom_css", "custom_js",
               "last_publish_at", "last_publish_status", "last_publish_message")
    data = {k: v for k, v in fields.items() if k in allowed}
    if "site_config" in data and isinstance(data["site_config"], dict):
        data["site_config"] = json.dumps(data["site_config"], ensure_ascii=False)
    conn = get_conn()
    row = conn.execute(
        "SELECT station_id FROM station_site WHERE station_id=?",
        (station_id,)).fetchone()
    if row:
        if data:
            conn.execute(
                f"UPDATE station_site SET {', '.join(f'{k}=?' for k in data)}"
                " WHERE station_id=?",
                (*data.values(), station_id))
    else:
        cols = ["station_id"] + list(data.keys())
        conn.execute(
            f"INSERT INTO station_site ({', '.join(cols)})"
            f" VALUES ({', '.join('?' * len(cols))})",
            (station_id, *data.values()))
    conn.commit()
    conn.close()
    return get_station_site(station_id)


# ------------------------- cópia de trabalho (editor) -------------------------

def working_dir(short: str, kind: str) -> Path:
    return SITES_DIR / _safe_short(short) / _check_kind(kind)


def render_dir(short: str, kind: str) -> Path:
    return SITES_DIR / _safe_short(short) / (f"{_check_kind(kind)}-render")


def preview_dir(short: str, kind: str) -> Path:
    return SITES_DIR / _safe_short(short) / (f"{_check_kind(kind)}-preview")


def repo_dir(short: str, kind: str) -> Path:
    return SITES_DIR / _safe_short(short) / (f"{_check_kind(kind)}-repo")


# ------------------------- APK enviado pelo admin -------------------------
# O APK do app pode ser enviado direto no painel (em vez de só o link do
# GitHub Releases). O arquivo fica em data/sites/<apelido>/apk/app.apk e
# o botão "Baixar APK" baixa dele. Limite 300 MB.
APK_MAX_BYTES = 300 * 1024 * 1024


def apk_dir(short: str) -> Path:
    return SITES_DIR / _safe_short(short) / "apk"


def apk_file_path(short: str) -> Path:
    return apk_dir(short) / "app.apk"


def apk_exists(short: str) -> bool:
    return apk_file_path(short).is_file()


def apk_download_url(short: str) -> str:
    return f"/api/public/{_safe_short(short)}/apk"


def set_apk_meta(station_id: int, filename: str, size: int) -> dict:
    return upsert_station_site(station_id, {
        "apk_filename": filename,
        "apk_uploaded_at": datetime.now(timezone.utc).isoformat(),
        "apk_size": size,
    })


def clear_apk_meta(station_id: int) -> dict:
    return upsert_station_site(station_id, {
        "apk_filename": "", "apk_uploaded_at": "", "apk_size": 0,
    })


B64_CHUNK = 150_000  # limite por arquivo no push (conector: ~197 KB)


def _decode_b64_files(root: Path) -> int:
    """Decodifica os arquivos `*.b64` do modelo para os binários reais.

    O GitHub (via API/MCP) só aceita texto: imagens, ícones e o
    gradle-wrapper.jar vivem no repo como base64 (`logo.jpg.b64`) e são
    decodificados aqui, na hora de materializar a cópia de trabalho — o
    painel, a prévia e a publicação sempre veem os arquivos reais.
    Arquivos grandes vão fatiados (`logo.jpg.b64.001`, `.002`, ...) e são
    remontados em ordem antes de decodificar.
    """
    import base64
    import re
    n = 0
    singles = {}   # base .b64 -> Path
    chunks = {}    # base .b64 -> {n: Path}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        m = re.fullmatch(r"(.*\.b64)\.(\d{3})", p.name)
        if m:
            chunks.setdefault(p.parent / m.group(1), {})[int(m.group(2))] = p
        elif p.name.endswith(".b64"):
            singles[p] = p
    for b64_path in singles:
        real = b64_path.with_suffix("")
        try:
            real.write_bytes(base64.b64decode(
                b64_path.read_bytes(), validate=True))
        except Exception:
            continue
        b64_path.unlink()
        n += 1
    for base, parts in chunks.items():
        real = base.with_suffix("")
        try:
            blob = b"".join(parts[i].read_bytes() for i in sorted(parts))
            real.write_bytes(base64.b64decode(blob, validate=True))
        except Exception:
            continue
        for p in parts.values():
            p.unlink()
        n += 1
    return n


def _split_b64_file(b64_path: Path) -> None:
    """Fatia um .b64 grande em partes de B64_CHUNK bytes (`.b64.001`...).
    Sem efeito quando o arquivo já cabe no limite."""
    data = b64_path.read_bytes()
    if len(data) <= B64_CHUNK:
        return
    for i in range(0, len(data), B64_CHUNK):
        part = b64_path.with_name(
            b64_path.name + f".{i // B64_CHUNK + 1:03d}")
        part.write_bytes(data[i:i + B64_CHUNK])
    b64_path.unlink()


def init_working_copy(short: str, kind: str, model_id: str, reset: bool = False) -> Path:
    """Copia o modelo para a cópia de trabalho. Se já existe e reset=False,
    mantém os arquivos editados pelo usuário."""
    kind = _check_kind(kind)
    model = get_template(model_id)
    if not model or model.get("kind") != kind:
        raise ValueError(f"modelo {model_id!r} não existe para {kind}")
    dst = working_dir(short, kind)
    if dst.exists() and not reset:
        return dst
    if dst.exists():
        shutil.rmtree(dst)
    src = template_dir(model_id)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(
        "node_modules", "dist", "build", ".git", ".gradle", "__pycache__"))
    _decode_b64_files(dst)
    (dst / ".troco-model.json").write_text(
        json.dumps({"model": model_id, "kind": kind}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    return dst


def working_model(short: str, kind: str):
    """Modelo que originou a cópia de trabalho (ou None)."""
    marker = working_dir(short, kind) / ".troco-model.json"
    if not marker.exists():
        return None
    try:
        return json.loads(marker.read_text(encoding="utf-8")).get("model")
    except Exception:
        return None


def _inside(base: Path, rel: str) -> Path:
    """Resolve `rel` dentro de `base`; rejeita fuga (..) e links."""
    target = (base / rel).resolve()
    if target != base.resolve() and base.resolve() not in target.parents:
        raise ValueError("caminho fora da cópia de trabalho")
    return target


def list_working_files(short: str, kind: str):
    """Arquivos editáveis da cópia de trabalho (relativos, texto)."""
    base = working_dir(short, kind)
    if not base.exists():
        return []
    out = []
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if p.suffix.lower() in BINARY_EXTS:
            continue
        if p.name.startswith("."):
            continue
        if p.stat().st_size > MAX_EDIT_BYTES:
            continue
        try:
            p.read_text(encoding="utf-8")
        except Exception:
            continue
        out.append(str(rel))
    return out


def read_working_file(short: str, kind: str, rel: str) -> str:
    base = working_dir(short, kind)
    target = _inside(base, rel)
    if not target.is_file():
        raise FileNotFoundError(rel)
    if target.stat().st_size > MAX_EDIT_BYTES:
        raise ValueError("arquivo grande demais para editar no painel")
    return target.read_text(encoding="utf-8")


def write_working_file(short: str, kind: str, rel: str, content: str) -> None:
    base = working_dir(short, kind)
    target = _inside(base, rel)
    if target.suffix.lower() in BINARY_EXTS:
        raise ValueError("arquivo binário não é editável no painel")
    if len(content.encode("utf-8")) > MAX_EDIT_BYTES:
        raise ValueError("arquivo grande demais")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def revert_working_file(short: str, kind: str, rel: str, model_id: str) -> None:
    """Volta o arquivo para o conteúdo do modelo."""
    base = working_dir(short, kind)
    target = _inside(base, rel)
    src = _inside(template_dir(model_id), rel)
    if not src.is_file():
        # arquivo criado pelo usuário: apagar é o "reverter"
        if target.is_file():
            target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, target)


# ------------------------- adaptador VPS (src/vps-api.ts) -------------------------

def vps_api_ts() -> str:
    """Módulo TypeScript gerado na publicação: implementa as MESMAS funções
    que os modelos usavam no Firebase/Supabase, falando com a API pública
    da VPS. O `src/vps-config.json` (escrito no render) é o fallback
    quando a VPS está fora do ar."""
    return r'''// Gerado pelo painel Troço Rádios na publicação — não editar à mão.
// Fala com a API pública da VPS; os dados fixos assados em
// ./vps-config.json são o fallback se a VPS estiver fora do ar.
const CFG: any = (window as any).__TROCO_CONFIG__ || {};
const API: string = String(CFG.apiBaseUrl || "").replace(/\/$/, "");
const SHORT: string = String(CFG.stationShort || "");
// @ts-ignore — JSON importado pelo Vite (o build não roda tsc)
import BAKED_CONFIG from "./vps-config.json";

const SESSION_KEY = "troco_session_id";
function sessionId(): string {
  let id = "";
  try { id = sessionStorage.getItem(SESSION_KEY) || ""; } catch {}
  if (!id) {
    const c: any = (window as any).crypto;
    id = (c && c.randomUUID ? c.randomUUID() : "s-" + Date.now() + "-" + Math.random().toString(36).slice(2));
    try { sessionStorage.setItem(SESSION_KEY, id); } catch {}
  }
  return id;
}

async function fetchConfig(): Promise<any | null> {
  try {
    const res = await fetch(`${API}/api/public/${SHORT}/site-config`, { cache: "no-store" });
    if (!res.ok) return null;
    const data = await res.json();
    if (!data || !data.settings) return null;
    return { ...data.settings, visitorsStats: data.visitorsStats };
  } catch { return null; }
}
function baked(): any | null {
  const b: any = (BAKED_CONFIG as any) || {};
  return b && Object.keys(b).length ? b : null;
}

// ------------------------- Firestore shim (site-a, site-b) -------------------------
export const db: any = {};
export function doc(_db: any, coll: string, id: string) { return { __coll: coll, __id: id }; }
export function collection(_db: any, coll: string) { return { __coll: coll }; }
export function query(collRef: any, ...conds: any[]) { return { __coll: collRef.__coll, __conds: conds }; }
export function where(field: string, op: string, value: any) { return { field, op, value }; }
export function increment(n: number) { return { __increment: n }; }

function snapshotFromConfig(cfg: any | null) {
  return { exists: () => cfg != null, data: () => cfg, id: "config" };
}

export async function getDoc(ref: any) {
  if (ref.__coll === "configs") {
    const cfg = (await fetchConfig()) || baked();
    return snapshotFromConfig(cfg);
  }
  return snapshotFromConfig(null);
}

export async function setDoc(ref: any, _data: any) {
  // configs: o painel é o editor — o site publicado não grava config.
  // online_presence: heartbeat -> presença na VPS.
  if (ref.__coll === "online_presence") {
    await postPresence(ref.__id);
  }
  return;
}

export async function updateDoc(ref: any, data: any) {
  if (ref.__coll === "configs") {
    // pageview (visitorsStats.*) -> visita dedupada no servidor.
    const keys = Object.keys(data || {});
    if (keys.some((k) => String(k).startsWith("visitorsStats"))) {
      await postVisit();
    }
    return;
  }
  if (ref.__coll === "online_presence") {
    await postPresence(ref.__id);
  }
  return;
}

export async function deleteDoc(_ref: any) { return; } // o servidor limpa os antigos

export async function getDocs(ref: any) {
  if (ref.__coll === "online_presence") {
    const rows = await fetchPresence();
    const docs = rows.map((r: any) => ({
      id: r.session_id || r.id,
      ref: { __coll: "online_presence", __id: r.session_id || r.id },
      data: () => ({ stationId: SHORT, lastActive: r.last_active }),
    }));
    return { docs, forEach: (cb: any) => docs.forEach(cb), size: docs.length, empty: docs.length === 0 };
  }
  return { docs: [], forEach: () => {}, size: 0, empty: true };
}

export function onSnapshot(ref: any, onNext: any, onError?: any) {
  const coll = ref.__coll;
  let timer: any = null;
  let stopped = false;
  const tick = async () => {
    if (stopped) return;
    try {
      if (coll === "configs") {
        const cfg = (await fetchConfig()) || baked();
        onNext(snapshotFromConfig(cfg));
      } else if (coll === "online_presence") {
        onNext(await getDocs(ref));
      }
    } catch (e) { if (onError) onError(e); }
  };
  tick();
  timer = setInterval(tick, coll === "configs" ? 10000 : 5000);
  return () => { stopped = true; if (timer) clearInterval(timer); };
}

async function postVisit() {
  try {
    await fetch(`${API}/api/public/${SHORT}/site-visit`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sessionId() }),
    });
  } catch {}
}

function presenceSessionId(docId: string): string {
  const parts = String(docId || "").split("__");
  return parts.length > 1 ? parts.slice(1).join("__") : (docId || sessionId());
}

async function postPresence(docId: string) {
  try {
    await fetch(`${API}/api/public/${SHORT}/site-presence`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: presenceSessionId(docId) }),
    });
  } catch {}
}

async function fetchPresence(): Promise<any[]> {
  try {
    const res = await fetch(`${API}/api/public/${SHORT}/site-presence`, { cache: "no-store" });
    if (!res.ok) return [];
    const data = await res.json();
    return data.rows || [];
  } catch { return []; }
}

// ------------------------- wrapper do modelo com globo (site-gazeta) -------------------------
export async function getStationConfig<T = any>(_stationId: string): Promise<T | null> {
  const cfg = (await fetchConfig()) || baked();
  return (cfg as T) || null;
}
export async function setStationConfig(_stationId: string, _settings: any): Promise<void> { return; }
export async function updateStationConfig(_stationId: string, patch: Record<string, any>): Promise<void> {
  if (patch && Object.keys(patch).some((k) => String(k).startsWith("visitorsStats"))) {
    await postVisit();
  }
  return;
}
export function subscribeStationConfig(_stationId: string, cb: (cfg: any) => void, onError?: any) {
  let timer: any = null;
  let stopped = false;
  let last = "";
  const tick = async () => {
    if (stopped) return;
    try {
      const cfg = (await fetchConfig()) || baked();
      if (cfg) {
        const s = JSON.stringify(cfg);
        if (s !== last) { last = s; cb(cfg); }
      }
    } catch (e) { if (onError) onError(e); }
  };
  tick();
  timer = setInterval(tick, 10000);
  return () => { stopped = true; if (timer) clearInterval(timer); };
}
export async function setPresence(presenceId: string, _stationId: string, _lastActive: number): Promise<void> {
  await postPresence(presenceId);
}
export async function cleanupPresence(_beforeTimestamp: number): Promise<void> { return; }
export async function deletePresence(_presenceId: string): Promise<void> { return; }
export function subscribePresence(_stationId: string, cb: (rows: any[]) => void, onError?: any) {
  let timer: any = null;
  let stopped = false;
  const tick = async () => {
    if (stopped) return;
    try { cb(await fetchPresence()); } catch (e) { if (onError) onError(e); }
  };
  tick();
  timer = setInterval(tick, 20000);
  return () => { stopped = true; if (timer) clearInterval(timer); };
}
export const supabase: any = {};
'''


# ------------------------- renderização -------------------------

def _rewrite_imports(text: str) -> str:
    """Troca os imports Firebase/Supabase pelo adaptador da VPS."""
    text = re.sub(r'from\s+["\']\./firebase["\']', 'from "./vps-api"', text)
    text = re.sub(r'from\s+["\']\./supabase["\']', 'from "./vps-api"', text)
    text = re.sub(r'from\s+["\']firebase/firestore["\']', 'from "./vps-api"', text)
    text = re.sub(r'from\s+["\']firebase/app["\']', 'from "./vps-api"', text)
    return text


def _strip_admin_panel(text: str) -> str:
    """Remove o AdminPanel do modelo (o editor é o painel Troço Rádios):
    a linha do import e o bloco JSX <AdminPanel ... /> (uma ou várias
    linhas). O resto da tela de admin fica — só o componente sai."""
    text = re.sub(r'^[ \t]*import\s+AdminPanel\s+from\s+["\']\./components/AdminPanel["\'];?\s*$\n?',
                  "", text, flags=re.MULTILINE)
    text = re.sub(r'<AdminPanel[\s\S]*?/>', "", text)
    return text


_MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".ico",
               ".mp3", ".mp4", ".webm", ".woff", ".woff2", ".ttf", ".otf"}


def _rewrite_public_assets(text: str, public_dir: Path) -> str:
    """Assets da pasta public/ escritos como "/pasta/..." na origem do
    modelo só funcionam no domínio raiz. Na prévia (servida em
    /site-preview/<id>/<kind>/) dariam 404 e a imagem quebrava. Vira
    "./pasta/..." — na raiz resolve igual, no subcaminho resolve certo."""
    if not public_dir.is_dir():
        return text
    for entry in public_dir.iterdir():
        if entry.is_dir():
            for q in ('"', "'", "`"):
                text = text.replace(f"{q}/{entry.name}/", f"{q}./{entry.name}/")
        elif entry.is_file() and entry.suffix.lower() in _MEDIA_EXTS:
            for q in ('"', "'", "`"):
                text = text.replace(f"{q}/{entry.name}{q}", f"{q}./{entry.name}{q}")
    return text


def _stub_fetch_call(text: str, url: str) -> str:
    """Troca fetch("url", {...}) por uma resposta vazia em memória,
    contando os parênteses para achar o fim da chamada (os argumentos
    são multilinha e têm chaves aninhadas)."""
    marker = f'fetch("{url}"'
    out = []
    i = 0
    while True:
        j = text.find(marker, i)
        if j < 0:
            out.append(text[i:])
            break
        out.append(text[i:j])
        p = j + len("fetch")
        depth = 0
        while p < len(text):
            ch = text[p]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            p += 1
        out.append('Promise.resolve(new Response("{}", { status: 200, '
                   'headers: { "Content-Type": "application/json" } }))')
        i = p + 1
    return "".join(out)


def _stub_news_backend(text: str) -> str:
    """O build publicado é estático — não há backend de notícias (o
    server.ts/Gemini foi removido na importação). Os fetches same-origin
    (/api/rss, /api/fetch-*-news) dariam 404 na prévia E no site
    publicado, sujando o console. Viram uma resposta vazia em memória:
    a seção de notícias mantém os itens padrão do modelo."""
    text = text.replace(
        "fetch(`/api/rss/${feedRegion}`)",
        'Promise.resolve(new Response("", { status: 200, '
        'headers: { "Content-Type": "text/xml" } }))')
    for url in ("/api/fetch-news", "/api/fetch-maceio-news", "/api/fetch-sc-news"):
        text = _stub_fetch_call(text, url)
    return text


def _inject_config(html: str, config_script: str, custom_head: str = "") -> str:
    head_extra = config_script + (("\n" + custom_head) if custom_head else "")
    if "</head>" in html:
        return html.replace("</head>", head_extra + "\n</head>", 1)
    return head_extra + "\n" + html


def _media_session_script(nowplaying_url: str, station_name: str) -> str:
    """Script injetado no <head> dos sites publicados: busca o tocando
    agora na API da VPS a cada 15 s e mostra o nome da música na
    notificação do celular / barra do navegador (MediaSession). Os modelos
    de site não têm isso; os de app já fazem no React."""
    return (
        "<script>(function(){var NP_URL="
        + json.dumps(nowplaying_url, ensure_ascii=False)
        + ",STATION=" + json.dumps(station_name, ensure_ascii=False)
        + ";function sync(){if(!('mediaSession' in navigator))return;"
          "fetch(NP_URL,{cache:'no-store'}).then(function(r){return r.json();})"
          ".then(function(data){var np=(data&&data.now_playing)||{};"
          "var song=np.song||{};var title=song.title||song.text||'';"
          "if(!title)return;try{navigator.mediaSession.metadata="
          "new MediaMetadata({title:title,artist:song.artist||STATION,"
          "album:STATION,artwork:song.art?[{src:song.art,sizes:'512x512',"
          "type:'image/jpeg'}]:[]});}catch(e){}}).catch(function(){});}"
          "sync();setInterval(sync,15000);})();</script>"
    )


def _patch_value(text: str, key: str, value) -> str:
    """Troca `key: "antigo"` (objeto) ou `key = "antigo"` (const) por
    `key: <json(value)>` / `key = <json(value)>` — só valores com aspas,
    não toca `key: string` da interface."""
    js = json.dumps(value, ensure_ascii=False)
    new, n = re.subn(r'(' + re.escape(key) + r'\s*[:=]\s*)"[^"]*"',
                     r'\g<1>' + js, text, count=1)
    if n == 0:
        new, n = re.subn(r'(' + re.escape(key) + r"\s*[:=]\s*)'[^']*'",
                         r'\g<1>' + js, text, count=1)
    return new


def _patch_schedule(text: str, schedule) -> str:
    """Troca o bloco `schedule: [...]` pelo agenda da estação."""
    if not isinstance(schedule, list):
        return text
    items = []
    for row in schedule:
        if not isinstance(row, dict):
            continue
        items.append({"time": str(row.get("time", "")),
                      "program": str(row.get("program", "")),
                      "host": str(row.get("host", ""))})
    js = json.dumps(items, ensure_ascii=False, indent=6)
    new, n = re.subn(r'schedule:\s*\[[^\]]*\]', "schedule: " + js, text,
                     count=1, flags=re.DOTALL)
    return new


def _patch_data_ts(text: str, station: dict, config: dict, api_base_url: str) -> str:
    """Preenche o src/data.ts do app com os dados da estação (render)."""
    short = station["short_name"]
    name = config.get("name") or station["name"]
    stream_url = listen_url(station, api_base_url)
    nowplaying_url = f"{api_base_url}/api/nowplaying/{short}"
    # sem domínio do site configurado, o botão "site" abre a página
    # pública da estação no painel (sempre existe).
    site_url = (config.get("site_url") or config.get("website") or
                f"{api_base_url}/public/{short}")
    logo = config.get("logo_url") or config.get("logoUrl") or ""
    whatsapp = config.get("whatsapp") or ""
    for key, val in (
        ("name", name),
        ("slogan", config.get("slogan") or ""),
        ("city", config.get("city") or ""),
        ("streamUrl", stream_url),
        ("alternativeStreamUrl", stream_url),
        ("websiteUrl", site_url),
        ("logoUrl", logo),
        ("whatsappNumber", re.sub(r"\D", "", str(whatsapp))),
        ("whatsappFormatted", str(whatsapp)),
        ("accentColor", config.get("primary_color") or config.get("accentColor") or ""),
        ("yellowColor", config.get("accent2_color") or config.get("yellowColor") or ""),
        ("goldColor", config.get("primary_color") or config.get("goldColor") or ""),
        ("navyColor", config.get("secondary_color") or config.get("navyColor") or ""),
        ("whiteColor", "#ffffff"),
        ("id", f"radio-{short}"),
    ):
        if val != "":
            text = _patch_value(text, key, val)
    # top-level (só no app-moderno)
    text = _patch_value(text, "stationShort", short)
    text = _patch_value(text, "apiBaseUrl", api_base_url)
    text = _patch_value(text, "nowPlayingUrl", nowplaying_url)
    # SOCIAL_LINKS.stream / .website
    if re.search(r"stream:\s*\"[^\"]*\"", text):
        text = re.sub(r'(stream:\s*)"[^"]*"', r'\g<1>' + json.dumps(stream_url),
                      text, count=1)
    if site_url and re.search(r"website:\s*\"[^\"]*\"", text):
        text = re.sub(r'(website:\s*)"[^"]*"', r'\g<1>' + json.dumps(site_url),
                      text, count=1)
    text = _patch_schedule(text, config.get("schedule"))
    return text


def _patch_site_package_json(text: str) -> str:
    """O build original era `vite build && esbuild server.ts ...` — o
    server.ts (Gemini) foi removido na importação; o build publicado é
    só o `vite build` estático."""
    try:
        pkg = json.loads(text)
    except Exception:
        return text
    scripts = pkg.get("scripts") or {}
    if "server.ts" in str(scripts.get("build", "")):
        scripts["build"] = "vite build"
    for key in ("dev", "start"):
        if "server.ts" in str(scripts.get(key, "")) or "server.cjs" in str(scripts.get(key, "")):
            scripts.pop(key, None)
    pkg["scripts"] = scripts
    return json.dumps(pkg, indent=2, ensure_ascii=False) + "\n"


def _patch_vite_config(text: str, station: dict, config: dict,
                       site_url: str) -> str:
    """O vite.config dos sites tem um plugin que reescreve <title> e as
    meta tags no build com valores fixos da rádio original — aponta
    esses valores para a estação que está sendo publicada."""
    title = config.get("name") or station["name"]
    desc = config.get("slogan") or f"{title} — rádio ao vivo 24 horas."
    text = re.sub(r'const title\s*=\s*"[^"]*"',
                  lambda m: "const title = " + json.dumps(title),
                  text, count=1)
    text = re.sub(r'const title\s*=\s*`[^`]*`',
                  lambda m: "const title = " + json.dumps(title),
                  text, count=1)
    text = re.sub(r'const description\s*=\s*"[^"]*"',
                  lambda m: "const description = " + json.dumps(desc),
                  text, count=1)
    text = re.sub(r'const description\s*=\s*\n?\s*"[^"]*"',
                  lambda m: "const description = " + json.dumps(desc),
                  text, count=1)
    text = re.sub(r'const description\s*=\s*`[^`]*`',
                  lambda m: "const description = " + json.dumps(desc),
                  text, count=1)
    text = re.sub(r'const siteUrl\s*=\s*process\.env\.APP_URL\s*\|\|\s*"[^"]*"',
                  lambda m: "const siteUrl = " + json.dumps(site_url),
                  text, count=1)
    text = re.sub(r'const siteUrl\s*=\s*"[^"]*"',
                  lambda m: "const siteUrl = " + json.dumps(site_url),
                  text, count=1)
    return text


def _patch_capacitor_config(text: str, station: dict) -> str:
    short = re.sub(r"[^a-z0-9_]", "_", station["short_name"].lower())
    text = re.sub(r"(appId:\s*)'[^']*'", r"\g<1>'com.trocoradios." + short + "'",
                  text, count=1)
    text = re.sub(r'(appId:\s*)"[^"]*"', r'\g<1>"com.trocoradios.' + short + '"',
                  text, count=1)
    text = re.sub(r"(appName:\s*)'[^']*'",
                  lambda m: m.group(1) + json.dumps(station["name"]),
                  text, count=1)
    text = re.sub(r'(appName:\s*)"[^"]*"',
                  lambda m: m.group(1) + json.dumps(station["name"]),
                  text, count=1)
    return text


def _build_apk_workflow() -> str:
    return """name: Build APK
# Gerado pelo painel Troço Rádios: a cada push na main, monta o APK
# (debug, instalável) e publica como Release no repositório.
on:
  push:
    branches: [main]
jobs:
  build-apk:
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 20
      - run: npm ci
      - run: npm run build
      - uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: 17
      - uses: android-actions/setup-android@v3
      - run: npx cap sync android
      - run: cd android && ./gradlew assembleDebug
      - name: Release do APK
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          TAG="apk-$(date +%Y%m%d-%H%M%S)"
          gh release create "$TAG" android/app/build/outputs/apk/debug/app-debug.apk \\
            --title "APK $TAG" --notes "APK gerado automaticamente pelo painel Troço Rádios."
"""


def site_settings_overlay(station: dict, config: dict,
                          api_base_url: str) -> dict:
    """Campos no formato Settings que os modelos entendem (hero.title,
    advertiser.title, player.streamUrl...), derivados do conteúdo do
    painel + estação. Sem isso os modelos usam SÓ os padrões deles: o
    um modelo com conteúdo de exemplo sempre mostrava o nome e
    o stream de exemplo, mesmo com o painel preenchido."""
    name = (config.get("name") or station["name"] or "").strip()
    desc = (config.get("slogan") or config.get("description") or "").strip()
    stream_url = listen_url(station, api_base_url or "")
    overlay = {
        "name": name,
        "hero": {"title": name},
        "advertiser": {"title": name.upper()},
        "liveCamera": {"statusLine2": name},
        "aboutText": desc,
        "player": {"streamUrl": stream_url},
    }
    if desc:
        # slogan do painel vira subtítulo do modelo (sem ele, o modelo
        # mostra o subtítulo de exemplo da rádio de origem).
        overlay["hero"]["subtitle"] = desc
        overlay["hero"]["tagline"] = desc
    return overlay


def _neutralize_forced_identity(text: str) -> str:
    """Alguns modelos forçam nomes/stream canônicos de exemplo em
    getNormalizedSettings DEPOIS de mesclar a config — a config do painel
    nunca vencia. Cada atribuição forçada passa a respeitar a config
    quando ela traz o valor. Só existe nesse formato no site-b (site-a e
    site-gazeta já respeitam a config); sem "rawSettings" no texto, não
    toca em nada."""
    if "rawSettings" not in text or "base.hero.title" not in text:
        return text
    text = re.sub(r'base\.hero\.title = ("[^"]*");',
                  lambda m: f"base.hero.title = rawSettings.hero?.title || {m.group(1)};",
                  text)
    text = re.sub(r'base\.liveCamera\.statusLine2 = ("[^"]*");',
                  lambda m: f"base.liveCamera.statusLine2 = rawSettings.liveCamera?.statusLine2 || {m.group(1)};",
                  text)
    text = re.sub(r'base\.advertiser\.title = ("[^"]*");',
                  lambda m: f"base.advertiser.title = rawSettings.advertiser?.title || {m.group(1)};",
                  text)
    text = re.sub(r'base\.aboutText = ("[^"]*");',
                  lambda m: f"base.aboutText = rawSettings.aboutText || {m.group(1)};",
                  text)
    text = re.sub(r'base\.player\.streamUrl = expectedStreamUrl;',
                  "base.player.streamUrl = rawSettings.player?.streamUrl || expectedStreamUrl;",
                  text)
    return text


# Nome de exibição padrão de cada modelo de site (o nome da rádio de
# origem do modelo). O render substitui esse nome pelo nome da estação
# nos arquivos renderizados — sem isso a prévia/site publicado mostrava
# os dados de exemplo do modelo (ex.: agenda com apresentador "Rádio
# Nova Gloria", galeria "Rádio Nova Gloria"). Só afeta o render; a cópia
# de trabalho (arquivos editáveis do usuário) fica intacta.
_DEFAULT_NAMES = {
    "site-a": "Site Simples",
    "site-b": "Rádio Nova Gloria",
    "site-gazeta": "Site com Globo",
}


def _patch_default_name(text: str, model_id: str, station_name: str) -> str:
    """Troca o nome padrão do modelo pelo nome da estação (e a versão em
    maiúsculas, e a variante Gloria/Glória)."""
    default = _DEFAULT_NAMES.get(model_id)
    if not default or default == station_name:
        return text
    pairs = [(default, station_name),
             (default.upper(), station_name.upper())]
    if "Gloria" in default:
        v = default.replace("Gloria", "Glória")
        pairs += [(v, station_name), (v.upper(), station_name.upper())]
    for old, new in sorted(pairs, key=lambda kv: -len(kv[0])):
        text = text.replace(old, new)
    return text


# Arquivo de logo padrão de cada modelo (a imagem que o modelo mostra
# no cabeçalho/hero quando a estação não tem logo próprio). O render
# substitui o ARQUIVO pelo logo da estação — sem isso a prévia/site
# publicado mostra a marca da rádio de origem do modelo (ex.: o site-b
# traz a imagem "NOVA GLORIA" embutida em public/nova-gloria/logo.jpg).
# Modelos sem logo local (site-gazeta) ou com logo remoto padrão (app)
# são tratados em _apply_station_logo.
_LOGO_FILES = {
    "site-a": ["public/radio/logo.jpg"],
    "site-b": ["public/nova-gloria/logo.jpg"],
    "site-gazeta": [],
    "app": [],
    "app-gospel": ["public/logo.jpg"],
    "app-moderno": [],
}


def _hex_rgb(value: str, fallback=(249, 115, 22)) -> tuple:
    """#rrggbb (ou rrggbb, ou #rgb) -> (r, g, b); inválido volta fallback."""
    try:
        v = (value or "").strip().lstrip("#")
        if len(v) == 3:
            v = "".join(c * 2 for c in v)
        if len(v) != 6:
            return fallback
        return (int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    except Exception:
        return fallback


def _logo_font(size: int):
    """DejaVuSans-Bold se existir no sistema; senão a fonte padrão do PIL."""
    try:
        from PIL import ImageFont
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        ):
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()
    except Exception:
        return None


def _generated_logo_jpeg(name: str, bg_rgb: tuple) -> bytes:
    """Logo neutro 512x512 com o nome da estação em branco sobre a cor
    primária. Usado quando a estação não tem logo configurado."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (512, 512), bg_rgb)
    draw = ImageDraw.Draw(img)
    words = (name or "Rádio").strip().upper().split()
    lines, size = [name.strip().upper()], 64
    # encolhe a fonte até o nome caber em no máximo 2 linhas de 440px
    for size in range(72, 19, -4):
        font = _logo_font(size)
        if font is None:
            break
        built, cur, cur_w = [], [], 0
        for w in words:
            ww = draw.textlength(w, font=font)
            add = ww if not cur else cur_w + draw.textlength(" ", font=font) + ww
            if add <= 440:
                cur.append(w)
                cur_w = add
            elif not cur:
                # palavra sozinha não cabe nem na menor fonte: corta
                built.append(w)
                cur, cur_w = [], 0
            else:
                built.append(" ".join(cur))
                cur, cur_w = [w], ww
        if cur:
            built.append(" ".join(cur))
        lines = built
        if len(lines) <= 2:
            break
    font = _logo_font(size)
    if font is None:
        return b""
    heights = [draw.textbbox((0, 0), ln, font=font)[3] for ln in lines]
    total = sum(heights) + 16 * (len(lines) - 1)
    y = (512 - total) // 2
    for ln, h in zip(lines, heights):
        w = draw.textlength(ln, font=font)
        draw.text(((512 - w) / 2, y), ln, font=font, fill=(255, 255, 255))
        y += h + 16
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _public_http_url(url: str) -> bool:
    """http(s) para host público: bloqueia SSRF para localhost/rede
    interna/metadata da nuvem (o logo_url é editável no painel e o
    download roda no servidor). Redirect para host interno continua
    sendo risco residual (urllib segue redirect sem revalidar)."""
    import ipaddress
    import socket
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if parts.username or parts.password:
            return False
        for info in socket.getaddrinfo(parts.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:
                return False
        return True
    except Exception:
        return False


def _download_logo_image(url: str):
    """Baixa o logo configurado (http(s) público ou data:image) e
    devolve um objeto PIL Image, ou None se falhar. file:// saiu: lia
    imagem qualquer do disco do servidor e publicava como logo."""
    from PIL import Image
    import base64
    url = (url or "").strip()
    if not url:
        return None
    try:
        if url.startswith("data:image"):
            _, _, b64 = url.partition(",")
            if len(b64) > 12 * 1024 * 1024:
                return None
            raw = base64.b64decode(b64)
            return Image.open(io.BytesIO(raw))
        if not _public_http_url(url):
            return None
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 TrocoRadios"})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(8 * 1024 * 1024)
        return Image.open(io.BytesIO(raw))
    except Exception:
        return None


def _logo_image_jpeg(img, bg_rgb: tuple) -> bytes:
    """Converte a imagem do logo para JPEG 512x512 sobre fundo da cor
    primária (transparência vira o fundo; proporção preservada)."""
    from PIL import Image
    if img.width * img.height > 25_000_000:
        raise ValueError("imagem grande demais")
    img = img.convert("RGBA")
    img.thumbnail((512, 512))
    canvas = Image.new("RGBA", (512, 512), bg_rgb + (255,))
    canvas.alpha_composite(img, ((512 - img.width) // 2,
                                 (512 - img.height) // 2))
    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _station_logo_bytes(station: dict, config: dict) -> bytes:
    """Bytes JPEG do logo da estação para o render: o logo configurado no
    painel (logo_url da aba Site e App, ou o logo da estação), convertido;
    sem logo, um logo neutro gerado com o nome da estação. None se o PIL
    não estiver disponível (o render segue sem trocar o logo)."""
    try:
        from PIL import Image  # noqa: F401  (só para checar disponibilidade)
    except Exception:
        return None
    name = (config.get("name") or station.get("name") or "Rádio").strip()
    bg = _hex_rgb(config.get("primary_color") or "#f97316")
    url = (config.get("logo_url") or config.get("logoUrl")
           or station.get("logo_url") or "").strip()
    if url:
        img = _download_logo_image(url)
        if img is not None:
            try:
                return _logo_image_jpeg(img, bg)
            except Exception:
                pass
    try:
        return _generated_logo_jpeg(name, bg)
    except Exception:
        return None


def _apply_station_logo(out: Path, model_id: str, station: dict,
                        config: dict) -> None:
    """Substitui o logo padrão do modelo pelo logo da estação no diretório
    de render (prévia E publicação usam o render). Só toca o render; a
    cópia de trabalho e o modelo original ficam intactos."""
    img = _station_logo_bytes(station, config)
    if not img:
        return
    for rel in _LOGO_FILES.get(model_id) or []:
        target = out / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(img)
        except Exception:
            continue
    if model_id in ("app", "app-moderno"):
        # sem logo local padrão: cria public/logo.jpg e aponta o logoUrl
        # do app para ele (o logoUrl remoto do modelo some do render).
        try:
            target = out / "public" / "logo.jpg"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(img)
            data_ts = out / "src" / "data.ts"
            if data_ts.exists():
                text = data_ts.read_text(encoding="utf-8")
                new = _patch_value(text, "logoUrl", "./logo.jpg")
                if new != text:
                    data_ts.write_text(new, encoding="utf-8")
        except Exception:
            pass


def render_station(station: dict, kind: str, api_base_url: str) -> Path:
    """Renderiza a cópia de trabalho no diretório de render. Retorna o
    diretório. `station` é o dict da estação; `api_base_url` é a base
    pública da VPS (sem barra no fim)."""
    kind = _check_kind(kind)
    short = _safe_short(station["short_name"])
    site = get_station_site(station["id"])
    model_id = site.get(f"{kind}_model") or ("site-b" if kind == "site" else "app")
    config = site.get("site_config") or {}
    work = working_dir(short, kind)
    if not work.exists():
        init_working_copy(short, kind, model_id)
    elif working_model(short, kind) not in (None, model_id):
        # o modelo trocou no painel: a cópia de trabalho é do modelo
        # antigo — recria do modelo novo (os arquivos editados do antigo
        # não valem para o novo).
        init_working_copy(short, kind, model_id, reset=True)
    out = render_dir(short, kind)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(work, out, ignore=shutil.ignore_patterns(
        "node_modules", "dist", "build", ".git", ".gradle", "__pycache__"))
    api_base_url = (api_base_url or "").rstrip("/")
    stream_url = listen_url(station, api_base_url)
    nowplaying_url = f"{api_base_url}/api/nowplaying/{short}"
    troco_config = {
        "apiBaseUrl": api_base_url,
        "stationShort": short,
        "stationName": station["name"],
        "streamUrl": stream_url,
        "nowPlayingUrl": nowplaying_url,
    }
    config_script = ("<script>window.__TROCO_CONFIG__ = "
                     + json.dumps(troco_config, ensure_ascii=False)
                     .replace("</", "<\\/")
                     + ";</script>")
    if kind == "site":
        # Sites não têm MediaSession no modelo: injeta o script que mostra
        # o nome da música na notificação do celular / barra do navegador.
        config_script += "\n" + _media_session_script(nowplaying_url,
                                                      station["name"])
    if kind == "site":
        # build estático (sem o server.ts) + título/meta da estação
        pkg_json = out / "package.json"
        if pkg_json.exists():
            pkg_json.write_text(
                _patch_site_package_json(pkg_json.read_text(encoding="utf-8")),
                encoding="utf-8")
        vite_cfg = out / "vite.config.ts"
        if vite_cfg.exists():
            vite_cfg.write_text(
                _patch_vite_config(
                    vite_cfg.read_text(encoding="utf-8"), station, config,
                    site.get("site_url") or f"{api_base_url}/public/{short}"),
                encoding="utf-8")
        # dados fixos assados (fallback se a VPS cair) + adaptador VPS
        merged_config = _strip_secrets(
            {**config,
             **site_settings_overlay(station, config, api_base_url)})
        (out / "src" / "vps-config.json").write_text(
            json.dumps(merged_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        (out / "src" / "vps-api.ts").write_text(vps_api_ts(), encoding="utf-8")
        src_dir = out / "src"
        if src_dir.exists():
            for tsx in src_dir.rglob("*.tsx"):
                text = tsx.read_text(encoding="utf-8")
                new = _patch_default_name(
                    _neutralize_forced_identity(_stub_news_backend(
                        _rewrite_public_assets(
                            _strip_admin_panel(_rewrite_imports(text)),
                            out / "public"))),
                    model_id, station["name"])
                if new != text:
                    tsx.write_text(new, encoding="utf-8")
            for ts in src_dir.rglob("*.ts"):
                if ts.name in ("vps-api.ts",):
                    continue
                text = ts.read_text(encoding="utf-8")
                new = _patch_default_name(
                    _stub_news_backend(_rewrite_public_assets(
                        _rewrite_imports(text), out / "public")),
                    model_id, station["name"])
                if new != text:
                    ts.write_text(new, encoding="utf-8")
        admin_panel = out / "src" / "components" / "AdminPanel.tsx"
        if admin_panel.exists():
            admin_panel.unlink()
    else:
        data_ts = out / "src" / "data.ts"
        if data_ts.exists():
            data_ts.write_text(
                _rewrite_public_assets(
                    _patch_data_ts(data_ts.read_text(encoding="utf-8"),
                                   station, config, api_base_url),
                    out / "public"),
                encoding="utf-8")
        cap = out / "capacitor.config.ts"
        if cap.exists():
            cap.write_text(
                _patch_capacitor_config(cap.read_text(encoding="utf-8"), station),
                encoding="utf-8")
        wf = out / ".github" / "workflows" / "build-apk.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(_build_apk_workflow(), encoding="utf-8")
    # index.html: config + código extra do usuário + título da estação
    index = out / "index.html"
    if index.exists():
        html = index.read_text(encoding="utf-8")
        html = re.sub(r"<title>.*?</title>",
                      lambda m: "<title>"
                      + _html.escape(station["name"]) + "</title>",
                      html, count=1)
        html = _inject_config(html, config_script, site.get("custom_head") or "")
        if site.get("custom_css"):
            html = html.replace("</head>",
                                f"<style>\n{site['custom_css']}\n</style>\n</head>", 1)
        if site.get("custom_js"):
            html = html.replace("</body>",
                                f"<script>\n{site['custom_js']}\n</script>\n</body>", 1)
        index.write_text(html, encoding="utf-8")
    # SPA no Vercel: qualquer rota serve o index.html
    (out / "vercel.json").write_text(
        json.dumps({"rewrites": [{"source": "/(.*)",
                                  "destination": "/index.html"}]},
                   indent=2) + "\n", encoding="utf-8")
    # Logo da estação no lugar do logo padrão do modelo (ex.: o site-b
    # traz a imagem "NOVA GLORIA" embutida — sem isso a prévia/site
    # publicado mostra a marca da rádio de origem no cabeçalho).
    _apply_station_logo(out, model_id, station, config)
    return out


# ------------------------- prévia (build Vite) -------------------------

def build_preview(station: dict, kind: str, api_base_url: str,
                  timeout: int = 300) -> dict:
    """Renderiza e roda `npm ci` + `npm run build`; o dist vai para o
    diretório de prévia. Retorna {ok, preview_dir, error}."""
    kind = _check_kind(kind)
    short = _safe_short(station["short_name"])
    try:
        rendered = render_station(station, kind, api_base_url)
    except Exception as e:
        return {"ok": False, "error": f"render falhou: {e}"}
    build_tmp = SITES_DIR / short / f"{kind}-build-tmp"
    if build_tmp.exists():
        shutil.rmtree(build_tmp)
    shutil.copytree(rendered, build_tmp, ignore=shutil.ignore_patterns(
        "node_modules", "dist", "build", ".git", ".gradle", "__pycache__"))
    env = dict(os.environ, CI="true")
    try:
        r = subprocess.run(["npm", "ci", "--no-audit", "--no-fund"],
                           cwd=build_tmp, env=env, capture_output=True,
                           text=True, timeout=timeout)
        if r.returncode != 0:
            r = subprocess.run(["npm", "install", "--no-audit", "--no-fund"],
                               cwd=build_tmp, env=env, capture_output=True,
                               text=True, timeout=timeout)
            if r.returncode != 0:
                return {"ok": False,
                        "error": "npm install falhou: " + (r.stderr or r.stdout)[-2000:]}
        # A prévia é servida em /site-preview/<id>/<kind>/ (subcaminho), então
        # os assets precisam ser relativos (--base=./) — com a base padrão
        # ('/') o index.html pedia /assets/... na raiz do servidor e o JS/CSS
        # dava 404, deixando a prévia em branco. A publicação não muda: o
        # Vercel compila o repo com a base padrão, no domínio raiz.
        r = subprocess.run(["npm", "run", "build", "--", "--base=./"],
                           cwd=build_tmp, env=env,
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return {"ok": False,
                    "error": "npm run build falhou: " + (r.stderr or r.stdout)[-2000:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"build passou de {timeout}s"}
    except FileNotFoundError:
        return {"ok": False, "error": "npm/node não encontrados no servidor"}
    dist = build_tmp / "dist"
    if not dist.exists():
        return {"ok": False, "error": "build não gerou dist/"}
    prev = preview_dir(short, kind)
    if prev.exists():
        shutil.rmtree(prev)
    shutil.copytree(dist, prev)
    _patch_preview_index(prev, f"/site-preview/{station['id']}/{kind}/")
    shutil.rmtree(build_tmp, ignore_errors=True)
    return {"ok": True, "preview_dir": str(prev)}


def _patch_preview_index(preview_dir: Path, base_path: str) -> None:
    """A prévia é servida em /site-preview/<id>/<kind>/ (subcaminho), mas
    os modelos leem window.location.pathname para rotear — com o caminho
    da prévia eles caem na página 404 do modelo (foi o que aconteceu na
    VPS: cabeçalho do modelo + "PÁGINA NÃO ENCONTRADA"). Injeta <base>
    (os assets relativos continuam resolvendo no subcaminho) + um script
    que normaliza o pathname para '/' ANTES do bundle carregar, então o
    modelo abre a home. Só afeta a prévia; a publicação no Vercel não
    muda (lá o site fica na raiz)."""
    index = preview_dir / "index.html"
    if not index.exists():
        return
    html = index.read_text(encoding="utf-8")
    if "<base " in html:
        return
    inject = ('<base href="' + base_path + '">'
              '<script>try{history.replaceState({},"","/")}catch(e){}</script>')
    html2, n = re.subn(r"<head[^>]*>", lambda m: m.group(0) + inject,
                       html, count=1)
    if n == 0:
        html2 = inject + html
    index.write_text(html2, encoding="utf-8")


# ------------------------- GitHub -------------------------

def github_status(repo_url: str = None) -> dict:
    """Testa a conexão com o GitHub a partir desta VPS/servidor.
    Retorna {connected, method, detail, steps[]} — steps é o passo a
    passo para conectar quando não está conectado."""
    steps = [
        "Na VPS, gere uma chave SSH: ssh-keygen -t ed25519 -C \"troco-radios\" (Enter em tudo).",
        "Mostre a chave pública: cat ~/.ssh/id_ed25519.pub e copie.",
        "Na sua conta do GitHub: Settings > SSH and GPG keys > New SSH key, cole a chave.",
        "Teste na VPS: ssh -T git@github.com (deve responder com o usuário).",
        "Ou, em vez de SSH: instale o GitHub CLI e rode gh auth login.",
    ]
    if shutil.which("git") is None:
        return {"connected": False, "method": None,
                "detail": "git não está instalado neste servidor.", "steps": steps}
    ssh_keys = list(Path.home().glob(".ssh/id_*.pub"))
    gh_ok = False
    try:
        r = subprocess.run(["gh", "auth", "status"], capture_output=True,
                           text=True, timeout=15)
        gh_ok = r.returncode == 0
    except Exception:
        gh_ok = False
    ssh_ok = False
    ssh_detail = ""
    try:
        r = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
             "-o", "StrictHostKeyChecking=accept-new", "git@github.com"],
            capture_output=True, text=True, timeout=15)
        out = (r.stdout or "") + (r.stderr or "")
        ssh_ok = "successfully authenticated" in out.lower()
        ssh_detail = out.strip().splitlines()[-1] if out.strip() else ""
    except Exception as e:
        ssh_detail = str(e)
    if gh_ok:
        method = "gh"
        detail = "GitHub CLI autenticado (gh auth status OK)."
    elif ssh_ok:
        method = "ssh"
        detail = f"SSH autenticado no GitHub. {ssh_detail}"
    else:
        return {"connected": False, "method": None,
                "detail": ("Sem conexão com o GitHub neste servidor."
                           + (f" SSH: {ssh_detail}" if ssh_detail else "")
                           + (" Nenhuma chave SSH em ~/.ssh/." if not ssh_keys else "")),
                "steps": steps}
    if repo_url:
        if not _valid_repo_url(repo_url):
            return {"connected": False, "method": method,
                    "detail": ("URL de repositório inválida: use "
                               "https://github.com/dono/repo ou "
                               "git@github.com:dono/repo (sem token "
                               "na URL)."),
                    "steps": steps}
        try:
            r = subprocess.run(["git", "ls-remote", repo_url],
                               capture_output=True, text=True, timeout=20,
                               env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            if r.returncode != 0:
                return {"connected": False, "method": method,
                        "detail": "GitHub OK, mas o repositório não responde: "
                                  + _redact(repo_url),
                        "steps": steps}
        except Exception as e:
            return {"connected": False, "method": method,
                    "detail": f"GitHub OK, mas não foi possível alcançar o repositório: {e}",
                    "steps": steps}
    return {"connected": True, "method": method, "detail": detail, "steps": []}


def _git_env():
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0",
               GIT_SSH_COMMAND="ssh -o BatchMode=yes "
               "-o StrictHostKeyChecking=accept-new")
    return env


def publish_station(station: dict, kind: str, api_base_url: str,
                    timeout: int = 180) -> dict:
    """Renderiza e empurra para o repositório GitHub da estação com o git
    da VPS. Retorna {ok, message, commit?}. Só funciona com o GitHub
    conectado (ver github_status)."""
    kind = _check_kind(kind)
    short = _safe_short(station["short_name"])
    site = get_station_site(station["id"])
    repo_url = (site.get(f"repo_url_{kind}") or "").strip()
    if not repo_url:
        return {"ok": False,
                "message": f"Repositório do {kind} não configurado (aba Site e App)."}
    if not _valid_repo_url(repo_url):
        return {"ok": False,
                "message": ("URL de repositório inválida: use "
                            "https://github.com/dono/repo ou "
                            "git@github.com:dono/repo (sem token na URL).")}
    if not repo_url.startswith("file://"):
        status = github_status(repo_url)
        if not status["connected"]:
            return {"ok": False,
                    "message": "GitHub não conectado: " + status["detail"]}
    try:
        rendered = render_station(station, kind, api_base_url)
    except Exception as e:
        return {"ok": False, "message": f"render falhou: {_redact(e)}"}
    repo = repo_dir(short, kind)
    env = _git_env()
    try:
        if not (repo / ".git").exists():
            repo.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=env,
                           capture_output=True, text=True, timeout=30)
            subprocess.run(["git", "-C", str(repo), "config", "user.name",
                            "Troço Rádios"], env=env, capture_output=True,
                           text=True, timeout=30)
            subprocess.run(["git", "-C", str(repo), "config", "user.email",
                            "painel@localhost"], env=env,
                           capture_output=True, text=True, timeout=30)
        r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                           env=env, capture_output=True, text=True, timeout=30)
        if r.returncode != 0 or r.stdout.strip() != repo_url:
            subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"],
                           env=env, capture_output=True, text=True, timeout=30)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                            repo_url], env=env, capture_output=True,
                           text=True, timeout=30)
        # copia os arquivos renderizados (sem o .git do repo de trabalho)
        for item in repo.iterdir():
            if item.name == ".git":
                continue
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        shutil.copytree(rendered, repo, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(
                            "node_modules", "dist", "build", ".git",
                            ".gradle", "__pycache__"))
        subprocess.run(["git", "-C", str(repo), "add", "-A"], env=env,
                       capture_output=True, text=True, timeout=60)
        r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                           env=env, capture_output=True, text=True, timeout=30)
        commit = None
        changed = bool(r.stdout.strip())
        if changed:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            subprocess.run(["git", "-C", str(repo), "commit", "-m",
                            f"Publicar {kind} {short} ({stamp})"], env=env,
                           capture_output=True, text=True, timeout=60)
            r = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                               env=env, capture_output=True, text=True, timeout=30)
            commit = r.stdout.strip()
        # O push acontece mesmo sem mudanças: se o repo remoto foi
        # recriado (ou nunca recebeu o commit), o "sem mudanças" não
        # pode deixar o remoto vazio. Sem nada a enviar, é um no-op.
        r = subprocess.run(["git", "-C", str(repo), "push", "origin", "main"],
                           env=env, capture_output=True, text=True,
                           timeout=timeout)
        if r.returncode != 0:
            err = _redact((r.stderr or r.stdout or "").strip()[-1000:])
            upsert_station_site(station["id"], {
                "last_publish_status": "error",
                "last_publish_message": f"push falhou: {err}",
            })
            return {"ok": False, "message": f"push falhou: {err}"}
        if not changed:
            upsert_station_site(station["id"], {
                "last_publish_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "last_publish_status": "ok",
                "last_publish_message": "Sem mudanças desde a última publicação.",
            })
            return {"ok": True, "message": "Sem mudanças desde a última publicação."}
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "publicação passou do tempo limite"}
    except Exception as e:
        return {"ok": False, "message": f"publicação falhou: {_redact(e)}"}
    upsert_station_site(station["id"], {
        "last_publish_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "last_publish_status": "ok",
        "last_publish_message": f"{kind} publicado ({commit[:7] if commit else ''}).",
    })
    return {"ok": True, "message": f"{kind.capitalize()} publicado no GitHub.",
            "commit": commit}


# ------------------------- visitantes / presença (API pública) -------------------------

def visitors_stats(station_id: int) -> dict:
    """{totalPageviews, onlineCount, flags} para o site da estação."""
    conn = get_conn()
    total = conn.execute(
        "SELECT COALESCE(SUM(views), 0) t FROM site_visits WHERE station_id=?",
        (station_id,)).fetchone()["t"]
    flags = conn.execute(
        "SELECT country_code, country_name, SUM(views) v FROM site_visits"
        " WHERE station_id=? GROUP BY country_code, country_name"
        " ORDER BY v DESC LIMIT 20", (station_id,)).fetchall()
    now_ms = int(time.time() * 1000)
    online = conn.execute(
        "SELECT COUNT(*) c FROM site_presence WHERE station_id=?"
        " AND last_active > ?", (station_id, now_ms - 45000)).fetchone()["c"]
    conn.close()
    return {
        "totalPageviews": int(total or 0),
        "onlineCount": int(online or 0),
        "flags": [{"code": f["country_code"], "name": f["country_name"],
                   "views": int(f["v"])} for f in flags],
    }


def record_site_visit(station_id: int, session_id: str, country: dict) -> dict:
    """Conta 1 visita por sessão+dia (dedupe). Retorna visitorsStats."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO site_visit_dedupe (session_id, station_id, day)"
            " VALUES (?,?,?)", (session_id, station_id, today))
        if conn.execute("SELECT changes()").fetchone()[0]:
            conn.execute(
                "INSERT INTO site_visits (station_id, day, country_code, country_name, views)"
                " VALUES (?,?,?,?,1) ON CONFLICT(station_id, day, country_code)"
                " DO UPDATE SET views = views + 1",
                (station_id, today, country.get("code") or "BR",
                 country.get("name") or "Brasil"))
        conn.commit()
    finally:
        conn.close()
    return visitors_stats(station_id)


def record_site_presence(station_id: int, session_id: str) -> dict:
    """Marca a sessão como online agora; limpa as antigas (>5 min)."""
    now_ms = int(time.time() * 1000)
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO site_presence (session_id, station_id, last_active)"
            " VALUES (?,?,?) ON CONFLICT(session_id, station_id)"
            " DO UPDATE SET last_active=excluded.last_active",
            (session_id, station_id, now_ms))
        conn.execute("DELETE FROM site_presence WHERE last_active < ?",
                     (now_ms - 300000,))
        conn.commit()
    finally:
        conn.close()
    return visitors_stats(station_id)


def presence_rows(station_id: int):
    """Linhas de presença recentes: [{session_id, last_active}]."""
    now_ms = int(time.time() * 1000)
    conn = get_conn()
    rows = conn.execute(
        "SELECT session_id, last_active FROM site_presence"
        " WHERE station_id=? AND last_active > ?",
        (station_id, now_ms - 300000)).fetchall()
    conn.close()
    # O session_id cru é o identificador do visitante; a API pública
    # só precisa contar/distinguir, então sai um hash estável dele.
    return [{"session_id": hashlib.sha256(
                str(r["session_id"]).encode()).hexdigest()[:16],
             "last_active": r["last_active"]}
            for r in rows]
