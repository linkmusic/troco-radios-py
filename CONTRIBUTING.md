# Contribuindo

Obrigado pelo interesse no Troço Rádios Py.

## Antes de abrir issue ou PR

- Procure issues existentes para não duplicar.
- Use somente dados fictícios: nada de senhas, tokens, backups,
  mídia, nomes/telefones de clientes ou endereços de instalações
  reais em issues, prints, testes ou commits.
- Descreva versão (`version.json`), sistema, Python, passos para
  reproduzir e o que você esperava.

## Desenvolvimento

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
TROCO_ADMIN_PASSWORD='senha-de-teste-local' python3 main.py
```

Verificações mínimas antes do PR:

```bash
python3 -m compileall -q app scripts main.py
bash -n install.sh scripts/fetch_maps.sh
```

Os testes em `scripts/test_*.py` são de integração: rodam contra um
painel local de teste e leem a senha de `TROCO_TEST_ADMIN_PASSWORD`.
Não grave senha de teste no código.

## Licença das contribuições

Ao contribuir, você concorda que sua contribuição será distribuída
sob a GNU AGPL-3.0, a licença deste projeto. Não envie código,
templates, imagens ou textos de terceiros sem direito de
redistribuí-los sob essa licença.
