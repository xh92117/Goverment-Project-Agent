"""Bounded text-file tools for a temporary worker's own conversation."""

import hashlib
import json
import os
import stat
from contextvars import ContextVar
from copy import deepcopy
from types import SimpleNamespace

from langchain.tools import tool

from app.ndt.json_utils import canonical_json_hash
from deerflow.config.paths import get_paths
from deerflow.filesystem import io_path
from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.sandbox.file_operation_lock import get_file_operation_lock
from deerflow.sandbox.file_versions import FileVersionConflict, check_approved_file_version, file_version_error, local_file_version
from deerflow.tools.types import Runtime
from deerflow.uploads.manager import atomic_upload_file, normalize_filename, open_upload_file_no_symlink

MAX_READ_BYTES = 1024 * 1024
MAX_WRITE_BYTES = 100 * 1024
conversation_file_access = ContextVar("conversation_file_access", default=None)
conversation_input_access = ContextVar("conversation_input_access", default=None)


class ConversationInputUnavailable(ValueError):
    """A legitimate upload that the bounded UTF-8 reader cannot consume."""


def _scope(runtime: Runtime) -> tuple[str, str]:
    context = runtime.context or {}
    thread_id = context.get("thread_id")
    task_id = context.get("ndt_task_id")
    if not isinstance(thread_id, str) or not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
        raise PermissionError("Conversation file tools require a temporary worker scope")
    owner = resolve_runtime_user_id(runtime)
    if context.get("user_id") != owner:
        raise PermissionError("Conversation file owner mismatch")
    return owner, thread_id


def _filename(name: str) -> str:
    if not isinstance(name, str) or normalize_filename(name) != name or any(ord(char) < 32 or char in '<>:"|?*' for char in name) or name.endswith((" ", ".")):
        raise ValueError("Use a filename from this conversation, without a path")
    return name


def _stale_upload(name: str) -> dict:
    return {"status": "failed", "error_code": "stale_version", "filename": name,
            "error": "The upload changed or is no longer present. Discard earlier pages and restart at offset 0."}


