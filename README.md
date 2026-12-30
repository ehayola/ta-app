# TA Generator
Live at https://ta.omar.name.ng. Python (FastAPI) app in `app/`. Makes gridded Target Areas with the GTS Gridded TA SOP (12 steps, `app/generate_ta.py`).

- Server folder: `/data/apps/omar/ta-app` (private server), container `omar-ta`
- Not in git: map data (`/data/apps/omar/ta-data`) and the database password (`/data/apps/omar/ta-secrets`)
- `db/create_ta_app_role.sh` makes the database login on the server

## Settlements: MLoS checkouts only
The app reads the eHA MLoS checkouts in `/data/apps/omar/ta-data/checkouts`, the same files as Boundary Manager. There is no upload.

To use a newer checkout, copy the file there with the same kind of name: `ad_mlos_checkout_30122026.sqlite` (state code, then day, month, year). The newest date for each state is used at once; no restart is needed. Copy it under another name first and rename it when it is complete. Do not remove an old file while a run is going.
