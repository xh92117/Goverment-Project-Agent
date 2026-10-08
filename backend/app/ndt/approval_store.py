"""Owner-bound durable execution proposals, decisions, grants, and receipts."""

import copy
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, update

from app.ndt.models import NdtApprovalRow, NdtExecutionSnapshotRow, NdtToolExecutionRow


class ApprovalConflict(ValueError):
    pass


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

    async def create(self, phase_id, proposal):
        async with self.sf() as session:
            row = NdtApprovalRow(approval_id=uuid4().hex, owner_user_id=self.owner,
                                 thread_id=self.thread_id, project_id=self.project_id, run_id=self.run_id,
                                 phase_id=phase_id, proposal_json=copy.deepcopy(proposal))
            session.add(row)
            await session.commit()
            return self.view(row)

    async def decide(self, approval_id, *, revision, option_id, idempotency_key, instruction=""):
        decision = {"option_id": option_id, "idempotency_key": idempotency_key, "instruction": instruction.strip()}
        async with self.sf() as session:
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
                grant = {"kind": option_id, "binding": row.proposal_json["binding"],
                         "arguments_hash": row.proposal_json["arguments_hash"],
                         "invocation_id": row.proposal_json.get("invocation_id", "")}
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
                await session.execute(update(NdtApprovalRow).where(*self.scope(NdtApprovalRow),
                    NdtApprovalRow.approval_id != approval_id, NdtApprovalRow.state == "pending")
                    .values(state="cancelled", grant_json=None, revision=NdtApprovalRow.revision + 1,
                            updated_at=datetime.now(UTC)))
            await session.commit()
        return await self.get(approval_id)

    async def replace_pending(self, row, proposal):
        """Invalidate and replace one stale proposal atomically, including races."""
        async with self.sf() as session:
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
            return None if row is None else {"state": row.state, "config": copy.deepcopy(row.config_json),
                                            "runtime": copy.deepcopy(row.runtime_json), "revision": row.revision}

    async def save(self, *, config, runtime, state="running"):
        async with self.sf() as session:
            row = await session.scalar(select(NdtExecutionSnapshotRow).where(*self.scope(NdtExecutionSnapshotRow)))
            if row is None:
                row = NdtExecutionSnapshotRow(run_id=self.run_id, owner_user_id=self.owner,
                    thread_id=self.thread_id, project_id=self.project_id, config_json=copy.deepcopy(config),
                    runtime_json=copy.deepcopy(runtime), state=state)
                session.add(row)
            else:
                row.config_json, row.runtime_json, row.state = copy.deepcopy(config), copy.deepcopy(runtime), state
                row.revision += 1
                row.updated_at = datetime.now(UTC)
            await session.commit()

    async def receipt(self, call_id):
        async with self.sf() as session:
            row = await session.scalar(select(NdtToolExecutionRow).where(
                NdtToolExecutionRow.call_id == call_id, *self.scope(NdtToolExecutionRow)))
            return None if row is None else {"state": row.state, "arguments_hash": row.arguments_hash,
                                            "response": copy.deepcopy(row.response_json)}

    async def record_call(self, call_id, *, phase_id, tool_name, arguments_hash, state, response=None):
        async with self.sf() as session:
            row = await session.scalar(select(NdtToolExecutionRow).where(
                NdtToolExecutionRow.call_id == call_id, *self.scope(NdtToolExecutionRow)))
            if row is None:
                row = NdtToolExecutionRow(call_id=call_id, owner_user_id=self.owner, thread_id=self.thread_id,
                    project_id=self.project_id, run_id=self.run_id, phase_id=phase_id, tool_name=tool_name,
                    arguments_hash=arguments_hash, state=state, response_json=copy.deepcopy(response))
                session.add(row)
            else:
                if row.arguments_hash != arguments_hash:
                    raise ApprovalConflict("同一工具调用的参数已变化。")
                row.state, row.response_json = state, copy.deepcopy(response)
                row.updated_at = datetime.now(UTC)
            await session.commit()
