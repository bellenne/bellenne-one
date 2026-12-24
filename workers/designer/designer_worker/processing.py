import base64
import errno
import shutil
import time
from uuid import uuid4

import cv2
import httpx

from . import publication
from .composition import Refused, geometry
from .index import Interrupted
from .render import prepare
from .search import available, fit, search


def render_row(state, root, work, item, config):
    def suitable(w, h):
        try:
            geometry(w, h, item, config)
        except Refused:
            return False
        return True

    result = search(
        state, item["query"], item["width"], item["height"], verify_root=root, suitable=suitable
    )
    result["position"] = item["position"]
    if result["reason"]:
        return result
    candidates = result["candidates"]

    def rank(candidate):
        return fit(candidate["width"], candidate["height"], item["width"], item["height"])

    # Search has already rejected distinct designs. A broken preferred variant
    # may have another usable copy of the same design with a different ratio.
    for index, candidate in enumerate(candidates):
        try:
            geometry(candidate["width"], candidate["height"], item, config)
            if index:
                if index + 1 < len(candidates) and rank(candidate) == rank(candidates[index + 1]):
                    result["reason"] = "source_ambiguous"
                    break
                if result["method"] != "direct" and not available(state, root, candidate):
                    continue
            result["metrics"] = prepare(
                root / candidate["path"], work / str(item["position"]), item, config
            )
        except Refused as exc:
            result["reason"] = result["reason"] or str(exc)
            continue
        result["reason"] = None
        candidates.insert(0, candidates.pop(index))
        break
    return result


