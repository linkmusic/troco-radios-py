# Troço Rádios Py

Painel de rádio web leve em **Python (FastAPI) + SQLite**, sem Docker,
sem MariaDB e sem Redis. A interface é baseada no frontend Vue do
[AzuraCast](https://www.azuracast.com/), com identidade Troço Rádios
(preto e laranja) e textos em português; o motor de transmissão,
AutoDJ, API e banco foram reescritos em Python para rodar em VPS
pequena.

> **Beta.** Use primeiro em ambiente de teste. Faça backup antes de
> migrar rádios reais e acompanhe os logs nas primeiras transmissões
> ao vivo. Este projeto **não é o AzuraCast oficial** e não é
> afiliado nem endossado pelo projeto AzuraCast.

[English summary](README.en.md)

## Capturas de tela

![Estação no ar](docs/screenshots/station.png)

![Painel](docs/screenshots/dashboard.png)

| Login | Player público |
|---|---|
| ![Login](docs/screenshots/login.png) | ![Player público](docs/screenshots/public-player.png) |

## O que tem

- Multi-estação: mídia, playlists (rotação, agendada, uma vez por
  hora, pedidos, vinhetas), AutoDJ com FFmpeg, fila e “a seguir”.
- Ao vivo: encoder Icecast/Shoutcast (BUTT, Mixxx etc.), DJs/streamers
  com agenda, WebDJ no navegador e gravação opcional.
- Mounts MP3/AAC, HLS, relays remotos, páginas públicas, player,
  histórico, pedidos de música, podcasts e agenda.
- Usuários, funções/permissões, chaves de API, SFTP e
  relatórios de ouvintes.
- **Hora Certa integrada** (diferencial): o próprio painel gera a
  hora falada a cada minuto, no fuso de cada estação, sem script
  externo nem cron. Vozes centrais em `data/hora_certa/<voz>/`
  (formato ZaraRadio `HRSxx`/`MINxx`), playlist "Hora Certa" criada
  automaticamente em cada estação (a cada 2 músicas; o dono escolhe
  a voz), anúncio montado na hora de tocar nos formatos Completo,
  Curto, ZaraRadio ou Personalizado, e voz padrão gerada no
  servidor com espeak-ng para quem não tem arquivos de voz.
- Backup/restauração em formato compatível com o backup global do
  AzuraCast (`.zip`/`.tar.gz` com banco e mídia das estações).
- Site/app por estação a partir de modelos locais em `templates/`
  (modelos de clientes não acompanham este repositório; veja
  [`templates/README.md`](templates/README.md)).

## Requisitos

- Ubuntu 22.04/24.04 ou Debian 12 (instalador), ou qualquer Linux com
  Python **3.11+** para instalação manual.
- FFmpeg/ffprobe do sistema (recomendado).
- **Roda tranquilamente em VPS de 1 CPU e 300 MB de RAM** para uma
  rádio: em medição real, uma estação no ar usou cerca de 174 MB
  (pico de ~250 MB) e 15–30% de um núcleo. Para várias estações,
  muitos ouvintes ou folga em produção, 512 MB–1 GB é mais
  confortável. Disco conforme a mídia.

## Idiomas

Interface nos **20 idiomas do AzuraCast oficial** (português do
Brasil e de Portugal, inglês, espanhol, alemão, francês, italiano,
neerlandês, polonês, tcheco, grego, húngaro, norueguês, sueco,
turco, russo, ucraniano, japonês, coreano e chinês simplificado).
O idioma é detectado
pelo navegador, pode ser trocado no seletor da tela de login e na
preferência de cada usuário no painel (Perfil), e as páginas
públicas seguem o idioma do visitante. Para forçar o idioma padrão
da instância, defina `TROCO_LOCALE=en_US` ou `TROCO_LOCALE=es_ES`
no `.env` (ou passe a variável ao instalador).

## Instalação rápida (Ubuntu/Debian)

```bash
curl -fsSL https://raw.githubusercontent.com/linkmusic/troco-radios-py/main/install.sh | sudo bash
```

O instalador cria o usuário de serviço `troco-radios`, instala em
`/opt/troco-radios-py` e sobe o serviço systemd `troco-radios`.
No **primeiro acesso** pelo navegador, igual ao AzuraCast oficial,
abre a tela de instalação: você escolhe seu **e-mail e senha** de
administrador e já cria sua **primeira rádio**. Não existe conta
nem senha padrão.

Portas padrão:

| Porta | Uso |
|---:|---|
| 8000 | Painel, páginas públicas e streams HTTP (`PORT`) |
| 8001 | Encoder/DJ ao vivo |
| 2022 | SFTP de mídia (`TROCO_SFTP_PORT`) |

Coloque o painel atrás de HTTPS (Caddy, Nginx ou Cloudflare) antes de
expor para a internet. O túnel Cloudflare embutido é **desligado por
padrão** e só liga com `ENABLE_TUNNEL=1`.

## Instalação manual (desenvolvimento)

```bash
git clone https://github.com/linkmusic/troco-radios-py.git
cd troco-radios-py
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
TROCO_ADMIN_EMAIL=voce@exemplo.com \
TROCO_ADMIN_PASSWORD='troque-esta-senha' \
python3 main.py
```

Abra <http://localhost:8000> (redireciona para `/login`).

Sem `TROCO_ADMIN_PASSWORD`, o primeiro acesso abre a tela de
instalação (`/setup`), igual ao AzuraCast oficial: você escolhe
e-mail e senha de administrador e cria a primeira rádio.

## Configuração

Veja [`.env.example`](.env.example). Variáveis principais:

- `HOST`, `PORT` — endereço/porta do painel (padrão `0.0.0.0:8000`).
- `TROCO_ADMIN_EMAIL`, `TROCO_ADMIN_PASSWORD` — só na criação do
  primeiro administrador.
- `TROCO_SFTP_PORT` — porta SFTP (padrão `2022`).
- `ENABLE_TUNNEL=1` — liga o túnel Cloudflare opcional;
  `CLOUDFLARE_TUNNEL_TOKEN` para túnel nomeado.
- `TROCO_MAX_UPLOAD_MB`, `TROCO_STATION_QUOTA_GB` — limites opcionais.

Os dados ficam em `data/` (banco SQLite, mídia, backups, gravações).
**Nunca** versione `data/`, `.env` ou backups.

## Atualizar

Na instalação pelo `install.sh`, rode o instalador de novo: ele
atualiza o código, preserva `data/` e `.env`, reinstala dependências
e reinicia o serviço. Faça backup antes.

Manual: `git pull`, `pip install -r requirements.txt` e reinicie.

## Mapa de ouvintes (opcional)

O mapa base (Protomaps/OpenStreetMap, ~60 MB) não vem no
repositório. Para baixar:

```bash
bash scripts/fetch_maps.sh
```

## Testes

A bateria em `scripts/test_*.py` é de integração e espera um painel
rodando localmente com estações de teste. Defina
`TROCO_TEST_ADMIN_PASSWORD` com a senha do admin de teste; nenhuma
senha de teste fica gravada no código. A CI roda compilação e um
smoke test de instalação limpa (login + `/api/health`).

## Estrutura

```text
app/            Backend Python (FastAPI + SQLite)
frontend/       Interface Vue baseada no AzuraCast (bundle compilado)
docs/           Proveniência e reconstrução do frontend
scripts/        Instalação de mapas, importação e testes de integração
templates/      Modelos locais opcionais de site/app (não incluídos)
data/           Dados da instalação (criado ao rodar; fora do Git)
install.sh      Instalador Ubuntu/Debian + systemd
```

## Licença e créditos

Distribuído sob a **GNU AGPL-3.0** — veja [`LICENSE`](LICENSE) e
[`NOTICE`](NOTICE). A interface deriva do frontend do AzuraCast
(AGPL-3.0); as alterações estão em
[`docs/troco-radios-frontend.patch`](docs/troco-radios-frontend.patch)
e o passo a passo de reconstrução em
[`docs/troco-radios-frontend.md`](docs/troco-radios-frontend.md).

Contribuições: veja [`CONTRIBUTING.md`](CONTRIBUTING.md).
Vulnerabilidades: veja [`SECURITY.md`](SECURITY.md).
