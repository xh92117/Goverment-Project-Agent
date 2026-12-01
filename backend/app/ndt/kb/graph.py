"""Source-bound triples in each immutable library snapshot."""
import json
import re
import sqlite3
from contextlib import closing

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field

from app.ndt.json_utils import canonical_json
from app.ndt.kb import graph_prompts
from app.ndt.kb.library_schemas import RecipeParameters
from app.ndt.kb.recipes import digest
from app.ndt.kb.schemas import StrictModel
from deerflow.config import get_app_config
from deerflow.knowledge.model_response import response_text
from deerflow.knowledge.sqlite_index import _query_terms
from deerflow.models import create_chat_model


class Triple(StrictModel):
    anchor: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=200)
    predicate: str = Field(min_length=1, max_length=100)
    object: str = Field(min_length=1, max_length=200)
    quote: str = Field(min_length=1, max_length=2000)


class Extraction(StrictModel):
    triples: list[Triple] = Field(max_length=80)


def receipt_key(document, group):
    """Shared by extraction and erasure; historical keys must remain addressable."""
    route = document.get("graph_prompt")
    identity = (["ndt-triples-2", document["graph_signature"], route["signature"], group] if route
                else ["ndt-triples-1", document["graph_signature"], group])
    return "graph:" + digest(canonical_json(identity))


def model_signature(parameters):
    config = get_app_config()
    models = config.models
    if not models:
        raise ValueError("尚未配置图谱提取模型")
    name = parameters.graph_model or models[0].name
    model = config.get_model_config(name)
    if model is None:
        raise ValueError("所选图谱提取模型不可用")
    # Include configuration changes without exposing credentials in receipts.
    return name, digest(model.model_dump_json())


def batches(blocks):
    groups, group, size = [], [], 0
    for block in blocks:
        if not block.get("enabled", True):
            continue
        text = block["text"]
        if block.get("chunk_role") == "source":
            if group:
                groups.append(group)
                group, size = [], 0
            # Bounded model context only; windows are never stored as RAG chunks.
            # Each window retains the original page anchor and exact source text.
            start = 0
            while start < len(text):
                end = min(start + 3000, len(text))
                if end < len(text):
                    boundary = text.rfind("\n", start + 2000, end)
                    if boundary != -1:
                        end = boundary + 1
                groups.append([{"anchor": block["anchor"], "text": text[start:end]}])
                if end == len(text):
                    break
                start = end - 200
            continue
        if len(text) > 12000:
            raise ValueError("图谱提取单块超过12000字，请先调整分块")
        if group and (len(group) >= 8 or size + len(text) > 12000):
            groups.append(group)
            group, size = [], 0
        group.append({"anchor": block["anchor"], "text": text})
        size += len(text)
    if group:
        groups.append(group)
    return groups


def validate_triples(value, group):
    result = Extraction.model_validate(value)
    sources = {block["anchor"]: block["text"] for block in group}
    counts = {}
    for triple in result.triples:
        if (triple.anchor not in sources or triple.quote not in sources[triple.anchor]
                or triple.subject not in triple.quote or triple.object not in triple.quote
                or not all(value.strip() for value in (triple.subject, triple.predicate, triple.object, triple.quote))):
            raise ValueError("图谱三元组缺少可核对的原文证据")
        counts[triple.anchor] = counts.get(triple.anchor, 0) + 1
        if counts[triple.anchor] > graph_prompts.MAX_TRIPLES_PER_SOURCE:
            raise ValueError("图谱单块三元组超过上限")
    return result.model_dump()["triples"]


