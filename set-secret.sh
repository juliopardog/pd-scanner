#!/usr/bin/env bash
# Usage: ./set-secret.sh NAME   -> asks for the value (hidden) and saves NAME=value in .env
set -euo pipefail
name="${1:?usage: set-secret.sh NAME}"
[[ "$name" =~ ^[A-Z][A-Z0-9_]*$ ]] || { echo "bad name"; exit 1; }
cd "$(dirname "$0")"
read -rsp "Paste the value for $name (typing is hidden), then press Enter: " val; echo
val="${val//[$'\r\n']/}"
[[ -n "$val" ]] || { echo "Nothing entered; .env not changed."; exit 1; }
[[ "$val" != *"'"* ]] || { echo "Value contains a single quote; not supported."; exit 1; }
cp .env .env.bak-$(date +%Y%m%d%H%M%S)
grep -v "^$name=" .env > .env.tmp || true
printf "%s='%s'\n" "$name" "$val" >> .env.tmp
mv .env.tmp .env && chmod 600 .env
echo "Saved $name to ~/sam-scanner/.env (${#val} characters)."
