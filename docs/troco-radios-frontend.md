# Frontend oficial — mudanças Troço Rádios (reproduzível)

O painel usa o frontend oficial do AzuraCast (Vue) com o motor Python.
As mudanças visuais e de tradução feitas no checkout oficial estão
preservadas aqui para reconstruir o bundle a partir de um checkout limpo.

## Arquivos

- `troco-radios-frontend.patch` — diff de todos os arquivos de texto
  alterados no checkout oficial (`../azuracast-oficial/`):
  - `frontend/scss/_variables.scss` — `$primary` azul `#1e88e5` → laranja `#ff6b00`
  - `frontend/scss/overrides/_header.scss` — cabeçalho em gradiente laranja
  - `frontend/scss/_root.scss` — fundo da página de login (imagem escura)
  - `frontend/components/Layout/DashboardLayout.vue` — marca `Troço Rádios`
  - `frontend/components/Common/PanelFooter.vue` — rodapé `Troço Rádios`
  - `frontend/components/Admin/Backups.vue` — restauração por upload (em vez
    do comando `azuracast:restore`, que não existe no motor leve)
  - `frontend/components/Stations/Streamers/ConnectionInfo.vue` — sem a
    dica "para alguns clientes, use a porta +1": no motor leve Icecast e
    Shoutcast usam a mesma porta do encoder (8001), a porta +1 não existe
  - `frontend/components/Stations/Streamers/EditModal.vue` — escopo de
    validação errado no código oficial: o modal coletava
    `"stations-playlists"` (copiado do modal de playlists) em vez de
    `"stations-streamers"`; depois de visitar a página de Playlists, o
    formulário de playlists (em branco, nome obrigatório) deixava o
    escopo inválido e o Salvar do DJ não enviava nada, sem erro
    (2026-12-09, teste do painel)
  - `frontend/components/Common/Audio/AudioPlayer.vue` — recuperação de
    trava do player do painel: o oficial só tentava de novo em erro de
    rede; agora tenta de novo também em erro de decodificação, recarrega
    se o tempo ficar mais de 6 s sem avançar (vigia), e em fim de stream
    ao vivo (duração infinita) tenta de novo em vez de desligar o player
    (2026-12-10, som travava mudo depois do ao vivo)
  - `frontend/components/Stations/Logs.vue` — cartão "Precisa de ajuda?"
    removido (por decisão do projeto); a lista de logs ocupa a largura toda
  - `frontend/components/Layout/DashboardLayout.vue` — menu Ajuda:
    "Documentação" abre `/docs` (guia do usuário em português, no
    próprio servidor) e "Ajuda" abre `/docs#solucao-de-problemas`
    (seção de solução de problemas do mesmo guia). Antes, `/docs` era
    o Swagger da API e "Ajuda" abria a documentação oficial em inglês
    (`docs.azuracast.com/help/troubleshooting/`); o Swagger agora fica
    em `/api/docs` (2026-12-10, por decisão do projeto)
  - `frontend/vendor/tanstack.ts` — `refetchInterval` padrão de 20 s
    (tudo atualiza sem recarregar a página)
  - `translations/pt_BR.UTF-8/translations.json` — 313 textos que faltavam
    em português + 69 valores com "AzuraCast" → "Troço Rádios" + 4 textos
    novos da restauração de backup
- `../frontend/img/troco-bg-dark.webp` — fundo escuro/laranja do login
  (copiar para `frontend/img/troco-bg-dark.webp` no checkout oficial
  antes do build; o `_root.scss` já aponta para ele)

## Páginas públicas e WebDJ (2026-12-10, commit 77eb701a)

As páginas públicas NÃO são mudança no frontend oficial: usam as entradas
Vue oficiais já presentes no bundle (`js/pages/Public/*`) e um shell
servido pelo motor Python (`app/public_pages.py`). O design próprio antigo
(`frontend/public.html` / `frontend/webdj.html`) não é mais servido.

- `/public/<apelido>` → FullPlayer (player, histórico, pedir música, .pls)
- `/public/<apelido>/history|ondemand|schedule|podcasts|requests` → as
  páginas oficiais correspondentes; `/public/<apelido>/embed` e
  `/embed/<apelido>` → EmbedPlayer; `/webdj/<apelido>` → WebDJ oficial
- O player lê o tocando agora em `/api/nowplaying/<apelido>` (poll de
  20 s, sem SSE) e o relógio em `/api/time` (já existia em routes.py)
- Listas (pedidos, sob demanda) no formato oficial com paginação:
  `GET /api/public/<apelido>/requests-list` e `.../ondemand-list`
  ({total, rows}); pedir música: `POST /api/station/{id}/request/{media_id}`
- Agenda: `GET /api/public/<apelido>/schedule-events` (FullCalendar,
  playlists + DJs, no fuso da estação)
- .pls/.m3u: `GET /public/<apelido>/playlist.pls|m3u`
- WebDJ oficial usa o protocolo webcast (@webcast.js/webcaster):
  WebSocket com subprotocolo "webcast", hello com usuário/senha do DJ e
  áudio WebM/Opus; endpoint `ws /ws/webdj/<apelido>` (autentica o DJ,
  FFmpeg Opus → MP3 128k → ao vivo) e metadados do DJ no Tocando agora
  (`set_live_metadata` em autodj.py). Não confundir com o `/ws/dj`
  próprio (token de uso único), que continua existindo.
- As entradas Vue são resolvidas pelo manifest do bundle (com reserva
  para os nomes do bundle v8), então um rebuild com novos hashes não
  quebra as páginas públicas.

## Reconstruir

```bash
# A partir da raiz deste repositório, com um checkout oficial ao lado:
#   ../azuracast-oficial (sparse: frontend/ + translations/)
TROCO_REPO="$PWD"
cd ../azuracast-oficial
git checkout -- .                   # volta ao oficial puro (opcional)
git apply "$TROCO_REPO/docs/troco-radios-frontend.patch"
cp "$TROCO_REPO/frontend/img/troco-bg-dark.webp" frontend/img/
npm ci
npm run build
# saída: web/static/vite_dist/
rm -rf "$TROCO_REPO/frontend/vite_dist"
cp -r web/static/vite_dist "$TROCO_REPO/frontend/vite_dist"
cd "$TROCO_REPO"
```

Depois do build, conferir os hashes novos em
`web/static/vite_dist/.vite/manifest.json` e atualizar as referências em
`./frontend/oficial/index.html` (Login) e
`./app/oficial.py` (Dashboard/Layout).
O CSS do Layout e o JS do Login/Dashboard mudam de hash a cada build;
o caminho do Dashboard pode ser na raiz do bundle ou em `assets/`
(ver o manifesto — já aconteceu dos dois jeitos).