def verified_extraction(value, group):
    """Keep grounded relations; enlarge short quotes only within the same source block."""
    parsed = Extraction.model_validate(value)
    sources = {block["anchor"]: block["text"] for block in group}
    accepted, rejected, expanded, counts = [], 0, 0, {}
    for triple in parsed.triples:
        source = sources.get(triple.anchor, "")
        quote_start = source.find(triple.quote)
        if (quote_start < 0 or triple.subject not in source or triple.object not in source
                or not all(value.strip() for value in (triple.subject, triple.predicate, triple.object, triple.quote))):
            rejected += 1
            continue
        start, end = quote_start, quote_start + len(triple.quote)
        for entity in (triple.subject, triple.object):
            if entity in source[start:end]:
                continue
            positions = [match.start() for match in re.finditer(re.escape(entity), source)]
            position = min(positions, key=lambda offset: max(end, offset + len(entity)) - min(start, offset))
            start, end = min(start, position), max(end, position + len(entity))
        # Never bridge paragraphs to find an unrelated occurrence of an entity.
        if "\n\n" in source[start:end] and "\n\n" not in triple.quote:
            rejected += 1
            continue
        # Restore the sentence prefix: a model can omit an explicit condition by
        # quoting only the text after its comma. Keep table rows unchanged.
        sentence_start = max(source.rfind(mark, 0, start) + 1 for mark in ("。", "！", "？", "\n"))
        if "|" not in source[sentence_start:end]:
            start = sentence_start
        quote = source[start:end]
        relation = triple.subject + triple.predicate + triple.object
        condition = re.match(r"^(?:#+\s*)?((?:仅当|只有|当)[^。；\n]*?时|(?:若|如果)[^。；\n]*?则|在[^。；\n]*?后)", quote.strip())
        condition = condition or re.match(r"^(?:#+\s*)?([^。；\n]*?时)，", quote.strip())
        # A bare table number loses its header's units; keep it only when the
        # relation itself supplies the unit. Do not guess from engineering context.
        bare_table_number = "|" in quote and re.fullmatch(r"[\d\s.,，;；+−—–\-/]+", triple.object)
        unit_in_relation = re.search(r"\b(?:Hz|kHz|MHz|ms|us|mm|cm|m/s|m|s|kg|g|N|Pa|MPa)\b|μs|µs|毫米|厘米|赫兹|毫秒|米每秒|千克|牛顿", triple.predicate)
        if (len(quote) > 2000 or counts.get(triple.anchor, 0) >= graph_prompts.MAX_TRIPLES_PER_SOURCE
                or triple.subject == triple.object
                or condition and condition[1] not in relation
                or bare_table_number and not unit_in_relation):
            rejected += 1
            continue
        expanded += quote != triple.quote
        triple.quote = quote
        counts[triple.anchor] = counts.get(triple.anchor, 0) + 1
        accepted.append(triple.model_dump())
    if parsed.triples and not accepted:
        raise ValueError("图谱关系均缺少可核对的原文证据")
    return validate_triples({"triples": accepted}, group), rejected, expanded


