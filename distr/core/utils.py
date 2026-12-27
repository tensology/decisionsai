from distr.core.paths import MODELS_DIR
from distr.core.db import Session, Settings, ScreenPosition
from distr.core.db import get_session
try:
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QPoint
except Exception:
    QApplication = None  # type: ignore[assignment]
    QPoint = None  # type: ignore[assignment]
from types import MappingProxyType
from typing import Dict, Any, Mapping
import base64
import hashlib
import hmac
import logging
import json
import os
import platform
import re
import struct
import threading

logger = logging.getLogger(__name__)

# Incremented when every decrypt key candidate fails MAC; reset in load_settings_from_db.
_mac_validation_failure_count = 0
# Avoid spamming logs: load_settings_from_db is called many times per session.
_mac_decrypt_bulk_warning_logged = False

SETTINGS_DIR = os.path.join(MODELS_DIR, "settings")
ENCRYPTION_PREFIX = "enc:v1:"
SECRET_SETTINGS_FIELDS = {
    "assemblyai_key",
    "speechmatics_key",
    "openai_key",
    "anthropic_key",
    "cursor_key",
    "rube_token",
    "jev_key",
    "aws_polly_key",
    "elevenlabs_key",
    "openrouter_key",
    "groq_key",
    "kilo_key",
    "gemini_key",
    "nvidia_key",
    "pixazo_key",
    "kie_key",
    "tensology_key",
    # 7b: previously stored as plaintext; migrated to enc:v1 by load_settings_from_db's re-save.
    "icloud_app_password",
    "fishaudio_key",
    "replicate_api_token",
    "masko_key",
}
CONNECTED_ACCOUNT_SECRET_FIELDS = {
    "api_token",
    "api_key",
    "token",
    "access_token",
    "refresh_token",
    "client_secret",
    "bot_token",
    "signing_secret",
}


def _primary_settings_key_material() -> str:
    """Key material used when encrypting new secrets (matches legacy single-key behavior)."""
    key_material = (os.getenv("DECISIONSAI_SETTINGS_SECRET") or "").strip()
    if not key_material:
        key_material = f"{os.path.expanduser('~')}|{platform.node()}|decisionsai-settings"
    return key_material


def _primary_settings_key_bytes() -> bytes:
    return hashlib.sha256(_primary_settings_key_material().encode("utf-8")).digest()


def _iter_decrypt_key_bytes() -> list[bytes]:
    """Ordered unique keys to try when decrypting (migration / hostname / secret changes)."""
    seen: set[bytes] = set()
    keys: list[bytes] = []

    def add_material(material: str) -> None:
        if not material:
            return
        digest = hashlib.sha256(material.encode("utf-8")).digest()
        if digest not in seen:
            seen.add(digest)
            keys.append(digest)

    env = (os.getenv("DECISIONSAI_SETTINGS_SECRET") or "").strip()
    if env:
        add_material(env)
    add_material(f"{os.path.expanduser('~')}|{platform.node()}|decisionsai-settings")
    legacy_secret = (os.getenv("DECISIONSAI_SETTINGS_LEGACY_SECRET") or "").strip()
    if legacy_secret:
        add_material(legacy_secret)
    legacy_node = (os.getenv("DECISIONSAI_SETTINGS_LEGACY_NODE") or "").strip()
    if legacy_node:
        add_material(f"{os.path.expanduser('~')}|{legacy_node}|decisionsai-settings")
    return keys


def _stream_xor(data: bytes, key: bytes, nonce: bytes) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(data, out[: len(data)]))