def _text_snapshot(owner, thread_id, filename, *, _directory=None):
    """Read bounded bytes once through a checked FD; never resolve a supplied path."""
    name = _filename(filename)
    if not isinstance(owner, str) or not owner or not isinstance(thread_id, str) or not thread_id:
        raise PermissionError("Conversation input requires an explicit owner and thread")
    paths = get_paths()
    directory = paths.sandbox_uploads_dir(thread_id, user_id=owner) if _directory is None else _directory
    # The configured runtime root may itself be a mount; owner/thread descendants may not redirect it.
    expected = io_path(paths.base_dir).resolve() / directory.relative_to(paths.base_dir)
    if io_path(directory).resolve() != expected or not directory.is_relative_to(paths.thread_dir(thread_id, user_id=owner)):
        raise PermissionError("Unsafe conversation input directory")
    path = directory / name
    physical_path = io_path(path)
    before = physical_path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PermissionError("Only regular uploaded files can be read")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(physical_path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
            raise PermissionError("Only regular uploaded files can be read")
        if opened.st_nlink == 0 or not os.path.samestat(before, opened):
            raise FileVersionConflict("Input changed while opening")
        if opened.st_size > MAX_READ_BYTES:
            raise ConversationInputUnavailable("too_large")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(MAX_READ_BYTES + 1)
            finished = os.fstat(stream.fileno())
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_READ_BYTES:
        raise ConversationInputUnavailable("too_large")
    if (len(raw) != opened.st_size or finished.st_mtime_ns != opened.st_mtime_ns
            or finished.st_size != opened.st_size):
        raise FileVersionConflict("Input changed while reading")
    try:
        value = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ConversationInputUnavailable("non_utf8") from exc
    if any(ord(char) < 32 and char not in "\t\n\r\f" for char in value):
        raise ConversationInputUnavailable("binary")
    return {"filename": name, "content_hash": hashlib.sha256(raw).hexdigest(), "text": value,
            "byte_size": len(raw), "total_chars": len(value)}


def _read_text(owner: str, thread_id: str, filename: str, *, offset: int = 0, limit: int = 20000, expected_hash: str | None = None, _directory=None) -> dict:
    name = _filename(filename)
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 20000:
        raise ValueError("Invalid text range")
    if offset and not expected_hash:
        return {"status": "failed", "error_code": "version_required", "filename": name,
                "error": "Read offset 0 first, then pass its content_hash as expected_hash for every continuation."}
    try:
        snapshot = _text_snapshot(owner, thread_id, name, _directory=_directory)
    except FileNotFoundError:
        if expected_hash is None:
            raise
        return _stale_upload(name)
    except FileVersionConflict:
        return _stale_upload(name)
    if expected_hash is not None and expected_hash != snapshot["content_hash"]:
        return _stale_upload(name)
    value = snapshot.pop("text")
    end = min(offset + limit, len(value))
    return {**snapshot, "text": value[offset:offset + limit], "offset": offset, "end_offset": end,
            "next_offset": end if end < len(value) else None}


def _input_ref(source):
    identity = {key: value for key, value in source.items() if key != "input_ref"}
    identity["filename"] = os.path.normcase(identity["filename"])
    return canonical_json_hash(identity)


def _valid_hash(value):
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _valid_request_ref(value):
    return (isinstance(value, dict) and set(value) == {"message_id", "sha256"}
            and isinstance(value["message_id"], str) and bool(value["message_id"]) and _valid_hash(value["sha256"]))


def _input_descriptor(snapshot, *, owner, thread_id, request_ref, **identity):
    if not _valid_request_ref(request_ref):
        raise ValueError("Conversation input requires an original request reference")
    source = {"protocol_version": 1, "owner": owner, "thread_id": thread_id, "request_ref": deepcopy(request_ref),
              **{key: snapshot[key] for key in ("filename", "content_hash", "byte_size", "total_chars")}, **identity}
    source["input_ref"] = _input_ref(source)
    return source


def describe_conversation_inputs(*, owner, thread_id, request_ref, files, unavailable=None):
    """Describe only supplied upload names using actual scoped bytes, without returning their bodies.

    Caller supplies the authenticated owner/thread and actual current-message files.
    Client paths, sizes and hashes are not authoritative. With an unavailable list,
    unsupported or missing uploads append a body-free capability gap. Unsafe scope
    or filenames still raise; no unavailable input receives a reference.
    """
    if not isinstance(files, (list, tuple)):
        raise ValueError("Expected a current-message upload list")
    if not _valid_request_ref(request_ref):
        raise ValueError("Conversation input requires an original request reference")
    if not isinstance(owner, str) or not owner or not isinstance(thread_id, str) or not thread_id:
        raise PermissionError("Conversation input requires an explicit owner and thread")
    if unavailable is not None and not isinstance(unavailable, list):
        raise ValueError("Expected an unavailable input list")
    result, seen = [], set()
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("Invalid uploaded file descriptor")
        name = _filename(entry.get("filename"))
        if os.path.normcase(name) in seen:
            raise ValueError("Ambiguous uploaded file name")
        seen.add(os.path.normcase(name))
        try:
            snapshot = _text_snapshot(owner, thread_id, name)
        except (FileNotFoundError, ConversationInputUnavailable) as exc:
            if unavailable is None:
                raise
            unavailable.append({"filename": name, "reason": "missing" if isinstance(exc, FileNotFoundError) else str(exc)})
            continue
        result.append(_input_descriptor(snapshot, owner=owner, thread_id=thread_id, request_ref=request_ref, kind="upload"))
    return result


def describe_conversation_output(proof, *, owner, thread_id, request_ref, project_id, run_id):
    """Adapt an already verified persisted output chain to a fixed-version input."""
    if not isinstance(proof, dict):
        raise PermissionError("Invalid conversation output input")
    access = conversation_file_binding(owner=owner, thread_id=thread_id, project_id=project_id, run_id=run_id,
        phase_id=proof.get("creator_phase_id"), output_ref=proof.get("output_ref"), outputs=[proof])
    path = _output_path(owner, thread_id, proof["creator_phase_id"], proof["filename"])
    snapshot = _text_snapshot(owner, thread_id, path.name, _directory=path.parent)
    if snapshot["content_hash"] != access["resource_version"]:
        raise FileVersionConflict("Output changed while describing its input version")
    snapshot["filename"] = proof["filename"]
    return _input_descriptor(snapshot, owner=owner, thread_id=thread_id, request_ref=request_ref,
        kind="conversation_output", project_id=project_id, run_id=run_id,
        creator_phase_id=proof["creator_phase_id"], output_ref=proof["output_ref"])


def _validate_input(source, *, owner, thread_id):
    keys = {"protocol_version", "kind", "owner", "thread_id", "request_ref", "filename", "content_hash", "byte_size", "total_chars", "input_ref"}
    if isinstance(source, dict) and source.get("kind") == "conversation_output":
        keys |= {"project_id", "run_id", "creator_phase_id", "output_ref"}
    if (not isinstance(source, dict) or set(source) != keys or type(source.get("protocol_version")) is not int
            or source["protocol_version"] != 1 or source.get("kind") not in {"upload", "conversation_output"}
            or not isinstance(owner, str) or not owner or not isinstance(thread_id, str) or not thread_id
            or source.get("owner") != owner or source.get("thread_id") != thread_id
            or not _valid_request_ref(source.get("request_ref"))
            or not _valid_hash(source.get("content_hash")) or not _valid_hash(source.get("input_ref"))
            or any(type(source.get(key)) is not int or source[key] < 0 for key in ("byte_size", "total_chars"))
            or not source["total_chars"] <= source["byte_size"] <= MAX_READ_BYTES):
        raise PermissionError("Conversation input scope or protocol mismatch")
    _filename(source["filename"])
    if _input_ref(source) != source["input_ref"]:
        raise PermissionError("Conversation input descriptor changed")
    if source["kind"] == "conversation_output" and source["output_ref"] != _output_ref(
            owner, thread_id, source["project_id"], source["run_id"], source["creator_phase_id"], source["filename"]):
        raise PermissionError("Conversation output input identity mismatch")


def read_conversation_input(source, *, owner, thread_id, offset=0, limit=20000):
    """Read a server-selected descriptor; this helper itself is not a model tool."""
    _validate_input(source, owner=owner, thread_id=thread_id)
    name, directory = source["filename"], None
    if source["kind"] == "conversation_output":
        path = _output_path(owner, thread_id, source["creator_phase_id"], name)
        name, directory = path.name, path.parent
    page = _read_text(owner, thread_id, name, offset=offset, limit=limit,
                      expected_hash=source["content_hash"], _directory=directory)
    if (page.get("error_code") or page.get("byte_size") != source["byte_size"]
            or page.get("total_chars") != source["total_chars"]):
        raise FileVersionConflict("Selected input version changed; no text delivered")
    if offset > source["total_chars"]:
        raise ValueError("Read offset exceeds input length")
    page["filename"] = source["filename"]
    page["conversation_input_read"] = {"protocol_version": 1, "owner": owner, "thread_id": thread_id,
        "input_ref": source["input_ref"], "content_hash": source["content_hash"],
        "page_hash": hashlib.sha256(page["text"].encode()).hexdigest()}
    return page


def conversation_input_binding(*, owner, thread_id, input_ref, inputs):
    """Select only from server-owned assigned inputs and recheck the current bytes."""
    if isinstance(inputs, dict):
        inputs = [inputs[input_ref]] if input_ref in inputs else []
    selected = [source for source in inputs if isinstance(source, dict) and source.get("input_ref") == input_ref]
    if len(selected) != 1:
        raise PermissionError("Input reference is not uniquely assigned to this worker")
    source = selected[0]
    read_conversation_input(source, owner=owner, thread_id=thread_id, limit=1)
    return deepcopy(source)


def conversation_input_coverage(source, receipts, *, owner, thread_id, project_id, run_id, phase_ids):
    """Rebuild full-input coverage from ApprovalStore's scoped durable receipts only.

    ``receipts`` must be queried with owner/thread/project/run scope. ``phase_ids``
    comes from the goal's authenticated assignments, never a model declaration.
    This proves delivered page coverage, not understanding or output correctness.
    """
    _validate_input(source, owner=owner, thread_id=thread_id)
    if source["kind"] == "conversation_output" and (source["project_id"], source["run_id"]) != (project_id, run_id):
        raise PermissionError("Conversation output input coverage scope mismatch")
    pages, conflicting = {}, set()
    for receipt in receipts:
        if (not isinstance(receipt, dict) or receipt.get("state") != "completed"
                or receipt.get("tool_name") != "read_conversation_file" or receipt.get("phase_id") not in phase_ids):
            continue
        response = receipt.get("response") or {}
        extra = response.get("additional_kwargs") or {} if isinstance(response, dict) else {}
        if (not isinstance(response, dict) or response.get("type") != "tool" or response.get("status") != "success"
                or response.get("name") != "read_conversation_file" or not isinstance(extra, dict) or extra.get("error")
                or not isinstance(response.get("tool_call_id"), str) or not response["tool_call_id"]
                or receipt.get("call_id") != canonical_json_hash([run_id, receipt["phase_id"], response.get("tool_call_id")])):
            continue
        try:
            page = response["content"]
            page = json.loads(page) if isinstance(page, str) else page
            proof = page["conversation_input_read"]
            if (page.get("status") == "failed" or page.get("error_code") or not isinstance(page.get("text"), str)
                    or type(proof.get("protocol_version")) is not int or proof["protocol_version"] != 1
                    or any(proof.get(key) != source[key] for key in ("owner", "thread_id", "input_ref", "content_hash"))
                    or page.get("filename") != source["filename"] or page.get("content_hash") != source["content_hash"]
                    or page.get("byte_size") != source["byte_size"] or page.get("total_chars") != source["total_chars"]
                    or any(type(page.get(key)) is not int for key in ("offset", "end_offset", "total_chars", "byte_size"))
                    or not 0 <= page["offset"] <= page["end_offset"] <= source["total_chars"]
                    or len(page["text"]) != page["end_offset"] - page["offset"]
                    or proof.get("page_hash") != hashlib.sha256(page["text"].encode()).hexdigest()
                    or page.get("next_offset") is not None and type(page["next_offset"]) is not int
                    or page.get("next_offset") != (page["end_offset"] if page["end_offset"] < source["total_chars"] else None)):
                continue
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        call_id, interval = receipt["call_id"], (page["offset"], page["end_offset"], canonical_json_hash(page))
        if call_id in pages and pages[call_id] != interval:
            conflicting.add(call_id)
        pages[call_id] = interval
    for call_id in conflicting:
        pages.pop(call_id, None)
    ranges = []
    for start, end, _ in sorted(pages.values()):
        if ranges and start <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])
    cursor, missing = 0, []
    for start, end in ranges:
        if start > cursor:
            missing.append([cursor, start])
        cursor = max(cursor, end)
    if cursor < source["total_chars"]:
        missing.append([cursor, source["total_chars"]])
    return {"input_ref": source["input_ref"], "complete": bool(pages) and not missing,
            "ranges": ranges, "missing": missing, "call_ids": sorted(pages)}