def extract(library, document, blocks, usage):
    parameters = RecipeParameters.model_validate(document["parameters"])
    groups = batches(blocks)
    if len(groups) > parameters.max_graph_calls:
        raise ValueError("图谱提取调用预算不足，请提高上限或减少本次资料")
    name, signature = model_signature(parameters)
    if signature != document.get("graph_signature"):
        raise ValueError("图谱模型配置已变化，请重新预览构建")
    route = document.get("graph_prompt")
    current_prompt = route and route.get("version") == graph_prompts.VERSION and route.get("signature") == graph_prompts.signature(route)
    prompt = graph_prompts.prompt_text(route) if current_prompt else None
    # Constructor failures happen before transmission and must not claim a call.
    model = create_chat_model(name, thinking_enabled=False, managed_retries=True, max_tokens=8192)
    triples = []
    for group in groups:
        if not library._allowed(document, "store_full_text") or not library._allowed(document, "external_model"):
            raise PermissionError("资料未许可模型提取图谱")
        key = receipt_key(document, group)
        receipt = None
        with library.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM library_model_receipts WHERE key=?", (key,)).fetchone()
            if row:
                receipt = json.loads(row[0])
                if receipt.get("state") == "complete":
                    cached, rejected, expanded = verified_extraction(receipt["result"], group)
                    receipt["result"] = {"triples": cached}
                    receipt["rejected"] = receipt.get("rejected", 0) + rejected
                    receipt["expanded"] = receipt.get("expanded", 0) + expanded
                    db.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json(receipt), key))
                    triples.extend(cached)
                    usage["graph_rejected_triples"] = usage.get("graph_rejected_triples", 0) + receipt.get("rejected", 0)
                    usage["graph_expanded_quotes"] = usage.get("graph_expanded_quotes", 0) + receipt.get("expanded", 0)
                    continue
                if receipt.get("state") not in {"not_sent", "received"}:
                    raise ValueError("图谱模型调用结果待核验，不自动重放；请管理员检查调用记录")
            if not receipt or receipt.get("state") != "received":
                if not route:
                    raise ValueError("旧图谱缺少提取回执，请重新预览并选择抽取模板")
                if prompt is None:
                    raise ValueError("图谱抽取模板已变化，请重新预览构建")
                db.execute("INSERT OR REPLACE INTO library_model_receipts VALUES (?,?)", (key, canonical_json({"state": "started", "model": name, "prompt": route})))
        try:
            if not receipt or receipt.get("state") != "received":
                usage["graph_model_calls"] = usage.get("graph_model_calls", 0) + 1
                response = model.invoke([SystemMessage(content=prompt), HumanMessage(content=canonical_json(group))])
                receipt = {"state": "received", "model": name, "prompt": route, "content": response_text(response.content), "usage": response.usage_metadata}
                with library.db() as db:
                    db.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json(receipt), key))
            content = receipt["content"].strip()
            value = json.loads(content)
            extracted, rejected, expanded = verified_extraction(value, group)
            receipt = {"state": "complete", "model": name, "prompt": route, "result": {"triples": extracted},
                       "usage": receipt.get("usage"), "rejected": rejected, "expanded": expanded}
            with library.db() as db:
                db.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json(receipt), key))
            triples.extend(extracted)
            usage["graph_rejected_triples"] = usage.get("graph_rejected_triples", 0) + rejected
            usage["graph_expanded_quotes"] = usage.get("graph_expanded_quotes", 0) + expanded
        except Exception:
            raise ValueError("图谱提取未完成或返回无法核验；已保留调用记录，不自动重试") from None
    return triples


def build_triples(library, directory, entries, db, usage, progress=None, allow_model=False):
    db.executescript("""
        CREATE TABLE triples(id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL, subject TEXT NOT NULL,
            predicate TEXT NOT NULL, object TEXT NOT NULL, quote TEXT NOT NULL, extraction TEXT NOT NULL);
    """)
    by_document = {}
    indexed = {entry.index_id: entry for entry in entries}
    for entry in entries:
        if entry.entry_type == "section" and entry.metadata["library"]["method"] == "graph" and entry.metadata["block"].get("enabled", True):
            by_document.setdefault(entry.metadata["library"]["document_id"], []).append(entry)
    rows = []
    if by_document and progress:
        progress("extracting")
    for sections in by_document.values():
        doc = sections[0].metadata["library"]
        if not library._allowed(doc, "store_full_text"):
            continue
        if doc["parameters"].get("graph_extraction") == "model":
            if not allow_model:
                raise ValueError("安装包包含模型图谱；请在知识构建中显式确认提取，安装不会调用模型")
            blocks = [{**entry.metadata["block"], "text": (directory / entry.file_path).read_text(encoding="utf-8")} for entry in sections]
            by_anchor = {entry.source_anchor: entry.index_id for entry in sections}
            for triple in extract(library, doc, blocks, usage):
                rows.append((by_anchor[triple["anchor"]], triple["subject"], triple["predicate"], triple["object"], triple["quote"], "model"))
        else:
            for entry in sections:
                for target, kind, quote, label in db.execute("SELECT target,kind,quote,target_label FROM edges WHERE source=?", (entry.index_id,)):
                    target_title = indexed[target].metadata["block"]["title"] if target in indexed else label
                    rows.append((entry.index_id, entry.metadata["block"]["title"], "属于章节" if kind == "parent" else "引用", target_title, quote, "reference"))
    if by_document and progress:
        progress("storing")
    db.executemany("INSERT INTO triples(entry_id,subject,predicate,object,quote,extraction) VALUES (?,?,?,?,?,?)", list(dict.fromkeys(rows)))
    if progress:
        progress("indexing")
    db.executescript("""
        CREATE INDEX triples_entry ON triples(entry_id);
        CREATE INDEX triples_subject ON triples(subject);
        CREATE INDEX triples_object ON triples(object);
        CREATE VIRTUAL TABLE triples_fts USING fts5(subject, predicate, object, tokenize='trigram');
    """)
    db.execute("INSERT INTO triples_fts(rowid,subject,predicate,object) SELECT id,subject,predicate,object FROM triples")
    usage["graph_triples"] = len(set(rows))


