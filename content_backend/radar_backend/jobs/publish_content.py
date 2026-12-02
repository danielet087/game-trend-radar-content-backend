"""Freeze once, then replay the frozen JSON into the database's newest snapshot."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

from radar_core.jobs import JobResult, JobStatus
from radar_core.publication import publish_with_retry
from radar_backend.jobs.prepare_state import FRONTEND
from radar_backend.publication.content_snapshot import (
    FrozenContentPublication, OWNED_PATHS, freeze_enrichment, freeze_reconciliation,
    load_json, strict_catalog, PROVENANCE_FIELDS,
)
from radar_backend.state.json_documents import write_json


def _revision(frontend: Path) -> str:
    """The database revision prepare_state hydrated the inputs from."""
    revision = os.environ.get("RADAR_INPUT_REVISION")
    if not revision:
        raise RuntimeError("Primary inputs must be hydrated before collection")
    return revision


@contextmanager
def frontend_workspace():
    """A temporary folder that receives the frontend source's newest database snapshot.

    Each attempt replays the frozen batch there and commits the owned changes with a
    generation check; nothing is cloned or pushed, so no GitHub token is needed.
    """
    from radar_core.storage.workspace import DatabaseWorkspace
    with tempfile.TemporaryDirectory(prefix="radar-content-publish.",
                                     dir=os.environ.get("RUNNER_TEMP") or None) as folder:
        yield DatabaseWorkspace(folder, FRONTEND, disposable_workspace=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate", help="Reject corrupt catalog before collection writes")
    validate.add_argument("--frontend", type=Path, required=True)
    validate.add_argument("--master", type=Path)
    enrich = sub.add_parser("freeze-enrichment")
    enrich.add_argument("--appid", type=int, required=True)
    enrich.add_argument("--followers", type=lambda value: None if value == "" else int(value), required=True)
    enrich.add_argument("--release-date", required=True)
    enrich.add_argument("--force", action="store_true")
    enrich.add_argument("--event-action", default="")
    for field in PROVENANCE_FIELDS:
        enrich.add_argument("--" + field.replace("_", "-"), default="")
    reconcile = sub.add_parser("freeze-reconciliation")
    reconcile.add_argument("--master", type=Path, required=True)
    reconcile.add_argument("--source-revision", required=True)
    for command in (enrich, reconcile):
        command.add_argument("--frontend", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("--frozen", type=Path, required=True)
    publish.add_argument("--receipt", type=Path, required=True)
    publish.add_argument("--target-slot")
    args = parser.parse_args()
    if args.command == "validate":
        strict_catalog(args.frontend / "data", require_index=True)
        if args.master:
            value = load_json(args.master)
            if not isinstance(value, dict) or not isinstance(value.get("games"), list):
                raise SystemExit("Malformed authoritative master")
        return
    if args.command == "freeze-enrichment":
        frozen = freeze_enrichment(args.frontend, appid=args.appid, followers=args.followers,
                                   event_release_date=args.release_date, force=args.force,
                                   input_revision=_revision(args.frontend), event_action=args.event_action,
                                   source_provenance={field: getattr(args, field) for field in PROVENANCE_FIELDS})
        write_json(args.output, frozen)
        return
    if args.command == "freeze-reconciliation":
        frozen = freeze_reconciliation(args.frontend, master_path=args.master,
                                       input_revision=_revision(args.frontend), source_revision=args.source_revision)
        write_json(args.output, frozen)
        return
    if args.receipt.resolve() == args.frozen.resolve():
        raise SystemExit("Publication receipt must not overwrite the frozen batch")
    args.receipt.unlink(missing_ok=True)
    frozen = load_json(args.frozen)
    replay = FrozenContentPublication(frozen)
    kind = frozen["kind"]
    try:
        with frontend_workspace() as repository:
            receipt = publish_with_retry(
                repository, replay, paths=OWNED_PATHS,
                message=(f"data: enrich Steam AppID shard {frozen['records'][0]['appid']}"
                         if kind == "enrichment" else "data: reconcile qualified Steam catalog"),
                input_revision=frozen["input_revision"], payload_revision=replay.payload_revision,
                max_attempts=12 if kind == "enrichment" else 8,
            )
    except Exception:
        failure = JobResult(job="steam_content_enrichment" if kind == "enrichment" else "steam_catalog_reconcile",
                            status=JobStatus.FAILED, reason="Content publication was not acknowledged",
                            requires_publication=True, input_revision=frozen["input_revision"],
                            target_slot=args.target_slot or None)
        write_json(args.receipt, {"job_result": failure.to_dict(), "content_result": replay.result})
        raise
    complete = replay.result["complete"]
    job = JobResult(job="steam_content_enrichment" if kind == "enrichment" else "steam_catalog_reconcile",
                    status=JobStatus.COMPLETE if complete else JobStatus.PARTIAL,
                    reason="" if complete else "Published valid records; the collected batch remains partial or superseded",
                    collection_complete=complete, state_persisted=True, published=True,
                    requires_publication=True, input_revision=frozen["input_revision"],
                    target_slot=args.target_slot or None)
    report = {"publication_receipt": receipt.to_dict(), "job_result": job.to_dict(),
              "content_result": replay.result}
    write_json(args.receipt, report)
    print("CONTENT_PUBLICATION_RESULT", json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