def _output_filename(filename):
    # Output identity follows the local filesystem; uploaded names stay intact.
    return os.path.normcase(_filename(filename))


def _output_path(owner, thread_id, creator_phase_id, filename):
    if not isinstance(creator_phase_id, str) or len(creator_phase_id) != 32 or any(c not in "0123456789abcdef" for c in creator_phase_id):
        raise PermissionError("Invalid output creator scope")
    paths = get_paths()
    outputs = paths.sandbox_outputs_dir(thread_id, user_id=owner)
    if io_path(outputs).is_symlink() or not io_path(outputs).resolve().is_relative_to(io_path(paths.thread_dir(thread_id, user_id=owner)).resolve()):
        raise PermissionError("Unsafe conversation output directory")
    return outputs / f"{creator_phase_id}-{_output_filename(filename)}"


def _output_ref(owner, thread_id, project_id, run_id, creator_phase_id, filename):
    return canonical_json_hash([owner, thread_id, project_id, run_id, creator_phase_id, _output_filename(filename)])


def conversation_output_from_receipt(receipt, *, owner, thread_id, project_id, run_id, phase_id, call_id):
    """Extract a native success proof from a server-scoped durable receipt.

    The caller must obtain the receipt from ApprovalStore, never model input.
    This validates one effect; the caller separately verifies its version chain.
    """
    if not isinstance(receipt, dict) or receipt.get("state") != "completed" or receipt.get("tool_name") != "write_conversation_file":
        return None
    if receipt.get("call_id") != call_id or receipt.get("phase_id") != phase_id:
        return None
    response = receipt.get("response") or {}
    if not isinstance(response, dict):
        return None
    extra = response.get("additional_kwargs") or {}
    if (response.get("type") != "tool" or response.get("status") != "success" or response.get("name") != "write_conversation_file"
            or not isinstance(extra, dict) or extra.get("error")
            or canonical_json_hash([run_id, phase_id, response.get("tool_call_id")]) != call_id):
        return None
    try:
        payload = response.get("content")
        payload = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(payload, dict) or payload.get("status") != "succeeded" or payload.get("effect_status") != "confirmed":
            return None
        proof = payload["conversation_output"]
        if not isinstance(proof, dict) or type(proof.get("protocol_version")) is not int or proof["protocol_version"] != 1 or proof.get("kind") != "conversation_file":
            return None
        expected_scope = {"owner": owner, "thread_id": thread_id, "project_id": project_id, "run_id": run_id,
                          "writer_phase_id": phase_id, "call_id": call_id}
        if any(proof.get(key) != value for key, value in expected_scope.items()):
            return None
        path = _output_path(owner, thread_id, proof["creator_phase_id"], proof["filename"])
        if proof["output_ref"] != _output_ref(owner, thread_id, project_id, run_id, proof["creator_phase_id"], proof["filename"]):
            return None
        if payload.get("artifact_path") != f"/mnt/user-data/outputs/{path.name}":
            return None
        for value in (proof["after_version"], proof["content_hash"], proof["creating_call_id"], call_id):
            if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
                return None
        if proof["after_version"] != proof["content_hash"] or type(proof.get("created_in_task")) is not bool:
            return None
        before = proof["before_version"]
        if before != "absent" and (not isinstance(before, str) or len(before) != 64 or any(c not in "0123456789abcdef" for c in before)):
            return None
        if before == "absent" and (proof["creating_call_id"] != call_id or not proof["created_in_task"]):
            return None
        return deepcopy(proof)
    except (KeyError, TypeError, ValueError, PermissionError):
        return None


