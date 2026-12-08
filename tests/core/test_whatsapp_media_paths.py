"""Tests for WhatsApp media path helpers."""

from __future__ import annotations

import importlib.util
from pathlib import Path


_PATHS_MODULE_FILE = (
    Path(__file__).resolve().parents[2] / "distr" / "core" / "integrations" / "whatsapp" / "paths.py"
)
_SPEC = importlib.util.spec_from_file_location("wa_paths_module", _PATHS_MODULE_FILE)
assert _SPEC and _SPEC.loader
wa_paths = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wa_paths)

_MANAGER_FILE = (
    Path(__file__).resolve().parents[2]
    / "distr"
    / "core"
    / "integrations"
    / "whatsapp"
    / "manager.py"
)


def test_media_path_for_database_returns_relative_under_db_dir(tmp_path) -> None:
    db_dir = tmp_path / "db"
    media_file = db_dir / "whatsapp_media" / "voice.ogg"
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"audio")

    old_db_dir = wa_paths.DB_DIR
    wa_paths.DB_DIR = str(db_dir)
    try:
        stored = wa_paths.media_path_for_database(str(media_file))
    finally:
        wa_paths.DB_DIR = old_db_dir

    assert stored == "whatsapp_media/voice.ogg"


def test_media_path_for_database_keeps_absolute_outside_db_dir(tmp_path) -> None:
    db_dir = tmp_path / "db"
    external_file = tmp_path / "external" / "image.png"
    external_file.parent.mkdir(parents=True, exist_ok=True)
    external_file.write_bytes(b"img")

    old_db_dir = wa_paths.DB_DIR
    wa_paths.DB_DIR = str(db_dir)
    try:
        stored = wa_paths.media_path_for_database(str(external_file))
    finally:
        wa_paths.DB_DIR = old_db_dir

    assert stored == str(external_file)


def test_resolve_whatsapp_media_disk_path_resolves_relative_existing(tmp_path) -> None:
    db_dir = tmp_path / "db"
    media_file = db_dir / "whatsapp_media" / "clip.m4a"
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"audio")

    old_db_dir = wa_paths.DB_DIR
    wa_paths.DB_DIR = str(db_dir)
    try:
        resolved = wa_paths.resolve_whatsapp_media_disk_path("whatsapp_media/clip.m4a")
    finally:
        wa_paths.DB_DIR = old_db_dir

    assert Path(resolved) == media_file.resolve()


def test_resolve_whatsapp_media_disk_path_falls_back_to_legacy_basename(tmp_path) -> None:
    db_dir = tmp_path / "db"
    media_file = db_dir / "whatsapp_media" / "legacy.mp3"
    media_file.parent.mkdir(parents=True, exist_ok=True)
    media_file.write_bytes(b"audio")

    old_db_dir = wa_paths.DB_DIR
    wa_paths.DB_DIR = str(db_dir)
    try:
        resolved = wa_paths.resolve_whatsapp_media_disk_path("/old/storage/path/legacy.mp3")
    finally:
        wa_paths.DB_DIR = old_db_dir

    assert Path(resolved) == media_file.resolve()


def test_inbound_media_handler_does_not_transcribe_voice_inline() -> None:
    source = _MANAGER_FILE.read_text()
    start = source.index("    def _handle_inbound_media")
    end = source.index("    # \u2550", start)
    handler_source = source[start:end]

    assert "_schedule_voice_transcription" in handler_source
    assert "transcribe_audio_file(abs_saved)" not in handler_source


def test_burst_messages_keep_distinct_original_bytes_and_extensions(tmp_path, monkeypatch):
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    a = wa_paths.store_whatsapp_media(b'%PDF-first original', message_id='first', media_type='document', mime_type='application/pdf')
    b = wa_paths.store_whatsapp_media(b'%PDF-second original', message_id='second', media_type='document', mime_type='application/pdf')
    assert a != b and Path(a).suffix == Path(b).suffix == '.pdf'
    assert Path(a).read_bytes() == b'%PDF-first original'
    assert Path(b).read_bytes() == b'%PDF-second original'
    repeated = wa_paths.store_whatsapp_media(b'%PDF-first original', message_id='first', media_type='document', mime_type='application/pdf')
    assert repeated == a
    changed = wa_paths.store_whatsapp_media(b'%PDF-updated original', message_id='first', media_type='document', mime_type='application/pdf')
    assert changed != a and Path(a).read_bytes() == b'%PDF-first original'


