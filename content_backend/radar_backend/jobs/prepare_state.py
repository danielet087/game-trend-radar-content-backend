"""Write the collection inputs into plain folders from the primary database snapshot."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

FRONTEND = "danielet087/game-trend-radar"
BACKEND = "danielet087/game-trend-radar-backend"
MASTER = "data/steam_upcoming_master.json"
# The Steam queue's state: the games it lists for a released free demo (demo_listing, 2026-12-09).
QUEUE_STATE = "data/twitch_steam_import_state.json"


def _write(folder, name, raw):
    path = Path(folder) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_bytes(raw)
    temporary.replace(path)


def prepare(frontend, *, backend=None, listings=None, storage=None, hydrate=None):
    # The database is the only source since 2026-10-16; there is no Git mode to fall back to.
    # The folder records the snapshot it received, so freezing can tell what collection changed.
    if storage is None:
        from radar_core.storage import primary as storage
    if hydrate is None:
        from radar_core.storage.workspace import hydrate_directory as hydrate
    head = hydrate(frontend, FRONTEND)
    result = {"frontend_revision": head["revision"], "frontend_generation": head["generation"]}
    if backend is not None:
        master_head, files = storage.read_files(BACKEND, [MASTER])
        raw = files[MASTER]
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict) or not isinstance(document.get("games"), list):
            raise ValueError("The primary Steam master is malformed")
        _write(backend, MASTER, raw)
        result["master_revision"] = master_head["revision"]
    if listings is not None:
        # Read only to show the listed games; a malformed state lists none (refresh_references).
        state_head, files = storage.read_files(BACKEND, [QUEUE_STATE])
        _write(listings, QUEUE_STATE, files[QUEUE_STATE])
        result["queue_state_revision"] = state_head["revision"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frontend", type=Path, required=True)
    parser.add_argument("--backend", type=Path)
    parser.add_argument("--listings", type=Path, help="folder for the Steam queue state (demo listings)")
    args = parser.parse_args(argv)
    try:
        result = prepare(args.frontend, backend=args.backend, listings=args.listings)
        if output := os.environ.get("GITHUB_OUTPUT"):
            with open(output, "a", encoding="utf-8") as handle:
                for key, value in result.items():
                    handle.write(f"{key}={value}\n")
        if result.get("frontend_revision") and (environment := os.environ.get("GITHUB_ENV")):
            with open(environment, "a", encoding="utf-8") as handle:
                handle.write("RADAR_INPUT_REVISION=" + result["frontend_revision"] + "\n")
        print(json.dumps({"status": "ready", **result}))
    except Exception:
        raise SystemExit("Primary collection inputs could not be verified; no Git fallback was used.") from None


if __name__ == "__main__":
    main()
