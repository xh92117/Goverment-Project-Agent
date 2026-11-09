"""Manage staged v3 standards migration corpora as a local administrator."""

import argparse
import json
import os
import sqlite3
import sys
import zipfile
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preview = commands.add_parser("preview", help="核验并输出标准目录")
    preview.add_argument("--package", type=Path, required=True)
    preview.add_argument("--scratch-root", type=Path, help="可选的临时解包目录")
    stage = commands.add_parser("stage", help="核验并登记未启用的数据源")
    stage.add_argument("--package", type=Path, required=True)
    stage.add_argument("--data-root", type=Path, required=True)
    stage.add_argument("--expected-sha256", required=True)
    index = commands.add_parser("index", help="为已授权的发布条款构建本地向量")
    index.add_argument("--sha256", required=True, help="已暂存数据库的 SHA-256")
    index.add_argument("--base-sha256", help="已验证的旧索引数据库 SHA-256")
    index.add_argument("--profile", choices=("legacy", "contextual"), default="legacy",
                       help="默认构建兼容索引，contextual 全量构建独立的实验索引")
    versions = commands.add_parser("versions", help="查看暂存、已验收和已启用版本")
    diff = commands.add_parser("diff", help="比较候选版本和活动基线")
    diff.add_argument("--sha256", required=True)
    diff.add_argument("--base-sha256", help="默认使用当前活动标准库")
    accept = commands.add_parser("accept", help="核验差异、许可和索引，保存候选验收回执")
    accept.add_argument("--preview-sha256", required=True, help="差异预览返回的 preview_id")
    accept.add_argument("--keyword-only", action="store_true", help="明确验收仅关键词模式")
    activate = commands.add_parser("activate", help="启用已验收候选版本")
    rollback = commands.add_parser("rollback", help="回退到已启用过的版本")
    for mutation in (accept, activate):
        mutation.add_argument("--sha256", required=True)
    rollback_target = rollback.add_mutually_exclusive_group(required=True)
    rollback_target.add_argument("--sha256")
    rollback_target.add_argument("--empty", action="store_true", help="回退到首次启用前的空库")
    for mutation in (accept, activate, rollback):
        mutation.add_argument("--expected-version", type=int, required=True)
        mutation.add_argument("--idempotency-key", required=True)
    for management in (index, versions, diff, accept, activate, rollback):
        management.add_argument("--data-root", type=Path, required=True)
    args = parser.parse_args()

    backend = Path(__file__).resolve().parents[1] / "backend"
    sys.path[:0] = [str(backend), str(backend / "packages/harness")]
    if args.command not in {"preview", "stage"}:
        os.environ["AGENT_BASE_HOME"] = str(args.data_root.resolve())
    from app.ndt.kb import corpus_import

    try:
        if args.command == "preview":
            report = corpus_import.preview_package(args.package, scratch_root=args.scratch_root)
        elif args.command == "stage":
            report = corpus_import.stage_package(args.package, args.data_root, args.expected_sha256)
        else:
            report = manage(args)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile) as error:
        parser.exit(1, f"标准规程管理失败：{error}\n")
    print(json.dumps(report, ensure_ascii=True, indent=2))


def manage(args) -> dict:
    from app.ndt.kb.corpus_diff import diff_corpora
    from app.ndt.kb.corpus_ranking import build_corpus_vectors
    from app.ndt.kb.corpus_versions import accept_candidate, switch_version, version_state
    from app.ndt.kb.corpus_store import CorpusLibrary

    library = CorpusLibrary("local-standards-admin")
    if args.command == "index":
        return build_corpus_vectors(
            library, digest=args.sha256, base_digest=args.base_sha256,
            profile=args.profile, unpublished_only=args.profile == "legacy",
        )
    if args.command in {"versions", "diff"}:
        state = version_state(library)
        if args.command == "versions":
            return state
        report = diff_corpora(library.root, args.base_sha256 or state["active_digest"], args.sha256)
        return {**report, "expected_version": state["revision"]}
    if args.command == "accept":
        return accept_candidate(library, args.sha256, expected_version=args.expected_version, key=args.idempotency_key,
                                preview_sha256=args.preview_sha256, keyword_only=args.keyword_only)
    return switch_version(library, args.sha256, expected_version=args.expected_version,
                          key=args.idempotency_key, rollback=args.command == "rollback")


if __name__ == "__main__":
    main()