def _encrypt_secret(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith(ENCRYPTION_PREFIX):
        return raw
    key = _primary_settings_key_bytes()
    nonce = os.urandom(16)
    plaintext = raw.encode("utf-8")
    ciphertext = _stream_xor(plaintext, key, nonce)
    mac = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
    payload = base64.urlsafe_b64encode(nonce + ciphertext + mac).decode("ascii")
    return f"{ENCRYPTION_PREFIX}{payload}"


def _decrypt_secret(value: str) -> str:
    global _mac_validation_failure_count
    raw = (value or "").strip()
    if not raw:
        return ""
    if not raw.startswith(ENCRYPTION_PREFIX):
        return raw
    try:
        payload = base64.urlsafe_b64decode(raw[len(ENCRYPTION_PREFIX):].encode("ascii"))
        if len(payload) < 16 + 32:
            return raw
        nonce = payload[:16]
        mac = payload[-32:]
        ciphertext = payload[16:-32]
        for key in _iter_decrypt_key_bytes():
            expected_mac = hmac.new(key, nonce + ciphertext, hashlib.sha256).digest()
            if hmac.compare_digest(mac, expected_mac):
                return _stream_xor(ciphertext, key, nonce).decode("utf-8")
        _mac_validation_failure_count += 1
        logger.debug("Settings secret MAC validation failed for one field")
        return ""
    except Exception as exc:
        logger.warning("Failed to decrypt settings secret: %s", exc)
        return ""


def _encrypt_connected_accounts(accounts: Any) -> Any:
    if not isinstance(accounts, list):
        return accounts
    encrypted_accounts = []
    for account in accounts:
        if not isinstance(account, dict):
            encrypted_accounts.append(account)
            continue
        cloned = dict(account)
        for field in CONNECTED_ACCOUNT_SECRET_FIELDS:
            if field in cloned and isinstance(cloned[field], str):
                cloned[field] = _encrypt_secret(cloned[field])
        encrypted_accounts.append(cloned)
    return encrypted_accounts


def _decrypt_connected_accounts(accounts: Any) -> Any:
    if not isinstance(accounts, list):
        return accounts
    decrypted_accounts = []
    for account in accounts:
        if not isinstance(account, dict):
            decrypted_accounts.append(account)
            continue
        cloned = dict(account)
        for field in CONNECTED_ACCOUNT_SECRET_FIELDS:
            if field in cloned and isinstance(cloned[field], str):
                cloned[field] = _decrypt_secret(cloned[field])
        decrypted_accounts.append(cloned)
    return decrypted_accounts

def _secret_is_unreadable(raw: Any) -> bool:
    """True for an enc:v1 value no known key can open (does not touch the MAC failure counter)."""
    raw = (raw or "").strip() if isinstance(raw, str) else ""
    if not raw.startswith(ENCRYPTION_PREFIX):
        return False
    try:
        payload = base64.urlsafe_b64decode(raw[len(ENCRYPTION_PREFIX):].encode("ascii"))
    except Exception:
        return True
    if len(payload) < 16 + 32:
        return False  # _decrypt_secret hands such values back unchanged
    nonce, mac, ciphertext = payload[:16], payload[-32:], payload[16:-32]
    return not any(
        hmac.compare_digest(mac, hmac.new(key, nonce + ciphertext, hashlib.sha256).digest())
        for key in _iter_decrypt_key_bytes()
    )


_MASK_PLACEHOLDER_RE = re.compile(r"(\*{4,}|•{4,})")


def _parse_connected_accounts_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, ValueError, TypeError):
            return []
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _match_connected_account(incoming: dict[str, Any], old_accounts: list[dict[str, Any]]) -> dict[str, Any] | None:
    provider = str(incoming.get("provider") or "").strip().lower()
    if not provider:
        return None
    for id_field in ("name", "email", "jid", "user_id"):
        ident = str(incoming.get(id_field) or "").strip()
        if not ident:
            continue
        for old in old_accounts:
            if str(old.get("provider") or "").strip().lower() == provider and str(old.get(id_field) or "").strip() == ident:
                return old
    same_provider = [old for old in old_accounts if str(old.get("provider") or "").strip().lower() == provider]
    if len(same_provider) == 1:
        return same_provider[0]
    return None