def conversation_file_binding(*, owner, thread_id, project_id, run_id, phase_id, filename="", output_ref=None, expected_hash=None, outputs=()):
    """Resolve only server-selected output receipts, never a model-supplied path.

    ``outputs`` is a verified current-version index already narrowed to this
    worker's handoff by the controller. It is not a tool argument.
    """
    selected = None
    for candidate in outputs:
        if not isinstance(candidate, dict):
            raise PermissionError("Invalid conversation output binding")
        match = candidate.get("output_ref") == output_ref if output_ref is not None else (
            candidate.get("creator_phase_id") == phase_id and _output_filename(candidate.get("filename")) == _output_filename(filename))
        if match:
            if selected is not None:
                raise PermissionError("Ambiguous conversation output binding")
            selected = candidate
    if output_ref is not None and selected is None:
        raise PermissionError("Output reference is not in this worker's handoff")
    creator = phase_id
    if selected is not None:
        if any(selected.get(key) != value for key, value in {"owner": owner, "thread_id": thread_id, "project_id": project_id, "run_id": run_id}.items()):
            raise PermissionError("Conversation output scope mismatch")
        if filename and _output_filename(filename) != _output_filename(selected.get("filename")):
            raise PermissionError("Output reference and filename disagree")
        filename, creator = selected["filename"], selected["creator_phase_id"]
    path = _output_path(owner, thread_id, creator, filename)
    version = local_file_version(path)
    if selected is not None and (selected.get("output_ref") != _output_ref(owner, thread_id, project_id, run_id, creator, filename)
                                 or version != selected.get("after_version")):
        raise FileVersionConflict("Handed-off output changed; no operation started")
    if expected_hash is not None and expected_hash != version:
        raise FileVersionConflict("Output version changed; no operation started")
    proof = {"protocol_version": 1, "kind": "conversation_file", "owner": owner, "thread_id": thread_id,
             "project_id": project_id, "run_id": run_id, "creator_phase_id": creator, "writer_phase_id": phase_id,
             "filename": filename, "output_ref": _output_ref(owner, thread_id, project_id, run_id, creator, filename),
             "creating_call_id": selected.get("creating_call_id") if selected else None,
             "created_in_task": selected.get("created_in_task", False) if selected else version == "absent"}
    return {"resource_version": version, "file_guard": {"sandbox_id": "conversation", "path": str(path)},
            "conversation_output": proof, "output_owned": selected is not None}


