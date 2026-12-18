# Changelog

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
