#!/usr/bin/env bash
# Create .env from .env.example with generated passwords (Elasticsearch, MariaDB root and app).
# Re-run on an existing .env: only adds the MariaDB variables it lacks and moves a default
# SQLite DATABASE_URL to MariaDB; every other line is left alone.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
env_file="${root}/.env"
# URL-safe passwords (A-Z a-z 0-9 - _).
gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }

if [[ ! -e "${env_file}" ]]; then
  read -r es_pw root_pw app_pw < <(python3 -c 'import secrets; print(*(secrets.token_urlsafe(24) for _ in range(3)))')
  umask 077
  sed -e "s|^ELASTIC_PASSWORD=.*|ELASTIC_PASSWORD=${es_pw}|" \
      -e "s|^ELASTICSEARCH_PASSWORD=.*|ELASTICSEARCH_PASSWORD=${es_pw}|" \
      -e "s|^MARIADB_ROOT_PASSWORD=.*|MARIADB_ROOT_PASSWORD=${root_pw}|" \
      -e "s|^MARIADB_PASSWORD=.*|MARIADB_PASSWORD=${app_pw}|" \
      "${root}/.env.example" > "${env_file}"
  echo "Created .env (mode 600) with generated Elasticsearch and MariaDB passwords."
  exit 0
fi

echo ".env exists: adding only what is missing."
if [[ -n "$(tail -c 1 "${env_file}")" ]]; then echo >> "${env_file}"; fi
# ensure NAME VALUE: append NAME=VALUE unless .env already sets NAME.
ensure() {
  if ! grep -q "^$1=" "${env_file}"; then
    echo "$1=$2" >> "${env_file}"
    echo "Added $1."
  fi
}
ensure MARIADB_PORT 3306
ensure MARIADB_ROOT_PASSWORD "$(gen)"
ensure MARIADB_PASSWORD "$(gen)"

# The ${...} references are expanded by the core from the lines above, so the URL must come after
# them: the old default is deleted and the new line appended, not edited in place.
sqlite_default='DATABASE_URL=sqlite:///./aisearch.db'
if ! grep -q '^DATABASE_URL=' "${env_file}" || grep -qxF "${sqlite_default}" "${env_file}"; then
  tmp="$(mktemp)"
  trap 'rm -f "${tmp}"' EXIT
  grep -vxF "${sqlite_default}" "${env_file}" > "${tmp}" || true   # no match left is not an error
  cat "${tmp}" > "${env_file}"                                     # in place: keeps the file's mode
  echo 'DATABASE_URL=mysql+pymysql://aisearch:${MARIADB_PASSWORD}@127.0.0.1:${MARIADB_PORT}/aisearch?charset=utf8mb4' >> "${env_file}"
  echo "DATABASE_URL now points at the local MariaDB. Tenants in core/aisearch.db are not migrated (core/README.md)."
fi
chmod 600 "${env_file}"