def _preserve_connected_account_secrets(old_raw: Any, incoming_accounts: Any) -> Any:
    """Keep unreadable or masked secret tokens inside connected_accounts intact across load->save."""
    if not isinstance(incoming_accounts, list):
        return incoming_accounts
    old_accounts = _parse_connected_accounts_list(old_raw)
    if not old_accounts:
        return incoming_accounts
    out: list[Any] = []
    for account in incoming_accounts:
        if not isinstance(account, dict):
            out.append(account)
            continue
        cloned = dict(account)
        old_account = _match_connected_account(cloned, old_accounts)
        if old_account is not None:
            for field in CONNECTED_ACCOUNT_SECRET_FIELDS:
                new_val = cloned.get(field)
                old_val = old_account.get(field)
                if not isinstance(old_val, str) or not old_val:
                    continue
                if _looks_masked(new_val):
                    cloned[field] = old_val
                elif (new_val is None or (isinstance(new_val, str) and not new_val.strip())) and _secret_is_unreadable(old_val):
                    cloned[field] = old_val
        out.append(cloned)
    return out


def _looks_masked(value: Any) -> bool:
    """A redacted UI placeholder (mask_secret output, '••••' hints) — never a real secret to store."""
    return isinstance(value, str) and bool(_MASK_PLACEHOLDER_RE.search(value))


def save_settings_to_db(settings_dict: Dict[str, Any]) -> None:
    """Save settings to database"""
    normalized_settings = dict(settings_dict)
    for field in SECRET_SETTINGS_FIELDS:
        if field in normalized_settings and isinstance(normalized_settings[field], str):
            normalized_settings[field] = _encrypt_secret(normalized_settings[field])
    raw_connected_accounts = normalized_settings.get('connected_accounts')
    defer_connected_accounts_list = 'connected_accounts' in normalized_settings and isinstance(raw_connected_accounts, list)
    if 'connected_accounts' in normalized_settings and not defer_connected_accounts_list:
        normalized_settings['connected_accounts'] = _encrypt_connected_accounts(normalized_settings['connected_accounts'])

    with Session() as session:
        settings = session.query(Settings).first()
        if not settings:
            settings = Settings()
            session.add(settings)
        
        # Convert lists to JSON strings before saving
        if 'indexed_folders' in normalized_settings:
            normalized_settings['indexed_folders'] = json.dumps(normalized_settings['indexed_folders'])
        if 'connected_accounts' in normalized_settings and not defer_connected_accounts_list and not isinstance(normalized_settings['connected_accounts'], str):
            normalized_settings['connected_accounts'] = json.dumps(normalized_settings['connected_accounts'])
        for json_list_field in (
            'monk_sites',
            'monk_schedule',
            'development_hot_corner_pinned_project_ids',
            'incoming_proposals_auto_accept_projects',
            'dev_routine_auto_approve_projects',
        ):
            if json_list_field in normalized_settings and not isinstance(normalized_settings[json_list_field], str):
                normalized_settings[json_list_field] = json.dumps(normalized_settings[json_list_field])
        
        # Update all settings from the dictionary
        for key, value in normalized_settings.items():
            if hasattr(settings, key):
                old_value = getattr(settings, key)
                if key == 'connected_accounts' and defer_connected_accounts_list:
                    preserved = _preserve_connected_account_secrets(old_value, raw_connected_accounts)
                    value = json.dumps(_encrypt_connected_accounts(preserved))
                if key in SECRET_SETTINGS_FIELDS:
                    # Never replace a stored secret with a mask placeholder, and never blank a value we simply
                    # could not decrypt (MAC mismatch makes load return "", and every load->save would wipe it).
                    if _looks_masked(settings_dict.get(key)) or (not value and _secret_is_unreadable(old_value)):
                        continue
                setattr(settings, key, value)
                if old_value != value:
                    if key in SECRET_SETTINGS_FIELDS or key == 'connected_accounts':
                        logger.debug(f"Setting {key} updated (secret value not logged)")
                    else:
                        logger.debug(f"Setting {key} = {value} (was {old_value})")
            else:
                logger.warning(f"Settings model does not have attribute: {key}")
        
        try:
            session.commit()
            # Force flush to ensure changes are written to disk
            session.flush()
            # Verify critical settings were saved
            if 'accepted_eula' in normalized_settings:
                # Expire the object to force a fresh read from database
                session.expire(settings)
                session.refresh(settings)
                saved_value = getattr(settings, 'accepted_eula', None)
                logger.debug(f"Settings committed. Verified accepted_eula={saved_value}")
            else:
                logger.debug("Settings committed to database successfully")
            _bump_settings_revision()
        except Exception as e:
            session.rollback()
            logger.error(f"Error saving settings: {str(e)}")
            raise


