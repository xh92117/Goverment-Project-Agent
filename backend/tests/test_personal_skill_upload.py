import io, zipfile
from types import SimpleNamespace
from fastapi.testclient import TestClient
from test_skills_custom_router import _make_test_app, _make_skill_archive_bytes
from app.gateway.routers import skills
from deerflow.config.skills_config import SkillsConfig
from deerflow.skills.security_scanner import ScanResult

def test_personal_upload_extracts_and_isolates_accounts(tmp_path,monkeypatch):
    owner={'id':'alice'}
    config=SimpleNamespace(skills=SkillsConfig(path=str(tmp_path/'shared')))
    monkeypatch.setattr(skills,'get_effective_user_id',lambda:owner['id'])
    monkeypatch.setattr(skills,'get_paths',lambda:SimpleNamespace(user_dir=lambda uid:tmp_path/'users'/uid))
    async def scan(*args,**kwargs):return ScanResult(decision='allow',reason='test')
    monkeypatch.setattr('deerflow.skills.installer.scan_skill_content',scan)
    monkeypatch.setattr('deerflow.config.extensions_config.get_extensions_config',lambda:SimpleNamespace(skills={}))
    with TestClient(_make_test_app(config)) as c:
        data=_make_skill_archive_bytes('personal-helper')
        def upload(data=data):return c.post('/api/skills/personal/upload',files={'file':('helper.zip',data,'application/zip')})
        r=upload();assert r.status_code==200,r.text
        root=tmp_path/'users/alice/skills/custom/personal-helper'
        assert (root/'SKILL.md').is_file()
        assert (root/'references/guide.md').read_text()=='# Guide\n'
        assert upload().status_code==409
        listed=c.get('/api/skills');assert listed.status_code==200,listed.text
        assert listed.json()['skills'][0]['personal'] is True
        owner['id']='bob'
        assert c.get('/api/skills').json()['skills']==[]
        assert upload().status_code==200
        assert not (tmp_path/'shared/custom/personal-helper').exists()
        bad=io.BytesIO()
        with zipfile.ZipFile(bad,'w') as z:z.writestr('../escape/SKILL.md','bad')
        assert upload(bad.getvalue()).status_code==400
        assert not (tmp_path/'users/bob/escape').exists()