def test_failed_write_preserves_registered_file_and_cleans_partial(tmp_path, monkeypatch):
    import pytest
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    args = dict(message_id='../../contact', media_type='../../document', mime_type='image/jpeg; charset=binary')
    path = wa_paths.store_whatsapp_media(b'original', **args)
    assert Path(path).parent == tmp_path / 'whatsapp_media'
    assert Path(path).suffix == '.jpg'
    def fail(*args):
        raise OSError('Simulated replace failure')
    monkeypatch.setattr(Path, 'replace', fail)
    with pytest.raises(OSError):
        wa_paths.store_whatsapp_media(b'new bytes', **args)
    assert Path(path).read_bytes() == b'original'
    assert not list(tmp_path.rglob('*.part'))
    with pytest.raises(ValueError, match='empty'):
        wa_paths.store_whatsapp_media(b'', **args)


def test_inbound_same_name_pdfs_register_their_own_bytes(tmp_path, monkeypatch):
    import base64
    from types import SimpleNamespace
    from unittest.mock import Mock
    from distr.core.integrations.whatsapp.manager import WhatsAppWebSocketManager
    from distr.core.integrations.whatsapp import paths

    monkeypatch.setattr('distr.core.paths.DB_DIR', str(tmp_path))
    monkeypatch.setattr(paths, 'DB_DIR', str(tmp_path))
    manager = SimpleNamespace(_update_media_info=Mock(), _mark_relay_processed_by_message_id=Mock(), _schedule_voice_transcription=Mock())
    originals = [b'%PDF-first original', b'%PDF-second original']
    for number, content in enumerate(originals):
        WhatsAppWebSocketManager._handle_inbound_media(manager, {'message_id': f'message-{number}', 'media_type': 'document',
            'mime_type': 'application/pdf', 'filename': 'duplicate.pdf', 'file_length': len(content),
            'data_b64': base64.b64encode(content).decode()})
    registrations = manager._update_media_info.call_args_list
    assert len(registrations) == 2
    assert registrations[0].args[1] != registrations[1].args[1]
    for call, content in zip(registrations, originals):
        assert (tmp_path / call.args[1]).read_bytes() == content


def test_same_content_from_two_message_ids_shares_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    first = wa_paths.store_whatsapp_media(b'same video bytes', message_id='msg-a', media_type='video', mime_type='video/mp4')
    second = wa_paths.store_whatsapp_media(b'same video bytes', message_id='msg-b', media_type='video', mime_type='video/mp4')
    assert first == second
    files = [p for p in (tmp_path / 'whatsapp_media').iterdir() if p.is_file()]
    assert files == [Path(first)]
    assert Path(first).read_bytes() == b'same video bytes'


def test_different_content_gets_different_files(tmp_path, monkeypatch):
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    first = wa_paths.store_whatsapp_media(b'video one', message_id='msg-a', media_type='video', mime_type='video/mp4')
    second = wa_paths.store_whatsapp_media(b'video two', message_id='msg-a', media_type='video', mime_type='video/mp4')
    assert first != second
    assert Path(first).read_bytes() == b'video one'
    assert Path(second).read_bytes() == b'video two'


def test_existing_empty_file_is_rewritten(tmp_path, monkeypatch):
    import hashlib
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    content = b'real bytes'
    identity = hashlib.sha256(content).hexdigest()[:32]
    media_dir = tmp_path / 'whatsapp_media'
    media_dir.mkdir()
    (media_dir / f'whatsapp_video_{identity}.mp4').write_bytes(b'')
    stored = wa_paths.store_whatsapp_media(content, message_id='msg-a', media_type='video', mime_type='video/mp4')
    assert Path(stored).read_bytes() == content