def _bound_access(runtime, filename, output_ref, expected_hash):
    from app.ndt.approvals import current_approval_runtime

    owner, thread_id = _scope(runtime)
    control = current_approval_runtime.get()
    access = conversation_file_access.get()
    if access is None:
        if output_ref is not None or control is not None and control.state.get("task_policy") is not None:
            raise PermissionError("Conversation output requires a server execution binding")
        return None
    proof = access["conversation_output"]
    if control is None or any(proof.get(key) != value for key, value in {
        "owner": control.store.owner, "thread_id": control.store.thread_id,
        "project_id": control.store.project_id, "run_id": control.store.run_id,
    }.items()):
        raise PermissionError("Conversation output controller scope mismatch")
    if (proof.get("owner") != owner or proof.get("thread_id") != thread_id or proof.get("writer_phase_id") != runtime.context["ndt_task_id"]
            or filename and _output_filename(proof.get("filename")) != _output_filename(filename)
            or output_ref is not None and proof.get("output_ref") != output_ref):
        raise PermissionError("Conversation output execution scope mismatch")
    path = _output_path(owner, thread_id, proof["creator_phase_id"], proof["filename"])
    if access.get("file_guard") != {"sandbox_id": "conversation", "path": str(path)}:
        raise PermissionError("Conversation output path binding mismatch")
    if expected_hash is not None and expected_hash != access["resource_version"]:
        raise FileVersionConflict("Output version changed; no operation started")
    return access