def graph_matches(db, eligible, query, limit):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='triples'").fetchone():
        return []
    # Reuse Chinese phrase expansion: a whole natural-language question is not
    # a literal entity. Rank matching triples before deduplicating source blocks.
    words = _query_terms(query[:256])
    matches = []
    expression = " OR ".join('"' + word.replace('"', '""') + '"' for word in words if len(word) >= 3)
    if expression:
        rows = db.execute("""SELECT t.entry_id FROM triples_fts f JOIN triples t ON t.id=f.rowid
            WHERE triples_fts MATCH ? AND t.entry_id IN (SELECT value FROM json_each(?))
            ORDER BY bm25(triples_fts), t.id""", (expression, json.dumps(list(eligible))))
        for row in rows:
            if row[0] not in matches:
                matches.append(row[0])
                if len(matches) >= limit:
                    return matches
    # Two-character entities need LIKE because the FTS tokenizer uses trigrams.
    for word in list(dict.fromkeys(re.findall(r"[\w]+", query)))[:12]:
        if len(word) >= 3:
            continue
        pattern = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = db.execute("SELECT DISTINCT entry_id FROM triples WHERE subject LIKE ? ESCAPE '\\' OR object LIKE ? ESCAPE '\\' OR predicate LIKE ? ESCAPE '\\'", (pattern, pattern, pattern))
        for row in rows:
            if row[0] in eligible and row[0] not in matches:
                matches.append(row[0])
                if len(matches) >= limit:
                    return matches
    return matches


def entity_paths(library, directory, db, eligible, seed_ids, request):
    """Walk exact shared entities, retaining relation direction and source spans."""
    seeds = [key for key in seed_ids[:request.limit] if eligible[key].metadata['library']['method'] == 'graph']
    if not seeds:
        return {}, []
    rows = db.execute("SELECT subject,object FROM triples WHERE extraction='model' AND entry_id IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 1001", (json.dumps(seeds),)).fetchall()
    warnings = ['实体关联起点达到候选上限，路径可能未取全'] if len(rows) > 1000 else []
    entities = {row[field] for row in rows[:1000] for field in ('subject', 'object')}
    normalized = re.sub(r'\s+', '', request.query).casefold()
    terms = [term for term in _query_terms(request.query[:256]) if len(term) >= 2]

    def score(entity):
        name = re.sub(r'\s+', '', entity).casefold()
        return 1000 + len(name) if name in normalized else max((len(term) ** 2 for term in terms if term in entity.casefold()), default=0)

    ranked = sorted(entities, key=lambda name: (-score(name), name))
    if not ranked or not score(ranked[0]):
        return {}, warnings
    frontier = [(ranked[0], [])]
    visited, paths, texts = {ranked[0]}, {}, {}
    permitted = json.dumps(list(eligible))
    # ponytail: at most candidate_limit entities and three hops; indexed lookups
    # avoid loading the whole graph. Truncation remains visible to callers.
    for depth in range(request.graph_depth + 1):
        following = []
        for entity, previous in frontier:
            adjacent = db.execute("SELECT * FROM triples WHERE extraction='model' AND entry_id IN (SELECT value FROM json_each(?)) AND (subject=? OR object=?) ORDER BY id LIMIT ?", (permitted, entity, entity, request.candidate_limit + 1)).fetchall()
            if len(adjacent) > request.candidate_limit:
                warnings.append('实体关联扩展达到候选上限，路径未取全')
            for row in adjacent[:request.candidate_limit]:
                target = row['object'] if row['subject'] == entity else row['subject']
                if target in visited:
                    continue
                if depth == request.graph_depth:
                    warnings.append('实体关联扩展达到深度上限，路径未取全')
                    continue
                entry = eligible[row['entry_id']]
                doc = entry.metadata['library']
                permissions = (library.store.policy(doc['document_id']) or {}).get('permissions', doc['permissions'])
                if len(row['quote']) > permissions.get('snippet_chars', 2000):
                    warnings.append('实体关系证据超过片段许可，路径未取全')
                    continue
                if entry.index_id not in texts:
                    texts[entry.index_id] = (directory / entry.file_path).read_text(encoding='utf8')
                start = texts[entry.index_id].find(row['quote'])
                if start < 0:
                    raise ValueError('图谱关联证据与原文不一致')
                edge = {key: row[key] for key in ('subject', 'predicate', 'object', 'quote')}
                edge.update(source=entry.index_id, target=entry.index_id, kind='entity_relation',
                            traversal='forward' if row['subject'] == entity else 'reverse',
                            context_start=start, context_end=start + len(row['quote']))
                path = previous + [edge]
                if len(path) > len(paths.get(entry.index_id, [])):
                    paths[entry.index_id] = path
                visited.add(target)
                following.append((target, path))
                if len(visited) >= request.candidate_limit:
                    warnings.append('实体关联扩展达到候选上限，路径未取全')
                    return paths, warnings
        frontier = following
        if not frontier:
            break
    return paths, warnings


