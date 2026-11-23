"""Proposal media identity, durable bytes, scope, retries and actual thread download."""
import base64
import contextlib
import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat, WhatsAppMessage
from distr.core.incoming import media
# Import before per-test DB providers are patched; lifecycle helpers retain their
# module-level provider and must not capture a temporary fixture session.
from distr.core.workflow import development_threads  # noqa: F401

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j4z0AAAAASUVORK5CYII=')
PDF = b'%PDF-1.4\nsource PDF acceptance bytes\n%%EOF'


def test_large_cached_video_keeps_mime_and_supports_range_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    calls = []
    header = b'\x00\x00\x00\x18ftypisom\x00\x00\x00\x00'
    def download(location, destination, *, max_bytes, metadata):
        assert max_bytes == media.MAX_MEDIA_BYTES
        calls.append(location)
        with destination.open('wb') as handle:
            handle.write(header)
            handle.truncate(17 * 1024 * 1024)
        metadata['content_type'] = 'video/mp4'

    client = Mock()
    client.download.side_effect = download
    location = 'work-requests/91/attachment?snapshot_id=12795'
    path, mime = media.cached_tensology_attachment_file(location, client=client)
    assert path.stat().st_size > 15 * 1024 * 1024
    assert mime == 'video/mp4'
    assert media.cached_tensology_attachment_file(location, client=client) == (path, mime)
    assert calls == [location]
    monkeypatch.setattr(media, 'cached_tensology_attachment_file', lambda value: (path, mime))
    from distr.gui.web.routes.development.incoming import register_routes
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    response = TestClient(app).get('/workflows/studio/incoming/proposals/attachment',
        params={'path': location}, headers={'Range': 'bytes=0-15'})
    assert response.status_code == 206
    assert response.content == header
    assert response.headers['content-type'] == 'video/mp4'
    assert response.headers['content-range'] == f'bytes 0-15/{path.stat().st_size}'
    assert response.headers['x-content-type-options'] == 'nosniff'
    monkeypatch.setattr('distr.core.incoming.proposals.list_incoming_proposals', lambda **kw: {'proposals': [{'id': 'tensology:91'}]})
    monkeypatch.setattr(media, 'resolve_proposal_managed_attachment', lambda *a: (path, {'name': 'source.mp4', 'mime_type': mime}))
    managed = TestClient(app).get('/workflows/studio/incoming/proposals/files/video',
        params={'proposal_id': 'tensology:91'}, headers={'Range': 'bytes=0-15'})
    assert managed.status_code == 206
    assert managed.content == header
    assert managed.headers['content-type'] == 'video/mp4'


