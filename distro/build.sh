#!/usr/bin/env bash
# Makes the files of a release, in dist/: Qubane's own Linux for WSL, the program alone for updates, and their checksums.
#   bash distro/build.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."
rm -rf dist && mkdir dist
tar czf dist/qubane.tar.gz --owner=0 --group=0 --exclude=__pycache__ --exclude=./dist --exclude=./.git --exclude=./.github --exclude=./docs --exclude=./tests --transform 's,^\.,qubane,' .
docker build ${BUILD_ARGS:-} --platform linux/amd64 -t qubane-distro -f distro/Dockerfile .
c="$(docker create qubane-distro)"; trap 'docker rm "$c" >/dev/null' EXIT
# WSL makes these itself at each start.
docker export "$c" | python3 distro/pack.py | gzip -9 > dist/qubane.wsl
(cd dist && sha256sum qubane.wsl qubane.tar.gz > SHA256SUMS && ls -la)