class RenderJob:
    """One encrypted checkpoint per irreversible boundary, including the final API request."""

    def __init__(self, worker, record):
        self.worker = worker
        self.state = worker.state
        self.record = record
        self.job = record["job"]
        self.config = self.job["config"] | {"trial": record.get("trial", False)}
        self.trial = record.get("trial", False)
        if (
            self.job["mode"] != worker.mode
            or self.config["mode"] != worker.mode
            or (self.trial and worker.mode != "test")
        ):
            raise ValueError("Wrong render profile")
        self.source = worker.resolve(self.config["source_root"])
        self.output = worker.resolve(self.config["output_root"])
        order = self.job["order_number"]
        if not order or order.endswith((".", " ")) or any(c in order for c in "/\\:"):
            raise ValueError("Unsafe order")
        month = self.config.get("output_month")
        if month and not publication.MONTH_NAME.fullmatch(month):
            raise ValueError("Invalid output month")
        self.history_root = self.output if month else None
        self.order = self.output / month / order if month else self.output / order
        self.work = self.state.path.with_suffix(".work") / record["workspace"]

    def checkpoint(self, stage, **changes):
        self.record.update(stage=stage, **changes)
        self.state.save(self.record)
        self.state.put(stage=stage)

    def finish(self, status):
        self.worker.finish_local(self.record, status)
        if self.work.is_dir():
            try:
                shutil.rmtree(self.work)
            except OSError:
                self.state.event("cleanup_failed")

    def guard(self):
        if self.worker.stop.is_set():
            raise Interrupted()
        if not self.trial:
            self.worker.heartbeat()
        if self.worker.stop.is_set():
            raise Interrupted()

    def render(self):
        if self.state.get("index", {}).get("root") != str(self.source):
            raise OSError("Index unavailable")
        self.source.stat()
        rows = self.record["results"]
        for item in self.job["items"][len(rows) :]:
            if self.worker.stop.is_set():
                raise Interrupted()
            pos = item["position"]
            self.state.put(row=pos, stage="render")
            if not self.trial:
                self.worker.send(
                    self.job, "progress", {"seq": pos, "stage": "render", "position": pos}, f"-{pos}"
                )
            started = time.monotonic()
            result = render_row(self.state, self.source, self.work, item, self.config)
            result.setdefault("metrics", {})["elapsed_seconds"] = round(time.monotonic() - started, 3)
            rows.append(result)
            self.state.save(self.record)
        if self.trial or self.config.get("diagnostics"):
            self.diagnostics(rows)
        if all(r["reason"] for r in rows):
            self.checkpoint(
                "complete",
                data={"items": [{"position": r["position"], "reason": r["reason"]} for r in rows]},
            )
            return
        if not publication.exists(self.output):
            raise OSError("Output share unavailable")
        if self.history_root:
            publication.exists(self.order.parent)  # Reject a linked month before reading numbers.
        data = publication.manifest(self.work, self.order, self.job["items"], rows, self.history_root)
        self.checkpoint("publication", data=data)

    def diagnostics(self, rows):
        if not self.trial:
            self.worker.send(self.job, "diagnostics", {"items": rows})
        previews = {}
        for row in rows:
            if row["reason"]:
                continue
            pos = row["position"]
            for role in ("source", "crop", "result", "fragments", "markup"):
                path = self.work / str(pos) / (role + ".jpg")
                if not path.exists():
                    continue
                if self.trial:
                    previews[role] = base64.b64encode(path.read_bytes()).decode()
                    continue
                job = self.job
                key = f"{job['job_id']}-{job['generation']}-{pos}-{role}"
                fields = self.worker.lease(job) | {
                    "role": role,
                    "position": pos,
                    "size": path.stat().st_size,
                    "sha256": publication.sha(path),
                }
                with path.open("rb") as stream:
                    self.worker.request(
                        "POST",
                        f"jobs/{job['job_id']}/artifacts",
                        headers={"Idempotency-Key": key},
                        files={"file": (path.name, stream, "image/jpeg")},
                        data=fields,
                    )
        if self.trial:
            self.state.put(trial_images=previews)

    def permit(self):
        data = self.record["data"]
        items = [{"position": r["position"], "reason": r["reason"]} for r in data["items"]]
        if self.trial:
            permit = {"publication_id": str(uuid4())}
        else:
            permit = self.worker.send(self.job, "publication", {"items": items})
        data.update(publication_id=permit["publication_id"])
        self.checkpoint("publishing")

    def upload(self, target):
        data = self.record["data"]
        path = self.work / "preview.zip"
        publication.archive(target, data, path)
        job = self.job
        digest = publication.sha(path)
        fields = self.worker.lease(job) | {
            "role": "preview_zip",
            "size": path.stat().st_size,
            "sha256": digest,
        }
        with path.open("rb") as stream:
            response = self.worker.request(
                "POST",
                f"jobs/{job['job_id']}/artifacts",
                headers={"Idempotency-Key": f"{job['job_id']}-{job['generation']}-preview"},
                files={"file": (f"{job['order_number']} {data['folder']}.zip", stream, "application/zip")},
                data=fields,
            )
        if response["sha256"] != digest:
            raise OSError("Invalid archive acknowledgement")

    def complete(self):
        data = self.record["data"]
        if self.trial:
            status = "success" if data.get("folder") else "manual"
            self.state.put(
                trial_result=str(self.order / str(data["folder"])) if data.get("folder") else None
            )
        else:
            status = self.worker.send(self.job, "complete", data)["outcome"]
        self.state.put(fault=None)
        self.finish(status)

    def hold(self):
        self.worker.assign(None)
        self.checkpoint("recovery")

    def reconcile(self):
        data = self.record["data"]
        self.state.put(stage="recovery", job=self.job["job_id"])
        try:
            status = (
                publication.evidence(self.order, data, self.history_root)
                if publication.exists(self.output)
                else "uncertain"
            )
        except OSError:
            status = "uncertain"
        reply = self.worker.request(
            "POST",
            f"jobs/{self.job['job_id']}/reconcile",
            json={"publication_id": data["publication_id"], "journal_state": status},
        )
        if reply.get("decision") == "closed":
            self.finish(reply.get("outcome") or "failed")
        elif reply.get("state") == "publishing" and reply["publication_id"] == data["publication_id"]:
            self.checkpoint("publishing", job=reply)
            self.worker.assign(reply)

    def fail(self):
        if self.trial:
            self.finish("failed")
            return
        reply = self.worker.send(self.job, "fail", self.record["failure"])
        if reply["state"] == "recovery":
            self.hold()
        else:
            self.finish("failed")

    def process(self):
        stage = self.record["stage"]
        if stage == "complete":
            self.complete()
            return
        if stage == "recovery":
            self.reconcile()
            return
        if stage == "fail":
            self.fail()
            return
        if not self.trial and not self.worker.active:
            self.worker.assign(self.job)
        if self.source.is_relative_to(self.output) or self.output.is_relative_to(self.source):
            raise OSError("Overlapping roots")
        if any(self.config[key] != self.worker.config[key] for key in ("source_root", "output_root")):
            raise OSError("Roots changed")
        if stage == "render":
            self.guard()
            self.render()
        if self.record["stage"] == "publication":
            self.permit()
        if self.record["stage"] == "publishing":
            data = self.record["data"]
            if not publication.exists(self.output):
                raise OSError("Output share unavailable")
            target = publication.publish(self.work, self.order, data, self.guard, self.history_root)
            if self.job["mode"] == "production" and all(not row["reason"] for row in data["items"]):
                self.upload(target)
            self.checkpoint("complete")
        self.complete()

    def technical(self, exc):
        code = "processing_error"
        if getattr(exc, "errno", None) == errno.ENOSPC:
            code = "no_space"
            self.state.put(fault="storage")
        elif isinstance(exc, PermissionError):
            code = "permission_denied"
        elif isinstance(exc, OSError):
            code = "storage_io"
        elif isinstance(exc, MemoryError):
            code = "memory"
        elif isinstance(exc, httpx.HTTPStatusError):
            code = "upload_limit" if exc.response.status_code == 413 else "rejected_artifact"
        self.state.event("processing_error", type(exc).__name__)
        stage = self.record["stage"]
        self.checkpoint(
            "fail",
            failure={
                "stage": stage,
                "code": code,
                "retryable": True,
                "write_state": "unknown"
                if self.record.get("data", {}).get("publication_id")
                else "not_started",
            },
        )
        self.fail()

    def run(self):
        try:
            self.process()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (413, 422) and self.record["stage"] != "fail":
                self.technical(exc)
                return
            if exc.response.status_code not in (404, 409):
                raise
            if self.record.get("data", {}).get("publication_id"):
                self.hold()
            else:
                self.finish("lease_lost")
        except (OSError, cv2.error, MemoryError, OverflowError) as exc:
            self.technical(exc)