_settings_cache_lock = threading.RLock()
_cached_settings_key: tuple | None = None
_cached_settings_dict: Dict[str, Any] | None = None
_cached_settings_proxy: Mapping[str, Any] | None = None
_local_settings_generation: int = 0
_settings_cache_hits: int = 0
_settings_db_loads: int = 0


def _resolve_session_db_file() -> str | None:
    """Return the backing SQLite file path for ``Session`` when cacheable, else ``None``."""
    kw = getattr(Session, "kw", None)
    if not isinstance(kw, dict):
        return None
    bind = kw.get("bind")
    url = getattr(bind, "url", None)
    db_file = getattr(url, "database", None)
    if not isinstance(db_file, str) or not db_file or db_file == ":memory:":
        return None
    return db_file


def _stat_signature(path: str) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _read_shared_rev(db_file: str) -> int:
    rev_path = f"{db_file}.rev"
    try:
        with open(rev_path, "rb") as fh:
            raw = fh.read(8)
        if len(raw) == 8:
            return struct.unpack("<Q", raw)[0]
    except OSError:
        pass
    return 0


def _bump_settings_revision() -> None:
    """Invalidate in-process snapshot and bump cross-process shared revision counter."""
    global _cached_settings_key, _cached_settings_dict, _cached_settings_proxy, _local_settings_generation
    db_file = _resolve_session_db_file()
    with _settings_cache_lock:
        _local_settings_generation += 1
        _cached_settings_key = None
        _cached_settings_dict = None
        _cached_settings_proxy = None
        if db_file:
            rev_path = f"{db_file}.rev"
            next_rev = _read_shared_rev(db_file) + 1
            tmp_path = f"{rev_path}.{os.getpid()}.tmp"
            try:
                with open(tmp_path, "wb") as fh:
                    fh.write(struct.pack("<Q", next_rev))
                os.replace(tmp_path, rev_path)
            except OSError:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def invalidate_settings_cache() -> None:
    """Explicitly clear the in-memory settings snapshot cache."""
    _bump_settings_revision()


def get_settings_cache_stats() -> Dict[str, int]:
    """Return telemetry counters for settings snapshot hits vs uncached DB loads."""
    with _settings_cache_lock:
        total = _settings_cache_hits + _settings_db_loads
        return {
            "hits": _settings_cache_hits,
            "db_loads": _settings_db_loads,
            "total_calls": total,
        }


def _compute_settings_cache_key(db_file: str) -> tuple:
    return (
        id(Session),
        db_file,
        _local_settings_generation,
        _read_shared_rev(db_file),
        _stat_signature(db_file),
        _stat_signature(f"{db_file}-wal"),
        os.getenv("DECISIONSAI_SETTINGS_SECRET", ""),
        os.getenv("DECISIONSAI_SETTINGS_LEGACY_NODE", ""),
        os.getenv("DECISIONSAI_SETTINGS_LEGACY_SECRET", ""),
    )


def _fast_clone_value(val: Any) -> Any:
    if isinstance(val, list):
        return [_fast_clone_value(item) for item in val]
    if isinstance(val, dict):
        return {k: _fast_clone_value(v) for k, v in val.items()}
    return val


def _fast_clone_settings(src: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        k: (_fast_clone_value(v) if isinstance(v, (list, dict)) else v)
        for k, v in src.items()
    }


