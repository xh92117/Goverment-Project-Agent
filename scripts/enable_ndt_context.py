"""Explicitly enable NDT context engineering, preserving other server settings.

Run with the Gateway's Python, e.g. docker exec -i ndt-agent-gateway
/app/backend/.venv/bin/python - < scripts/enable_ndt_context.py.
"""
import argparse
import datetime
import os
from pathlib import Path
import uuid

import yaml


def enable(config_path, backup_root, *, budget_only=False):
    original = config_path.read_text(encoding="utf-8")
    config = yaml.safe_load(original) or {}
    memory = config.setdefault("memory", {})
    engineering = memory.setdefault("engineering", {})
    engineering.update(max_input_tokens=272000, reserve_output_tokens=8192, safety_margin_tokens=13600)
    if not budget_only:
        engineering.update(archive_enabled=True, recall_enabled=True, lifecycle_enabled=True,
            shadow_recall=True, extraction_enabled=False, distillation_enabled=False, background_concurrency=2)
    summary = config.setdefault("summarization", {})
    summary["trigger"] = None  # NDT binds the complete request's 80% threshold.
    if not budget_only:
        summary.update(enabled=True, keep={"type": "messages", "value": 20}, trim_tokens_to_summarize=None)
    new_text = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    previous_umask = os.umask(0o077)
    try:
        backup_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = backup_root / f"config-before-context-{stamp}-{uuid.uuid4().hex[:8]}.yaml"
        with backup.open("x", encoding="utf-8") as handle:
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
        # Single-file bind mounts require updating the existing inode.
        with config_path.open("r+", encoding="utf-8") as handle:
            handle.seek(0)
            handle.write(new_text)
            handle.truncate()
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.umask(previous_umask)
    print(f"配置备份：{backup}")
    print("已更新272,000上下文预算；NDT在可用输入的80%检查压缩。")
    if not budget_only:
        print("已开启自动摘要及影子记忆；后台抽取和整理保持关闭。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("/app/backend/config.yaml"))
    parser.add_argument("--backup-dir", type=Path, default=Path("/app/backend/.agent-base/config-backups"))
    parser.add_argument("--budget-only", action="store_true", help="Only update the context budget; preserve memory and compression switches")
    args = parser.parse_args()
    enable(args.config, args.backup_dir, budget_only=args.budget_only)
