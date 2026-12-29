"""Deterministic structure boundaries and derived retrieval children."""
import hashlib
import re


def tokens(text):
    return (len(text.encode("utf-8")) + 2) // 3


def context_label(title):
    # A numbered clause may put its whole body on the heading line. Repeating
    # that body in every child index would defeat small-chunk retrieval.
    if len(title) <= 120:
        return title
    parsed = heading(title)
    return (parsed[2] if parsed else None) or title[:120]


def index_context(block):
    """Keep imported vectors bound to the same title and context as local builds."""
    title = block["title"]
    context = block.get("heading_path") or [title]
    if block.get("chunk_role") == "child":
        title = context_label(title)
        context = [context_label(item) for item in context]
    return title, " / ".join(context) + "\n" + block.get("overlap_context", "")


def heading(line):
    line = line.strip()
    marked = re.match(r"^(#{1,6})\s+(.+?)(?:\s+#+)?$", line)
    title = marked[2] if marked else line
    numbered = re.match(r"^((?:[A-Z]\.)?\d+(?:[.．]\d+)*)(?:[、．.]\s*|\s+|(?=[\u4e00-\u9fff]))(\S.*)$", title)
    article = re.match(r"^第\s*((?:[A-Z][.．])?\d+(?:[.．]\d+)*)\s*条(?:\s*之\s*(\d+))?(?!\s*之)(?=$|\s|[：:、.．])", title)
    chinese = re.match(r"^第[一二三四五六七八九十百零〇\d]+[章节篇部分]\s*\S*", title)
    annex = re.match(r"^附录\s*[A-Z一二三四五六七八九十\d]", title)
    if not (marked or numbered or article or chinese or annex):
        return None
    # Bare measurements/list values are not clause headings.
    if numbered and not marked and re.match(r"^(?:mm|cm|m|MPa|kPa|Hz|kHz|%|℃|毫米|厘米|米|兆帕|千帕|赫兹|摄氏度)(?:\s|$)", numbered[2], re.I):
        return None
    number = numbered[1].replace("．", ".") if numbered else None
    if article:
        number = article[1].replace("．", ".") + (f"条之{article[2]}" if article[2] else "")
    level = len(marked[1]) if marked else number.count(".") + 1 if number else 1
    return title, level, number


def _table_start(lines, index):
    if re.match(r"\s*<table(?:\s|>)", lines[index], re.I):
        return "html"
    if index + 1 < len(lines) and "|" in lines[index] and "|" in lines[index + 1]:
        cells = lines[index + 1].strip().strip("|").split("|")
        if all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells):
            return "pipe"
    return None


def units(text, *, with_spans=False):
    """Keep tables/fences atomic and bind adjacent captions, units and notes."""
    lines, output, index = text.splitlines(), [], 0
    offsets, position = [], 0
    for line in text.splitlines(keepends=True):
        offsets.append(position)
        position += len(line)
    offsets.append(len(text))
    while index < len(lines):
        if not lines[index].strip():
            index += 1
            continue
        start = index
        table = _table_start(lines, index)
        fence = re.match(r"\s*(`{3,}|~{3,})", lines[index])
        if table == "html":
            index += 1
            while "</table>" not in lines[index - 1].lower() and index < len(lines):
                index += 1
        elif table == "pipe":
            index += 2
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                index += 1
        elif fence:
            index += 1
            while index < len(lines):
                end = re.fullmatch(r"\s*" + re.escape(fence[1][0]) + "{" + str(len(fence[1])) + r",}\s*", lines[index])
                index += 1
                if end:
                    break
        elif heading(lines[index]):
            index += 1
        else:
            index += 1
            while index < len(lines) and lines[index].strip() and not heading(lines[index]) and not _table_start(lines, index) and not re.match(r"\s*(?:`{3,}|~{3,})", lines[index]):
                index += 1
        kind = "table" if table else "code" if fence else "heading" if heading(lines[start]) else "paragraph"
        source_start = offsets[start]
        if table:
            while output and output[-1][0] == "paragraph" and re.search(r"(?:^表\s*\S+|^Table\s+\d|下表|单位\s*[:：]|[:：]$)", output[-1][1], re.I):
                source_start = output.pop()[2]
            # Footnotes immediately following a table travel with that table.
            while index < len(lines):
                note = index
                while note < len(lines) and not lines[note].strip():
                    note += 1
                if note >= len(lines) or not re.match(r"\s*(?:注(?:\s*\d+)?[:：\s]|说明[:：]|单位[:：]|Note\b|Source:|\[\^?\w+\]:)", lines[note], re.I):
                    break
                end = note + 1
                while end < len(lines) and lines[end].strip() and not heading(lines[end]) and not _table_start(lines, end):
                    end += 1
                index = end
        body = text[source_start:offsets[index]].rstrip("\r\n")
        output.append((kind, body, source_start, source_start + len(body)))
    return output if with_spans else [(kind, body) for kind, body, _, _ in output]


def _identify(blocks):
    counts = {}
    for block in blocks:
        key = hashlib.sha256((block["title"] + "\n" + block["text"]).encode()).hexdigest()[:24]
        counts[key] = counts.get(key, 0) + 1
        block.update(anchor=key + ":" + str(counts[key]), content_sha256=hashlib.sha256(block["text"].encode()).hexdigest(),
                     token_estimate=tokens(block["text"]), references=re.findall(r"(?:见|参照|符合)\s*(\d+(?:\.\d+)+)", block["text"]))
    return blocks


