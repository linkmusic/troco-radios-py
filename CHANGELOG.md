# Changelog

## 2.2.0 — primeira versão estável

Release fechada acima da versão de trabalho 2.1.13, reunindo
2.1.1–2.1.13, provado ao vivo na Troço FM (Azure) desde
2026-12-18:

- Bloco sequencial inteiro na ordem (programa numerado e
  intervalo comercial), sem varredura, sem vinheta/Hora Certa
  no meio; redefinir fila só ao reiniciar a transmissão.
- Intervalos por minuto (:18/:38/:58) sem janela: não vazam
  antes nem depois de programa agendado.
- Hora Certa integrada no painel (diferencial), inteira, sem
  corte; vinheta sem loop com fila morta.
- Player sem delay de metadado; filtro All da mídia; botão de
  ouvir em mídia e episódio de podcast (inclusive migrados).
- 20 idiomas, ajuda própria, instalação em 1 comando, roda em
  1 CPU / 300 MB para uma estação.

## 2.1.4 — ouvir episódio migrado e item remoto da fila

- Episódio de podcast migrado (caminho gravado de outra máquina)
  volta a tocar/baixar no painel e na página pública: o arquivo é
  resolvido pelo nome na pasta de podcasts da estação, igual às
  mídias migradas. Arte do episódio idem.
- Fila da playlist: item de URL remota (sem media_id) não gera
  mais link de ouvir quebrado (/api/media/None/play); o play é a
  própria URL remota.

## 2.1.1 — bloco sequencial inteiro e fim da varredura

- Bloco sequencial de mídia (merge ou loop_once agendado, ex.:
  intervalo comercial e programa numerado) toca o bloco INTEIRO,
  na ordem, a partir do início em cada janela — pelo voltamos,
  sem começar rotacionado mesmo se o bloco anterior parou no
  meio. Vinheta e Hora Certa não intercalam dentro do bloco, a
  fila pré-preenchida nasce com o bloco na ordem e o bloco não
  interrompe a música que está tocando: entra na próxima troca
  natural. backend_options "merge" em texto puro agora vale.
- "Redefinir fila" do agendamento (reset_queue/reset_nested) só
  vale ao REINICIAR a transmissão, nunca a cada janela/programa:
  não limpa a fila nem interrompe a música na virada do horário.
- Fim da varredura que quebrou o Troço Night de 2026-12-18 23h
  (1.521 peças em ~1 min no histórico, programa sem tocar):
  interrupt de duas playlists ativas não se alterna mais
  interrompendo a cada poucos chunks; caminho de mídia gravado
  de outra máquina resolve pelo nome na pasta da estação também
  na escolha direta da playlist; histórico/No Ar só registram
  quando o áudio sai de verdade; peça que não toca sai da
  rotação por 10 min e falhas seguidas ganham ritmo de silêncio
  em vez de girar varrendo a programação.

## 2.1.0 — release beta consolidada

- Release fechada com número maior que a versão normal de trabalho
  (2.0.167): reúne tudo desde a v2.0.153 — login sem erro cru,
  fusos no formato oficial, sem Web Hooks, player mais rápido,
  encoders de qualidade em qualquer formato, aba Atualizações
  funcional com escolha release/versão atual e download do canal
  escolhido, velocidade real das interfaces de rede, podcasts da
  playlist com fuso de publicação, metadados ICY no stream e
  chave de API com X-API-Key.
- Daqui em diante: a versão normal continua 2.1.1, 2.1.2... e a
  próxima release fechada sobe o degrau (2.2.0).

## 2.0.167 — atualização baixa do canal escolhido

- "Atualizar via Web" baixa a release publicada se a escolha for
  release, ou a versão atual da main se a escolha for a atual
  (antes baixava sempre a main, ignorando a escolha).

## 2.0.166 — você escolhe: release ou versão atual

- A verificação de atualização consulta o GitHub e compara as
  versões de verdade. Na tela de atualizações a pessoa escolhe
  entre a release publicada e a versão atual do GitHub (com aviso
  de que a atual pode ter bugs por não ser a release fechada),
  mostrando o número das duas.

## 2.0.165 — chave de API funciona (X-API-Key)

- A autenticação agora aceita o cabeçalho X-API-Key, como a API do
  AzuraCast oficial: a chave gerada no painel era ignorada e só
  Bearer/cookie funcionavam.

