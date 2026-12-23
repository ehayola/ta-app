#!/bin/sh
# Creates the database login the TA Generator uses to read boundaries/MLoS and save TA runs in omar_data.
# The password is generated on the server, stored only in a file readable by the TA container, and never printed.
# Run on the server:  sh create_ta_app_role.sh
set -e
SECRET_DIR=/data/apps/omar/ta-secrets
sudo mkdir -p "$SECRET_DIR"
if ! sudo test -s "$SECRET_DIR/db_password"; then
  openssl rand -hex 24 | sudo tee "$SECRET_DIR/db_password" >/dev/null
fi
sudo chown -R 1000:1000 "$SECRET_DIR"; sudo chmod 700 "$SECRET_DIR"; sudo chmod 400 "$SECRET_DIR/db_password"

# line 1 of stdin = password (read by sh), the rest = SQL (read by psql); nothing lands on disk or in ps output
{ sudo head -n1 "$SECRET_DIR/db_password"; cat <<'SQL'
select 'create role ta_app login' where not exists (select 1 from pg_roles where rolname = 'ta_app') \gexec
alter role ta_app login password :'pw';
grant connect on database omar_data to ta_app;
grant usage on schema spatial, core, registry, ta to ta_app;
grant select on spatial.grid3_ward_v4_0, spatial.grid3_lga_2020, spatial.grid3_state_2020, spatial.source_manifest to ta_app;
grant select on core.settlement, core.settlement_version, core.ward, core.lga, core.state, registry.source_file to ta_app;
grant select, insert on ta.run, ta.settlement_area, ta.grid_cell to ta_app;
SQL
} | docker exec -i omar-postgis sh -c 'read -r PW; exec psql -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d omar_data -v pw="$PW"'

docker network connect omar-data omar-ta 2>/dev/null || true
echo "ta_app ready; password stored in $SECRET_DIR/db_password (not shown)"