def _write_bound_text(access, content):
    from app.ndt.approvals import current_tool_execution_id

    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError("Output text exceeds the per-file limit")
    call_id = current_tool_execution_id.get()
    if not isinstance(call_id, str) or len(call_id) != 64 or any(c not in "0123456789abcdef" for c in call_id):
        raise PermissionError("Conversation output requires a persisted invocation")
    proof = deepcopy(access["conversation_output"])
    path = _output_path(proof["owner"], proof["thread_id"], proof["creator_phase_id"], proof["filename"])
    io_path(path.parent).mkdir(parents=True, exist_ok=True)
    resource = SimpleNamespace(id="conversation", file_version=local_file_version)
    raw = content.encode("utf-8")
    with get_file_operation_lock(resource, str(path)):
        before = local_file_version(path)
        if before != access["resource_version"]:
            raise FileVersionConflict("Output changed after binding; no write started")
        check_approved_file_version(resource, str(path))
        with atomic_upload_file(path.parent, path.name) as (_, stream):
            stream.write(raw)
        after = local_file_version(path)
        if after != hashlib.sha256(raw).hexdigest():
            raise RuntimeError("Conversation output write could not be verified")
        proof.update(call_id=call_id, creating_call_id=proof.get("creating_call_id") or call_id,
                     before_version=before, after_version=after, content_hash=after)
    return {"status": "succeeded", "effect_status": "confirmed", "artifact_path": f"/mnt/user-data/outputs/{path.name}", "conversation_output": proof}


