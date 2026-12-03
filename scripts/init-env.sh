#!/usr/bin/env bash
# Create .env from .env.example with a generated Elasticsearch password.
# Safe to re-run: leaves an existing .env alone.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -e "${root}/.env" ]]; then
  echo ".env already exists; leaving it alone." >&2
  exit 0
fi
password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
umask 077
sed -e "s|^ELASTIC_PASSWORD=.*|ELASTIC_PASSWORD=${password}|" \
    -e "s|^ELASTICSEARCH_PASSWORD=.*|ELASTICSEARCH_PASSWORD=${password}|" \
    "${root}/.env.example" > "${root}/.env"
echo "Created .env (mode 600) with a generated Elasticsearch password."
