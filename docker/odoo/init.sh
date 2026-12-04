#!/bin/bash
# First-boot setup for the local Odoo (run by the odoo-init service in docker-compose.yml).
# Creates the database with an Australian company, then installs Purchase, Inventory
# and Invoicing with the Australian chart of accounts and GST taxes. Idempotent.
set -euo pipefail

DB="${ODOO_DB:?}"
APPS=(purchase stock account l10n_au)

until pg_isready -q; do sleep 1; done

if psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '${DB}'" | grep -q 1; then
    echo "Database ${DB} already exists."
else
    echo "Creating database ${DB} (no demo data, company country AU)..."
    odoo db init "${DB}" --username "${ODOO_USER:?}" --password "${ODOO_PASSWORD:?}" --country AU
fi

missing=()
for app in "${APPS[@]}"; do
    state=$(psql -d "${DB}" -tAc "SELECT state FROM ir_module_module WHERE name = '${app}'")
    [[ "${state}" == "installed" ]] || missing+=("${app}")
done

if (( ${#missing[@]} )); then
    echo "Installing: ${missing[*]} (this takes a few minutes)..."
    odoo module install -d "${DB}" "${missing[@]}"
else
    echo "Apps already installed: ${APPS[*]}"
fi

echo "Odoo is ready."