def test_old_cache_recovers_original_mime_without_redownloading(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    client = Mock()
    def download(location, destination, **kwargs):
        destination.write_bytes(PNG)
    client.download.side_effect = download
    first = media.cached_tensology_attachment_file('work-requests/89/attachment?snapshot_id=4372', client=client)
    second = media.cached_tensology_attachment_file('work-requests/89/attachment?snapshot_id=4372', client=client)
    assert first == second
    assert first[1] == 'image/png'
    assert client.download.call_count == 1


def test_untrusted_active_media_is_not_served_as_inline_html(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    client = Mock()
    def download(location, destination, *, metadata, **kwargs):
        destination.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
        metadata['content_type'] = 'image/svg+xml'
    client.download.side_effect = download
    for _ in range(2):
        _, mime = media.cached_tensology_attachment_file('work-requests/1/attachment?snapshot_id=1', client=client)
        assert mime == 'application/octet-stream'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    engine = create_engine('sqlite:///:memory:', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextlib.contextmanager
    def sessions():
        with factory() as db:
            yield db
            db.commit()

    monkeypatch.setattr(media, 'get_session', sessions)
    with sessions() as db:
        root = Chat(title='Media proposal', project_id=7)
        db.add(root)
        db.flush()
        cid = root.id
    return sessions, cid


def test_whatsapp_all_files_same_names_durable_and_thread_scoped(store, tmp_path, monkeypatch):
    sessions, cid = store
    source = tmp_path/'relay'
    source.mkdir()
    expected = {'image-a': PNG, 'image-b': PNG+b'other-image', 'pdf-c': PDF}
    with sessions() as db:
        for key, data in expected.items():
            path = source/key
            path.write_bytes(data)
            db.add(WhatsAppMessage(message_id=key, jid='client@g.us', media_type='document' if key=='pdf-c' else 'image',
                   media_filename='spec.pdf' if key=='pdf-c' else 'screenshot.png', media_mime_type='application/pdf' if key=='pdf-c' else 'image/png', media_local_path=str(path)))
        db.add(WhatsAppMessage(message_id='wrong-conversation', jid='other@g.us', media_type='image', media_local_path=str(source/'image-a')))
    proposal = {'id': 'local:whatsapp:test', 'source': 'whatsapp', 'source_thread_id': 'client@g.us', 'message_ids': list(expected)}
    attachments = media.proposal_attachments(proposal, 7)
    assert len(attachments) == 3
    assert len({item['path'] for item in attachments}) == 3
    assert {item['source_message_id'] for item in attachments} == set(expected)
    for item in attachments:
        assert Path(item['path']).read_bytes() == expected[item['source_message_id']]
    media.register_thread_attachments(cid, attachments)
    media.register_thread_attachments(cid, attachments)
    assert len(media.thread_attachments(cid)) == 3
    for path in source.iterdir():
        path.unlink()
    for item in media.thread_attachments(cid):
        path, record = media.resolve_thread_attachment(cid, item['id'])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record['sha256']
    assert len(media.public_thread_attachments(cid)) == 3
    assert all('path' not in item for item in media.public_thread_attachments(cid))
    with pytest.raises(FileNotFoundError):
        media.resolve_thread_attachment(cid+1, attachments[0]['id'])
    with pytest.raises(ValueError, match='source WhatsApp messages'):
        media.proposal_attachments({**proposal, 'message_ids': ['wrong-conversation']}, 7)


def test_missing_whatsapp_media_is_skipped_and_reported_not_blocking_thread(store, monkeypatch):
    # Per the owner: a file that cannot be fetched no longer blocks thread creation.
    sessions, _ = store
    monkeypatch.setattr('distr.core.incoming.project_links.source_project_index', lambda **kwargs: {('whatsapp', 'client@g.us'): {7}})
    from distr.core.db.projects import Project
    monkeypatch.setattr('distr.core.db.get_session', sessions)
    with sessions() as db:
        db.add(Project(id=7, name='Media test project'))
        db.add(Chat(id=901, project_id=7, title='Media handoff test', provider='ollama', model_name='test'))
        db.add(WhatsAppMessage(message_id='missing', jid='client@g.us', media_type='document', media_filename='brief.pdf'))
    monkeypatch.setattr(media, '_download_whatsapp', Mock(side_effect=OSError('gone')))
    from distr.core.incoming import proposals
    create = Mock(return_value=901)
    monkeypatch.setattr('distr.core.workflow.development_threads.ensure_development_thread', create)
    registered = Mock(return_value={'failed': []})
    monkeypatch.setattr(media, 'register_thread_attachments', registered)
    reports = []
    monkeypatch.setattr(proposals, '_record_attachment_report', lambda cid, failed, ticket, **kwargs: reports.append((cid, failed)))
    monkeypatch.setattr(proposals, '_record_proposal_handoff', Mock())
    monkeypatch.setattr('distr.core.incoming.events.publish_incoming_change', Mock())
    chat_id = proposals.create_proposal_thread({'id': 'local:missing', 'source': 'whatsapp', 'project_id': 7,
                                                'source_thread_id': 'client@g.us', 'message_ids': ['missing']})
    assert chat_id == 901
    create.assert_called_once()
    registered.assert_called_once_with(901, [])
    assert reports and reports[0][0] == 901 and [row['name'] for row in reports[0][1]] == ['brief.pdf']


def test_remote_multiple_files_on_same_snapshot_identity_and_scoped_urls(store):
    _, cid = store
    client = Mock()
    def download(location, path, **kwargs):
        path.write_bytes(PDF if 'attachment_index=1' in location else PNG)
    client.download.side_effect = download
    entries = [dict(name='same-name', mime_type=mime, snapshot_id=8, api_path=f'work-requests/45/attachment?snapshot_id=8&attachment_index={index}')
               for index, mime in enumerate(['image/png', 'application/pdf'])]
    proposal = {'id': 'tensology:45', 'attachments': entries}
    attachments = media.proposal_attachments(proposal, 7, client=client)
    assert len({item['id'] for item in attachments}) == 2
    assert len({item['path'] for item in attachments}) == 2
    assert {Path(item['path']).read_bytes() for item in attachments} == {PNG, PDF}
    media.register_thread_attachments(cid, attachments)
    with pytest.raises(ValueError, match='scoped download'):
        media.proposal_attachments({**proposal, 'attachments': [dict(entries[0], api_path='work-requests/46/attachment?snapshot_id=8')]}, 7, client=client)
    client.download.side_effect = OSError('not available')
    # Once the immutable original is verified locally, relay loss cannot break a handoff.
    assert media.proposal_attachments(proposal, 7, client=client) == attachments
    assert client.download.call_count == 2


def test_actual_download_api_returns_exact_bytes_and_rejects_missing_changed_file(store, tmp_path):
    _, cid = store
    root = tmp_path/'.decisions/workspaces/projects/7/attachments'
    root.mkdir(parents=True)
    path = root/'brief.pdf'
    path.write_bytes(PDF)
    media.register_thread_attachments(cid, [{'path': str(path), 'name': 'brief.pdf', 'mime_type': 'application/pdf'}])
    public = media.public_thread_attachments(cid)[0]
    from distr.gui.web.routes.development.threads import register_routes
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router, prefix='/api')
    client = TestClient(app)
    response = client.get(public['url'])
    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers['content-type'] == 'application/pdf'
    assert client.get(public['url'].replace('/tasks/'+str(cid)+'/', '/tasks/'+str(cid+1)+'/')).status_code == 404
    path.write_bytes(PDF+b'changed')
    assert client.get(public['url']).status_code == 404
    unavailable = media.public_thread_attachments(cid)[0]
    assert unavailable['url'] == '' and unavailable['download_error']
    path.write_bytes(PDF)
    assert media.public_thread_attachments(cid)[0]['url'] == public['url']


def test_registered_media_is_in_harness_inputs_and_rejects_arbitrary_paths(store, tmp_path):
    _, cid = store
    snapshot = tmp_path/'.decisions/workspaces/boards/18/intake/ticket-1'
    snapshot.mkdir(parents=True)
    path = snapshot/'snapshot.pdf'
    path.write_bytes(PDF)
    media.register_thread_attachments(cid, [{'path': str(path), 'name': 'snapshot.pdf', 'mime_type': 'application/pdf'}])
    from distr.core.workflow.development_harness import _safe_turn_attachments
    assert _safe_turn_attachments(media.thread_attachments(cid))[0]['path'] == str(path)
    outside = tmp_path/'not-an-attachment'
    outside.write_bytes(PDF)
    with pytest.raises(ValueError, match='outside managed'):
        media.register_thread_attachments(cid, [{'path': str(outside)}])


def test_existing_tensology_handoff_reuses_proposal_and_refreshes_media(store, monkeypatch):
    from distr.core import tensology_client as tc
    from distr.core.db.workflow import DevelopmentWorkItem
    sessions, cid = store
    with sessions() as db:
        db.add(DevelopmentWorkItem(chat_id=cid, identity_key='source:incoming_proposal:tensology:45', source_type='incoming_proposal'))
    monkeypatch.setattr('distr.core.db.get_session', sessions)
    ticket = {'id': 17, 'project_id': 90, 'reference': 'MEDIA-17', 'title': 'Media acceptance',
              'source_metadata': {'incoming_proposal_id': 45},
              'attachments': [{'name': 'brief.pdf', 'type': 'application/pdf', 'api_path': 'tickets/17/attachment?url=brief.pdf'}]}
    assert tc._existing_tensology_thread(ticket) == cid
    monkeypatch.setattr(tc, '_resolve_tensology_project', lambda ticket: {'id': 7, 'name': 'Media project'})
    client = Mock()
    content = PDF
    def download(location, destination):
        destination.write_bytes(content)
        return len(content)
    client.download.side_effect = download
    assert tc._process_tensology_ticket(client, ticket)
    registered = media.thread_attachments(cid)
    assert len(registered) == 1 and Path(registered[0]['path']).read_bytes() == PDF
    content = PDF+b'new-source-version'
    assert tc._process_tensology_ticket(client, ticket)
    registered = media.thread_attachments(cid)
    assert len(registered) == 1 and Path(registered[0]['path']).read_bytes() == content
    assert client.download.call_count == 2
    client.download.side_effect = OSError('source missing')
    assert tc._process_tensology_ticket(client, ticket) is False
    assert client.patch.call_args.args[1]['status'] == 'failed'


def test_tensology_mirrored_ticket_keeps_native_attachment_records(store, monkeypatch, tmp_path):
    from distr.core import tensology_client as tc
    from distr.core.db.kanban import KanbanTicketFile
    sessions, _ = store
    monkeypatch.setattr('distr.core.db.get_session', sessions)
    path = tmp_path/'.decisions/workspaces/projects/7/attachments/brief.pdf'
    path.parent.mkdir(parents=True)
    path.write_bytes(PDF)
    ticket = {'id': 17, 'reference': 'MEDIA-17', 'project_id': 90, 'title': 'Media acceptance',
              'attachments': [{'name': 'brief.pdf', 'type': 'application/pdf', 'local_path': str(path)}]}
    project = {'id': 7, 'name': 'Media project'}
    first = tc._ensure_tensology_kanban_ticket(ticket, project, 433)
    second = tc._ensure_tensology_kanban_ticket(ticket, project, 433)
    assert first == second
    with sessions() as db:
        records = db.query(KanbanTicketFile).filter_by(ticket_id=first).all()
        assert len(records) == 1 and Path(records[0].file_path).read_bytes() == PDF


def test_tensology_dispatch_includes_structured_media_not_just_prompt(store, monkeypatch, tmp_path):
    from distr.core import tensology_client as tc
    path = tmp_path/'.decisions/workspaces/projects/7/attachments/brief.pdf'
    path.parent.mkdir(parents=True)
    path.write_bytes(PDF)
    ticket = {'id': 17, 'reference': 'MEDIA-17', 'project_id': 90, 'title': 'Media acceptance',
              'attachments': [{'name': 'brief.pdf', 'type': 'application/pdf', 'local_path': str(path)}]}
    monkeypatch.setattr(tc, '_tensology_project_route', lambda project: {'backend': 'pi', 'provider': 'ollama', 'model': 'local-test'})
    monkeypatch.setattr(tc, '_ensure_tensology_kanban_ticket', lambda *args: 123)
    monkeypatch.setattr(tc, '_execution_skill_ids', lambda *args: ([], False))
    monkeypatch.setattr('distr.core.workflow.phases.route_ticket_workflow_id', lambda *args, **kwargs: 433)
    post = Mock(return_value={'task': {'id': 77}})
    monkeypatch.setattr(tc, '_local_api_post', post)
    assert tc._create_tensology_thread(ticket, {'id': 7, 'name': 'Media project'})[0] == 77
    assert post.call_args.args[1]['attachments'] == [{'name': 'brief.pdf', 'path': str(path), 'mime_type': 'application/pdf', 'size': len(PDF)}]


def test_thread_download_forces_untrusted_active_content_to_download(store, tmp_path):
    _, cid = store
    path=tmp_path/'.decisions/workspaces/projects/7/attachments/payload.html'
    path.parent.mkdir(parents=True)
    path.write_text('<script>throw new Error("untrusted")</script>')
    media.register_thread_attachments(cid,[{'path':str(path),'name':'payload.html','mime_type':'text/html'}])
    from distr.gui.web.routes.development.threads import register_routes
    app,router=FastAPI(),APIRouter()
    register_routes(router,None)
    app.include_router(router,prefix='/api')
    response=TestClient(app).get(media.public_thread_attachments(cid)[0]['url'])
    assert response.status_code==200
    assert response.headers['content-disposition'].startswith('attachment;')
    assert response.headers['x-content-type-options']=='nosniff'
    path.unlink()
    with pytest.raises(FileNotFoundError):
        media.required_thread_attachments(cid)


def test_list_manifest_and_ensure_soft_fail(store, tmp_path, monkeypatch):
    sessions, cid = store
    source = tmp_path / "relay"
    source.mkdir()
    good = source / "ok.png"
    good.write_bytes(PNG)
    with sessions() as db:
        db.add(WhatsAppMessage(
            message_id="ok-1", jid="client@g.us", media_type="image",
            media_filename="ok.png", media_mime_type="image/png", media_local_path=str(good),
        ))
        db.add(WhatsAppMessage(
            message_id="missing-1", jid="client@g.us", media_type="image",
            media_filename="gone.png", media_mime_type="image/png", media_local_path="",
        ))
    proposal = {
        "id": "local:whatsapp:manifest",
        "source": "whatsapp",
        "source_thread_id": "client@g.us",
        "message_ids": ["ok-1", "missing-1"],
    }
    listed = media.list_proposal_attachment_manifest(proposal)
    assert {item["source_message_id"] for item in listed} == {"ok-1", "missing-1"}
    result = media.ensure_proposal_attachments(proposal, 7, strict=False)
    assert len(result["attachments"]) == 1
    assert result["attachments"][0]["source_message_id"] == "ok-1"
    assert result["failures"]
    assert "gone.png" in result["failures"][0]["name"] or "Could not attach" in result["failures"][0]["error"]
    media.register_thread_attachments(cid, result["attachments"])
    assert len(media.thread_attachments(cid)) == 1


def test_ensure_tensology_missing_link_soft(store):
    proposal = {
        "id": "tensology:999",
        "origin": "tensology",
        "source": "gmail",
        "attachments": [{"name": "x.png", "mime_type": "image/png", "api_path": ""}],
    }
    result = media.ensure_proposal_attachments(proposal, 7, strict=False)
    assert result["attachments"] == []
    assert result["failures"]
    assert "download link" in result["failures"][0]["error"].lower() or "missing" in result["failures"][0]["error"].lower()


def test_canonical_media_recovers_verified_existing_thread_without_running_engine(store, tmp_path):
    import json
    sessions, cid = store
    source = tmp_path/'.decisions/workspaces/projects/7/attachments/original.png'
    source.parent.mkdir(parents=True)
    source.write_bytes(PNG)
    original = media._record(source, 'original.png', 'image/png', 'whatsapp:original', source_message_id='original')
    with sessions() as db:
        chat=db.get(Chat,cid)
        chat.params=json.dumps({'incoming_proposal_handoff':{'key':'tensology:45'},'development':{'execution':{'status':'failed'}}})
    from distr.core.incoming.transcription import cache_transcript
    cache_transcript(original,'Retained source transcript.')
    media.register_thread_attachments(cid,[original])
    client=Mock();client.download.side_effect=OSError('relay gone')
    proposal={'id':'tensology:45','project_id':7,'source':'whatsapp','source_thread_id':'client@g.us',
              'message_ids':['original'],'attachments':[{'name':'original.png','source_message_id':'original',
              'mime_type':'image/png','api_path':'work-requests/45/attachment?snapshot_id=8'}]}
    before_count=None
    with sessions() as db:before_count=db.query(Chat).count()
    result=media.ensure_proposal_attachments(proposal,7,client=client,strict=True)
    assert not result['failures'] and len(result['attachments'])==1
    assert Path(result['attachments'][0]['path']).read_bytes()==PNG
    assert result['attachments'][0]['source_message_id']=='original'
    assert result['attachments'][0]['transcript']=='Retained source transcript.'
    with sessions() as db:
        assert db.query(Chat).count()==before_count
        assert json.loads(db.get(Chat,cid).params)['development']['execution']['status']=='failed'
    # A different proposal/project cannot borrow the same source cache implicitly.
    with pytest.raises(ValueError):
        media.ensure_proposal_attachments({**proposal,'id':'tensology:46','attachments':[{
            **proposal['attachments'][0],'api_path':'work-requests/46/attachment?snapshot_id=8'}]},8,client=client)


def test_verified_media_cache_rejects_changed_bytes(store):
    client=Mock();client.download.side_effect=lambda location,path,**kw:path.write_bytes(PDF)
    proposal={'id':'tensology:45','attachments':[{'name':'source.pdf','mime_type':'application/pdf','api_path':'work-requests/45/attachment?snapshot_id=8'}]}
    first=media.ensure_proposal_attachments(proposal,7,client=client)
    path=Path(first['attachments'][0]['path'])
    path.write_bytes(b'corrupted')
    client.download.side_effect=OSError('upstream gone')
    result=media.ensure_proposal_attachments(proposal,7,client=client,strict=False)
    assert not result['attachments'] and result['failures']


def test_strict_local_handoff_survives_provider_cache_deletion(store, tmp_path, monkeypatch):
    sessions,cid=store
    source=tmp_path/'provider.jpg';source.write_bytes(PNG)
    with sessions() as db:
        db.add(WhatsAppMessage(message_id='source',jid='client@g.us',media_type='photo',media_mime_type='image/png',media_local_path=str(source)))
    proposal={'id':'local:whatsapp:retained','source':'whatsapp','source_thread_id':'client@g.us','message_ids':['source']}
    first=media.ensure_proposal_attachments(proposal,7,chat_id=cid)
    source.unlink()
    monkeypatch.setattr(media,'_download_whatsapp',Mock(side_effect=OSError('upstream gone')))
    second=media.ensure_proposal_attachments(proposal,7,chat_id=cid)
    assert second['attachments']==first['attachments']
    assert len(media.thread_attachments(cid))==1


def test_tensology_attachment_manifest_keeps_source_identity_and_integrity():
    from distr.core.incoming.proposals import _from_tensology
    source={'id':45,'source':'whatsapp','source_message_ids':['original'],'source_conversation':{'thread_id':'client@g.us'},
            'attachments':[{'name':'source.jpg','source_message_id':'original','size':123,'sha256':'a'*64,'mime_type':'image/jpeg','api_path':'work-requests/45/attachment?snapshot_id=8'}]}
    result=_from_tensology(source)
    assert result['attachments'][0]['source_message_id']=='original'
    assert result['attachments'][0]['size']==123 and result['attachments'][0]['sha256']=='a'*64


def test_cached_copy_can_restore_canonical_media_without_redownload(store):
    client=Mock();client.download.side_effect=lambda location,path,**kw:path.write_bytes(PDF)
    proposal={'id':'tensology:45','attachments':[{'name':'source.pdf','mime_type':'application/pdf','api_path':'work-requests/45/attachment?snapshot_id=8'}]}
    first=media.ensure_proposal_attachments(proposal,7,client=client)
    sha=first['attachments'][0]['sha256']
    assert 'replication_error' in first['attachments'][0]
    client.download.side_effect=OSError('relay gone')
    client.restore_attachment.return_value={'success':True,'sha256':sha}
    restored=media.ensure_proposal_attachments(proposal,7,client=client)
    assert restored['attachments'][0]['remote_sha256']==sha
    assert 'replication_error' not in restored['attachments'][0]
    assert client.download.call_count==1
    count=client.restore_attachment.call_count
    media.ensure_proposal_attachments(proposal,7,client=client)
    assert client.restore_attachment.call_count==count


def test_corrupt_preview_cache_is_not_relabelled_as_a_verified_original(tmp_path, monkeypatch):
    monkeypatch.setattr(Path,'home',lambda:tmp_path)
    client=Mock();client.download.side_effect=lambda location,path,**kw:path.write_bytes(PNG)
    location='work-requests/45/attachment?snapshot_id=8'
    path,_=media.cached_tensology_attachment_file(location,client=client)
    path.write_bytes(b'corrupted preview')
    client.download.side_effect=OSError('relay gone')
    with pytest.raises(OSError):media.cached_tensology_attachment_file(location,client=client)
    assert client.download.call_count==2


def test_interrupted_recovery_copy_preserves_previous_verified_original(tmp_path, monkeypatch):
    from distr.core.incoming import media_cache
    source=tmp_path/'source';source.write_bytes(PNG)
    destination=tmp_path/'original';destination.write_bytes(PDF)
    def broken_copy(original,output):
        output.write(b'partial')
        raise OSError('interrupted')
    monkeypatch.setattr(media_cache.shutil,'copyfileobj',broken_copy)
    with pytest.raises(OSError):media_cache.copy_original(source,destination)
    assert destination.read_bytes()==PDF
    assert not list(tmp_path.glob('*.part'))
