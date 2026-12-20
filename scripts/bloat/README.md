# moto_reversible_bloat (optional)

Reversible systemless whiteout of a few stock dirs (`.replace` files under the
module's `system/...` tree). **Leave `3c_devicemanagement` visible** — the Moto
updater chain wants it. Everything else (debloat) is plain `pm disable-user`.