def test_safari_m4a_sidecar_matches_web_lookup_name(tmp_path):
    import os
    saved = tmp_path / 'whatsapp_media' / 'whatsapp_voice_0123456789abcdef0123456789abcdef.ogg'
    sidecar = wa_paths.safari_m4a_sidecar_path(saved)
    assert sidecar == saved.with_name('whatsapp_voice_0123456789abcdef0123456789abcdef.m4a')
    assert str(sidecar) == os.path.splitext(str(saved))[0] + '.m4a'


def test_inbound_voice_note_transcodes_to_sidecar_once(tmp_path, monkeypatch):
    import base64
    from types import SimpleNamespace
    from unittest.mock import Mock
    from distr.core.integrations.whatsapp.manager import WhatsAppWebSocketManager
    from distr.core.integrations.whatsapp import paths

    monkeypatch.setattr(paths, 'DB_DIR', str(tmp_path))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[-1]).write_bytes(b'm4a')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/ffmpeg')
    monkeypatch.setattr('subprocess.run', fake_run)
    manager = SimpleNamespace(_update_media_info=Mock(), _mark_relay_processed_by_message_id=Mock(), _schedule_voice_transcription=Mock())
    for message_id in ('voice-1', 'voice-2'):
        WhatsAppWebSocketManager._handle_inbound_media(manager, {
            'message_id': message_id, 'media_type': 'voice', 'mime_type': 'audio/ogg; codecs=opus',
            'data_b64': base64.b64encode(b'ogg-voice-bytes').decode(), 'file_length': 15,
        })
    assert len(calls) == 1
    saved = Path(manager._update_media_info.call_args_list[0].args[1])
    assert (tmp_path / saved).with_suffix('.m4a').read_bytes() == b'm4a'
    registered = [call.args[1] for call in manager._update_media_info.call_args_list]
    assert registered[0] == registered[1]


def test_media_reference_check_matches_relative_and_absolute_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    media = tmp_path / 'whatsapp_media' / 'whatsapp_video_abc.mp4'
    media.parent.mkdir()
    media.write_bytes(b'v')
    assert wa_paths.other_whatsapp_messages_reference_media(
        'whatsapp_media/whatsapp_video_abc.mp4', [str(media)])
    assert wa_paths.other_whatsapp_messages_reference_media(
        str(media), ['whatsapp_media/whatsapp_video_abc.mp4'])
    assert not wa_paths.other_whatsapp_messages_reference_media(
        'whatsapp_media/whatsapp_video_abc.mp4', ['whatsapp_media/whatsapp_video_other.mp4', None, ''])


def test_row_reference_check_ignores_rows_being_removed(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core.db import Base, WhatsAppMessage

    monkeypatch.setattr(wa_paths, 'DB_DIR', str(tmp_path))
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine, tables=[WhatsAppMessage.__table__])
    session = sessionmaker(bind=engine)()
    shared = 'whatsapp_media/whatsapp_video_shared.mp4'
    session.add_all([
        WhatsAppMessage(id=1, message_id='a', jid='chat-a@s', media_local_path=shared),
        WhatsAppMessage(id=2, message_id='b', jid='chat-b@s', media_local_path=str(tmp_path / shared)),
        WhatsAppMessage(id=3, message_id='c', jid='chat-b@s', media_local_path='whatsapp_media/whatsapp_video_other.mp4'),
    ])
    session.commit()

    # Deleting row 1 alone: row 2 (absolute path form) still points at the same file.
    assert wa_paths.whatsapp_media_referenced_by_other_rows(session, shared, [1])
    # Deleting rows 1 and 2 together: nothing else references it.
    assert not wa_paths.whatsapp_media_referenced_by_other_rows(session, shared, [1, 2])
    assert not wa_paths.whatsapp_media_referenced_by_other_rows(session, '', [1])
    session.close()
