"""One durable FIFO native worker for the active platform runtime."""

import asyncio
import logging
import os
import threading
from uuid import uuid4

from app.gateway.project_store import make_project_store
from app.ndt.analysis.artifacts import analysis_root, store_execution
from app.ndt.analysis.repository import AnalysisRepository
from app.ndt.datasets import DatasetService
from app.ndt.services import NdtProjectService
from app.ndt.software_runtime import RESULT_WARNINGS, execute_vendor, runtime_adapter_version, runtime_binary_hashes

logger = logging.getLogger(__name__)


def _acquire_worker_lock(handle, platform_name: str = os.name) -> None:
    if platform_name == "nt":
        import msvcrt

        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    if platform_name == "posix":
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    raise OSError(f"Unsupported native worker platform: {platform_name}")


class NativeAnalysisWorker:
    def __init__(self, session_factory, paths, datasets_factory=None):
        self.repository = AnalysisRepository(session_factory)
        self.paths = paths
        self.worker_id = uuid4().hex
        self.stopping = threading.Event()
        self.task = None
        self.lock = None
        self.datasets_factory = datasets_factory or self._datasets

    def _datasets(self, owner):
        projects = NdtProjectService(owner_user_id=owner, repository=self.repository, project_store=make_project_store(owner))
        return DatasetService(owner=owner, repository=self.repository, projects=projects, paths=self.paths, max_file_bytes=None)

    async def start(self):
        if os.name not in {"nt", "posix"}:
            logger.warning("Native analysis worker is unsupported on os.name=%s", os.name)
            return

        path = self.paths.base_dir / "software" / ".native-worker.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        try:
            _acquire_worker_lock(handle)
        except OSError:
            handle.close()
            logger.info("Native analysis worker is already owned by another Gateway process")
            return
        self.lock = handle
        try:
            await self.repository.recover_interrupted()
            self.task = asyncio.create_task(self._loop(), name="ndt-native-analysis")
        except BaseException:
            self.lock.close()
            self.lock = None
            raise

    async def close(self):
        self.stopping.set()
        try:
            if self.task:
                await self.task  # Native child is stopped before releasing ownership.
        finally:
            if self.lock:
                self.lock.close()
                self.lock = None

    async def _loop(self):
        while not self.stopping.is_set():
            try:
                if await self.run_once():
                    continue
            except Exception:
                logger.exception("Native analysis worker cycle failed")
                try:
                    await self.repository.recover_interrupted()
                except Exception:
                    logger.exception("Native analysis interruption recovery failed")
            await asyncio.sleep(0.5)

    async def run_once(self) -> bool:
        claimed = await self.repository.claim_next(self.worker_id)
        if claimed is None:
            return False
        request, attempt = claimed
        datasets = self.datasets_factory(request.owner_user_id)
        stop = threading.Event()
        native = None
        artifact = None
        execution = {
            "schema_version": "ndt-native-execution-v1",
            "outcome": "failed",
            "error_code": "input_unavailable",
            "vendor_result": None,
            "record_results": [],
            "vendor_json": None,
            "elapsed_seconds": None,
            "adapter_version": runtime_adapter_version(),
            "binary_sha256": runtime_binary_hashes(),
            "warnings": RESULT_WARNINGS,
        }
        try:
            snapshot = await datasets.get(request.project_id, request.dataset_id, version=request.dataset_revision)
            frozen = request.validation_snapshot_json
            if snapshot.model_dump(mode="json") != frozen["dataset"]:
                raise ValueError("Dataset snapshot changed")
            raw = await datasets.raw_path(snapshot)
            metadata = await datasets.companion_path(snapshot)
            # Preserve the exact catalog/SOP version accepted at submission.
            from app.ndt.software import SoftwareCatalog

            SoftwareCatalog().get(frozen["software_id"], frozen["software_version"], frozen["package_sha256"])
            work = analysis_root(self.paths, request.owner_user_id) / request.analysis_id / attempt.attempt_id / "native"
            native = asyncio.create_task(asyncio.to_thread(execute_vendor, work, raw, metadata, frozen["dataset"], stop, frozen["request"]["parameters"]))
            while not native.done():
                current = await self.repository.get_analysis_status(request.owner_user_id, request.project_id, request.analysis_id)
                if self.stopping.is_set() or current is None or current["state"] != "running":
                    stop.set()
                await asyncio.sleep(0.1)
            execution = await native
            # Deleting the project or changing originals during execution cannot
            # publish an accepted result even if the native program completed.
            await datasets.projects.get_project(request.project_id)
            await datasets.raw_path(snapshot)
        except asyncio.CancelledError:
            stop.set()
            if native:
                execution = await asyncio.shield(native)
            execution.update(outcome="needs_attention", error_code="worker_interrupted", vendor_result=None, vendor_json=None)
        except Exception:
            stop.set()
            if native:
                await asyncio.shield(native)
            execution.update(outcome="failed", error_code="input_or_environment_changed", vendor_result=None, vendor_json=None)
            logger.exception("Native execution could not be accepted: %s", request.analysis_id)
        execution["provenance"] = {key: value for key, value in request.validation_snapshot_json.items() if key != "dataset"}
        try:
            artifact = await asyncio.to_thread(store_execution, self.paths, request.owner_user_id, request.analysis_id, attempt.attempt_id, execution)
        except OSError:
            execution.update(outcome="failed", error_code="result_storage_failed")
            logger.exception("Native result storage failed: %s", request.analysis_id)
        for retry in range(3):
            try:
                await self.repository.finish(request, attempt, outcome=execution["outcome"], artifact=artifact, execution=execution)
                break
            except Exception:
                current = await self.repository.get_analysis_status(request.owner_user_id, request.project_id, request.analysis_id)
                if current and current["state"] not in {"running", "cancel_requested"}:
                    break  # A commit may have succeeded before its response failed.
                if retry == 2:
                    raise
                await asyncio.sleep(0.1)
        return True
