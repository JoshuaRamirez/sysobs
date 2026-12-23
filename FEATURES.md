# sysobs features (v0.4.0)

## Recording

- `snapshot`: one normalized snapshot (host, volumes, power, host sample, disk
  io, interfaces, processes, per-process network, sockets, open files) into a
  star schema of CSVs; a light sample first.
- `watch`: the scheduled sampler; a light sample every tick, a full snapshot in
  a child when none is running.
- `procwatch`: every process start and exit, polled, spooled to NDJSON, folded
  in by the snapshot.
- Light samples: one `ps` per tick, gzip NDJSON beside the store, 14 days kept.
- Priority under load: over 2x cores of load, user-interactive QoS, tier 0,
  children under `taskpolicy -t 0 -l 0`.

- Stall heartbeat (inside `procwatch`): three clocks a pass; a pass over 5 s
  late is recorded at recovery as `stall`, `sleep`, `clock-change`, and at
  start `restart` or `detector-down`; the window server starting again is
  `ui-restart`; new system watchdog, hang, spin and panic reports are logged
  once each. The recovery `ps` and the report reading run off the loop. `stalls/` beside the store, about 8 KB a day.

## Reading

- `stalls`: freezes and the gaps that are not, by class, with what was
  heaviest at recovery; `--backfill` classifies gaps in the light samples;
  `--beats` is the heartbeat's lateness distribution.

- `light`: the light samples by window or nearest a time, heaviest first.
- `list`, `show`, `top`: snapshots, one snapshot, heaviest processes in one.
- `events`: starts and exits in a window.
- `db`, `query`: the SQLite mirror and SQL against it.
- `verify`, `schema`: referential integrity, the schema.

## Menu bar (app/)

- SysObs.app: the latest snapshot and the machine-wide picture (load, CPU,
  memory, swap), the top processes by CPU and by memory from the newest light
  sample, the last hour's starts and exits, "Take a Snapshot Now", a Settings
  window (refresh interval, list length). Reads the store's tails and
  `sysobs light --json`; never a writer. `docs/menu-bar-app.md`.

## Keeping

- `prune`: tiered retention that keeps references intact.
- `install.sh` / `uninstall.sh`: substrate jobs or launchd agents, svc
  descriptors, absolute interpreter.
- `selftest` and `tests/`: the behaviour contract.
