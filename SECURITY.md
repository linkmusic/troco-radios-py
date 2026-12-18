# Segurança

O Troço Rádios Py está em **beta**. Só a versão mais recente da
branch `main` recebe correções de segurança.

## Reportar vulnerabilidade

Não abra issue pública com exploit, credenciais ou dados de uma
instalação real. Use o canal privado de vulnerabilidades do GitHub
(Security → Report a vulnerability) neste repositório; se ele não
estiver disponível, contate o mantenedor pelo perfil do GitHub sem
enviar senhas, tokens ou backups.

Inclua: versão (`version.json`), sistema operacional, passos para
reproduzir com dados fictícios e o impacto observado.

## Boas práticas de instalação

- Troque a senha do administrador no primeiro acesso.
- Exponha o painel somente atrás de HTTPS.
- Nunca versione `data/`, `.env`, backups ou tokens de túnel.
- Mantenha o túnel Cloudflare desligado (`ENABLE_TUNNEL=0`) se você
  não precisa dele.
- Faça backup de `data/` antes de atualizar e guarde cópia fora do
  servidor.
