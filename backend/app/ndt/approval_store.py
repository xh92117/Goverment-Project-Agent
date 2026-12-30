"""Owner-bound durable execution proposals, decisions, grants, and receipts."""

import copy
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Text, and_, case, cast, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from deerflow.tools.ndt_protocol import NATIVE_MESSAGES
from app.ndt.models import NdtApprovalRow, NdtExecutionPlanRow, NdtExecutionSnapshotRow, NdtResearchContentRow, NdtToolExecutionRow
from deerflow.runtime.diagnostics import measured_async, record

logger = logging.getLogger(__name__)
_CONTENT_REF = "__ndt_content_ref"


class ApprovalConflict(ValueError):
    pass


class ApprovalStopped(ApprovalConflict):
    def __init__(self, decision):
        super().__init__("用户已停止本次运行，不能再发起审批。")
        self.decision = decision


def has_stop_decision(approvals):
    return any((row.get("decision") or {}).get("option_id") == "stop" for row in approvals)


class ApprovalStore:
    def __init__(self, sf, *, owner, thread_id, project_id, run_id):
        self.sf = sf
        self.owner, self.thread_id, self.project_id, self.run_id = owner, thread_id, project_id, run_id

    def scope(self, model):
        return (model.owner_user_id == self.owner, model.thread_id == self.thread_id,
                model.project_id == self.project_id, model.run_id == self.run_id)

    @staticmethod
    def view(row):
        return {"approval_id": row.approval_id, "phase_id": row.phase_id, "revision": row.revision,
                "state": row.state, "proposal": copy.deepcopy(row.proposal_json),
                "decision": copy.deepcopy(row.decision_json), "grant": copy.deepcopy(row.grant_json)}

    async def list(self):
        async with self.sf() as session:
            rows = (await session.scalars(select(NdtApprovalRow).where(*self.scope(NdtApprovalRow))
                                          .order_by(NdtApprovalRow.created_at, NdtApprovalRow.approval_id))).all()
            return [self.view(row) for row in rows]

    async def get(self, approval_id):
        async with self.sf() as session:
            row = await session.scalar(select(NdtApprovalRow).where(
                NdtApprovalRow.approval_id == approval_id, *self.scope(NdtApprovalRow)))
            if row is None:
                raise KeyError("Approval is unavailable in this conversation")
            return self.view(row)

    async def _lock_run(self, session):
        # Serialize approval writers for this run. An UPDATE also acquires the
        # SQLite writer lock before any reads, so create and stop cannot race.
        snapshot = NdtExecutionSnapshotRow
        locked = await session.scalar(update(snapshot).where(*self.scope(snapshot))
            .values(revision=snapshot.revision).returning(snapshot.run_id))
        if locked is None:
            raise KeyError("Execution approval is unavailable in this conversation")

    async def _stop_decision(self, session):
        row = await session.scalar(select(NdtApprovalRow).where(*self.scope(NdtApprovalRow),
            NdtApprovalRow.decision_json["option_id"].as_string() == "stop").limit(1))
        return self.view(row) if row is not None else None

    async def stop_decision(self):
        async with self.sf() as session:
            return await self._stop_decision(session)

    async def request_stop(self):
        """Persist stop before awaiting worker cleanup, preserving concurrent progress."""
        async with self.sf() as session:
            await self._lock_run(session)
            row = await session.scalar(select(NdtExecutionSnapshotRow).where(*self.scope(NdtExecutionSnapshotRow)))
            row.runtime_json = {**row.runtime_json, "stopped": True}
            row.state = "interrupted"
            row.revision += 1
            row.updated_at = datetime.now(UTC)
            await self._cancel_pending(session)
            await session.commit()

    async def execution_stopped(self):
        async with self.sf() as session:
            row = (await session.execute(select(NdtExecutionSnapshotRow.state, NdtExecutionSnapshotRow.runtime_json["stopped"])
                .where(*self.scope(NdtExecutionSnapshotRow)))).first()
            if row is None:
                raise KeyError("Execution approval is unavailable in this conversation")
            return row.state == "interrupted" or bool(row[1]) or await self._stop_decision(session) is not None

    async def _cancel_pending(self, session):
        await session.execute(update(NdtApprovalRow).where(*self.scope(NdtApprovalRow),
            NdtApprovalRow.state == "pending").values(state="cancelled", grant_json=None,
            revision=NdtApprovalRow.revision + 1, updated_at=datetime.now(UTC)))

    async def cancel_stopped_pending(self):
        """Clear approvals left by an older run that published after stop."""
        async with self.sf() as session:
            await self._lock_run(session)
            if await self._stop_decision(session) is not None:
                await self._cancel_pending(session)
                await session.commit()

    @staticmethod
    def _grant(proposal, kind):
        return {"kind": kind, "binding": proposal["binding"], "arguments_hash": proposal["arguments_hash"],
                "invocation_id": proposal.get("invocation_id", "")}

    async def create(self, phase_id, proposal, *, lead_choice=None):
        async with self.sf() as session:
            await self._lock_run(session)
            if stopped := await self._stop_decision(session):
                raise ApprovalStopped(stopped)
            row = NdtApprovalRow(approval_id=uuid4().hex, owner_user_id=self.owner,
                                 thread_id=self.thread_id, project_id=self.project_id, run_id=self.run_id,
                                 phase_id=phase_id, proposal_json=copy.deepcopy(proposal))
            if lead_choice is not None:
                permitted = {"tool_allowance": "once", "stage_continue": "phase"}.get(proposal["operation"])
                if not permitted or not proposal.get("auto_review") or lead_choice not in {permitted, "decline"} or (lead_choice != "decline" and
                        lead_choice not in {option["id"] for option in proposal["options"]}):
                    raise ApprovalConflict("主智能体的决定超出本次申请范围。")
                row.state = "decided"
                row.decision_json = {"option_id": lead_choice, "actor": "lead"}
                row.grant_json = None if lead_choice == "decline" else self._grant(proposal, lead_choice)
            session.add(row)
            await session.commit()
            return self.view(row)

    async def decide(self, approval_id, *, revision, option_id, idempotency_key, instruction=""):
        decision = {"option_id": option_id, "idempotency_key": idempotency_key, "instruction": instruction.strip()}
        async with self.sf() as session:
            await self._lock_run(session)
            row = await session.scalar(select(NdtApprovalRow).where(
                NdtApprovalRow.approval_id == approval_id, *self.scope(NdtApprovalRow)))
            if row is None:
                raise KeyError("Approval is unavailable in this conversation")
            if row.decision_json == decision and row.state == "decided":
                return self.view(row)
            if row.state != "pending" or row.revision != revision:
                raise ApprovalConflict("授权申请已变化，请重新读取。")
            if option_id not in {option["id"] for option in row.proposal_json["options"]}:
                raise ApprovalConflict("该选项不属于当前授权申请。")
            if option_id == "adjust" and not instruction.strip():
                raise ApprovalConflict("请说明需要调整的策略或范围。")
            if option_id != "adjust" and instruction.strip():
                raise ApprovalConflict("仅调整方案选项接受补充要求。")
            grant = None
            if option_id in {"once", "phase"}:
                grant = self._grant(row.proposal_json, option_id)
            changed = await session.execute(update(NdtApprovalRow).where(
                NdtApprovalRow.approval_id == approval_id, *self.scope(NdtApprovalRow),
                NdtApprovalRow.state == "pending", NdtApprovalRow.revision == revision)
                .values(state="decided", decision_json=decision, grant_json=grant, revision=revision + 1,
                        updated_at=datetime.now(UTC)))
            if changed.rowcount != 1:
                await session.rollback()
                accepted = await self.get(approval_id)
                if accepted["state"] == "decided" and accepted["decision"] == decision:
                    return accepted
                raise ApprovalConflict("授权已由另一个请求处理，请刷新。")
            if option_id == "stop":
                await self._cancel_pending(session)
            await session.commit()
        return await self.get(approval_id)

    async def replace_pending(self, row, proposal):
        """Invalidate and replace one stale proposal atomically, including races."""
        async with self.sf() as session:
            await self._lock_run(session)
            if stopped := await self._stop_decision(session):
                raise ApprovalStopped(stopped)
            changed = await session.execute(update(NdtApprovalRow).where(
                NdtApprovalRow.approval_id == row["approval_id"], *self.scope(NdtApprovalRow),
                NdtApprovalRow.state == "pending", NdtApprovalRow.revision == row["revision"])
                .values(state="stale", grant_json=None, revision=row["revision"] + 1, updated_at=datetime.now(UTC)))
            if changed.rowcount != 1:
                await session.rollback()
                raise ApprovalConflict("申请已由另一个请求更新，请重新读取。")
            replacement = NdtApprovalRow(approval_id=uuid4().hex, owner_user_id=self.owner,
                thread_id=self.thread_id, project_id=self.project_id, run_id=self.run_id,
                phase_id=row["phase_id"], proposal_json=copy.deepcopy(proposal))
            session.add(replacement)
            await session.commit()
            return self.view(replacement)

    async def invalidate(self, approval_id):
        async with self.sf() as session:
            await session.execute(update(NdtApprovalRow).where(
                NdtApprovalRow.approval_id == approval_id, *self.scope(NdtApprovalRow),
                NdtApprovalRow.state.in_(["pending", "decided"]))
                .values(state="stale", grant_json=None, revision=NdtApprovalRow.revision + 1,
                        updated_at=datetime.now(UTC)))
            await session.commit()

    async def cancel(self):
        async with self.sf() as session:
            await session.execute(update(NdtApprovalRow).where(*self.scope(NdtApprovalRow),
                NdtApprovalRow.state.in_(["pending", "decided"])).values(state="cancelled", grant_json=None, updated_at=datetime.now(UTC)))
            await session.commit()

    async def snapshot(self):
        async with self.sf() as session:
            row = await session.scalar(select(NdtExecutionSnapshotRow).where(*self.scope(NdtExecutionSnapshotRow)))
            if row is None:
                return None
            runtime = copy.deepcopy(row.runtime_json)
            research = runtime.get("research")
            sources = self._research_sources(runtime)
            if research is not None:
                version = research.get("version")
                has_refs = any(_CONTENT_REF in source for source in sources)
                if (type(version) is not int or version not in {1, 2}
                        or (version == 1 and any(_CONTENT_REF in source or not isinstance(source.get("content"), str) for source in sources))
                        or (version == 2 and not has_refs)
                        or (version == 2 and any(_CONTENT_REF not in source or "content" in source for source in sources))):
                    raise ApprovalConflict("研究快照格式不受支持，不能恢复该运行。")
                if any(not isinstance(source[_CONTENT_REF], str) or len(source[_CONTENT_REF]) != 64
                       or any(char not in "0123456789abcdef" for char in source[_CONTENT_REF])
                       for source in sources if _CONTENT_REF in source):
                    raise ApprovalConflict("研究正文引用损坏，不能恢复该运行。")
            hashes = {source[_CONTENT_REF] for source in sources if _CONTENT_REF in source}
            if hashes:
                bodies = dict((await session.execute(select(NdtResearchContentRow.content_hash, NdtResearchContentRow.content)
                    .where(*self.scope(NdtResearchContentRow), NdtResearchContentRow.content_hash.in_(hashes)))).all())
                if hashes != bodies.keys() or any(hashlib.sha256(body.encode()).hexdigest() != key for key, body in bodies.items()):
                    raise ApprovalConflict("研究正文缺失或损坏，不能恢复该运行。")
                for source in sources:
                    if _CONTENT_REF in source:
                        source["content"] = bodies[source.pop(_CONTENT_REF)]
                research["version"] = 1  # Hydrated logical ledger; storage version 2 is never passed to ResearchRun.
            return {"state": row.state, "config": copy.deepcopy(row.config_json), "runtime": runtime, "revision": row.revision}

    async def read_origin_contract(self, contract_ref, origin_thread_id):
        """Read one exact original contract in this owner's project, never its grants."""
        from app.ndt.task_authorization import validate_task_policy
        from app.ndt.task_contract import contract_reference, validate_task_contract

        if not isinstance(contract_ref, dict) or not isinstance(origin_thread_id, str) or not origin_thread_id:
            raise ApprovalConflict("原计划合同引用不可用。")
        async with self.sf() as session:
            rows = (await session.execute(select(NdtExecutionSnapshotRow.run_id,
                NdtExecutionSnapshotRow.runtime_json["task_policy"].label("policy"),
                NdtExecutionSnapshotRow.runtime_json["task_contract"].label("contract")).where(
                NdtExecutionSnapshotRow.owner_user_id == self.owner,
                NdtExecutionSnapshotRow.project_id == self.project_id,
                NdtExecutionSnapshotRow.thread_id == origin_thread_id,
                NdtExecutionSnapshotRow.runtime_json["task_contract"]["contract_id"].as_string() == contract_ref.get("contract_id")
            ).limit(2))).all()
            if len(rows) != 1:
                raise ApprovalConflict("无法唯一核对原计划的任务合同。")
            row = rows[0]
            policy = validate_task_policy(row.policy, owner=self.owner,
                thread_id=origin_thread_id, project_id=self.project_id, run_id=row.run_id)
            contract = validate_task_contract(row.contract, policy)
            if contract_reference(contract) != contract_ref or contract["state"] != "ready":
                raise ApprovalConflict("原计划合同修订或内容已变化。")
            return contract

    @staticmethod
    def _research_sources(runtime):
        return [source for task in (runtime.get("research") or {}).get("tasks", {}).values()
                for source in task.get("evidence", {}).values()]

    @measured_async("snapshot.save")
    async def save(self, *, config, runtime, state="running"):
        started = time.perf_counter()
        saved = copy.deepcopy(runtime)
        if saved.get("stopped"):
            state = "interrupted"
        research = saved.get("research")
        bodies = {}
        if research is not None and (type(research.get("version")) is not int or research["version"] != 1):
            raise ApprovalConflict("研究快照格式不受支持，不能保存该运行。")
        for source in self._research_sources(saved):
            if _CONTENT_REF in source:
                raise ApprovalConflict("保存研究快照必须提供完整正文。")
            if not isinstance(source.get("content"), str):
                raise ApprovalConflict("保存研究快照必须提供完整正文。")
            body = source.pop("content")
            key = hashlib.sha256(body.encode()).hexdigest()
            source[_CONTENT_REF] = key
            bodies[key] = body
        if bodies:
            research["version"] = 2  # Older inline-only readers must reject references before execution resumes.
        content_bytes = content_count = 0
        async with self.sf() as session:
            insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
            # Start with a scoped write, not a SELECT followed by an upgrade
            # of a stale SQLite read snapshot while another run is saving.
            statement = insert(NdtExecutionSnapshotRow).values(
                run_id=self.run_id, owner_user_id=self.owner, thread_id=self.thread_id,
                project_id=self.project_id, config_json=copy.deepcopy(config), runtime_json=saved,
                state=state, revision=1, updated_at=datetime.now(UTC))
            # The update can reuse the proposed row without serializing both JSON values again.
            incoming = statement.excluded
            # The row lock of this UPSERT makes stop monotonic across controllers.
            # Merge only the stop bit; never restore another writer's old budget.
            stopped = NdtExecutionSnapshotRow.runtime_json["stopped"].as_boolean().is_(True)
            if session.bind.dialect.name == "sqlite":
                stopped_runtime = func.json_set(incoming.runtime_json, "$.stopped", func.json("true"))
            else:
                stopped_runtime = cast(func.jsonb_set(cast(incoming.runtime_json, JSONB),
                    literal(["stopped"], type_=ARRAY(Text)), literal(True, type_=JSONB)), NdtExecutionSnapshotRow.runtime_json.type)
            recorded = await session.scalar(statement.on_conflict_do_update(
                    index_elements=["run_id"], where=and_(*self.scope(NdtExecutionSnapshotRow)),
                    set_={"config_json": incoming.config_json,
                        "runtime_json": case((stopped, stopped_runtime), else_=incoming.runtime_json),
                        "state": case((stopped, "interrupted"), else_=incoming.state), "revision": NdtExecutionSnapshotRow.revision + 1,
                        "updated_at": incoming.updated_at})
                .returning(NdtExecutionSnapshotRow.run_id))
            if recorded is None:
                raise ApprovalConflict("运行快照范围不匹配，不能覆盖其他会话的进度。")
            if bodies:
                existing = set((await session.scalars(select(NdtResearchContentRow.content_hash)
                    .where(*self.scope(NdtResearchContentRow), NdtResearchContentRow.content_hash.in_(bodies)))).all())
                for key in bodies.keys() - existing:
                    insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
                    inserted = await session.scalar(insert(NdtResearchContentRow).values(
                        run_id=self.run_id, owner_user_id=self.owner, thread_id=self.thread_id,
                        project_id=self.project_id, content_hash=key, content=bodies[key])
                        .on_conflict_do_nothing(index_elements=["run_id", "content_hash"])
                        .returning(NdtResearchContentRow.content_hash))
                    if inserted is None:
                        # A concurrent cancellation/continuation may save the same
                        # legacy inline body. Its scoped identity must still match.
                        if await session.scalar(select(NdtResearchContentRow.content_hash).where(
                                *self.scope(NdtResearchContentRow), NdtResearchContentRow.content_hash == key)) is None:
                            raise ApprovalConflict("研究正文范围不匹配，不能保存该运行。")
                    else:
                        content_bytes += len(bodies[key].encode())
                        content_count += 1
            await session.commit()
        record("snapshot.new_content_bytes", content_bytes)
        record("snapshot.new_content_count", content_count)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("NDT snapshot saved run_id=%s runtime_json_bytes=%s config_json_bytes=%s new_content_bytes=%s new_content_count=%s elapsed_ms=%.2f",
                self.run_id, len(json.dumps(saved, ensure_ascii=False).encode()), len(json.dumps(config, ensure_ascii=False).encode()),
                content_bytes, content_count, (time.perf_counter() - started) * 1000)

    async def delivery_calls_settled(self, plan_ids=(), *, require_plan_delivery=False):
        """A delivery retry cannot resolve pending or unknown tool effects."""
        async with self.sf() as session:
            unsettled = await session.scalar(select(NdtToolExecutionRow.call_id).where(
                *self.scope(NdtToolExecutionRow), NdtToolExecutionRow.state != "completed").limit(1))
            if unsettled is not None:
                return False
            requested = set(plan_ids)
            if requested:
                bound = await session.scalar(select(NdtExecutionSnapshotRow.runtime_json["plans"]).where(
                    *self.scope(NdtExecutionSnapshotRow)))
                if not isinstance(bound, dict) or not requested <= set(bound.values()):
                    return False
                rows = (await session.execute(select(NdtExecutionPlanRow.plan_id, NdtExecutionPlanRow.results_json["completion"]).where(
                    *NdtExecutionPlanRow.visible_to(owner=self.owner, project_id=self.project_id, thread_id=self.thread_id),
                    NdtExecutionPlanRow.plan_id.in_(requested),
                    NdtExecutionPlanRow.status == "completed"))).all()
                if {plan_id for plan_id, _ in rows} != requested:
                    return False
                if not require_plan_delivery or any(isinstance(done, dict) and bound.get(done.get("call_id")) == plan_id
                        and (done.get("reviewed_nodes") or done.get("resumed_nodes")) for plan_id, done in rows):
                    return True
                # Earlier plans have no completion marker. Their full, run-scoped
                # tool receipts can still prove which transition the receiving lead made.
                legacy_ids = {plan_id for plan_id, done in rows if not done}
                legacy_calls = [key for key, plan_id in bound.items() if plan_id in legacy_ids]
                if legacy_calls:
                    receipts = await session.execute(select(NdtToolExecutionRow.call_id, NdtToolExecutionRow.response_json).where(
                        *self.scope(NdtToolExecutionRow), NdtToolExecutionRow.call_id.in_(legacy_calls),
                        NdtToolExecutionRow.tool_name.in_(["ndt_action", "resume_plan"]), NdtToolExecutionRow.phase_id == "lead",
                        NdtToolExecutionRow.state == "completed"))
                    for key, response in receipts:
                        try:
                            packet = json.loads(response["content"])
                            data = packet["data"]
                            if (packet["state"] == "succeeded" and data["plan_id"] == bound[key] and data["status"] == "completed"
                                    and (data.get("reviewed_nodes") or data.get("resumed_nodes"))):
                                return True
                        except (KeyError, TypeError, ValueError):
                            continue
                return False
            return not require_plan_delivery

    async def assigned_plan_node(self, phase_id, plan_ids):
        """Recover the original worker contract for a phase saved before expert_role was recorded."""
        if not plan_ids:
            return None
        async with self.sf() as session:
            plans = await session.execute(select(NdtExecutionPlanRow.definition_json["nodes"],
                NdtExecutionPlanRow.results_json["nodes"]).where(
                *NdtExecutionPlanRow.visible_to(owner=self.owner, project_id=self.project_id, thread_id=self.thread_id),
                NdtExecutionPlanRow.plan_id.in_(plan_ids)))
            for nodes, results in plans:
                for result in results or []:
                    if any(attempt.get("delegation_id") == phase_id for attempt in result.get("attempts", [])):
                        return next((node for node in nodes if node["node_id"] == result["node_id"]), None)
        return None

    async def receipt(self, call_id):
        async with self.sf() as session:
            row = await session.scalar(select(NdtToolExecutionRow).where(
                NdtToolExecutionRow.call_id == call_id, *self.scope(NdtToolExecutionRow)))
            return None if row is None else {"state": row.state, "arguments_hash": row.arguments_hash,
                                            "response": copy.deepcopy(row.response_json), "call_id": row.call_id,
                                            "phase_id": row.phase_id, "tool_name": row.tool_name}

    async def effect_receipts(self):
        """Read this run's complete effect history, including native action truth."""
        from app.ndt.json_utils import canonical_json_hash
        from app.ndt.models import NdtActionRow

        async with self.sf() as session:
            rows = (await session.scalars(select(NdtToolExecutionRow).where(*self.scope(NdtToolExecutionRow))
                .order_by(NdtToolExecutionRow.updated_at, NdtToolExecutionRow.call_id))).all()
            action_ids = [canonical_json_hash([row.call_id, "ndt_action"]) for row in rows if row.tool_name in NATIVE_MESSAGES]
            actions = {}
            # Keep complete chains while respecting SQLite's bound-parameter limit.
            for offset in range(0, len(action_ids), 400):
                native = (await session.scalars(select(NdtActionRow).where(
                    NdtActionRow.action_id.in_(action_ids[offset:offset + 400]), NdtActionRow.owner_user_id == self.owner,
                    NdtActionRow.thread_id == self.thread_id, NdtActionRow.project_id == self.project_id))).all()
                actions.update({row.action_id: {"action_id": row.action_id, "operation": row.operation,
                    "state": row.state, "references": copy.deepcopy(row.references), "error_code": row.error_code} for row in native})
            return [{"call_id": row.call_id, "phase_id": row.phase_id, "tool_name": row.tool_name,
                     "arguments_hash": row.arguments_hash, "state": row.state, "response": copy.deepcopy(row.response_json),
                     "native_action": actions.get(canonical_json_hash([row.call_id, "ndt_action"])) if row.tool_name in NATIVE_MESSAGES else None}
                    for row in rows]

    async def record_call(self, call_id, *, phase_id, tool_name, arguments_hash, state, response=None):
        async with self.sf() as session:
            # One write avoids SQLite's read-snapshot -> write upgrade race
            # when many worker reads journal their results concurrently.
            insert = sqlite_insert if session.bind.dialect.name == "sqlite" else postgres_insert
            now = datetime.now(UTC)
            saved = copy.deepcopy(response)
            recorded = await session.scalar(insert(NdtToolExecutionRow).values(
                call_id=call_id, owner_user_id=self.owner, thread_id=self.thread_id, project_id=self.project_id,
                run_id=self.run_id, phase_id=phase_id, tool_name=tool_name, arguments_hash=arguments_hash,
                state=state, response_json=saved, updated_at=now).on_conflict_do_update(
                    index_elements=["call_id"], set_={"state": state, "response_json": saved, "updated_at": now},
                    where=and_(*self.scope(NdtToolExecutionRow), NdtToolExecutionRow.arguments_hash == arguments_hash,
                        NdtToolExecutionRow.phase_id == phase_id, NdtToolExecutionRow.tool_name == tool_name))
                .returning(NdtToolExecutionRow.call_id))
            if recorded is None:
                raise ApprovalConflict("同一工具调用的范围、工具或参数已变化。")
            await session.commit()
