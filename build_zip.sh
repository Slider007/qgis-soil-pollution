#!/bin/sh
# Собирает dist/soil_pollution-<версия>.zip для «Модули → Установить из ZIP».
set -e
cd "$(dirname "$0")"
VERSION=$(sed -n 's/^version=//p' soil_pollution/metadata.txt)
mkdir -p dist
ZIP="dist/soil_pollution-$VERSION.zip"
rm -f "$ZIP"
zip -qr "$ZIP" soil_pollution -x '*__pycache__*' '*.pyc' '*.DS_Store'
echo "$ZIP"
