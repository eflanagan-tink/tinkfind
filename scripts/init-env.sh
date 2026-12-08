#!/usr/bin/env bash
# Create .env from .env.example with generated passwords (Elasticsearch, and the
# MariaDB root and app users). Safe to re-run:
#   - no .env: creates it (mode 600);
#   - an existing .env: leaves every line alone, except that it appends the
#     MARIADB_* variables it lacks (with generated passwords), and switches
#     DATABASE_URL to MariaDB only when it is still the old SQLite default
#     (sqlite:///./aisearch.db) or absent. Anything else is never touched.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
env_file="${root}/.env"
sqlite_default='sqlite:///./aisearch.db'

# URL-safe (A-Z a-z 0-9 - _), so a password can sit inside DATABASE_URL unescaped.
gen() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }

# The value of NAME in .env (last assignment wins, like a shell), or nothing.
value_of() { { grep -E "^$1=" "${env_file}" || true; } | tail -n 1 | cut -d= -f2-; }
has() { grep -qE "^$1=" "${env_file}"; }

if [[ ! -e "${env_file}" ]]; then
  es_password="$(gen)"
  root_password="$(gen)"
  app_password="$(gen)"
  umask 077
  sed -e "s|^ELASTIC_PASSWORD=.*|ELASTIC_PASSWORD=${es_password}|" \
      -e "s|^ELASTICSEARCH_PASSWORD=.*|ELASTICSEARCH_PASSWORD=${es_password}|" \
      -e "s|^MARIADB_ROOT_PASSWORD=.*|MARIADB_ROOT_PASSWORD=${root_password}|" \
      -e "s|^MARIADB_PASSWORD=.*|MARIADB_PASSWORD=${app_password}|" \
      -e "s|^DATABASE_URL=\(mysql+pymysql://aisearch:\)[^@]*@|DATABASE_URL=\1${app_password}@|" \
      "${root}/.env.example" > "${env_file}"
  echo "Created .env (mode 600) with generated Elasticsearch and MariaDB passwords."
  exit 0
fi

changed=0
switched=0
# Appends go through >> so the file keeps its owner and mode.
if [[ -n "$(tail -c 1 "${env_file}")" ]]; then echo >> "${env_file}"; fi

if ! has MARIADB_PORT; then
  printf '\n# --- MariaDB (added by scripts/init-env.sh) ---\nMARIADB_PORT=3306\n' >> "${env_file}"
  changed=1
fi
if ! has MARIADB_ROOT_PASSWORD; then
  echo "MARIADB_ROOT_PASSWORD=$(gen)" >> "${env_file}"
  changed=1
fi
if ! has MARIADB_PASSWORD; then
  echo "MARIADB_PASSWORD=$(gen)" >> "${env_file}"
  changed=1
fi

current_url="$(value_of DATABASE_URL)"
if ! has DATABASE_URL || [[ "${current_url}" == "${sqlite_default}" ]]; then
  app_password="$(value_of MARIADB_PASSWORD)"
  port="$(value_of MARIADB_PORT)"
  if [[ "${app_password}" =~ ^[A-Za-z0-9_-]+$ && "${port}" =~ ^[0-9]+$ ]]; then
    url="mysql+pymysql://aisearch:${app_password}@127.0.0.1:${port}/aisearch?charset=utf8mb4"
    if has DATABASE_URL; then
      tmp="$(mktemp "${root}/.env.XXXXXX")"   # mode 600; copied over .env below to keep its inode and mode
      sed -e "s|^DATABASE_URL=.*|DATABASE_URL=${url}|" "${env_file}" > "${tmp}"
      cat "${tmp}" > "${env_file}"
      rm -f "${tmp}"
    else
      echo "DATABASE_URL=${url}" >> "${env_file}"
    fi
    echo "DATABASE_URL now points at the local MariaDB (it was the SQLite default)."
    changed=1
    switched=1
  else
    echo "DATABASE_URL left as SQLite: MARIADB_PASSWORD or MARIADB_PORT in .env is not URL-safe." >&2
    echo "Set it yourself: mysql+pymysql://aisearch:<MARIADB_PASSWORD>@127.0.0.1:<MARIADB_PORT>/aisearch?charset=utf8mb4" >&2
  fi
elif [[ "${current_url}" != mysql* ]]; then
  echo "DATABASE_URL is custom (not the SQLite default): left alone." >&2
fi

if (( changed )); then
  chmod 600 "${env_file}"
  echo "Updated .env (mode 600): added the missing MariaDB settings. Nothing else was changed."
  echo "Next: docker compose up -d."
  if (( switched )); then
    echo "Tenants and keys in core/aisearch.db are not migrated: recreate them (core/README.md)."
  fi
else
  echo ".env already has the MariaDB settings; leaving it alone."
fi
