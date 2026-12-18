#!/bin/bash
# Baixa os assets do mapa da página de Ouvintes (Protomaps) — 45 MB de mapa
# + 15 MB de fontes/sprites. Idempotente: pula o que já existe.
# Uso: bash scripts/fetch_maps.sh   (a partir da raiz do projeto)
set -e
cd "$(dirname "$0")/.."
MAPS_DIR="frontend/maps"
mkdir -p "$MAPS_DIR/assets"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

if [ ! -s "$MAPS_DIR/basemap.pmtiles" ]; then
    echo "== baixando go-pmtiles 1.31.2 =="
    curl -sL --max-time 120 -o "$TMP/pmtiles.tar.gz" \
        "https://github.com/protomaps/go-pmtiles/releases/download/v1.31.2/go-pmtiles_1.31.2_Linux_x86_64.tar.gz"
    tar -xzf "$TMP/pmtiles.tar.gz" -C "$TMP" pmtiles
    echo "== extraindo mapa-múndi (maxzoom 6, ~45 MB) =="
    DAY=$(date -u +%Y%m%d)
    "$TMP/pmtiles" extract "https://build.protomaps.com/${DAY}.pmtiles" \
        "$MAPS_DIR/basemap.pmtiles" --maxzoom=6
else
    echo "basemap.pmtiles já existe, pulando"
fi

if [ ! -d "$MAPS_DIR/assets/sprites" ]; then
    echo "== baixando fontes/sprites do mapa =="
    curl -sL --max-time 120 -o "$TMP/basemaps-assets.tar.gz" \
        "https://github.com/protomaps/basemaps-assets/archive/028c18f713baecad011301ff7a69acc39bcc2ae7.tar.gz"
    tar -xzf "$TMP/basemaps-assets.tar.gz" --strip-components=1 -C "$MAPS_DIR/assets" \
        "basemaps-assets-028c18f713baecad011301ff7a69acc39bcc2ae7/fonts" \
        "basemaps-assets-028c18f713baecad011301ff7a69acc39bcc2ae7/sprites"
else
    echo "assets do mapa já existem, pulando"
fi

ls -la "$MAPS_DIR" "$MAPS_DIR/assets"
du -sh "$MAPS_DIR"
echo OK