## 2.0.164 — metadados ICY no stream (player)

- O stream agora manda metadado ICY (StreamTitle artista - música)
  a cada 16 KB para quem pede Icy-MetaData, igual ao Icecast oficial:
  app, VLC e portais mostram o título certo em vez de vazio/errado.
  Cabeçalhos icy-metaint, icy-name e icy-br incluídos.

## 2.0.163 — podcasts: episódios da playlist e fuso de publicação

- Podcast com fonte playlist + publicação automática agora gera os
  episódios a partir das mídias da playlist (antes mostrava zero
  episódios para sempre), sem duplicar e sem apagar a mídia da
  estação ao excluir o episódio automático.
- Data de publicação comparada na hora local da estação (antes era
  UTC do servidor: episódio recém-publicado sumia e futuro podia
  aparecer antes da hora) no feed, na página pública e nos downloads.
- Link público do podcast corrigido (/podcast/, não /podcasts/).

## 2.0.162 — rede de verdade + atualização automática

- Interfaces de Rede mostram a velocidade real (bytes/s entre
  chamadas), não o total acumulado.
- Opção "Atualização automática" na aba Atualizar: uma vez por
  dia, havendo versão nova, atualiza e reinicia sozinho.

## 2.0.161 — aba Atualizar funcional

- "Verificar atualizações" enxerga as pre-releases (beta) e
  "Atualizar via Web" baixa a versão nova do GitHub, troca o
  código preservando dados/.env e reinicia o painel sozinho.

## 2.0.160 — OGG, Opus e HLS em qualidade

- OGG com libvorbis (antes o vorbis nativo fraco do ffmpeg),
  Opus com libopus em modo audio/VBR e HLS com AAC twoloop, em
  qualquer ponto de montagem.

## 2.0.159 — MP3 também em qualidade

- MP3 com `compression_level 2` (antes 7, modo rápido) em todos
  os mounts, igual ao AAC da 2.0.158: qualidade em qualquer ponto
  de montagem, padrão ou secundário.

## 2.0.158 — AAC com qualidade de verdade

- Codificador AAC no modo `twoloop` (antes `fast`, o mais fraco):
  mesmo bitrate, som muito melhor — AAC 64 kbps comparável ao do
  AzuraCast oficial.

## 2.0.157 — player começa mais rápido

- Rajada inicial do stream calculada por bytes (8 s de áudio de
  verdade), não por número de pedaços: em AAC 64 kbps ela vinha
  curta e o player demorava ~4 s para sair som.

## 2.0.156 — sem Web Hooks

- Web Hooks removidos do painel e da lógica (aba, endpoints CRUD/
  teste, disparos e permissão). Tabela antiga e backup continuam
  compatíveis; nada lê nem dispara webhook. O envio de e-mail de
  teste do admin continua igual.

## 2.0.155 — fusos com UTC na frente

- Lista de fusos no formato do oficial: "(UTC-03:00)
  America/Sao_Paulo", "(UTC+01:00) Europe/Berlin", ordenada pelo
  deslocamento, incluindo Etc/GMT+ e Etc/GMT-.

## 2.0.154 — login aceita JSON

- POST /login aceita formulário e JSON; campo faltando volta para
  a tela de login com aviso (antes mostrava erro cru
  `{"detail":[{"type":"missing",...}]}`).

## 2.0.153 — ajuda própria nos 20 idiomas

- Ajuda/Documentação não vai mais para o site oficial: documentação
  própria, adaptada da estrutura oficial para este painel (sem o
  que ele não tem), nos 20 idiomas, no idioma do painel.

## 2.0.152 — sem software de terceiros + fusos do oficial

- Lista de fusos horários igual à do AzuraCast oficial (só fusos
  IANA canônicos + Etc/UTC, sem duplicados nem nomes internos),
  no painel e na tela de instalação.

- Removidos do painel e da lógica: Shoutcast 2 DNAS, Rocket
  Streaming Audio Server (RSAS), Stereo Tool e o banco de IP
  MaxMind GeoLite (endpoints, flags `is*Installed` falsas, método
  de pós-processamento, leitura `.mmdb` e dependência `maxminddb`).
  A localização do ouvinte segue pela consulta pública ip-api.
  Protocolo Shoutcast de encoder/DJ e relays continua igual.
