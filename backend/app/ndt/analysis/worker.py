"""One durable FIFO native worker for the active platform runtime."""

import asyncio
import logging
import os
import signal
import threading
from contextlib import suppress
from uuid import uuid4

from app.gateway.project_store import make_project_store
from app.ndt.analysis.artifacts import InvalidAnalysisImage, analysis_root, store_analysis_images, store_execution
from app.ndt.analysis.repository import AnalysisRepository
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetService
from app.ndt.services import NdtConflictError, NdtNotFoundError, NdtProjectService
from app.ndt.software import SoftwareCatalog
from app.ndt.software_runtime import NativeExecutionError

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

    async def start(self) -> bool:
        if os.name not in {"nt", "posix"}:
            logger.warning("Native analysis worker is unsupported on os.name=%s", os.name)
            return False

        path = self.paths.base_dir / "software" / ".native-worker.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
        try:
            _acquire_worker_lock(handle)
        except OSError:
            handle.close()
            logger.info("Native analysis worker is already owned by another Gateway process")
            return False
        self.lock = handle
        try:
            await self.repository.recover_interrupted()
            self.task = asyncio.create_task(self._loop(), name="ndt-native-analysis")
            return True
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
        frozen = request.validation_snapshot_json
        stop = threading.Event()
        native = None
        artifact = None
        image_artifacts = []
        task_store = None
        requires_image = False
        execution = {
            "schema_version": "ndt-native-execution-v1",
            "outcome": "failed",
            "error_code": "input_unavailable",
            "vendor_result": None,
            "record_results": [],
            "vendor_json": None,
            "elapsed_seconds": None,
            "adapter_version": None,
            "platform": None,
            "binary_sha256": {},
            "warnings": [],
        }
        try:
            # Resolve the immutable package and recipe recorded at submission.
            catalog = SoftwareCatalog()
            try:
                package, digest, operation, adapter = await asyncio.to_thread(
                    catalog.resolve_recipe, request.recipe_id, request.recipe_version, frozen["software_version"], frozen["package_sha256"]
                )
            except (NdtConflictError, NdtNotFoundError):
                if not frozen.get("plugin_protocol"):
                    raise
                raise NativeExecutionError("plugin_version_unavailable") from None
            requires_image = adapter.result_kind == "vendor_image_unreviewed"
            execution.update(adapter.execution_defaults())
            skill_name = catalog.skill_name(package)
            if (
                package.software_id != frozen["software_id"]
                or digest != frozen["package_sha256"]
                or operation.id != frozen["operation_id"]
                or operation.version != frozen["operation_version"]
                or operation.sop_version != frozen["sop_version"]
                or frozen.get("adapter_id", adapter.adapter_id) != adapter.adapter_id
                or frozen.get("skill_name", skill_name) != skill_name
            ):
                raise ValueError("Software operation snapshot changed")
            snapshot = await datasets.get(request.project_id, request.dataset_id, version=request.dataset_revision)
            if snapshot.model_dump(mode="json") != frozen["dataset"]:
                raise ValueError("Dataset snapshot changed")
            parameters = frozen["request"]["parameters"]
            if not package.is_plugin and (resolve_parameters := getattr(adapter, "resolve_parameters", None)):
                resolved = resolve_parameters({name: ParameterSource.model_validate(value) for name, value in parameters.items()})
                if resolved != frozen.get("parameter_resolution"):
                    raise ValueError("Software parameter resolution changed")
            raw, metadata = await adapter.input_paths(datasets, snapshot)
            runtime = await asyncio.to_thread(catalog.operation_runtime, package, adapter, skill_name, for_worker=True)
            if not runtime["can_execute"]:
                execution["error_code"] = "plugin_unavailable" if package.is_plugin else "runtime_unavailable"
            elif self.stopping.is_set():
                execution.update(outcome="needs_attention", error_code="worker_interrupted")
            else:
                if "task_execution" in frozen:
                    from app.ndt.analysis import AnalysisSubmitRequest
                    from app.ndt.analysis.authorization import verify_task_execution
                    from app.ndt.approval_store import ApprovalStore
                    from app.ndt.json_utils import canonical_json_hash
                    submitted = AnalysisSubmitRequest.model_validate(frozen["request"])
                    request_hash = canonical_json_hash({"project_id": request.project_id, **submitted.model_dump(mode="json")})
                    if request_hash != request.payload_hash:
                        raise NativeExecutionError("execution_authorization_unavailable")
                    await datasets.projects.get_project(request.project_id)
                    raw, metadata = await adapter.input_paths(datasets, snapshot)
                    await verify_task_execution(self.repository._sf, frozen["task_execution"], owner=request.owner_user_id,
                        project_id=request.project_id, request=submitted, request_hash=request_hash)
                    scope = frozen["task_execution"]["scope"]
                    task_store = ApprovalStore(self.repository._sf, owner=request.owner_user_id, project_id=request.project_id,
                                               thread_id=scope["thread_id"], run_id=scope["run_id"])
                work = analysis_root(self.paths, request.owner_user_id) / request.analysis_id / attempt.attempt_id / "native"
                execution_options = {"frozen": frozen} if package.is_plugin else {}
                native = asyncio.create_task(asyncio.to_thread(adapter.execute, work, raw, metadata, frozen["dataset"], stop, parameters, **execution_options))
                while not native.done():
                    current = await self.repository.get_analysis_status(request.owner_user_id, request.project_id, request.analysis_id)
                    if (self.stopping.is_set() or current is None or current["state"] != "running"
                            or task_store is not None and await task_store.execution_stopped()):
                        stop.set()
                    await asyncio.sleep(0.1)
                execution.update(await native)
                # An accepted result requires a live project and unchanged input originals.
                if execution["outcome"] == "succeeded":
                    await datasets.projects.get_project(request.project_id)
                    await adapter.input_paths(datasets, snapshot)
        except NativeExecutionError as exc:
            execution["error_code"] = exc.code
        except asyncio.CancelledError:
            stop.set()
            if native is not None:
                with suppress(Exception):
                    execution.update(await asyncio.shield(native))
            execution.update(outcome="needs_attention", error_code="worker_interrupted", vendor_result=None, vendor_json=None, record_results=[])
        except Exception:
            stop.set()
            if native is not None:
                with suppress(Exception):
                    finished = await asyncio.shield(native)
                    if finished["outcome"] == "needs_attention":
                        execution.update(finished)
            if execution["outcome"] != "needs_attention":
                execution.update(outcome="failed", error_code="input_or_environment_changed", vendor_result=None, vendor_json=None, record_results=[])
            logger.exception("Native execution could not be accepted: %s", request.analysis_id)
        bmp = execution.pop("image_bmp", None)
        if execution["outcome"] == "succeeded" and requires_image:
            try:
                resolution = frozen.get("parameter_resolution") or {}
                settings = resolution.get("sdk_settings") or {}
                requested_size = settings.get("image_size") or resolution.get("image_size")
                expected_size = (requested_size["width"], requested_size["height"]) if requested_size else None
                execution["images"], image_artifacts = await asyncio.to_thread(
                    store_analysis_images, self.paths, request.owner_user_id, request.analysis_id, attempt.attempt_id, bmp, expected_size
                )
            except InvalidAnalysisImage:
                execution.update(outcome="failed", error_code="result_image_invalid")
            except Exception:
                execution.update(outcome="failed", error_code="result_storage_failed")
                logger.exception("Native image storage failed: %s", request.analysis_id)
        execution["provenance"] = {key: value for key, value in frozen.items() if key != "dataset"}
        try:
            artifact = await asyncio.to_thread(store_execution, self.paths, request.owner_user_id, request.analysis_id, attempt.attempt_id, execution)
        except (OSError, TypeError, ValueError):
            if execution["outcome"] != "needs_attention":
                execution.update(outcome="failed", error_code="result_storage_failed")
            logger.exception("Native result storage failed: %s", request.analysis_id)
        for retry in range(3):
            try:
                await self.repository.finish(request, attempt, outcome=execution["outcome"], artifact=artifact, execution=execution, image_artifacts=image_artifacts)
                break
            except Exception:
                current = await self.repository.get_analysis_status(request.owner_user_id, request.project_id, request.analysis_id)
                if current and current["state"] not in {"running", "cancel_requested"}:
                    break  # A commit may have succeeded before its response failed.
                if retry == 2:
                    raise
                await asyncio.sleep(0.1)
        return True


