#!/bin/sh

if [ "$POSTGRES_PASSWORD" = "$APP_DB_PASSWORD" ]; then
    echo 'Use different POSTGRES_PASSWORD and APP_DB_PASSWORD values.' >&2
    exit 1
fi

psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password APP_DB_PASSWORD
BEGIN;
CREATE ROLE mini_erp LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
ALTER DATABASE mini_erp OWNER TO mini_erp;
COMMIT;
SQL
