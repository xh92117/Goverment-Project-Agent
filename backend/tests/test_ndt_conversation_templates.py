import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from test_ndt_library import activate, build, request
from test_ndt_library import library as library
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.gateway import services
from app.ndt.conversation_templates import TEMPLATE_REFS_KEY
from app.ndt.kb.library_schemas import BuildRequest, Permissions, PolicyPatch
from app.ndt.kb.templates import available_templates


def test_project_conversation_pins_selected_template_versions(ndt, library, monkeypatch):
    templates = [request(library, f"# {title}\n模板正文", title=title, document_type=f"{kind}_template", method="wiki", confirmed=True)
                 for kind, title in (("plan", "方案模板"), ("report", "报告模板"))]
    activate(library, build(library, BuildRequest(files=[template.files[0] for template in templates])))
    selection = {kind: available_templates(ndt.owner, kind)["items"][0]["reference"] for kind in ("plan", "report")}
    monkeypatch.setattr(services, "ndt_bound_project", AsyncMock(return_value=None))

    def runtime(project, supplied):
        config = {"configurable": {"project_id": project}}
        services.merge_run_context_overrides(config, {TEMPLATE_REFS_KEY: supplied})
        return config

    async def exercise():
        supplied = deepcopy(selection)
        config = runtime(ndt.project_id, supplied)
        await services.validate_ndt_run(ndt.thread_id, None, "ndt", config, None)
        supplied["plan"]["anchor"] = "mutated"
        assert config["context"][TEMPLATE_REFS_KEY] == config["configurable"][TEMPLATE_REFS_KEY] == selection

        await services.validate_ndt_run(ndt.thread_id, None, "ndt", config, {TEMPLATE_REFS_KEY: selection})
        for project, refs, metadata, status in [
            ("", selection, None, 400),
            ("another-project", selection, None, 404),
            (ndt.project_id, {"report": selection["plan"]}, None, 409),
            (ndt.project_id, {"other": selection["plan"]}, None, 422),
            (ndt.project_id, selection, {TEMPLATE_REFS_KEY: {"report": selection["report"]}}, 409),
        ]:
            with pytest.raises(HTTPException) as error:
                await services.validate_ndt_run(ndt.thread_id, None, "ndt", runtime(project, refs), metadata)
            assert error.value.status_code == status

        # The immutable reference must still be permitted on the next admission.
        library.policy(selection["plan"]["document_id"], PolicyPatch(
            permissions=Permissions(authorization_source="display only"), expected_version=1), "remove-model-access")
        with pytest.raises(HTTPException) as error:
            await services.validate_ndt_run(ndt.thread_id, None, "ndt", config, {TEMPLATE_REFS_KEY: selection})
        assert error.value.status_code == 403

    asyncio.run(exercise())
