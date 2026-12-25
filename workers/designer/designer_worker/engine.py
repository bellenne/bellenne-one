import threading
import time
from uuid import uuid4

import httpx

from . import VERSION, publication
from .index import Interrupted, refresh, unc, window
from .processing import RenderJob
from .search import confirm, search, suitability
from .security import api_url


def client(url, token):
    return httpx.Client(
        base_url=api_url(url),
        headers={"Authorization": "Bearer " + token},
        timeout=httpx.Timeout(15, connect=5),
        trust_env=False,
        follow_redirects=False,
    )


class Worker:
    """One synchronous job executor and a separate, interruptible heartbeat loop."""

    def __init__(self, state, http, mode, *, resolve=unc, clock=time.time, stop=None):
        self.state = state
        self.http = http
        self.mode = mode
        self.resolve = resolve
        self.clock = clock
        self.stop = stop or threading.Event()
        self.wake = threading.Event()
        self.heartbeat_wake = threading.Event()
        self.lock = threading.Lock()
        self.heartbeat_lock = threading.Lock()
        self.active = None
        self.rejected = None
        self.config = None
        self.next_config = 0
        self.retry_scan = 0

    def request(self, method, path, **kwargs):
        response = self.http.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json() if response.status_code != 204 else None

    def configure(self):
        cfg = self.request("GET", "config")
        if cfg["mode"] != self.mode or self.mode not in ("test", "production"):
            raise ValueError("Wrong worker mode")
        self.resolve(cfg["source_root"])
        self.resolve(cfg["output_root"])
        window(cfg, self.clock())
        if not (0 < cfg["heartbeat_seconds"] < cfg["lease_seconds"] and cfg["polling_seconds"] > 0):
            raise ValueError("Invalid heartbeat settings")
        self.config = cfg
        self.next_config = self.clock() + 60
        self.state.put(
            mode=self.mode,
            version=VERSION,
            settings_version=cfg["version"],
            source=cfg["source_root"],
            offline_seconds=cfg.get("offline_seconds", 300),
            schedule=[cfg["index_weekday"], cfg["index_hour"], cfg["timezone"]],
        )
        self.heartbeat_wake.set()

    @staticmethod
    def lease(job):
        return {"generation": job["generation"], "lease_token": job["lease_token"]}

    def assign(self, job):
        with self.lock:
            self.active = job
            self.rejected = None
        self.state.put(job=job["job_id"] if job else None)
        self.heartbeat_wake.set()

    def heartbeat(self):
        with self.heartbeat_lock:
            self.exchange_heartbeat()

    def exchange_heartbeat(self):
        ack = [int(k) for k in self.state.commands("done")[:100]]
        payload = {
            "version": VERSION,
            "capabilities": ["file_search", "index", "search_report", "render", "publish", "height_limit_cm"],
            "acknowledged": ack,
            "fault": self.state.get("fault"),
        }
        with self.lock:
            job = self.active
        if job:
            payload.update(job_id=job["job_id"], lease=self.lease(job))
        try:
            data = self.request("POST", "workers/heartbeat", json=payload)
        except httpx.HTTPStatusError as exc:
            if job and exc.response.status_code in (404, 409):
                with self.lock:
                    if job is self.active:
                        self.rejected = job
            raise
        self.state.sync_commands(ack, data["commands"])
        for command in data["commands"]:
            if command["command"] == "alias" and self.mode == "test":
                if self.state.get("index", {}).get("root") != str(self.resolve(command["root"])):
                    continue
                try:
                    confirm(self.state, command["query"], command["target"])
                except ValueError:
                    self.state.event("alias_obsolete")
                with self.state.open(True) as db:
                    db.execute("INSERT OR REPLACE INTO commands VALUES(?,'done')", (str(command["id"]),))
        self.state.put(connected=True, heartbeat=int(self.clock()), expires=data.get("expires_at"))
        if data["config_version"] != self.config["version"]:
            self.next_config = 0
            self.wake.set()
        if data["commands"]:
            self.wake.set()

    def heartbeat_loop(self):
        while not self.stop.is_set():
            self.heartbeat_wake.clear()
            delay = 5
            if self.config:
                delay = self.config["heartbeat_seconds"]
                try:
                    self.heartbeat()
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    self.state.put(connected=False)
                    self.state.event("heartbeat_error", type(exc).__name__)
                    delay = min(delay, 5)
            self.heartbeat_wake.wait(delay)

    def send(self, job, action, body, suffix=""):
        key = f"{job['job_id']}-{job['generation']}-{action}{suffix}"
        return self.request(
            "POST",
            f"jobs/{job['job_id']}/{action}",
            json=self.lease(job) | body,
            headers={"Idempotency-Key": key},
        )

    def finish_local(self, record, status):
        with self.lock:
            self.active = None
            self.rejected = None
        self.state.finish(record["job"]["job_id"], status, record["results"])
        self.heartbeat_wake.set()

    def deliver(self, record):
        # The exact request stays in the encrypted slot until One acknowledges it.
        job = record["job"]
        if record["stage"] == "fail":
            self.send(job, "fail", record["failure"])
            self.finish_local(record, "failed")
        else:
            self.send(job, "search-report", {"items": record["results"]})
            self.finish_local(record, "checked")

    def execute(self, record):
        if "workspace" in record:
            RenderJob(self, record).run()
            return
        job = record["job"]
        cfg = job["config"]
        if (
            job["mode"] != "test"
            or self.mode != "test"
            or cfg["mode"] != "test"
            or job["state"] != "processing"
        ):
            raise ValueError("Wrong assignment")
        if record["stage"] in ("report", "fail"):
            self.deliver(record)
            return
        if self.active is None:
            self.assign(job)
            self.heartbeat()
        if cfg["source_root"] != self.config["source_root"]:
            record.update(
                stage="fail",
                failure={
                    "stage": "search",
                    "code": "source_changed",
                    "retryable": True,
                    "write_state": "not_started",
                },
            )
            self.state.save(record)
            self.deliver(record)
            return
        self.state.put(stage="search")
        try:
            root = self.resolve(cfg["source_root"])
            root.stat()
            if self.state.get("index", {}).get("root") != str(root):
                raise OSError("Index unavailable")
            for item in job["items"][len(record["results"]) :]:
                if self.stop.is_set():
                    raise Interrupted()
                if self.rejected is self.active:
                    self.finish_local(record, "lease_lost")
                    return
                seq = len(record["results"]) + 1
                self.send(
                    job,
                    "progress",
                    {"seq": seq, "stage": "search", "position": item["position"]},
                    f"-{seq}",
                )
                result = search(
                    self.state,
                    item["query"],
                    item["width"],
                    item["height"],
                    verify_root=root,
                    suitable=suitability(item, cfg),
                )
                record["results"].append({"position": item["position"], **result})
                self.state.save(record)
                self.state.put(row=seq)
        except (OSError, LookupError):
            record.update(
                stage="fail",
                failure={
                    "stage": "search",
                    "code": "index_unavailable",
                    "retryable": True,
                    "write_state": "not_started",
                },
            )
        else:
            record["stage"] = "report"
        self.state.save(record)
        self.deliver(record)

    def claim(self, diagnostic):
        self.state.save({"stage": "claiming", "diagnostic": diagnostic})
        job = self.request("POST", "jobs/claim-search" if diagnostic else "jobs/claim")
        if job is None and diagnostic:
            self.claim(False)
            return
        if job is None:
            self.state.save(None)
            self.state.put(stage="idle", job=None)
            return
        if job["state"] in ("recovery", "publishing"):
            # Missing local journal. Never guess which files belong to a prior writer.
            self.state.put(stage="recovery", job=job["job_id"])
            self.request(
                "POST",
                f"jobs/{job['job_id']}/reconcile",
                json={"publication_id": job["publication_id"], "journal_state": "uncertain"},
            )
            return
        record = {"job": job, "results": [], "stage": "search"}
        if not diagnostic:
            record.update(stage="render", workspace=uuid4().hex)
        self.state.save(record)
        self.state.put(row=0)
        self.execute(record)

    def trial(self, item):
        key = uuid4().hex
        job = {
            "mode": "test",
            "job_id": "GUI-" + key,
            "order_number": "GUI-" + key,
            "config": self.config | {"output_month": publication.month_folder(self.clock())},
            "items": [dict(item, position=1)],
        }
        record = {"job": job, "trial": True, "workspace": key, "results": [], "stage": "render"}
        self.state.save(record, consume_trial=True)
        self.state.put(job=job["job_id"], trial_result=None)
        self.execute(record)

    def tick(self):
        if not self.config or self.clock() >= self.next_config:
            self.configure()
        record = self.state.pending()
        try:
            if record and record["stage"] != "claiming":
                self.execute(record)
                return
            if record:
                self.claim(record.get("diagnostic", self.mode == "test"))
                return
            cfg = self.config
            root = self.resolve(cfg["source_root"])
            slot = window(cfg, self.clock())
            index = self.state.get("index", {})
            commands = self.state.commands("pending")
            initial = index.get("root") != str(root)
            if initial or commands or (slot and index.get("slot") != slot):
                if self.clock() < self.retry_scan:
                    return
                self.state.put(stage="indexing", scanned=0)
                try:
                    refresh(self.state, root, self.stop, slot=slot, commands=commands, now=self.clock)
                except OSError as exc:
                    self.retry_scan = self.clock() + 60
                    self.state.put(
                        stage="nas_unavailable",
                        fault="index" if isinstance(exc, PermissionError) else "nas_unavailable",
                    )
                    self.state.event("nas_unavailable")
                    return
                self.state.put(stage="idle", fault=None)
            if self.state.get("paused", False):
                self.state.put(stage="paused")
            elif not self.stop.is_set():
                if self.mode == "test" and (item := self.state.get("trial")):
                    self.trial(item)
                else:
                    self.claim(self.mode == "test")
        except httpx.HTTPStatusError as exc:
            pending = self.state.pending()
            if pending and "job" in pending and exc.response.status_code in (404, 409):
                if pending.get("data", {}).get("publication_id"):
                    RenderJob(self, pending).hold()
                else:
                    self.finish_local(pending, "lease_lost")
            else:
                raise

    def run(self):
        heartbeat = threading.Thread(target=self.heartbeat_loop, name="DesignerHeartbeat")
        self.state.put(stage="connecting", connected=False, job=None)
        heartbeat.start()
        try:
            while not self.stop.is_set():
                self.wake.clear()
                try:
                    self.tick()
                    delay = self.config["polling_seconds"]
                except Interrupted:
                    break
                except (httpx.HTTPError, ValueError, KeyError, OSError) as exc:
                    code = (
                        str(exc.response.status_code)
                        if isinstance(exc, httpx.HTTPStatusError)
                        else type(exc).__name__
                    )
                    self.state.put(stage="connection_error", connected=False)
                    self.state.event("connection_error", code)
                    delay = 5
                self.wake.wait(delay)
        finally:
            self.stop.set()
            self.heartbeat_wake.set()
            heartbeat.join()
            self.state.put(stage="stopped", connected=False)

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        self.heartbeat_wake.set()
