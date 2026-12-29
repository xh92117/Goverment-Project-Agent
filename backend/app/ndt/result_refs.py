"""Server-issued, run-scoped references to complete worker text results.

The existing output store owns immutable bytes. This adapter grants access only
after a real completed submission receipt; it never exposes the worker pager.
"""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.ndt.json_utils import canonical_json_hash
from deerflow.config.paths import get_paths
from deerflow.tools.scoped_tool_outputs import MAX_OUTPUT_PAGE_CHARS, ScopedToolOutputs, run_output_io


class ResultRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1] = 1
    ref_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    total_chars: int = Field(gt=0)


class ResultReferences:
    """One adapter per authenticated runtime, installed only for the new contract.

    ``binding_for_phase`` is the runtime's server-owned contract validator. It
    must return version, contract_revision, attempt_id and goal_ids. Neither it
    nor storage_root is a model parameter. Plans retain their own delivery store.
    """

    def __init__(self, control, binding_for_phase, *, storage_root=None):
        self.control = control
        self.binding_for_phase = binding_for_phase
        self.storage_root = storage_root or (
            get_paths().thread_dir(control.store.thread_id, user_id=control.store.owner).resolve() / "result-cache")
        self.lock = asyncio.Lock()

    def _state(self):
        state = self.control.state.setdefault("result_refs", {"version": 1, "submissions": {}, "issued": {}, "reads": {}, "accepted": {}})
        if (type(state.get("version")) is not int or state["version"] != 1
                or any(not isinstance(state.get(key), dict) for key in ("submissions", "issued", "reads", "accepted"))):
            raise PermissionError("Result reference protocol is unavailable")
        return state

    def _binding(self, phase_id):
        if phase_id == "lead" or phase_id not in self.control.state["children"]:
            raise PermissionError("Result producer is not an assigned worker")
        binding = copy.deepcopy(self.binding_for_phase(phase_id))
        if (not isinstance(binding, dict) or type(binding.get("version")) is not int or binding["version"] != 1
                or type(binding.get("contract_revision")) is not int or binding["contract_revision"] < 1
                or not isinstance(binding.get("attempt_id"), str) or not binding["attempt_id"]
                or not isinstance(binding.get("goal_ids"), list)
                or any(not isinstance(goal, str) or not goal for goal in binding["goal_ids"])):
            raise PermissionError("Result producer contract is unavailable")
        scope = {key: getattr(self.control.store, key) for key in ("owner", "thread_id", "project_id", "run_id")}
        if any(not isinstance(scope[key], str) or not scope[key] for key in ("owner", "thread_id", "run_id")):
            raise PermissionError("Result execution scope is unavailable")
        return {"scope": scope, "phase_id": phase_id, "contract": binding}

    def _storage(self, binding):
        scope = {"user_id": binding["scope"]["owner"], **{k: binding["scope"][k] for k in ("thread_id", "project_id", "run_id")},
                 "phase_id": binding["phase_id"], "producer_binding": canonical_json_hash(binding)}
        return ScopedToolOutputs(scope=scope, storage_root=self.storage_root), SimpleNamespace(context=scope)

    async def _identity(self, *, check_stop=True):
        await self.control.execution_identity()
        if check_stop and await self.control.check_stopped():
            raise PermissionError("Execution stopped before result access")

    async def save_submission(self, phase_id, body, *, tool_call_id):
        return await self.control.on_owner_loop(self._save_submission, phase_id, body, tool_call_id=tool_call_id)

    async def _save_submission(self, phase_id, body, *, tool_call_id):
        await self._identity()
        if not isinstance(body, str) or not body.strip() or not isinstance(tool_call_id, str) or not tool_call_id:
            raise ValueError("A complete result body and actual submission call are required")
        binding = self._binding(phase_id)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        async with self.lock:
            state = self._state()
            existing = state["submissions"].get(tool_call_id)
            if existing is not None:
                if existing["binding"] != binding or existing["body"]["sha256"] != digest:
                    raise PermissionError("Result submission identity changed")
                await self._page(existing, 0, 1)
                return copy.deepcopy(existing["body"])
            storage, runtime = self._storage(binding)
            body_ref = await run_output_io(storage.save, body, tool_name="stage_progress", outcome="submitted", runtime=runtime)
            submission = {"binding": binding, "body": body_ref, "call_id": tool_call_id}
            state["submissions"][tool_call_id] = submission
            try:
                await self.control.persist()
            except BaseException:
                # Bytes may remain orphaned, but no in-memory grant may escape a failed commit.
                state["submissions"].pop(tool_call_id, None)
                raise
            return copy.deepcopy(body_ref)

    async def _receipt(self, submission):
        receipt = await self.control.store.receipt(submission["call_id"])
        response = (receipt or {}).get("response") or {}
        if (not receipt or receipt.get("state") != "completed" or receipt.get("tool_name") != "stage_progress"
                or receipt.get("phase_id") != submission["binding"]["phase_id"]
                or response.get("type") != "tool" or response.get("status") != "success"
                or response.get("name") != "stage_progress"):
            raise PermissionError("Result submission has no completed worker receipt")
        try:
            payload = json.loads(response["content"])
        except (TypeError, ValueError, KeyError) as exc:
            raise PermissionError("Result submission receipt is invalid") from exc
        if (not isinstance(payload, dict) or payload.get("status") != "recorded"
                or payload.get("result_submission") != submission["body"]):
            raise PermissionError("Result body is not bound to the completed receipt")
        return payload

    async def issue(self, phase_id, *, completed_stage_call_id):
        return await self.control.on_owner_loop(self._issue, phase_id, completed_stage_call_id=completed_stage_call_id)

    async def _issue(self, phase_id, *, completed_stage_call_id):
        await self._identity()
        async with self.lock:
            state = self._state()
            submission = state["submissions"].get(completed_stage_call_id)
            if submission is None or submission["binding"] != self._binding(phase_id):
                raise PermissionError("Result submission belongs to another producer or attempt")
            payload = await self._receipt(submission)
            await self._page(submission, 0, 1)
            existing = next((row for row in state["issued"].values() if row["call_id"] == completed_stage_call_id), None)
            if existing is not None:
                return ResultRef.model_validate(existing["reference"])
            reference = ResultRef(ref_id=uuid4().hex, content_hash=submission["body"]["sha256"], total_chars=submission["body"]["total_chars"])
            state["issued"][reference.ref_id] = {**copy.deepcopy(submission), "reference": reference.model_dump(),
                                                "summary": str(payload.get("summary") or "")[:4000]}
            try:
                await self.control.persist()
            except BaseException:
                state["issued"].pop(reference.ref_id, None)
                raise
            return reference

    async def _lookup(self, ref_id, expected_hash):
        row = self._state()["issued"].get(ref_id)
        if row is None:
            raise PermissionError("Result reference was not issued in this execution")
        ref = ResultRef.model_validate(row["reference"])
        if (ref.ref_id != ref_id or ref.content_hash != expected_hash or ref.content_hash != row["body"]["sha256"]
                or ref.total_chars != row["body"]["total_chars"] or row["binding"] != self._binding(row["binding"]["phase_id"])):
            raise PermissionError("Result reference version or producer changed")
        await self._receipt(row)
        return row

    async def _page(self, row, offset, limit):
        storage, runtime = self._storage(row["binding"])
        return await run_output_io(storage.read, row["body"]["output_id"], row["body"]["sha256"], offset, limit, runtime=runtime)

    async def load_submission(self, phase_id, *, completed_stage_call_id):
        """Server-only adapter for existing domain checks; never marks lead review coverage."""
        return await self.control.on_owner_loop(self._load_submission, phase_id, completed_stage_call_id=completed_stage_call_id)

    async def _load_submission(self, phase_id, *, completed_stage_call_id):
        await self._identity()
        row = self._state()["submissions"].get(completed_stage_call_id)
        if row is None or row["binding"] != self._binding(phase_id):
            raise PermissionError("Result producer or attempt changed")
        await self._receipt(row)
        return await self._text(row)

    async def _text(self, row):
        # ponytail: reuse the hash-verifying pager. Very large texts rehash per
        # page; a future shared verified-stream reader can remove that cost.
        pieces, offset = [], 0
        while True:
            page = await self._page(row, offset, MAX_OUTPUT_PAGE_CHARS)
            pieces.append(page["content"])
            if page["next_offset"] is None:
                if row["binding"] != self._binding(row["binding"]["phase_id"]):
                    raise PermissionError("Result producer changed while reading")
                return "".join(pieces)
            offset = page["next_offset"]

    async def read(self, ref_id, expected_hash, offset=0, limit=MAX_OUTPUT_PAGE_CHARS):
        return await self.control.on_owner_loop(self._read, ref_id, expected_hash, offset=offset, limit=limit)

    async def _read(self, ref_id, expected_hash, *, offset, limit):
        await self._identity()
        async with self.lock:
            row = await self._lookup(ref_id, expected_hash)
            state = self._state()
            previous = state["reads"].get(ref_id, 0)
            if type(offset) is not int or offset > previous:
                raise ValueError("Read complete result pages consecutively from offset zero")
            page = await self._page(row, offset, limit)
            state["reads"][ref_id] = max(previous, offset + len(page["content"]))
            read_id = uuid4().hex
            previous_read = row.get("last_read_id")
            row["last_read_id"] = read_id
            try:
                await self.control.persist()
            except BaseException:
                state["reads"][ref_id] = previous
                if previous_read is None:
                    row.pop("last_read_id", None)
                else:
                    row["last_read_id"] = previous_read
                raise
            return {"reference": copy.deepcopy(row["reference"]), "content": page["content"], "offset": offset,
                    "next_offset": page["next_offset"], "read_id": read_id,
                    "complete_text_read": state["reads"][ref_id] == page["total_chars"]}

    async def accept(self, ref_id, expected_hash, *, decision, note):
        return await self.control.on_owner_loop(self._accept, ref_id, expected_hash, decision=decision, note=note)

    async def _accept(self, ref_id, expected_hash, *, decision, note):
        await self._identity()
        if decision not in {"accepted", "changes_required", "insufficient_evidence"} or not isinstance(note, str) or not note.strip():
            raise ValueError("An explicit result review is required")
        async with self.lock:
            row = await self._lookup(ref_id, expected_hash)
            state = self._state()
            if decision == "accepted" and state["reads"].get(ref_id, 0) != row["reference"]["total_chars"]:
                raise PermissionError("Read the complete original result before acceptance")
            await self._page(row, 0, 1)
            previous = state["accepted"].get(ref_id)
            state["accepted"][ref_id] = {"binding": copy.deepcopy(row["binding"]), "content_hash": expected_hash,
                                       "decision": decision, "note": note, "last_read_id": row.get("last_read_id")}
            try:
                await self.control.persist()
            except BaseException:
                if previous is None:
                    state["accepted"].pop(ref_id, None)
                else:
                    state["accepted"][ref_id] = previous
                raise

    async def resolve_accepted(self, ref_id, expected_hash):
        return await self.control.on_owner_loop(self._resolve_accepted, ref_id, expected_hash)

    async def review_body(self, ref_id, expected_hash):
        """Read the already reviewed full original without committing acceptance."""
        return await self.control.on_owner_loop(self._review_body, ref_id, expected_hash)

    async def _review_body(self, ref_id, expected_hash):
        await self._identity()
        row = await self._lookup(ref_id, expected_hash)
        if self._state()["reads"].get(ref_id, 0) != row["reference"]["total_chars"]:
            raise PermissionError("Read the complete original result before review")
        text = await self._text(row)
        await self._identity()
        return text

    async def _resolve_accepted(self, ref_id, expected_hash):
        # Stopping new execution does not erase already accepted deliverables.
        await self._identity(check_stop=False)
        row = await self._lookup(ref_id, expected_hash)
        accepted = self._state()["accepted"].get(ref_id) or {}
        if (accepted.get("decision") != "accepted" or accepted.get("binding") != row["binding"]
                or accepted.get("content_hash") != expected_hash):
            raise PermissionError("Result has not been accepted for this contract and attempt")
        text = await self._text(row)
        await self._identity(check_stop=False)
        return text

    def projection(self, reference, *, read_id=None):
        """Bounded view of a server-issued reference, for model-only projections."""
        self.control.check_identity()
        ref = ResultRef.model_validate(reference)
        row = self._state()["issued"].get(ref.ref_id)
        if (row is None or row["reference"] != ref.model_dump()
                or row["binding"] != self._binding(row["binding"]["phase_id"])):
            raise PermissionError("Result reference is no longer available")
        accepted = self._state()["accepted"].get(ref.ref_id) or {}
        review = (accepted if accepted.get("binding") == row["binding"] and accepted.get("content_hash") == ref.content_hash else {})
        return {"result_ref": ref.model_dump(), "summary": row["summary"],
                "current_unreviewed_page": bool(read_id and read_id == row.get("last_read_id") and read_id != review.get("last_read_id")),
                "review": {key: review[key] for key in ("decision", "note") if key in review}}

    def reader_tool(self):
        from langchain_core.tools import StructuredTool

        async def read_result(ref_id: str, expected_hash: str, offset: int = 0, limit: int = MAX_OUTPUT_PAGE_CHARS) -> str:
            """Read only an issued worker result, preserving its original hash; continue until next_offset is null."""
            return json.dumps(await self.read(ref_id, expected_hash, offset, limit), ensure_ascii=False)

        return StructuredTool.from_function(coroutine=read_result)
