"""Read-only recall evaluation of an explicitly selected local library and case set."""
import argparse
import json
import os
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library-root", type=Path, required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--scope", choices=("public", "private"), required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--generation")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--allow-model-calls", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "backend"), str(root / "backend/packages/harness")]
    os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
    os.environ.setdefault("AGENT_BASE_CONFIG_PATH", str(root / "configs/ndt-baseline.example.yaml"))
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.library_schemas import TestSet
    from deerflow.knowledge.generations import KnowledgeGenerations
    if not (args.library_root / "generations/catalog.sqlite3").is_file():
        parser.error("Selected library does not exist")
    cases = TestSet.model_validate_json(args.cases.read_text(encoding="utf-8"))
    if not args.allow_model_calls:
        for case in cases.cases:
            case.search.max_model_calls = 0
    library = LibraryService(args.owner, args.scope)
    library.root = args.library_root.resolve()
    library.store = KnowledgeGenerations(library.root / "generations")
    report = library.evaluate_cases(cases, args.generation)
    # The exported summary deliberately omits licensed evidence bodies.
    summary = {key: value for key, value in report.items() if key != "results"}
    summary.update(case_set=cases.name, model_calls=sum(item["result"]["model_calls"] for item in report["results"]),
                   results=[{"query": item["query"], "recall": item["recall"], "elapsed_ms": item["result"]["elapsed_ms"],
                             "anchors": [hit["evaluation_anchor"] for hit in item["result"]["results"]]} for item in report["results"]])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in summary.items() if key != "results"}, ensure_ascii=True))


if __name__ == "__main__":
    main()
