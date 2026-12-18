# Modelos locais de site/app (opcional)

Os modelos de site/app de estações reais **não acompanham** este
repositório, porque contêm identidade, textos e links dos seus
donos. O painel funciona sem eles; a aba Site e App apenas não terá
modelos para escolher.

Para usar os seus, coloque cada modelo numa pasta aqui dentro com um
`template.json`, por exemplo:

```json
{
  "id": "meu-modelo",
  "kind": "site",
  "name": "Meu modelo de site",
  "notes": "Descrição curta do modelo."
}
```

`kind` é `site` ou `app`. Pastas dentro de `templates/` são
ignoradas pelo Git (exceto este README), então seu conteúdo local
não é publicado por acidente. Só redistribua modelos que você tem
direito de licenciar sob a AGPL-3.0.