def load_settings_snapshot() -> Mapping[str, Any]:
    """Return a zero-copy read-only view of current settings (CoW cached when backed by SQLite file)."""
    global _cached_settings_key, _cached_settings_dict, _cached_settings_proxy
    global _settings_cache_hits, _settings_db_loads

    if os.getenv("DECISIONS_SETTINGS_CACHE_ENABLED", "true").strip().lower() in {"0", "false", "no"}:
        return MappingProxyType(_load_settings_from_db_uncached())

    db_file = _resolve_session_db_file()
    if db_file is None:
        with _settings_cache_lock:
            _settings_db_loads += 1
        return MappingProxyType(_load_settings_from_db_uncached())

    key = _compute_settings_cache_key(db_file)
    with _settings_cache_lock:
        if key == _cached_settings_key and _cached_settings_proxy is not None:
            _settings_cache_hits += 1
            return _cached_settings_proxy

    fresh = _load_settings_from_db_uncached()
    post_key = _compute_settings_cache_key(db_file)
    frozen_copy = _fast_clone_settings(fresh)
    proxy = MappingProxyType(frozen_copy)
    with _settings_cache_lock:
        _settings_db_loads += 1
        _cached_settings_key = post_key
        _cached_settings_dict = frozen_copy
        _cached_settings_proxy = proxy
    return proxy


def load_settings_from_db() -> Dict[str, Any]:
    """Load settings from database (or validated CoW in-memory snapshot) and return a mutable dict."""
    global _cached_settings_key, _cached_settings_dict, _cached_settings_proxy
    global _settings_cache_hits, _settings_db_loads

    if os.getenv("DECISIONS_SETTINGS_CACHE_ENABLED", "true").strip().lower() in {"0", "false", "no"}:
        return _load_settings_from_db_uncached()

    db_file = _resolve_session_db_file()
    if db_file is None:
        with _settings_cache_lock:
            _settings_db_loads += 1
        return _load_settings_from_db_uncached()

    key = _compute_settings_cache_key(db_file)
    with _settings_cache_lock:
        if key == _cached_settings_key and _cached_settings_dict is not None:
            _settings_cache_hits += 1
            return _fast_clone_settings(_cached_settings_dict)

    fresh = _load_settings_from_db_uncached()
    post_key = _compute_settings_cache_key(db_file)
    frozen_copy = _fast_clone_settings(fresh)
    with _settings_cache_lock:
        _settings_db_loads += 1
        _cached_settings_key = post_key
        _cached_settings_dict = frozen_copy
        _cached_settings_proxy = MappingProxyType(frozen_copy)
    return fresh


def _load_settings_from_db_uncached() -> Dict[str, Any]:
    """Uncached SQLite + JSON + MAC decryption read of the Settings row."""
    global _mac_validation_failure_count, _mac_decrypt_bulk_warning_logged
    _mac_validation_failure_count = 0
    with Session() as session:
        # Query settings directly - each new session gets fresh data from database
        # Avoid session.refresh() as it can cause SQLAlchemy recursion errors with complex annotations
        # The session context manager ensures we get a fresh query each time
        settings = session.query(Settings).first()
        if not settings:
            return {}
        
        # No need to refresh - we're using a fresh session, so data is already current
        
        # Convert SQLAlchemy model to dictionary
        settings_dict = {}
        migration_needed = False
        for column in Settings.__table__.columns:
            if column.name != 'id':
                try:
                    value = getattr(settings, column.name)
                    # Parse JSON strings back to lists
                    if column.name in [
                        'indexed_folders',
                        'connected_accounts',
                        'monk_sites',
                        'monk_schedule',
                        'development_hot_corner_pinned_project_ids',
                        'incoming_proposals_auto_accept_projects',
                        'dev_routine_auto_approve_projects',
                    ] and value:
                        try:
                            value = json.loads(value)
                        except json.JSONDecodeError:
                            value = []
                    if column.name == 'connected_accounts':
                        if isinstance(value, list):
                            for account in value:
                                if not isinstance(account, dict):
                                    continue
                                for field in CONNECTED_ACCOUNT_SECRET_FIELDS:
                                    field_value = account.get(field)
                                    if isinstance(field_value, str) and field_value and not field_value.startswith(ENCRYPTION_PREFIX):
                                        migration_needed = True
                        value = _decrypt_connected_accounts(value)
                    if column.name in SECRET_SETTINGS_FIELDS and isinstance(value, str):
                        if value and not value.startswith(ENCRYPTION_PREFIX):
                            migration_needed = True
                        value = _decrypt_secret(value)
                    settings_dict[column.name] = value
                except Exception as e:
                    # Column might not exist in database yet (migration pending)
                    # Log and continue - the migration will add it
                    logger.debug(f"Could not load column {column.name} from database (may not exist yet): {e}")
                    # Set to None so it can use defaults
                    settings_dict[column.name] = None
        
        # Log EULA status for debugging
        if 'accepted_eula' in settings_dict:
            logger.debug(f"load_settings_from_db: accepted_eula={settings_dict.get('accepted_eula')}")
        else:
            logger.warning("load_settings_from_db: accepted_eula not found in database settings!")

        if migration_needed:
            try:
                save_settings_to_db(dict(settings_dict))
                logger.info("Migrated legacy plaintext settings secrets to encrypted format")
            except Exception as exc:
                logger.warning("Failed to migrate settings secrets: %s", exc)

        failures = _mac_validation_failure_count
        _mac_validation_failure_count = 0
        if failures:
            if not _mac_decrypt_bulk_warning_logged:
                _mac_decrypt_bulk_warning_logged = True
                logger.warning(
                    "Could not decrypt %s encrypted setting field(s) (MAC mismatch). "
                    "Typical causes: copied database from another machine, hostname change, or "
                    "DECISIONSAI_SETTINGS_SECRET mismatch. Fix: set DECISIONSAI_SETTINGS_LEGACY_NODE "
                    "to the old computer name, or DECISIONSAI_SETTINGS_LEGACY_SECRET to the prior "
                    "secret string, then restart — or re-enter API keys in Settings.",
                    failures,
                )
            else:
                logger.debug(
                    "Encrypted settings still unreadable (%s field(s)); see earlier MAC warning.",
                    failures,
                )
        else:
            _mac_decrypt_bulk_warning_logged = False

        return settings_dict



