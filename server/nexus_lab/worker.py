from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .policy import LocalPolicy, check_task_compatibility
from .shadi import AgentShadiClient, ShadiInterrupted

LOG = logging.getLogger("nexus-worker")


def load_config() -> dict[str, Any]:
    config_path = Path((os.getenv("NEXUS_WORKER_CONFIG") or os.getenv("PANIVERSE_WORKER_CONFIG", "./worker.json"))).expanduser()
    if not config_path.is_file():
        raise RuntimeError(f"Worker config not found: {config_path}. Copy worker.example.json and configure it locally.")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["_config_path"] = str(config_path)
    return config


class WorkerEngine:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.policy = LocalPolicy.from_dict(config.get("local_policy") or {})
        self.coordinator_url = str(config.get("coordinator_url") or "").rstrip("/")
        self.token = str(config.get("access_token") or "")
        self.poll_seconds = max(1.0, float(config.get("poll_seconds", 3)))
        # Coordinator defaults to a 180-second lease. Renew well before expiry.
        self.lease_heartbeat_seconds = max(10.0, float(config.get("lease_heartbeat_seconds", 45)))
        self.enabled = bool(config.get("enabled", True))
        self.paused = False
        self.current_task_id: str | None = None
        self.current_chunk_id: str | None = None
        self.last_error = ""
        self.station_id = ""
        self.monitor: dict[str, Any] = {
            "phase": "Idle", "task_title": "", "task_id": "", "chunk_id": "",
            "model": "", "processed": 0, "failed": 0, "total": 0,
            "percent": 0, "source_preview": "", "updated_at": time.time(),
        }
        self.active_lease_token: str | None = None
        self.stop_requested = asyncio.Event()
        self._controlled_run_id: str | None = None
        self._controlled_run_state = "running"
        self.task: asyncio.Task | None = None
        tls_ca_file = str(config.get("tls_ca_file") or "").strip()
        verify: str | bool = tls_ca_file if tls_ca_file else True
        self.http = httpx.AsyncClient(base_url=self.coordinator_url, timeout=8, trust_env=False,
                                      verify=verify,
                                      headers={"Authorization": f"Bearer {self.token}"})
        self.shadi = AgentShadiClient(
            str(config.get("shadi_url") or "http://127.0.0.1:8765"),
            str(config.get("state_file") or "~/.local/state/nexus-lab/shadi-workflows.json"),
        )

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        await self.http.aclose()

    async def start(self) -> None:
        self.enabled = True
        self.paused = False
        self.stop_requested.clear()
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.run_loop())

    async def pause(self) -> dict[str, Any]:
        self.paused = True
        await self._sync_run_control()
        await self._heartbeat("paused")
        return self.snapshot()

    async def resume(self) -> dict[str, Any]:
        self.paused = False
        await self._sync_run_control()
        await self._heartbeat("processing" if self.current_chunk_id else "idle")
        return self.snapshot()

    async def stop(self) -> dict[str, Any]:
        self.enabled = False
        self.stop_requested.set()
        # Do not release a leased chunk here: the in-flight processing task must
        # acknowledge cancellation first. _process_with_lease then releases it.
        try:
            await self.shadi.control_run("cancel")
        except Exception as exc:
            # The run may have completed between the UI request and this call;
            # the stop event still prevents the worker from accepting new work.
            self.last_error = f"Local cancel request: {exc}"[:1000]
        await self._heartbeat("paused")
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled, "paused": self.paused,
            "current_task_id": self.current_task_id, "current_chunk_id": self.current_chunk_id,
            "last_error": self.last_error, "local_policy": self.policy.public_summary(),
            "station_id": self.station_id, "monitor": dict(self.monitor),
        }

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.http.request(method, path, **kwargs)
        if response.is_error:
            try:
                detail = response.json().get("detail", response.text)
            except Exception:
                detail = response.text
            raise RuntimeError(f"Coordinator {method} {path}: HTTP {response.status_code}: {detail}")
        return response.json() if response.content else {}

    async def _heartbeat(self, state: str) -> None:
        try:
            await self._request("POST", "/api/workers/me/heartbeat", json={
                "state": state,
                "capabilities": self.policy.public_summary(),
                "runtime": {"current_task_id": self.current_task_id, "current_chunk_id": self.current_chunk_id,
                           "station_id": self.station_id, "monitor": dict(self.monitor),
                           "shadi_url_is_local": True, "last_error": self.last_error[:500]},
            })
        except Exception as exc:
            self.last_error = f"Heartbeat failed: {exc}"[:1000]

    async def run_loop(self) -> None:
        while True:
            if not self.enabled or self.paused:
                await self._heartbeat("paused")
                await asyncio.sleep(self.poll_seconds)
                continue
            try:
                tasks = await self._request("GET", "/api/tasks")
                accepted = [t for t in tasks if t.get("assignment_state") == "accepted" and t.get("status") in {"published", "in_progress"}]
                worked = False
                for item in accepted:
                    if not self.enabled or self.paused:
                        break
                    task = await self._request("GET", f"/api/tasks/{item['id']}")
                    model = await self.shadi.model_name()
                    compatible, reasons = check_task_compatibility(task, self.policy, model)
                    if not compatible:
                        self.last_error = "Local policy rejected task: " + " ".join(reasons)
                        await self._heartbeat("error")
                        continue
                    lease = await self._request("POST", f"/api/tasks/{task['id']}/lease")
                    if not lease.get("available"):
                        continue
                    worked = True
                    self.current_task_id = task["id"]
                    self.current_chunk_id = lease["chunk_id"]
                    self.active_lease_token = lease["lease_token"]
                    self.monitor = {
                        "phase": "Starting local Agent Shadi", "task_title": str(task.get("title") or "NEXUS LAB task"),
                        "task_id": str(task["id"]), "chunk_id": str(lease["chunk_id"]),
                        "model": str(model or "Local model"), "processed": 0, "failed": 0,
                        "total": len(lease.get("records") or []), "percent": 0,
                        "source_preview": str((lease.get("records") or [{}])[0].get("text") or "")[:240],
                        "updated_at": time.time(),
                    }
                    self._controlled_run_id = None
                    self._controlled_run_state = "running"
                    await self._heartbeat("processing")
                    try:
                        result = await self._process_with_lease(
                            task, lease["chunk_id"], lease["lease_token"], lease.get("records") or []
                        )
                        await self._request("POST", f"/api/chunks/{lease['chunk_id']}/complete", json={
                            "lease_token": lease["lease_token"],
                            "records": result["records"],
                            "error": result.get("run_error") or "",
                        })
                        self.last_error = ""
                        self.monitor.update({"phase": "Chunk completed · awaiting shared review", "percent": 100,
                                             "updated_at": time.time()})
                        await self._heartbeat("idle")
                    except ShadiInterrupted as exc:
                        self.last_error = str(exc)
                        await self._release_current(self.last_error)
                        await self._heartbeat("paused" if self.paused else "idle")
                    except Exception as exc:
                        self.last_error = str(exc)[:1000]
                        await self._release_current(self.last_error)
                        await self._heartbeat("error")
                    finally:
                        self.current_task_id = None
                        self.current_chunk_id = None
                        self.active_lease_token = None
                if not worked:
                    await self._heartbeat("idle")
            except asyncio.CancelledError:
                raise
            except httpx.RequestError as exc:
                self.last_error = (
                    f"Cannot reach the NEXUS LAB coordinator at {self.coordinator_url}. "
                    "Start NEXUS LAB on this computer, then retry. "
                    f"Network detail: {type(exc).__name__}"
                )[:1000]
                LOG.warning("%s Retrying automatically.", self.last_error)
                await asyncio.sleep(max(self.poll_seconds, 5.0))
                continue
            except Exception as exc:
                self.last_error = str(exc)[:1000]
                LOG.error("Worker loop error: %s", self.last_error)
                await self._heartbeat("error")
            await asyncio.sleep(self.poll_seconds)

    async def _process_with_lease(
        self, task: dict[str, Any], chunk_id: str, lease_token: str, records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Run Shadi while a second coroutine keeps the exclusive chunk lease alive.

        A failed renewal cancels local processing rather than allowing a stale owner
        to continue after another workstation may have reclaimed the chunk.
        """
        process_task = asyncio.create_task(self.shadi.process_chunk(
            task, chunk_id, records, progress_callback=self._update_monitor_progress
        ))
        renew_task = asyncio.create_task(self._renew_lease(chunk_id, lease_token))
        stop_task = asyncio.create_task(self.stop_requested.wait())
        monitor_task = asyncio.create_task(self._monitor_heartbeat_loop())
        try:
            done, _pending = await asyncio.wait(
                {process_task, renew_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_task in done and self.stop_requested.is_set():
                process_task.cancel()
                try:
                    await process_task
                except BaseException:
                    pass
                raise ShadiInterrupted("Processing was stopped by this workstation. The chunk is being returned to the queue.")
            if renew_task in done:
                # Renewal normally runs until cancelled. Completion means it failed.
                error = renew_task.exception()
                process_task.cancel()
                try:
                    await process_task
                except BaseException:
                    pass
                raise RuntimeError(f"Chunk lease renewal failed; local processing was stopped: {error}")
            return await process_task
        finally:
            for background_task in (renew_task, stop_task, monitor_task):
                background_task.cancel()
                try:
                    await background_task
                except BaseException:
                    pass

    def _update_monitor_progress(self, run: dict[str, Any]) -> None:
        total = max(0, int(run.get("total") or self.monitor.get("total") or 0))
        processed = max(0, int(run.get("processed") or 0))
        failed = max(0, int(run.get("failed") or 0))
        percent = int(min(100, round((processed + failed) * 100 / total))) if total else 0
        state = str(run.get("status") or "running")
        self.monitor.update({
            "phase": "Agent Shadi · " + state.replace("_", " ").title(),
            "processed": processed, "failed": failed, "total": total,
            "percent": percent, "run_id": str(run.get("id") or ""),
            "updated_at": time.time(),
        })

    async def _monitor_heartbeat_loop(self) -> None:
        """Publish a small live status feed while local Shadi is processing."""
        while self.current_chunk_id:
            self.monitor["updated_at"] = time.time()
            await self._heartbeat("processing")
            await asyncio.sleep(2.0)

    def set_station(self, station_id: str) -> dict[str, Any]:
        self.station_id = str(station_id or "")[:100]
        self.monitor["station_id"] = self.station_id
        self.monitor["updated_at"] = time.time()
        return self.snapshot()

    async def _sync_run_control(self) -> None:
        """Apply local pause/resume only when Shadi's run state allows it."""
        run_id = self.shadi.active_run_id
        if not run_id:
            return
        desired = "paused" if self.paused else "running"
        if run_id != self._controlled_run_id:
            self._controlled_run_id = run_id
            self._controlled_run_state = "running"  # A newly created Shadi run starts queued, then running.
        if desired == self._controlled_run_state:
            return

        run = await self.shadi.run_status(run_id)
        actual = str(run.get("status") or "")
        if actual not in {"running", "paused"}:
            # A new run may still be queued, or it may already be terminal.
            # Retry queued runs on the next heartbeat; do not turn a normal
            # state transition into a false lease-renewal failure.
            if actual in {"completed", "completed_with_errors", "failed", "cancelled", "interrupted"}:
                self._controlled_run_state = desired
            return
        if desired == "paused" and actual == "running":
            await self.shadi.control_run("pause")
        elif desired == "running" and actual == "paused":
            await self.shadi.control_run("resume")
        self._controlled_run_state = desired

    async def _renew_lease(self, chunk_id: str, lease_token: str) -> None:
        last_renewal = time.monotonic()
        while True:
            # Check controls frequently so a pause made just before Shadi creates
            # its run is not lost. Lease renewal itself remains less frequent.
            await asyncio.sleep(1.0)
            await self._sync_run_control()
            if time.monotonic() - last_renewal >= self.lease_heartbeat_seconds:
                await self._request("POST", f"/api/chunks/{chunk_id}/heartbeat", json={
                    "lease_token": lease_token,
                    "reason": "Renewed by the local worker while Agent Shadi is processing",
                })
                last_renewal = time.monotonic()

    async def _release_current(self, reason: str) -> None:
        if not self.current_chunk_id or not self.active_lease_token:
            return
        try:
            await self._request("POST", f"/api/chunks/{self.current_chunk_id}/release", json={
                "lease_token": self.active_lease_token, "reason": reason[:500],
            })
        except Exception as exc:
            self.last_error = f"Could not release chunk lease: {exc}"[:1000]


config = load_config()
engine = WorkerEngine(config)


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    await engine.start()
    yield
    await engine.close()


app = FastAPI(title="NEXUS LAB Local Worker", version="0.1.0", lifespan=app_lifespan)


def local_access(x_nexus_local_token: str | None = Header(default=None)) -> None:
    expected = str(config.get("local_control_token") or "")
    # If a local token is configured, require it on control endpoints.
    if expected and x_nexus_local_token != expected:
        raise HTTPException(401, "Local control token is missing or invalid")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "nexus-local-worker"}


@app.get("/status", dependencies=[Depends(local_access)])
def status() -> dict[str, Any]:
    return engine.snapshot()


class StationUpdate(BaseModel):
    station_id: str = Field(default="", max_length=100)


@app.post("/control/station", dependencies=[Depends(local_access)])
async def update_station(payload: StationUpdate) -> dict[str, Any]:
    state = engine.set_station(payload.station_id)
    await engine._heartbeat("processing" if engine.current_chunk_id else "idle")
    return state


@app.post("/control/pause", dependencies=[Depends(local_access)])
async def pause() -> dict[str, Any]:
    return await engine.pause()


@app.post("/control/resume", dependencies=[Depends(local_access)])
async def resume() -> dict[str, Any]:
    return await engine.resume()


@app.post("/control/stop", dependencies=[Depends(local_access)])
async def stop() -> dict[str, Any]:
    return await engine.stop()


@app.post("/control/start", dependencies=[Depends(local_access)])
async def start() -> dict[str, Any]:
    await engine.start()
    return engine.snapshot()


def main() -> None:
    host = str(config.get("control_host") or "127.0.0.1")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("The local worker control server must remain bound to loopback")
    port = int(config.get("control_port", 8788))
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