- Removidos também "Enviar Configuração do Stereo Tool" (upload
  do `.sts`) e o "Arquivo Fallback Personalizado" (endpoints e uso
  no motor; estação sem música fica em silêncio, sem arquivo
  personalizado).
- `frontend/hide-fields.js` restaurado (crossfade/AutoCue/
  ReplayGain/pós-processamento fora do painel, helper de 2FA) e
  escondendo menu/cards de software de terceiros.

## 2.0.151 — Ajuda/Documentação igual ao oficial

- A aba Ajuda/Documentação abre a documentação oficial do
  AzuraCast (`azuracast.com/docs`), nos mesmos caminhos, como no
  painel oficial.

## 2.0.150 — atualizador do instalador

- Rodar o instalador de novo (atualização) falhava com "dubious
  ownership" do Git. Corrigido: clone sem `.git` e Git com
  `safe.directory`.

## 2.0.149 — ajuda/documentação de volta

- `app/docs_pt.html` tinha ficado fora do repositório aberto e a
  aba Ajuda/Documentação (`/docs`) dava erro 500. Arquivo
  restaurado; ajuda abre em qualquer idioma da interface.

## 2.0.148 — tela de instalação igual ao oficial

- Primeiro acesso abre `/setup`: a pessoa escolhe e-mail e senha
  de administrador e já cria a primeira rádio, como no AzuraCast
  oficial. Sem conta nem senha padrão; o instalador não gera mais
  senha. (`TROCO_ADMIN_EMAIL`/`TROCO_ADMIN_PASSWORD` continuam
  valendo para instalação automatizada.)
- Textos da tela de instalação nos 20 idiomas.

## 2.0.147 — 100% das mensagens traduzidas

- Todas as 230 mensagens conhecidas da API (erros, pop-ups e
  modelos com variáveis) traduzidas nos 20 idiomas do AzuraCast
  oficial, sem cair no inglês.
- Traduções em `app/translations/<locale>.json`, carregadas sob
  demanda para não pesar na RAM.

## 2.0.146 — mensagens da API no idioma do usuário

- Erros e pop-ups da API agora saem no idioma escolhido:
  inglês e espanhol com todas as mensagens conhecidas traduzidas;
  os demais idiomas com as mensagens centrais (permissão, não
  encontrado, inválido etc.) e o restante em inglês.
- O idioma vem da preferência do usuário logado ou, para
  visitantes, de `?lang=`, cookie ou navegador.
- Página de erro do navegador também traduzida.

## 2.0.145 — todos os idiomas do AzuraCast oficial

- Interface nos **20 idiomas** do AzuraCast oficial: português
  (Brasil e Portugal), inglês, espanhol, alemão, francês, italiano,
  neerlandês, polonês, tcheco, grego, húngaro, norueguês, sueco,
  turco, russo, ucraniano, japonês, coreano e chinês simplificado.
- Seletor de idioma no login com todos eles; preferência por
  usuário no painel e páginas públicas no idioma do visitante.

## 2.0.144 — inglês e espanhol

- Interface em **português, inglês e espanhol**: seletor de idioma
  no login, preferência por usuário no painel (Perfil) e páginas
  públicas seguindo o idioma do visitante.
- Detecção automática pelo navegador (`Accept-Language`), escolha
  manual com `?lang=en` / `?lang=es` / `?lang=pt` (gravada em
  cookie) e idioma padrão da instância com `TROCO_LOCALE=en_US`
  ou `es_ES` no `.env`/instalador.
- Mensagens de erro do login e títulos das páginas públicas
  traduzidos nos três idiomas.

## 2.0.143 — open source beta

- Primeira publicação open source em repositório novo e limpo, sem
  banco, mídia, backups, logs, credenciais ou templates de clientes.
- Licença GNU AGPL-3.0 e `NOTICE` com atribuição ao AzuraCast.
- Instalador Ubuntu/Debian com systemd (`install.sh`) e senha inicial
  gerada na instalação; sem senha padrão conhecida.
- Túnel Cloudflare desligado por padrão (opt-in com
  `ENABLE_TUNNEL=1`).
- README em português e resumo em inglês, `SECURITY.md`,
  `CONTRIBUTING.md` e CI com smoke test de instalação limpa.
- Mapa de ouvintes vira download opcional
  (`scripts/fetch_maps.sh`), fora do repositório.