def load_preferences_config():    
    path = os.path.join(SETTINGS_DIR, "preferences.json")
    try:
        with open(path, "r") as f:
            config = json.load(f)
    except FileNotFoundError:
        logger.error(f"Error: Preferences file not found at {path}")
        config = {}
    except json.JSONDecodeError:
        logger.error(f"Error: Invalid JSON in config file at {path}")
        config = {}
    return config


def get_screens_hash():
    screens = QApplication.screens()
    screen_info = sorted([
        f"{screen.name()}:{screen.geometry().width()}x{screen.geometry().height()}+{screen.geometry().x()}+{screen.geometry().y()}"
        for screen in screens
    ])
    screens_string = "|".join(screen_info)
    return hashlib.md5(screens_string.encode()).hexdigest()

def get_screen_names():
    return [screen.name() for screen in QApplication.screens()]

def save_oracle_position(x, y, screen=None):
    settings = load_settings_from_db()
    if not settings.get('restore_position'):
        logging.debug("Position not saved - restore_position setting is disabled")
        return
    
    if not screen:
        screen = QApplication.screenAt(QPoint(int(x), int(y)))
        if not screen:
            logging.warning(f"Could not find screen for position {x}, {y}")
            return
    
    # Get screen geometry for validation
    screen_geo = screen.geometry()
    
    # Ensure coordinates are within screen bounds and non-negative
    x = max(0, min(x, screen_geo.width()))
    y = max(0, min(y, screen_geo.height()))
    
    screens_id = get_screens_hash()
    logging.debug(f"\n=== Saving Oracle Position ===")
    logging.debug(f"Screen Configuration Hash: {screens_id}")
    logging.debug(f"Current Screen: {screen.name()}")
    logging.debug(f"Screen Geometry: {screen_geo}")
    logging.debug(f"Relative Position: ({x}, {y})")
    
    with get_session() as session:
        try:
            # Try to get existing record
            position = session.query(ScreenPosition).filter_by(screens_id=screens_id).first()
            
            if position:
                # Update existing record
                position.screen_name = screen.name()
                position.pos_x = x
                position.pos_y = y
            else:
                # Create new record
                position = ScreenPosition(
                    screens_id=screens_id,
                    screen_name=screen.name(),
                    pos_x=x,
                    pos_y=y
                )
                session.add(position)
            
            session.commit()
            logging.debug("Position saved successfully")
            
        except Exception as e:
            session.rollback()
            logging.error(f"Failed to save position: {e}")
            raise