def structure_chunks(parsed, parameters):
    strategy = getattr(parameters, "chunk_strategy", "structure")
    if strategy == "delimiter":
        return delimiter_chunks(parsed, parameters)
    target = parameters.parent_target_tokens if strategy == "parent_child" else parameters.target_tokens
    blocks, stack, occurrence = [], [], 0
    title, parent, clause = "正文", None, None
    for page in parsed["pages"]:
        for kind, body in units(page["text"]):
            if kind == "heading":
                title, level, clause = heading(body)
                while stack and stack[-1][0] >= level:
                    stack.pop()
                parent = clause.rsplit(".", 1)[0] if clause and "." in clause else None
                stack.append((level, title))
                occurrence += 1
            same = blocks and blocks[-1]["heading_occurrence"] == occurrence and blocks[-1]["page"] == page["page"]
            if same and (blocks[-1]["unit_kind"] == "heading" or kind == "paragraph" and blocks[-1]["unit_kind"] == "paragraph" and tokens(blocks[-1]["text"] + "\n\n" + body) <= target):
                blocks[-1]["text"] += "\n\n" + body
                blocks[-1]["unit_kind"] = kind
            else:
                blocks.append({"title": title, "parent": parent, "clause_number": clause,
                               "heading_path": [item[1] for item in stack], "page": page["page"], "text": body,
                               "heading_occurrence": occurrence, "unit_kind": kind})
    _identify(blocks)
    for previous, block in zip(blocks, blocks[1:]):
        if strategy == "structure" and block["title"] == previous["title"] == "正文" and block["unit_kind"] == previous["unit_kind"] == "paragraph" and parameters.overlap_tokens:
            context = previous["text"][-parameters.overlap_tokens * 3:]
            while context and tokens(context) > parameters.overlap_tokens:
                context = context[1:]
            block["overlap_context"] = context
    if strategy == "parent_child":
        for block in blocks:
            block["chunk_role"] = "parent"
            block["child_count"] = len(retrieval_children(block, parameters.target_tokens))
    return blocks


def delimiter_chunks(parsed, parameters):
    """Literal separators; preserve delimiters, tables and code as source text."""
    blocks = []
    for page in parsed["pages"]:
        text = page["text"]
        protected = [(start, end) for kind, _, start, end in units(text, with_spans=True)
                     if kind in {"table", "code"}]
        start = 0
        for match in re.finditer(re.escape(parameters.delimiter), text):
            if any(match.start() < end and match.end() > begin for begin, end in protected):
                continue
            end = match.end()
            if text[start:end].strip():
                blocks.append({"title": "正文", "parent": None, "page": page["page"],
                               "text": text[start:end], "unit_kind": "delimiter"})
                start = end
        if text[start:].strip():
            blocks.append({"title": "正文", "parent": None, "page": page["page"],
                           "text": text[start:], "unit_kind": "delimiter"})
        elif start < len(text) and blocks and blocks[-1]["page"] == page["page"]:
            blocks[-1]["text"] += text[start:]
    _identify(blocks)
    for previous, block in zip(blocks, blocks[1:]):
        if parameters.overlap_tokens and previous["page"] == block["page"]:
            context = previous["text"][-parameters.overlap_tokens * 3:]
            while context and tokens(context) > parameters.overlap_tokens:
                context = context[1:]
            block["overlap_context"] = context
    return blocks


def retrieval_children(parent, target):
    """Sentence boundaries only; unsplittable sentences/tables may exceed target."""
    source, pieces = parent["text"], []
    for kind, text, start, end in units(source, with_spans=True):
        stops = [start + match.end() for match in re.finditer(r"[。！？；]|[.!?;](?=\s)", text)] if kind in {"paragraph", "heading"} and tokens(text) > target else []
        for stop in [*stops, end]:
            if not source[start:stop].strip():
                start = stop
                continue
            if pieces and kind not in {"table", "code"} and pieces[-1][0] not in {"table", "code"} and tokens(source[pieces[-1][1]:stop]) <= target:
                pieces[-1] = (kind, pieces[-1][1], stop)
            else:
                pieces.append((kind, start, stop))
            start = stop
    result = []
    for index, (kind, start, end) in enumerate(pieces):
        text = source[start:end]
        digest = hashlib.sha256((parent["anchor"] + ":" + str(index) + ":" + text).encode()).hexdigest()[:24]
        result.append({**{key: value for key, value in parent.items() if key not in {"text", "child_count", "overlap_context"}},
                       "anchor": digest + ":1", "parent_anchor": parent["anchor"], "chunk_role": "child", "unit_kind": kind,
                       "source_start": start, "source_end": end,
                       "text": text, "content_sha256": hashlib.sha256(text.encode()).hexdigest(), "token_estimate": tokens(text)})
    return result


def index_blocks(blocks, parameters):
    for block in blocks:
        if parameters.get("chunk_strategy") == "parent_child":
            children = retrieval_children(block, parameters["target_tokens"])
            yield {**block, "chunk_role": "parent", "child_count": len(children)}
            yield from children
        else:
            yield block
