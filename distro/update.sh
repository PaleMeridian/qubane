#!/bin/sh
# Updates Qubane from a qubane.tar.gz. install.ps1 runs it in Qubane's own Linux: qubane-update FILE
set -e
cd ~ && rm -rf .update && mkdir .update
tar xzf "$1" -C .update
cd .update/qubane && bash install.sh
cd ~ && rm -rf .update