async def main() -> None:
    """Run the native queue as the sole process of its Linux container."""
    if os.name != "posix":
        raise RuntimeError("Standalone native analysis worker requires Linux")
    from app.gateway.config import get_gateway_config
    from app.ndt.migrations import ensure_schema
    from deerflow.config.app_config import get_app_config
    from deerflow.config.paths import get_paths
    from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine_from_config

    await init_engine_from_config(get_app_config().database, include_auth_models=get_gateway_config().enable_local_auth)
    try:
        engine = get_engine()
        factory = get_session_factory()
        if engine is None or factory is None:
            raise RuntimeError("Native analysis requires a persistent database")
        await ensure_schema(engine)
        worker = NativeAnalysisWorker(factory, get_paths())
        if not await worker.start():
            raise RuntimeError("Native analysis worker lock is held by another process")
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for name in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(name, stopping.set)
        shutdown = asyncio.create_task(stopping.wait(), name="ndt-worker-shutdown")
        try:
            done, _pending = await asyncio.wait({shutdown, worker.task}, return_when=asyncio.FIRST_COMPLETED)
            if worker.task in done:
                worker.task.result()
                raise RuntimeError("Native analysis worker stopped unexpectedly")
        finally:
            shutdown.cancel()
            await worker.close()
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(main())