def clause_span(text, number):
    """Locate an original clause without converting a graph page to RAG chunks."""
    from app.ndt.kb.chunking import heading, units
    from app.ndt.kb.retrieval import normalize_number
    wanted = normalize_number(number)
    start, level = None, None
    for kind, body, offset, _ in units(text, with_spans=True):
        if kind != "heading":
            continue
        _, current_level, current_number = heading(body)
        current = normalize_number(current_number or "")
        if start is not None and not current.startswith(wanted + ".") and (current or current_level <= level):
            return start, offset
        if current == wanted:
            start, level = offset, current_level
    return (start, len(text)) if start is not None else None


def source_context(text, query, limit):
    """Locate a verbatim query passage in an unsplit source, without new chunks."""
    if len(text) <= limit:
        return text, 0
    terms = _query_terms(query[:256])
    # Bounded lexical passage selection; a match is not a semantic answer.
    paragraphs = re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text)
    best, score = None, 0
    for paragraph in paragraphs:
        value = paragraph.group().lower()
        matched = [term for term in terms if term in value]
        weight = sum(len(term) ** 2 for term in matched)
        if weight > score:
            best, score = paragraph, weight
    if best is None:
        return text[:limit], 0
    if len(best.group()) <= limit:
        start = best.start() - (limit - len(best.group())) // 2
    else:
        value = best.group().lower()
        term = max((term for term in terms if term in value), key=len)
        start = best.start() + value.index(term) - limit // 3
    start = max(0, min(start, len(text) - limit))
    return text[start:start + limit], start


def graph_view(library, generation, document_id, offset=0, limit=50):
    generation, entries = library.store.entries(generation)
    eligible = {entry.index_id: entry for entry in entries if entry.entry_type == "section"
                and entry.metadata["library"]["document_id"] == document_id
                and entry.metadata["library"]["method"] == "graph"
                and entry.metadata["block"].get("enabled", True)}
    if not eligible:
        raise KeyError("此记录没有该文档的图谱")
    if not all(library._allowed(entry.metadata["library"], "display") for entry in eligible.values()):
        raise PermissionError("此文档未许可显示")
    path = library.store.directory(generation) / "retrieval.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='triples'").fetchone():
            return {"triples": [], "total": 0, "next_offset": None, "indexed": False}
        ids = list(eligible)
        # Filter by source before pagination, so other documents cannot consume a page.
        db.execute("CREATE TEMP TABLE permitted(id TEXT PRIMARY KEY)")
        db.executemany("INSERT INTO permitted VALUES (?)", ((item,) for item in ids))
        total = db.execute("SELECT count(*) FROM triples WHERE entry_id IN (SELECT id FROM permitted)").fetchone()[0]
        rows = db.execute("SELECT * FROM triples WHERE entry_id IN (SELECT id FROM permitted) ORDER BY id LIMIT ? OFFSET ?", (limit, offset)).fetchall()
        result = [{**dict(row), "reference": library._reference(generation, eligible[row["entry_id"]]).model_dump()} for row in rows]
    return {"triples": result, "total": total, "next_offset": offset + limit if offset + limit < total else None, "indexed": True}