def _write_text(owner: str, thread_id: str, task_id: str, filename: str, content: str) -> str:
    name = _filename(filename)
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError("Output text exceeds the per-file limit")
    paths = get_paths()
    outputs = paths.sandbox_outputs_dir(thread_id, user_id=owner)
    io_path(outputs).mkdir(parents=True, exist_ok=True)
    if io_path(outputs).is_symlink() or not io_path(outputs).resolve().is_relative_to(io_path(paths.thread_dir(thread_id, user_id=owner)).resolve()):
        raise PermissionError("Unsafe conversation output directory")
    path = outputs / f"{task_id}-{name}"
    resource = SimpleNamespace(id="conversation", file_version=local_file_version)
    with get_file_operation_lock(resource, str(path)):
        check_approved_file_version(resource, str(path))
        path, stream = open_upload_file_no_symlink(outputs, path.name)
        with stream:
            stream.write(content.encode("utf-8"))
    return f"/mnt/user-data/outputs/{path.name}"


@tool("read_conversation_file", parse_docstring=True)
def read_conversation_file(runtime: Runtime, filename: str = "", offset: int = 0, limit: int = 20000, expected_hash: str | None = None, output_ref: str | None = None, input_ref: str | None = None) -> dict:
    """Read a UTF-8 text upload from this conversation only, in bounded pages.

    Args:
        filename: Exact uploaded filename, or handed-off output filename, without a directory.
        offset: Character offset to resume reading.
        limit: Maximum characters to return, up to 20000.
        expected_hash: Pass the first page's content_hash with every nonzero offset. Restart on a version change.
        output_ref: Output reference supplied in this worker's handoff; omit when reading an upload.
        input_ref: Exact fixed-version input reference assigned to this worker by the server.
    """
    owner, thread_id = _scope(runtime)
    source = conversation_input_access.get()
    if source is not None:
        _validate_input(source, owner=owner, thread_id=thread_id)
        if (input_ref is not None and input_ref != source["input_ref"]
                or filename and os.path.normcase(_filename(filename)) != os.path.normcase(source["filename"])
                or output_ref is not None and output_ref != source.get("output_ref")):
            raise PermissionError("Read arguments differ from the assigned input")
        if expected_hash is not None and expected_hash != source["content_hash"]:
            raise FileVersionConflict("Read version differs from the assigned input")
        return read_conversation_input(source, owner=owner, thread_id=thread_id, offset=offset, limit=limit)
    if input_ref is not None:
        raise PermissionError("Input reference requires a server execution binding")
    if output_ref is not None:
        access = _bound_access(runtime, filename, output_ref, expected_hash)
        proof = access["conversation_output"]
        path = _output_path(owner, thread_id, proof["creator_phase_id"], proof["filename"])
        return {**_read_text(owner, thread_id, path.name, offset=offset, limit=limit,
                            expected_hash=access["resource_version"], _directory=path.parent), "output_ref": output_ref}
    return _read_text(owner, thread_id, filename, offset=offset, limit=limit, expected_hash=expected_hash)


@tool("write_conversation_file", parse_docstring=True)
def write_conversation_file(runtime: Runtime, filename: str, content: str, output_ref: str | None = None, expected_hash: str | None = None) -> dict | str:
    """Save a UTF-8 text deliverable in this conversation's downloadable outputs.

    Args:
        filename: Output filename without a directory, such as summary.md or cleaned.csv.
        content: Complete UTF-8 text content, up to 100 KiB.
        output_ref: Exact output reference supplied in this worker's handoff when revising an earlier output.
        expected_hash: Last confirmed content_hash when revising an existing output.
    """
    owner, thread_id = _scope(runtime)
    try:
        access = _bound_access(runtime, filename, output_ref, expected_hash)
        if access is not None:
            return _write_bound_text(access, content)
        return _write_text(owner, thread_id, runtime.context["ndt_task_id"], filename, content)
    except FileVersionConflict:
        return file_version_error()
