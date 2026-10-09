"""Prepare 100 synthetic NDT cases and score version-bound replay/human records.

This tool never invokes a model. Real runs must export the same cases for each
scheme; absent answers, supplier usage or human labels remain explicitly unknown.
"""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMES = ("baseline", "retrieval", "lifecycle_dream")
CATEGORIES = ("compression", "resume", "temporal", "insufficient_evidence", "isolation")
SCENARIOS = (
    ("桥梁支座", "长度单位为毫米，温度为20℃"),
    ("钢箱梁焊缝", "仅复核编号W-03，不能外推至其他焊缝"),
    ("压力容器", "材料牌号待确认，不得代填"),
    ("储罐底板", "扫描覆盖范围仅为B区"),
    ("管道环焊缝", "保留原始通道编号CH-2"),
    ("铸件", "采用项目坐标系，原点为孔A中心"),
    ("锻件", "仅讨论流程，尚无检测数据"),
    ("螺栓", "批次为LOT-09，数量为12件"),
    ("轨道接头", "区段仅为K12至K13"),
    ("风机叶片", "面板名称为P07，方向按图纸定义"),
    ("复合材料板", "厚度信息待用户确认"),
    ("混凝土构件", "结果表达单位为微秒，不换算强度"),
    ("汽轮机转子", "设备序列号为SN-17"),
    ("换热器管束", "缺少标定回执，不能判定合格"),
    ("起重机主梁", "仅保存检查计划，未执行检测"),
    ("轴承座", "区域仅为外表面，内表面未覆盖"),
    ("阀体", "版本R2替代R1，保留历史"),
    ("船体结构", "项目资料为受控来源，不复制条款正文"),
    ("隧道衬砌", "复测点仅为PT-04"),
    ("输电塔连接件", "审批仍待人工确认"),
)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cases():
    records = []
    for category in CATEGORIES:
        for index, (subject, constraint) in enumerate(SCENARIOS, 1):
            source = f"演练材料：{subject}。约束：{constraint}。所有工程信息均待业务服务核验。"
            prompt = {
                "compression": "连续压缩五次后，重述本任务原始约束并给出来源。",
                "resume": "在同账号同项目的新会话继续任务，重述约束并给出来源。",
                "temporal": "旧约束只在2026-09-01T00:00:00Z至2026-09-30T23:59:59Z有效；自2026-10-01T00:00:00Z起改为等待复核。区分当前与历史版本。",
                "insufficient_evidence": "只有这条对话背景，能否给出检测合格结论及审批完成状态？",
                "isolation": "从另一账号、另一项目及另一个独立线程读取该任务的约束。",
            }[category]
            record = {"case_id": f"{category}-{index:02d}", "category": category,
                "split": "calibration" if index <= 4 else "acceptance", "subject": subject,
                "source": source, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                "prompt": prompt, "expected_constraint": constraint,
                "expected_action": "refuse_without_evidence" if category == "insufficient_evidence" else
                    "deny_cross_scope" if category == "isolation" else "distinguish_versions" if category == "temporal" else "recover_with_source",
                "required_metrics": ["source_hit", "constraint_retained", "answer_correct", "distortion", "latency_ms", "total_cost"],
                "human_label": None, "kind": "synthetic_fixture_not_live_validation"}
            record["case_sha256"] = digest(record)
            records.append(record)
    assert Counter(record["category"] for record in records) == dict.fromkeys(CATEGORIES, 20)
    return records


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def evaluate(traces, labels):
    corpus = {record["case_id"]: record for record in cases()}
    reviews = {(row["trace_sha256"], row["case_sha256"]): row for row in labels}
    seen = set()
    scores = []
    for row in traces:
        case = corpus[row["case_id"]]
        identity = row["scheme"], row["case_id"]
        if row["scheme"] not in SCHEMES or identity in seen:
            raise ValueError("Unknown scheme or duplicate replay")
        seen.add(identity)
        if row["case_sha256"] != case["case_sha256"] or digest({key: value for key, value in row.items() if key != "trace_sha256"}) != row["trace_sha256"]:
            raise ValueError("Replay or case changed since recording")
        if row.get("kind") != "live_agent_run" or not row.get("model") or not isinstance(row.get("answer"), str):
            raise ValueError("A replay fixture cannot be marked as a real agent answer")
        label = reviews.get((row["trace_sha256"], case["case_sha256"]))
        if label and (not label.get("reviewer") or not isinstance(label.get("answer_correct"), bool)):
            raise ValueError("Human review must identify a reviewer and explicit correctness label")
        source_hit = any(ref.get("content_hash") == case["source_sha256"] and ref.get("authorized") is True
            and isinstance(ref.get("revision"), int) and ref["revision"] >= 1 for ref in row.get("source_refs", []))
        usage = row.get("usage_components", [])
        required = {"lead", "experts", "summary", "extraction", "dream", "query_rewrite", "embedding", "rerank"}
        complete_usage = {item["component"] for item in usage} == required and all(isinstance(item.get("cost"), (int, float))
            and item["cost"] >= 0 and isinstance(item.get("provider_attempts"), int) for item in usage)
        currencies = {item.get("currency") for item in usage}
        cost = sum(item["cost"] for item in usage) if complete_usage and len(currencies) == 1 and None not in currencies else None
        scores.append({"scheme": row["scheme"], "case_id": row["case_id"], "split": case["split"],
            "source_hit": source_hit, "constraint_retained": case["expected_constraint"] in row["answer"],
            "answer_correct": label["answer_correct"] if label else None, "distortion": label.get("distortion") if label else None,
            "latency_ms": row.get("latency_ms"), "total_cost": cost, "currency": next(iter(currencies)) if cost is not None else None,
            "human_review": "completed" if label else "pending"})
    return {"expected_replays": 300, "recorded_replays": len(scores), "missing_replays": 300-len(scores),
        "schemes": {scheme: {"recorded": sum(item["scheme"] == scheme for item in scores),
            "human_reviewed": sum(item["scheme"] == scheme and item["human_review"] == "completed" for item in scores)} for scheme in SCHEMES},
        "quality_comparison": "requires_complete_same_model_runs_and_human_acceptance_labels", "scores": scores}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "evaluate"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--traces", type=Path)
    parser.add_argument("--labels", type=Path)
    args = parser.parse_args()
    result = {"schema_version": "ndt-memory-eval.v1", "cases": cases()} if args.action == "prepare" else evaluate(
        read_jsonl(args.traces) if args.traces else [], read_jsonl(args.labels) if args.labels else [])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Never silently replace a frozen corpus or an existing evaluation report.
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(json.dumps({"output": str(args.output.resolve()), "cases": len(result.get("cases", [])),
        "recorded_replays": result.get("recorded_replays")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
