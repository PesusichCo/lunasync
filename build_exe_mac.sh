#!/bin/bash
# Builds dist/LunaSync.exe (64-bit Windows) from a Mac or Linux box using
# Docker.  The image contains Windows Python + PyInstaller running under Wine,
# so no Windows machine is needed.  Docker Desktop must be running.
set -e
cd "$(dirname "$0")"
IMAGE=batonogov/pyinstaller-windows:latest
STAGE=$(mktemp -d)
cp lunasync.pyw "$STAGE/"
docker pull "$IMAGE"
docker run --rm -v "$STAGE:/src" "$IMAGE" \
  "pyinstaller --clean -y --onefile --windowed --name LunaSync --dist ./dist --workpath /tmp/build lunasync.pyw"
mkdir -p dist
cp "$STAGE/dist/LunaSync.exe" dist/LunaSync.exe
rm -rf "$STAGE"
echo
echo "Done: dist/LunaSync.exe"
