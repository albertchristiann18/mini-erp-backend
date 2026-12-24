#!/bin/sh

if [ "$POSTGRES_USER" = "$DB_USER" ]; then
    echo 'DB_USER must not be the database admin user.' >&2
    exit 1
fi

if [ "$POSTGRES_PASSWORD" = "$DB_PASSWORD" ]; then
    echo 'Use different POSTGRES_PASSWORD and DB_PASSWORD values.' >&2
    exit 1
fi

psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_user DB_USER
\getenv app_password DB_PASSWORD
\getenv app_db POSTGRES_DB
BEGIN;
CREATE ROLE :"app_user" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
ALTER DATABASE :"app_db" OWNER TO :"app_user";
COMMIT;
SQL
