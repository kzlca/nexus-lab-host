from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
import os
from pathlib import Path
from typing import Any, Callable

import httpx


class ShadiError(RuntimeError):
    pass


class ShadiInterrupted(ShadiError):
    pass


def _fingerprint(value: str) -> str:
    digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    arabic = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "هٔ", "ة": "ه", "ـ": ""})
    normalized = unicodedata.normalize("NFKC", str(value or "")).translate(arabic).translate(digits)
    normalized = normalized.replace("\u200c", " ").replace("\u200f", " ").replace("\u200e", " ").casefold()
    compact = re.sub(r"[^\w\u0600-\u06ff]+", "", normalized)
    return hashlib.sha256(compact.encode("utf-8")).hexdigest() if compact else ""


def restore_source_metadata(
    input_records: list[dict[str, Any]], extracted_records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Restore original source IDs/dates lost by Shadi's current paste API."""
    input_metadata: dict[str, dict[str, str]] = {}
    for item in input_records:
        key = _fingerprint(str(item.get("text") or ""))
        if key:
            input_metadata.setdefault(key, {
                "source_ref": str(item.get("source_ref") or ""),
                "posted_at": str(item.get("posted_at") or ""),
            })
    restored: list[dict[str, Any]] = []
    for record in extracted_records:
        item = dict(record)
        source_text = str(item.get("raw_text") or item.get("source_text") or "")
        metadata = input_metadata.get(_fingerprint(source_text), {})
        item["source_ref"] = metadata.get("source_ref") or str(item.get("source_ref") or "")
        item["posted_at"] = metadata.get("posted_at") or str(item.get("posted_at") or "")
        item["source_text"] = source_text
        restored.append(item)
    return restored


class AgentShadiClient:
    """Narrow HTTP adapter for the existing Agent Shadi local API."""

    def __init__(self, base_url: str, state_path: str | Path, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.state_path = Path(state_path).expanduser()
        self.timeout = timeout
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            self.state_path.parent.chmod(0o700)
        self.active_run_id: str | None = None
        self._workflow_map = self._load_workflow_map()

    def _load_workflow_map(self) -> dict[str, str]:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_workflow_map(self) -> None:
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._workflow_map, indent=2), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self.state_path)

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout) as client:
            response = await client.request(method, path, **kwargs)
            if response.is_error:
                try:
                    detail = response.json().get("detail", response.text)
                except Exception:
                    detail = response.text
                raise ShadiError(f"Agent Shadi {method} {path} returned HTTP {response.status_code}: {detail}")
            return response

    async def health(self) -> dict[str, Any]:
        return (await self._request("GET", "/health")).json()

    async def model_status(self) -> dict[str, Any]:
        return (await self._request("GET", "/api/settings/model/status", params={"force": "true"})).json()

    async def model_name(self) -> str:
        try:
            settings = (await self._request("GET", "/api/settings/model")).json()
            return str(settings.get("model") or "").strip()
        except ShadiError:
            return ""

    async def _workflow_id(self, task: dict[str, Any]) -> str:
        task_id = str(task["id"])
        cached = self._workflow_map.get(task_id)
        if cached:
            try:
                await self._request("GET", f"/api/workflows/{cached}")
                return cached
            except ShadiError:
                self._workflow_map.pop(task_id, None)

        created = (await self._request("POST", "/api/workflows", json={
            "name": f"NEXUS LAB · {task['title'][:80]}",
            "description": f"Local worker workflow for NEXUS LAB task {task_id}",
            "template": "custom",
        })).json()
        wid = str(created["id"])
        config = created.get("config") or {}
        config.update({
            "profile": "custom",
            "fields": task["schema"],
            "prompt": task["prompt"],
            "review_mode": True,
            "learn_from_corrections": False,
            "auto_deduplicate_exact": True,
            "preprocessing": {"normalize_digits": True, "remove_urls": False, "remove_phone_numbers": False, "remove_patterns": []},
        })
        await self._request("PUT", f"/api/workflows/{wid}/config", json={"config": config})
        self._workflow_map[task_id] = wid
        self._save_workflow_map()
        return wid

    async def process_chunk(
        self, task: dict[str, Any], chunk_id: str, records: list[dict[str, Any]],
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        await self.health()
        model_state = await self.model_status()
        if not model_state.get("ok"):
            raise ShadiError(f"Agent Shadi's local model is not ready: {model_state.get('message', 'Configure and test the local model in Agent Shadi first.')}")

        wid = await self._workflow_id(task)
        source_label = f"NEXUS LAB:{task['id']}:{chunk_id}"
        imported = 0
        for item in records:
            payload = {
                "text": str(item.get("text") or ""),
                "source": source_label,
                "posted_at": str(item.get("posted_at") or "") or None,
            }
            result = (await self._request("POST", f"/api/workflows/{wid}/messages/paste", json=payload)).json()
            imported += int(result.get("added", 0))

        run_result: dict[str, Any] | None = None
        try:
            started = (await self._request("POST", f"/api/workflows/{wid}/process", json={
                "include_processed": False,
                "limit": max(1, len(records)),
                "explicit_batch": True,
            })).json()
            run_id = str(started["run_id"])
            self.active_run_id = run_id
            run_result = await self._poll_run(wid, run_id, progress_callback)
        except ShadiError as exc:
            # A cancelled/finished run can leave no queued messages on retry. In that
            # case, existing per-source results are still fetched below.
            message = str(exc)
            if "There are no queued messages" not in message:
                raise
        finally:
            self.active_run_id = None

        all_records = await self._records(wid)
        chunk_records = [r for r in all_records if str(r.get("source") or "") == source_label]
        # Agent Shadi's current paste endpoint records its own paste index as
        # source_ref. Restore source identifiers/dates from the leased input.
        restored_records = restore_source_metadata(records, chunk_records)
        mapped: list[dict[str, Any]] = []
        for record in restored_records:
            source_text = str(record.get("source_text") or "")
            mapped.append({
                "source_text": source_text,
                "source_ref": str(record.get("source_ref") or ""),
                "posted_at": str(record.get("posted_at") or ""),
                "fingerprint": _fingerprint(source_text),
                "data": record.get("data") or {},
                "provenance": record.get("provenance") or {},
                "warnings": record.get("warnings") or [],
                "errors": record.get("errors") or [],
                "confidence": float(record.get("confidence") or 0),
            })

        run_status = str((run_result or {}).get("status") or "existing_results")
        if run_status in {"cancelled", "paused", "interrupted"}:
            raise ShadiInterrupted(f"Local Agent Shadi run ended in state '{run_status}'. The chunk will be released for a safe retry.")
        return {
            "records": mapped,
            "imported": imported,
            "run_status": run_status,
            "run_error": str((run_result or {}).get("error") or ""),
            "warning": "Results remain in Agent Shadi's needs_review state until a human approves them.",
        }

    async def _poll_run(
        self, workflow_id: str, run_id: str,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        terminal = {"completed", "completed_with_errors", "failed", "cancelled", "interrupted"}
        try:
            while True:
                run = (await self._request("GET", f"/api/runs/{run_id}")).json()
                state = str(run.get("status") or "")
                if progress_callback is not None:
                    try:
                        progress_callback(run)
                    except Exception:
                        # Monitoring must never interrupt local extraction.
                        pass
                if state in terminal:
                    return run
                await asyncio.sleep(0.75)
        except asyncio.CancelledError:
            # The lease guard may cancel this coroutine if ownership is lost.
            # Ask the local Shadi process to stop before allowing the chunk to retry.
            try:
                await self._request("POST", f"/api/runs/{run_id}/cancel")
            except Exception:
                pass
            raise

    async def _records(self, workflow_id: str) -> list[dict[str, Any]]:
        payload = (await self._request("GET", f"/api/workflows/{workflow_id}/records", params={"status": "all", "limit": 5000})).json()
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            return payload.get("items") or payload.get("records") or []
        return []

    async def run_status(self, run_id: str) -> dict[str, Any]:
        return (await self._request("GET", f"/api/runs/{run_id}")).json()

    async def control_run(self, action: str) -> None:
        if not self.active_run_id:
            return
        await self._request("POST", f"/api/runs/{self.active_run_id}/{action}")
