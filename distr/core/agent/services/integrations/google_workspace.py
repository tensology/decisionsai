"""
Google Workspace Connector Service

This service provides comprehensive access to Google Workspace APIs including:
- Gmail (read, send, draft, delete emails)
- Google Drive (list folders, read files, upload files, read PDFs)
- Google Calendar (create events, read events, check schedule)
- Google Docs (create from markdown, convert markdown)
- Google Sheets and Slides
"""

import logging
import json
import os
import io
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import requests
from email.mime.text import MIMEText
import base64
import re

logger = logging.getLogger(__name__)

_REFRESH_FAILURE_BACKOFF = timedelta(minutes=15)
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

# Google Workspace AI Tools Addendum (effective 2027-02-01):
# AI agents must route Workspace/Gmail access via Google hosted MCP servers or
# Workspace CLI rather than direct REST APIs, and cap Workspace-derived
# embeddings/profiles to 30 days retention.
WORKSPACE_AI_MANDATE_DATE = "2027-02-01"
WORKSPACE_EMBEDDING_RETENTION_DAYS = 30
WORKSPACE_AGENT_TRANSPORT_MODES = frozenset({"mcp", "cli", "rest"})


def resolve_workspace_agent_transport(override: str | None = None) -> str:
    """Resolve the active transport mode ('mcp', 'cli', or legacy 'rest')."""
    raw = str(override or os.environ.get("DECISIONSAI_WORKSPACE_AGENT_TRANSPORT") or "").strip().lower()
    if raw in WORKSPACE_AGENT_TRANSPORT_MODES:
        return raw
    if os.environ.get("GOOGLE_WORKSPACE_MCP_URL", "").strip():
        return "mcp"
    return "rest"


def workspace_retention_cutoff(
    now: Optional[datetime] = None,
    *,
    max_days: int = WORKSPACE_EMBEDDING_RETENTION_DAYS,
) -> datetime:
    """Return the earliest UTC timestamp allowed for Workspace-derived embeddings/profiles."""
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    days = min(max(1, int(max_days)), WORKSPACE_EMBEDDING_RETENTION_DAYS)
    return ref - timedelta(days=days)


def is_within_workspace_retention(
    created_at: datetime,
    *,
    now: Optional[datetime] = None,
) -> bool:
    """Return True if a Workspace-derived embedding/profile is within the 30-day cap."""
    ts = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    return ts >= workspace_retention_cutoff(now=now)


def warn_if_direct_workspace_rest(
    endpoint: str,
    *,
    caller: str = "agent",
    now: Optional[datetime] = None,
) -> bool:
    """Warn when an AI agent path calls direct Google Workspace REST APIs."""
    if str(caller or "").strip().lower() != "agent":
        return False
    if resolve_workspace_agent_transport() != "rest":
        return False
    ref = now if now is not None else datetime.now(timezone.utc)
    mandate_dt = datetime(2027, 2, 1, tzinfo=timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    status = "violates" if ref >= mandate_dt else "approaches"
    logger.warning(
        "Direct Google Workspace REST call (%s) %s the %s AI Tools Addendum; "
        "set DECISIONSAI_WORKSPACE_AGENT_TRANSPORT=mcp or configure GOOGLE_WORKSPACE_MCP_URL.",
        endpoint,
        status,
        WORKSPACE_AI_MANDATE_DATE,
    )
    return True


class GmailReplyPreparationError(ValueError):
    """A Gmail reply could not be constructed before any send request."""


def gmail_send_confirmed(result: Any, *, thread_id: str | None = None) -> bool:
    if not isinstance(result, dict):
        return False
    message_id = result.get("id")
    return (
        isinstance(message_id, str) and bool(message_id.strip())
        and (thread_id is None or result.get("threadId") == thread_id)
    )


def _local_iana_timezone() -> Optional[str]:
    """Best-effort IANA time zone name for the host (e.g. 'Africa/Johannesburg')."""
    env_tz = (os.environ.get("TZ") or "").strip().lstrip(":")
    if env_tz:
        try:
            ZoneInfo(env_tz)
            return env_tz
        except ZoneInfoNotFoundError:
            pass
    try:
        real_localtime = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in real_localtime:
            candidate = real_localtime.split(marker, 1)[1].strip("/")
            if candidate:
                ZoneInfo(candidate)
                return candidate
    except (OSError, ZoneInfoNotFoundError):
        pass
    return None


_RECURRENCE_SHORTHANDS = {
    "daily": "RRULE:FREQ=DAILY",
    "every day": "RRULE:FREQ=DAILY",
    "everyday": "RRULE:FREQ=DAILY",
    "weekly": "RRULE:FREQ=WEEKLY",
    "every week": "RRULE:FREQ=WEEKLY",
    "weekdays": "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
    "weekday": "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
    "monthly": "RRULE:FREQ=MONTHLY",
    "every month": "RRULE:FREQ=MONTHLY",
    "yearly": "RRULE:FREQ=YEARLY",
    "annually": "RRULE:FREQ=YEARLY",
    "every year": "RRULE:FREQ=YEARLY",
}
_RRULE_FREQ_RE = re.compile(
    r"(?i)(?:^|;)FREQ=(?:DAILY|WEEKLY|MONTHLY|YEARLY|HOURLY|MINUTELY|SECONDLY)(?:;|$)"
)


def _normalize_calendar_recurrence(recurrence: Any) -> Optional[List[str]]:
    """Normalize Google Calendar recurrence rules into RFC 5545 strings (e.g. ['RRULE:FREQ=DAILY'])."""
    if recurrence is None:
        return None
    if isinstance(recurrence, str):
        text = recurrence.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"Invalid recurrence JSON: {recurrence!r}") from exc
            if not isinstance(parsed, list):
                raise ValueError("recurrence must be a rule string or list of rule strings")
            items = parsed
        else:
            items = [text]
    elif isinstance(recurrence, (list, tuple)):
        items = list(recurrence)
    else:
        raise ValueError("recurrence must be a rule string or list of RFC 5545 rule strings")

    normalized: List[str] = []
    for raw_item in items:
        if not isinstance(raw_item, str):
            raise ValueError(f"Invalid recurrence entry: {raw_item!r}")
        rule = raw_item.strip()
        if not rule:
            continue
        shorthand = _RECURRENCE_SHORTHANDS.get(rule.lower())
        if shorthand:
            normalized.append(shorthand)
            continue
        upper_prefix = rule.split(":", 1)[0].upper() if ":" in rule else ""
        if upper_prefix in ("RRULE", "EXRULE", "RDATE", "EXDATE"):
            body = rule.split(":", 1)[1].strip()
            if not body:
                raise ValueError(f"Invalid recurrence rule: {raw_item!r}")
            if upper_prefix == "RRULE" and not _RRULE_FREQ_RE.search(body):
                raise ValueError(
                    f"Invalid RRULE (missing valid FREQ=...): {raw_item!r}"
                )
            normalized.append(f"{upper_prefix}:{body}")
        elif _RRULE_FREQ_RE.search(rule):
            normalized.append(f"RRULE:{rule}")
        else:
            raise ValueError(
                f"Invalid recurrence rule {raw_item!r}. Use RFC 5545 format such as 'RRULE:FREQ=DAILY'."
            )
    return normalized


def _normalize_calendar_reminders(reminders: Any) -> Optional[Dict[str, Any]]:
    """Normalize Google Calendar reminders into {'useDefault': bool, 'overrides': [...]}."""
    if reminders is None:
        return None
    if isinstance(reminders, str):
        text = reminders.strip()
        if not text:
            return None
        if text.isdigit():
            reminders = int(text)
        elif text.startswith(("{", "[")):
            try:
                reminders = json.loads(text)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"Invalid reminders JSON: {reminders!r}") from exc
        else:
            raise ValueError(
                f"Invalid reminders value {reminders!r}. Pass minutes (int), list of overrides, or Google Calendar reminders dict."
            )

    if isinstance(reminders, bool):
        raise ValueError("reminders cannot be a boolean; pass minutes (int) or a reminders dict")

    if isinstance(reminders, int):
        if reminders < 0 or reminders > 40320:
            raise ValueError("reminder minutes must be between 0 and 40320")
        return {"useDefault": False, "overrides": [{"method": "popup", "minutes": reminders}]}

    if isinstance(reminders, dict):
        use_default = reminders.get("useDefault")
        raw_overrides = reminders.get("overrides")
        if raw_overrides is None and "minutes" in reminders:
            raw_overrides = [reminders]
            use_default = False
        if use_default is True and not raw_overrides:
            return {"useDefault": True}
        if raw_overrides is None:
            if use_default is False:
                return {"useDefault": False, "overrides": []}
            raise ValueError("reminders dict must specify 'useDefault' or 'overrides'")
        reminders = raw_overrides

    if isinstance(reminders, (list, tuple)):
        overrides: List[Dict[str, Any]] = []
        for entry in reminders:
            if isinstance(entry, bool):
                raise ValueError("Invalid reminder entry: boolean")
            if isinstance(entry, int):
                minutes = entry
                method = "popup"
            elif isinstance(entry, dict):
                method = str(entry.get("method") or "popup").strip().lower()
                raw_min = entry.get("minutes")
                if isinstance(raw_min, bool) or raw_min is None:
                    raise ValueError(f"Reminder override requires integer 'minutes': {entry!r}")
                try:
                    minutes = int(raw_min)
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"Invalid reminder minutes: {entry!r}") from exc
            else:
                raise ValueError(f"Invalid reminder override: {entry!r}")
            if method not in ("popup", "email"):
                raise ValueError(f"Unsupported reminder method {method!r}; use 'popup' or 'email'")
            if minutes < 0 or minutes > 40320:
                raise ValueError("reminder minutes must be between 0 and 40320")
            overrides.append({"method": method, "minutes": minutes})
        return {"useDefault": False, "overrides": overrides}

    raise ValueError(f"Unsupported reminders value: {reminders!r}")


def _calendar_datetime(value: datetime, time_zone: Optional[str] = None) -> datetime:
    """Attach the requested or system-local zone to naive calendar datetimes."""
    if value.tzinfo is not None:
        return value
    if time_zone:
        try:
            return value.replace(tzinfo=ZoneInfo(time_zone))
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown calendar time zone: {time_zone}") from exc
    return value.replace(tzinfo=datetime.now().astimezone().tzinfo)


def _calendar_query_time(value: datetime) -> str:
    aware = _calendar_datetime(value)
    return aware.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _walk_gmail_parts(part: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Flatten Gmail MIME parts, including nested multipart children."""
    parts: List[Dict[str, Any]] = []
    stack = list(part.get('parts') or [])
    while stack:
        current = stack.pop(0)
        parts.append(current)
        children = current.get('parts') or []
        if children:
            stack[0:0] = children
    return parts



def _gmail_attachment_ids_equal(left, right) -> bool:
    """True when Gmail attachment ids match exactly, after URL-decoding, or as a unique prefix."""
    from urllib.parse import unquote
    a = unquote(str(left or "")).strip()
    b = unquote(str(right or "")).strip()
    if not a or not b:
        return False
    if a == b:
        return True
    return len(a) >= 20 and len(b) >= 20 and (a.startswith(b) or b.startswith(a))


def _resolve_gmail_attachment_part(
    attachments,
    *,
    attachment_id: str = "",
    content_id: str = "",
    filename_hint: str = "",
):
    """Pick the MIME-part metadata row for an attachment id, content id, or filename."""
    items = [item for item in (attachments or []) if isinstance(item, dict)]
    if attachment_id:
        for item in items:
            if _gmail_attachment_ids_equal(item.get("attachment_id"), attachment_id):
                return item
    cid = str(content_id or "").strip().strip("<>").lower()
    if cid:
        for item in items:
            if str(item.get("content_id") or "").strip().strip("<>").lower() == cid:
                return item
    hint = str(filename_hint or "").strip().lower()
    if hint:
        named = [item for item in items if str(item.get("filename") or "").strip().lower() == hint]
        if len(named) == 1:
            return named[0]
    if len(items) == 1 and (filename_hint or content_id or attachment_id):
        return items[0]
    return None


def _safe_attachment_filename(filename: str) -> str:
    """Return a filesystem-safe attachment filename while preserving extension."""
    name = os.path.basename(filename or "").strip() or "attachment"
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name)
    name = name.strip(" .")
    return name or "attachment"


class GoogleWorkspaceConnector:
    """Comprehensive Google Workspace API connector"""

    _google_refresh_retry_after_global: Optional[datetime] = None
    _google_refresh_error_global: Optional[str] = None

    @classmethod
    def reset_refresh_backoff(cls) -> None:
        """Clear process-wide refresh failure cooldown after reconnect or disconnect."""
        cls._google_refresh_retry_after_global = None
        cls._google_refresh_error_global = None
    
    def __init__(self):
        self.access_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_expires_at: Optional[datetime] = None
        self.client_id: Optional[str] = None
        self.client_secret: Optional[str] = None
        self.last_error: Optional[str] = self.__class__._google_refresh_error_global
        self._google_refresh_retry_after: Optional[datetime] = self.__class__._google_refresh_retry_after_global
        self._load_credentials()
    
    def _load_credentials(self) -> bool:
        """Load OAuth credentials and tokens from database"""
        try:
            from distr.core.settings import load_settings_from_db
            from distr.gui.web.oauth import extract_google_oauth_client, load_google_oauth_config
            
            # Load OAuth config
            oauth_config = load_google_oauth_config()
            if not oauth_config:
                logger.debug("Google OAuth config not found")
                return False
            
            web_config = extract_google_oauth_client(oauth_config)
            self.client_id = web_config.get('client_id')
            self.client_secret = web_config.get('client_secret')
            
            if not self.client_id or not self.client_secret:
                logger.warning("Google OAuth client credentials not found")
                return False
            
            # Load tokens from database
            settings = load_settings_from_db()
            connected_accounts = []
            
            if settings.get('connected_accounts'):
                try:
                    accounts_data = settings.get('connected_accounts', '[]')
                    if isinstance(accounts_data, str):
                        parsed = json.loads(accounts_data)
                    else:
                        parsed = accounts_data
                    
                    if isinstance(parsed, list):
                        connected_accounts = parsed
                    elif isinstance(parsed, dict):
                        connected_accounts = [parsed]
                except Exception as e:
                    logger.warning(f"Failed to parse connected_accounts: {e}")
                    return False
            
            # Find Google account
            google_account = None
            for account in connected_accounts:
                if isinstance(account, dict) and account.get('provider') == 'google':
                    google_account = account
                    break
            
            if not google_account or not google_account.get('access_token'):
                logger.warning("Google account not connected or no access token")
                return False
            
            self.access_token = google_account.get('access_token')
            self.refresh_token = google_account.get('refresh_token')
            
            # Check token expiration
            expires_in = google_account.get('expires_in', 3600)
            connected_at = google_account.get('connected_at')
            if connected_at:
                try:
                    connected_time = datetime.fromisoformat(connected_at.replace('Z', '+00:00'))
                    if connected_time.tzinfo is not None:
                        connected_time = connected_time.astimezone(timezone.utc).replace(tzinfo=None)
                    self.token_expires_at = connected_time + timedelta(seconds=expires_in)
                except (ValueError, TypeError):
                    self.token_expires_at = datetime.utcnow() + timedelta(seconds=expires_in)
            else:
                self.token_expires_at = datetime.utcnow() + timedelta(seconds=expires_in)
            
            logger.info("Google Workspace credentials loaded successfully")
            return True
            
        except Exception as e:
            logger.error(f"Failed to load Google credentials: {e}", exc_info=True)
            return False
    
    def is_connected(self) -> bool:
        """Check if Google is connected and tokens are available"""
        if not self.access_token:
            return self._load_credentials()
        return True

    def connection_health(self) -> tuple[bool, str]:
        """Return whether the saved Google account can currently authenticate."""
        if not self.is_connected():
            return False, "Google Workspace is not connected."
        if not self._ensure_valid_token():
            return False, str(self.last_error or "Google authentication failed. Reconnect the account.")
        return True, ""
    
    def _ensure_valid_token(self) -> bool:
        """Ensure access token is valid, refresh if needed"""
        if not self.is_connected():
            self.last_error = (
                "Google Workspace is not connected. Reconnect the Google account in Settings."
            )
            return False
        
        # Check if token needs refresh (refresh 5 minutes before expiration)
        if self.token_expires_at and datetime.utcnow() >= (self.token_expires_at - timedelta(minutes=5)):
            retry_after = (
                getattr(self, "_google_refresh_retry_after", None)
                or self.__class__._google_refresh_retry_after_global
            )
            if retry_after and datetime.utcnow() < retry_after:
                self.last_error = (
                    getattr(self, "last_error", None)
                    or self.__class__._google_refresh_error_global
                    or "Google authentication recently failed. Reconnect the Google account in Settings."
                )
                logger.debug(
                    "Skipping Google access-token refresh until %s after recent failure",
                    retry_after.isoformat(),
                )
                return False
            return self._refresh_access_token()
        
        return True
    
    def _refresh_access_token(self) -> bool:
        """Refresh the access token using refresh token"""
        if not self.refresh_token:
            self.last_error = (
                "Google authentication has no refresh token. Reconnect the Google account in Settings."
            )
            self.__class__._google_refresh_error_global = self.last_error
            logger.error("No refresh token available")
            return False
        
        response = None
        try:
            token_uri = "https://oauth2.googleapis.com/token"
            token_data = {
                'client_id': self.client_id,
                'client_secret': self.client_secret,
                'refresh_token': self.refresh_token,
                'grant_type': 'refresh_token'
            }
            
            response = requests.post(token_uri, data=token_data, timeout=(3, 8))
            response.raise_for_status()
            tokens = response.json()
            
            self.access_token = tokens.get('access_token')
            expires_in = tokens.get('expires_in', 3600)
            self.token_expires_at = datetime.utcnow() + timedelta(seconds=expires_in)
            self._google_refresh_retry_after = None
            self.__class__._google_refresh_retry_after_global = None
            self.last_error = None
            self.__class__._google_refresh_error_global = None
            
            # Update tokens in database
            self._save_tokens_to_db()
            
            logger.info("Access token refreshed successfully")
            return True
            
        except Exception as e:
            provider_detail = ""
            if response is not None:
                try:
                    payload = response.json()
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    error_code = str(payload.get("error") or "").strip()
                    error_description = str(payload.get("error_description") or "").strip()
                    provider_detail = ": ".join(
                        part for part in (error_code, error_description) if part
                    )
            self.last_error = (
                "Google authentication failed while refreshing access. "
                "Reconnect the Google account in Settings."
                + (f" Google reported: {provider_detail}." if provider_detail else "")
            )
            self.__class__._google_refresh_error_global = self.last_error
            self._google_refresh_retry_after = datetime.utcnow() + _REFRESH_FAILURE_BACKOFF
            self.__class__._google_refresh_retry_after_global = self._google_refresh_retry_after
            logger.warning(
                "Failed to refresh Google access token; suppressing retry until %s: %s",
                self._google_refresh_retry_after.isoformat(),
                e,
            )
            return False
    
    def _save_tokens_to_db(self):
        """Save updated tokens to database using the encrypted settings path."""
        try:
            from distr.core.settings import load_settings_from_db, save_settings_to_db

            settings = load_settings_from_db()
            raw_accounts = settings.get('connected_accounts', '[]')
            connected_accounts = []
            if raw_accounts:
                try:
                    parsed = json.loads(raw_accounts) if isinstance(raw_accounts, str) else raw_accounts
                    if isinstance(parsed, list):
                        connected_accounts = parsed
                    elif isinstance(parsed, dict):
                        connected_accounts = [parsed]
                except (json.JSONDecodeError, ValueError, TypeError):
                    connected_accounts = []

            google_account = next(
                (a for a in connected_accounts if isinstance(a, dict) and a.get('provider') == 'google'),
                None,
            )
            if google_account:
                google_account['access_token'] = self.access_token
                if self.refresh_token:
                    google_account['refresh_token'] = self.refresh_token
                if self.token_expires_at:
                    google_account['expires_in'] = max(
                        60,
                        int((self.token_expires_at - datetime.utcnow()).total_seconds()),
                    )
                google_account['connected_at'] = datetime.now(timezone.utc).isoformat()
                save_settings_to_db({'connected_accounts': connected_accounts})
        except Exception as e:
            logger.error(f"Failed to save tokens to database: {e}", exc_info=True)
    
    def _make_request(self, method: str, url: str, *, before_send=None, **kwargs) -> Optional[Dict[str, Any]]:
        """Make authenticated API request"""
        if not self._ensure_valid_token():
            return None
        
        headers = kwargs.get('headers', {})
        headers['Authorization'] = f'Bearer {self.access_token}'
        kwargs['headers'] = headers
        gmail_send = method.upper() == "POST" and url == GMAIL_SEND_URL
        if gmail_send:
            kwargs["allow_redirects"] = False
            if before_send is not None:
                before_send()
        
        try:
            response = requests.request(method, url, **kwargs)
            if gmail_send and not 200 <= response.status_code < 300:
                self.last_error = f"Gmail send was not confirmed (HTTP {response.status_code})."
                logger.error("%s", self.last_error)
                return None
            response.raise_for_status()
            self.last_error = None
            return response.json() if response.content else {}
        except requests.exceptions.HTTPError as e:
            error_msg = f"API request failed: {e}"
            activation_url = None
            service_name = "API"
            response_text = None
            
            # requests.Response is falsey for 4xx/5xx statuses, so an ordinary
            # truthiness check discards precisely the error payload we need.
            if getattr(e, 'response', None) is not None:
                # Try to get response text, content, or status
                try:
                    response_text = e.response.text if hasattr(e.response, 'text') and e.response.text else None
                    if not response_text and hasattr(e.response, 'content'):
                        try:
                            response_text = e.response.content.decode('utf-8', errors='ignore')
                        except (UnicodeDecodeError, AttributeError):
                            response_text = str(e.response.content)
                    if not response_text:
                        response_text = f"Status: {e.response.status_code}, Headers: {dict(e.response.headers)}"
                except Exception as text_error:
                    response_text = f"Could not read response: {text_error}"
                
                # Log full response for debugging 400 and 500 errors
                if e.response.status_code in [400, 500]:
                    api_name = "Docs API" if "docs.googleapis.com" in url else "Gmail API" if "gmail.googleapis.com" in url else "API"
                    logger.error(f"{api_name} {e.response.status_code} error - Status: {e.response.status_code}")
                    logger.error(f"{api_name} {e.response.status_code} error - Full response: {response_text}")
                    logger.error(f"Request URL: {url}, Method: {method}")
                    if 'json' in kwargs:
                        request_data = kwargs.get('json')
                        # Log request data but mask sensitive info
                        if isinstance(request_data, dict) and 'message' in request_data:
                            safe_data = request_data.copy()
                            if 'raw' in safe_data.get('message', {}):
                                raw_msg = safe_data['message']['raw']
                                safe_data['message']['raw'] = f"{raw_msg[:50]}... (truncated, length: {len(raw_msg)})"
                            logger.error(f"Request data: {safe_data}")
                        else:
                            logger.error(f"Request data: {request_data}")
                
                if response_text:
                    try:
                        error_data = e.response.json()
                        if 'error' in error_data:
                            error_info = error_data['error']
                            
                            # Check for API not enabled errors
                            if (error_info.get('reason') == 'accessNotConfigured' or 
                                error_info.get('status') == 'PERMISSION_DENIED' or
                                'SERVICE_DISABLED' in str(error_info)):
                                
                                # Extract activation URL and service name
                                if 'details' in error_info:
                                    for detail in error_info['details']:
                                        if isinstance(detail, dict):
                                            if 'metadata' in detail and 'activationUrl' in detail['metadata']:
                                                activation_url = detail['metadata']['activationUrl']
                                            if 'metadata' in detail and 'serviceTitle' in detail['metadata']:
                                                service_name = detail['metadata']['serviceTitle']
                                
                                # Build user-friendly error message
                                if activation_url:
                                    error_msg = f"{service_name} is not enabled. Please enable it at: {activation_url}"
                                else:
                                    error_msg = f"{service_name} is not enabled. Please enable it in Google Cloud Console."
                                
                                self.last_error = error_msg
                                logger.error(error_msg)
                                return None
                    except Exception as parse_error:
                        logger.debug(f"Could not parse error response: {parse_error}")
            
            self.last_error = error_msg
            logger.error(f"{error_msg}, Response: {response_text if response_text else 'N/A'}")
            return None
        except Exception as e:
            if gmail_send:
                self.last_error = "Gmail send was not confirmed."
                logger.error("%s (%s)", self.last_error, type(e).__name__)
                return None
            self.last_error = f"Google Workspace request failed: {e}"
            logger.error(f"API request error: {e}", exc_info=True)
            return None
    
    # ==================== Gmail Methods ====================
    
    def check_inbox(self, max_results: int = 10, query: str = "in:inbox") -> List[Dict[str, Any]]:
        """Check Gmail inbox - shows all emails in inbox by default (both read and unread)"""
        if not self._ensure_valid_token():
            return []
        
        url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
        req_params: Dict[str, Any] = {"maxResults": max_results}
        if query is not None and str(query).strip():
            req_params["q"] = str(query).strip()
        result = self._make_request('GET', url, params=req_params)
        
        if not result:
            return []
        
        raw_msgs = result.get('messages', []) or []
        if len(raw_msgs) <= 1:
            messages = []
            for msg_id in raw_msgs:
                msg_detail = self.get_email(msg_id['id'])
                if msg_detail:
                    messages.append(msg_detail)
            return messages

        from concurrent.futures import ThreadPoolExecutor

        msg_ids = [m['id'] for m in raw_msgs if isinstance(m, dict) and m.get('id')]
        max_workers = min(8, len(msg_ids))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            fetched = list(pool.map(self.get_email, msg_ids))
        return [m for m in fetched if m]
    
    def get_email(self, message_id: str) -> Optional[Dict[str, Any]]:
        """Get email details by ID"""
        if not message_id:
            logger.error("get_email called with empty message_id")
            return None
        if not self._ensure_valid_token():
            return None
        
        logger.info(f"get_email called with message_id={message_id!r}")
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}"
        result = self._make_request('GET', url, params={'format': 'full'}, timeout=30)
        
        return self._parse_email(result, message_id) if result else None

    def get_email_thread(self, thread_id: str) -> Optional[List[Dict[str, Any]]]:
        """Read one Gmail thread, including archived messages."""
        from urllib.parse import quote

        if not thread_id or not self._ensure_valid_token():
            return None
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{quote(thread_id, safe='')}"
        result = self._make_request('GET', url, params={'format': 'full'}, timeout=20)
        if not result:
            return None
        if result.get('id') != thread_id:
            return []
        return [
            self._parse_email(row, row['id'])
            for row in result.get('messages') or []
            if isinstance(row, dict) and row.get('id') and row.get('threadId') == thread_id
        ]

    @staticmethod
    def _parse_email(result: Dict[str, Any], message_id: str) -> Dict[str, Any]:
        # Parse email data
        headers = {h['name']: h['value'] for h in result.get('payload', {}).get('headers', [])}
        reply_headers = {key.lower(): value for key, value in headers.items()}
        text_body = ""
        html_body = ""
        attachments: List[Dict[str, Any]] = []
        
        payload = result.get('payload', {})
        def _decode_part_data(part: Dict[str, Any]) -> str:
            data = part.get('body', {}).get('data', '')
            if not data:
                return ""
            try:
                return base64.urlsafe_b64decode(data).decode('utf-8', errors='replace')
            except Exception:
                return ""

        def _part_headers(part: Dict[str, Any]) -> Dict[str, str]:
            return {
                str(h.get('name') or '').lower(): str(h.get('value') or '')
                for h in (part.get('headers') or [])
                if isinstance(h, dict)
            }

        if 'parts' in payload:
            for part in _walk_gmail_parts(payload):
                mime = str(part.get('mimeType') or '')
                if mime == 'text/plain' and not text_body:
                    text_body = _decode_part_data(part)
                elif mime == 'text/html' and not html_body:
                    html_body = _decode_part_data(part)
                filename = part.get('filename') or ''
                attachment_id = part.get('body', {}).get('attachmentId')
                part_headers = _part_headers(part)
                content_id = str(part_headers.get('content-id') or '').strip().strip('<>')
                if attachment_id:
                    attachments.append({
                        'message_id': message_id,
                        'attachment_id': attachment_id,
                        'filename': filename or (f'inline-{content_id}' if content_id else 'attachment'),
                        'mime_type': mime,
                        'size': part.get('body', {}).get('size', 0),
                        'content_id': content_id,
                        'inline': bool(content_id and not filename),
                    })
        else:
            mime = str(payload.get('mimeType') or '')
            decoded = _decode_part_data(payload)
            if mime == 'text/html':
                html_body = decoded
            else:
                text_body = decoded
        
        body = text_body or html_body
        return {
            'id': message_id,
            'threadId': result.get('threadId'),
            'subject': headers.get('Subject', ''),
            'from': headers.get('From', ''),
            'to': headers.get('To', ''),
            'cc': reply_headers.get('cc', ''),
            'reply_to': reply_headers.get('reply-to', ''),
            'message_id_header': reply_headers.get('message-id', ''),
            'references': reply_headers.get('references', ''),
            'date': headers.get('Date', ''),
            'snippet': result.get('snippet', ''),
            'body': body,
            'text_body': text_body,
            'html_body': html_body,
            'labels': result.get('labelIds', []),
            'attachments': attachments,
        }

    def download_email_attachment(
        self,
        message_id: str,
        attachment_id: str,
        filename: str,
        destination_dir: str,
    ) -> Optional[str]:
        """Download a Gmail attachment to ``destination_dir`` and return its path."""
        if not self._ensure_valid_token():
            return None
        if not message_id or not attachment_id or not filename:
            logger.error("download_email_attachment missing required arguments")
            return None

        safe_name = _safe_attachment_filename(filename)
        dest_dir = Path(destination_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}/attachments/{attachment_id}"
        result = self._make_request('GET', url)
        if not result or not result.get('data'):
            return None
        data = str(result.get('data') or '')
        padding = "=" * (-len(data) % 4)
        try:
            raw = base64.urlsafe_b64decode((data + padding).encode("ascii"))
        except Exception as exc:
            logger.error("Failed to decode Gmail attachment %s: %s", attachment_id, exc, exc_info=True)
            return None
        path = dest_dir / safe_name
        path.write_bytes(raw)
        return str(path)

    def fetch_email_attachment_bytes(
        self,
        message_id: str,
        attachment_id: str = "",
        *,
        content_id: str = "",
        filename_hint: str = "",
    ) -> Optional[tuple[bytes, str, str]]:
        """Return ``(bytes, mime_type, filename)`` for a Gmail attachment.

        Prefer ``attachment_id``. When only ``content_id`` is known, resolve it via
        ``get_email`` metadata. Filename falls back to the matching MIME part or
        ``filename_hint`` so previews are not served as "attachment".
        """
        if not self._ensure_valid_token():
            return None
        message_id = str(message_id or "").strip()
        attachment_id = str(attachment_id or "").strip()
        content_id = str(content_id or "").strip().strip("<>")
        filename_hint = str(filename_hint or "").strip()
        if not message_id:
            return None
        mime_type = "application/octet-stream"
        filename = filename_hint or "attachment"
        detail = self.get_email(message_id) or {}
        matched = _resolve_gmail_attachment_part(
            detail.get("attachments") or [],
            attachment_id=attachment_id,
            content_id=content_id,
            filename_hint=filename_hint,
        )
        if matched:
            if not attachment_id:
                attachment_id = str(matched.get("attachment_id") or "").strip()
            elif _gmail_attachment_ids_equal(matched.get("attachment_id"), attachment_id):
                attachment_id = str(matched.get("attachment_id") or attachment_id).strip()
            mime_type = str(matched.get("mime_type") or mime_type)
            filename = str(matched.get("filename") or filename)
        if not attachment_id:
            return None
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}/attachments/{attachment_id}"
        result = self._make_request("GET", url)
        if not result or not result.get("data"):
            return None
        data = str(result.get("data") or "")
        padding = "=" * (-len(data) % 4)
        try:
            raw = base64.urlsafe_b64decode((data + padding).encode("ascii"))
        except Exception as exc:
            logger.error("Failed to decode Gmail attachment %s: %s", attachment_id, exc, exc_info=True)
            return None
        mime = mime_type.split(";", 1)[0].strip() or "application/octet-stream"
        # Sniff common image bytes when Gmail omits a useful mimeType on the part.
        if mime in {"", "application/octet-stream"} and raw:
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif raw.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif raw.startswith((b"GIF87a", b"GIF89a")):
                mime = "image/gif"
            elif raw.startswith(b"RIFF") and b"WEBP" in raw[:16]:
                mime = "image/webp"
            elif raw.startswith(b"%PDF"):
                mime = "application/pdf"
        return raw, mime, _safe_attachment_filename(filename)

    
    def send_email(self, to: str, subject: str, body: str, body_type: str = 'plain', cc: Optional[str] = None, bcc: Optional[str] = None, idempotency_key: str = "") -> bool:
        """Send email via Gmail"""
        if idempotency_key:
            from distr.core.resume_recovery import side_effect_decision

            decision = side_effect_decision(idempotency_key, channel="email")
            if decision == "already_sent":
                return True
            if decision == "ask_user":
                return False
        if not self._ensure_valid_token():
            return False
        
        try:
            message = MIMEText(body, body_type)
            message['to'] = to
            message['subject'] = subject
            if cc:
                message['cc'] = cc
            if bcc:
                message['bcc'] = bcc
            
            raw_message = base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8')
            
            data = {'raw': raw_message}
            result = self._make_request('POST', GMAIL_SEND_URL, json=data)
            confirmed = gmail_send_confirmed(result)
            if confirmed and idempotency_key:
                from distr.core.resume_recovery import record_side_effect_receipt

                record_side_effect_receipt(idempotency_key, str((result or {}).get("id") or "sent"))
            return confirmed
            
        except Exception as e:
            logger.error(f"Failed to send email: {e}", exc_info=True)
            return False
    
    def draft_email(self, to: str, subject: str, body: str, body_type: str = 'plain', *,
                    message_id: Optional[str] = None) -> Optional[str]:
        """Create an unsent draft, optionally linked to a verified original message."""
        if not self._ensure_valid_token():
            return None
        
        try:
            if message_id:
                draft_message = self.prepare_email_reply(message_id, body, body_type, to=to, require_reference=True)
            else:
                message = MIMEText(body, body_type)
                message['to'] = to
                message['subject'] = subject
                draft_message = {'raw': base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8')}

            url = "https://gmail.googleapis.com/gmail/v1/users/me/drafts"
            logger.debug(f"Creating draft: to={to}, subject={subject}, body_length={len(body)}")
            result = self._make_request('POST', url, json={'message': draft_message})
            
            if result and 'id' in result:
                draft_id = result.get('id')
                logger.info(f"Successfully created draft with ID: {draft_id}")
                return draft_id
            else:
                logger.error(f"Failed to create draft: No ID returned. Response: {result}")
                return None
            
        except Exception as e:
            logger.error(f"Failed to create draft: {e}", exc_info=True)
            import traceback
            logger.error(f"Traceback: {traceback.format_exc()}")
            return None
    
    def list_drafts(self, max_results: int = 10) -> List[Dict[str, Any]]:
        """List all draft emails"""
        if not self._ensure_valid_token():
            return []
        
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/drafts?maxResults={max_results}"
        result = self._make_request('GET', url)
        
        if not result:
            return []
        
        drafts = []
        for draft_item in result.get('drafts', []):
            draft_id = draft_item.get('id')
            message_id = draft_item.get('message', {}).get('id')
            
            if message_id:
                # Get the full message details
                email_detail = self.get_email(message_id)
                if email_detail:
                    email_detail['draft_id'] = draft_id
                    drafts.append(email_detail)
        
        return drafts
    
    def get_draft(self, draft_id: str) -> Optional[Dict[str, Any]]:
        """Get a specific draft by ID"""
        if not self._ensure_valid_token():
            return None
        
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/drafts/{draft_id}"
        result = self._make_request('GET', url)
        
        if not result:
            return None
        
        message_id = result.get('message', {}).get('id')
        if message_id:
            email_detail = self.get_email(message_id)
            if email_detail:
                email_detail['draft_id'] = draft_id
                return email_detail
        
        return None
    
    def list_emails_by_type(self, email_type: str = "sent", max_results: int = 10) -> List[Dict[str, Any]]:
        """List emails by type: 'sent', 'drafts', 'starred', 'important', etc."""
        if not self._ensure_valid_token():
            return []
        
        # Map email types to Gmail query
        query_map = {
            "sent": "in:sent",
            "drafts": "in:drafts",
            "starred": "is:starred",
            "important": "is:important",
            "unread": "is:unread",
            "read": "is:read",
            "trash": "in:trash",
            "spam": "in:spam"
        }
        
        query = query_map.get(email_type.lower(), f"in:{email_type}")
        include_spam_trash = email_type.lower() in {"spam", "trash"}
        url = (
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages"
            f"?maxResults={max_results}&q={query}"
            + ("&includeSpamTrash=true" if include_spam_trash else "")
        )
        result = self._make_request('GET', url)
        
        if not result:
            return []
        
        raw_msgs = result.get('messages', []) or []
        if len(raw_msgs) <= 1:
            messages = []
            for msg_id in raw_msgs:
                msg_detail = self.get_email(msg_id['id'])
                if msg_detail:
                    messages.append(msg_detail)
            return messages

        from concurrent.futures import ThreadPoolExecutor

        msg_ids = [m['id'] for m in raw_msgs if isinstance(m, dict) and m.get('id')]
        max_workers = min(8, len(msg_ids))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            fetched = list(pool.map(self.get_email, msg_ids))
        return [m for m in fetched if m]
    
    def prepare_email_reply(self, message_id: str, body: str, body_type: str = 'plain', *,
                            to: Optional[str] = None, subject: Optional[str] = None,
                            require_reference: bool = False) -> dict[str, str]:
        """Build the exact Gmail reply payload before attempting delivery."""
        original = self.get_email(message_id)
        if not original:
            raise GmailReplyPreparationError("The original Gmail message could not be loaded. Refresh Incoming and try again.")
        thread_id = str(original.get('threadId') or '').strip()
        if not thread_id:
            raise GmailReplyPreparationError("The original Gmail thread could not be verified. Refresh Incoming and try again.")
        rfc_id = str(original.get('message_id_header') or '').strip()
        if require_reference and not rfc_id:
            raise GmailReplyPreparationError("The original Gmail reply reference is missing. Your text is retained.")
        try:
            message = MIMEText(body, body_type)
            message['to'] = to if to is not None else original.get('reply_to') or original['from']
            original_subject = str(original.get('subject') or '')
            message['subject'] = subject if subject is not None else (
                original_subject if original_subject.lower().startswith('re:') else f'Re: {original_subject}')
            if rfc_id:
                message['In-Reply-To'] = rfc_id
                references = original.get('references') or ''
                if isinstance(references, list):
                    references = ' '.join(references)
                message['References'] = ' '.join(dict.fromkeys((str(references) + ' ' + rfc_id).split()))
            return {
                'raw': base64.urlsafe_b64encode(message.as_bytes()).decode('utf-8'),
                'threadId': thread_id,
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise GmailReplyPreparationError("The Gmail reply headers or text could not be prepared. Check your draft.") from exc

    def reply_to_email(self, message_id: str, body: str, body_type: str = 'plain', *,
                       to: Optional[str] = None, subject: Optional[str] = None) -> bool:
        """Reply to an email."""
        try:
            data = self.prepare_email_reply(message_id, body, body_type, to=to, subject=subject)
            result = self._make_request('POST', GMAIL_SEND_URL, json=data)
            return gmail_send_confirmed(result, thread_id=data['threadId'])
        except Exception as e:
            logger.error(f"Failed to reply to email: {e}", exc_info=True)
            return False
    
    def delete_email(self, message_id: str) -> bool:
        """Move a Gmail message to Trash (works with gmail.modify scope and is recoverable)."""
        if not self._ensure_valid_token():
            return False
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}/trash"
        result = self._make_request('POST', url)
        return result is not None

    def trash_emails(self, message_ids: List[str]) -> Dict[str, Any]:
        """Move multiple Gmail messages to Trash and report exact per-ID outcomes."""
        trashed: List[str] = []
        failed: List[str] = []
        for raw_id in message_ids or []:
            mid = str(raw_id or "").strip()
            if not mid:
                continue
            if self.delete_email(mid):
                trashed.append(mid)
            else:
                failed.append(mid)
        return {"trashed": trashed, "failed": failed, "count": len(trashed)}

    def modify_email_labels(
        self,
        message_id: str,
        *,
        add_labels: Optional[List[str]] = None,
        remove_labels: Optional[List[str]] = None,
    ) -> bool:
        """Add or remove Gmail labels on a message (e.g. SPAM, INBOX, UNREAD)."""
        if not self._ensure_valid_token():
            return False
        url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}/modify"
        payload = {
            "addLabelIds": list(add_labels or []),
            "removeLabelIds": list(remove_labels or []),
        }
        result = self._make_request('POST', url, json=payload)
        return result is not None

    def mark_as_spam(self, message_id: str) -> bool:
        """Move a Gmail message out of Inbox into Spam."""
        return self.modify_email_labels(message_id, add_labels=["SPAM"], remove_labels=["INBOX"])

    def archive_email(self, message_id: str) -> bool:
        """Archive a Gmail message (remove INBOX label)."""
        return self.modify_email_labels(message_id, remove_labels=["INBOX"])

    def mark_as_read(self, message_id: str) -> bool:
        """Mark a Gmail message as read (remove UNREAD label)."""
        return self.modify_email_labels(message_id, remove_labels=["UNREAD"])

    def get_label_counts(self, label_ids: Optional[List[str]] = None) -> Dict[str, Dict[str, int]]:
        """Return exact Gmail message/unread counts for labels (INBOX, SPAM, TRASH, UNREAD)."""
        if not self._ensure_valid_token():
            return {}
        counts: Dict[str, Dict[str, int]] = {}
        for label_id in (label_ids or ["INBOX", "SPAM", "TRASH"]):
            url = f"https://gmail.googleapis.com/gmail/v1/users/me/labels/{label_id}"
            res = self._make_request('GET', url)
            if isinstance(res, dict):
                counts[label_id] = {
                    "messages_total": int(res.get("messagesTotal") or 0),
                    "messages_unread": int(res.get("messagesUnread") or 0),
                }
        return counts
    
    # ==================== Google Drive Methods ====================
    
    def list_drive_folders(self, folder_id: str = "root") -> List[Dict[str, Any]]:
        """List folders in Google Drive"""
        if not self._ensure_valid_token():
            return []
        
        url = "https://www.googleapis.com/drive/v3/files"
        params = {
            'q': f"'{folder_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
            'fields': 'files(id, name, mimeType, modifiedTime)'
        }
        result = self._make_request('GET', url, params=params)
        
        return result.get('files', []) if result else []
    
    def list_drive_files(self, folder_id: str = "root", mime_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """List files in Google Drive"""
        if not self._ensure_valid_token():
            return []
        
        query = f"'{folder_id}' in parents and trashed=false"
        if mime_type:
            query += f" and mimeType='{mime_type}'"
        
        url = "https://www.googleapis.com/drive/v3/files"
        params = {
            'q': query,
            'fields': 'files(id, name, mimeType, modifiedTime, size)'
        }
        result = self._make_request('GET', url, params=params)
        
        return result.get('files', []) if result else []
    
    def read_drive_file(self, file_id: str) -> Optional[str]:
        """Read file content from Google Drive"""
        if not self._ensure_valid_token():
            return None
        
        # Get file metadata first
        url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
        file_info = self._make_request('GET', url, params={'fields': 'name, mimeType'})
        
        if not file_info:
            return None
        
        mime_type = file_info.get('mimeType', '')
        
        # For Google Docs, Sheets, Slides - export as text
        if mime_type == 'application/vnd.google-apps.document':
            export_url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export?mimeType=text/plain"
        elif mime_type == 'application/vnd.google-apps.spreadsheet':
            export_url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export?mimeType=text/csv"
        elif mime_type == 'application/vnd.google-apps.presentation':
            export_url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export?mimeType=text/plain"
        else:
            # For regular files, download directly
            export_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
        
        try:
            headers = {'Authorization': f'Bearer {self.access_token}'}
            response = requests.get(export_url, headers=headers)
            response.raise_for_status()
            return response.text
        except Exception as e:
            logger.error(f"Failed to read file: {e}", exc_info=True)
            return None
    
    def upload_to_drive(self, file_path: str, folder_id: str = "root", name: Optional[str] = None, convert_to_google_doc: bool = False) -> Optional[str]:
        """Upload file to Google Drive
        
        Args:
            file_path: Path to file to upload
            folder_id: Google Drive folder ID (default: "root")
            name: Optional custom name for the file
            convert_to_google_doc: If True and file is DOCX, convert to Google Doc format
        """
        if not self._ensure_valid_token():
            return None
        
        path = Path(file_path)
        if not path.exists():
            logger.error(f"File not found: {file_path}")
            return None
        
        file_name = name or path.name
        
        try:
            # Determine MIME type
            mime_type_map = {
                '.pdf': 'application/pdf',
                '.txt': 'text/plain',
                '.md': 'text/markdown',
                '.html': 'text/html',
                '.json': 'application/json',
                '.jpg': 'image/jpeg',
                '.jpeg': 'image/jpeg',
                '.png': 'image/png',
                '.gif': 'image/gif',
                '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                '.doc': 'application/msword'
            }
            mime_type = mime_type_map.get(path.suffix.lower(), 'application/octet-stream')
            
            # If converting DOC/DOCX to Google Doc, set target MIME type
            target_mime_type = None
            if convert_to_google_doc and path.suffix.lower() in ['.docx', '.doc']:
                target_mime_type = 'application/vnd.google-apps.document'
                # Remove extension from name if converting
                if file_name.endswith('.docx'):
                    file_name = file_name[:-5]
                elif file_name.endswith('.doc'):
                    file_name = file_name[:-4]
            
            # Get file metadata
            file_metadata = {
                'name': file_name,
                'parents': [folder_id]
            }
            
            if target_mime_type:
                file_metadata['mimeType'] = target_mime_type
            
            # Upload file with convert parameter if converting
            if target_mime_type:
                url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&convert=true"
            else:
                url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
            
            with open(file_path, 'rb') as f:
                files = {
                    'metadata': (None, json.dumps(file_metadata), 'application/json'),
                    'file': (file_name, f, mime_type)
                }
                
                headers = {'Authorization': f'Bearer {self.access_token}'}
                response = requests.post(url, headers=headers, files=files)
                response.raise_for_status()
                result = response.json()
                file_id = result.get('id')
                
                logger.info(f"File uploaded successfully: {file_id}, converted: {bool(target_mime_type)}")
                return file_id
                
        except Exception as e:
            logger.error(f"Failed to upload file: {e}", exc_info=True)
            return None

    def upload_image_as_google_drawing(
        self,
        file_path: str,
        folder_id: str = "root",
        name: Optional[str] = None,
    ) -> Optional[str]:
        """Upload SVG/PNG and convert to a native Google Drawing when possible."""
        if not self._ensure_valid_token():
            return None

        path = Path(file_path)
        if not path.exists():
            logger.error("Drawing export file not found: %s", file_path)
            return None

        file_name = (name or path.stem or "Diagram").strip() or "Diagram"
        suffix = path.suffix.lower()
        mime_type_map = {
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }
        source_mime = mime_type_map.get(suffix, "image/svg+xml")

        try:
            file_metadata = {
                "name": file_name,
                "parents": [folder_id or "root"],
                "mimeType": "application/vnd.google-apps.drawing",
            }
            url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&convert=true"
            with open(file_path, "rb") as f:
                files = {
                    "metadata": (None, json.dumps(file_metadata), "application/json"),
                    "file": (path.name, f, source_mime),
                }
                headers = {"Authorization": f"Bearer {self.access_token}"}
                response = requests.post(url, headers=headers, files=files, timeout=60)
                response.raise_for_status()
                file_id = response.json().get("id")
                logger.info("Uploaded Google Drawing: %s", file_id)
                return file_id
        except Exception as exc:
            logger.error("Google Drawing upload failed: %s", exc, exc_info=True)
            # ponytail: fallback uploads raster to Drive if Drawing convert fails
            if suffix in {".png", ".jpg", ".jpeg"}:
                return self.upload_to_drive(file_path, folder_id=folder_id, name=file_name)
            return None
    
    def convert_docx_to_google_doc(self, docx_file_id: str) -> Optional[str]:
        """Convert an uploaded DOCX file to a native Google Doc
        
        Args:
            docx_file_id: The file ID of the uploaded DOCX file
            
        Returns:
            The file ID of the converted Google Doc, or None if conversion failed
        """
        if not self._ensure_valid_token():
            return None
        
        try:
            # Get the file name
            file_info = self._make_request('GET', f"https://www.googleapis.com/drive/v3/files/{docx_file_id}", params={'fields': 'name'})
            file_name = file_info.get('name', 'Document') if file_info else 'Document'
            
            # Remove .docx extension if present
            if file_name.endswith('.docx') or file_name.endswith('.doc'):
                file_name = file_name.rsplit('.', 1)[0]
            
            # Download the file content
            download_url = f"https://www.googleapis.com/drive/v3/files/{docx_file_id}?alt=media"
            headers = {'Authorization': f'Bearer {self.access_token}'}
            response = requests.get(download_url, headers=headers)
            response.raise_for_status()
            file_content = response.content
            
            # Re-upload with Google Docs MIME type to trigger conversion
            file_metadata = {
                'name': file_name,
                'mimeType': 'application/vnd.google-apps.document'
            }
            
            upload_url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&convert=true"
            files = {
                'metadata': (None, json.dumps(file_metadata), 'application/json'),
                'file': (file_name, io.BytesIO(file_content), 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
            }
            
            upload_response = requests.post(upload_url, headers=headers, files=files)
            upload_response.raise_for_status()
            result = upload_response.json()
            
            if result and 'id' in result:
                google_doc_id = result.get('id')
                logger.info(f"Successfully converted DOCX {docx_file_id} to Google Doc {google_doc_id}")
                # Optionally delete the original DOCX
                try:
                    self._make_request('DELETE', f"https://www.googleapis.com/drive/v3/files/{docx_file_id}")
                except Exception:
                    pass  # Don't fail if deletion fails
                return google_doc_id
            else:
                logger.error(f"Failed to convert DOCX: No ID returned. Response: {result}")
                return None
                
        except Exception as e:
            logger.error(f"Failed to convert DOCX to Google Doc: {e}", exc_info=True)
            return None
    
    def get_document_url(self, doc_id: str) -> str:
        """Get the view/edit URL for a Google Doc"""
        return f"https://docs.google.com/document/d/{doc_id}/edit"
    
    def open_url_in_brave(self, url: str) -> bool:
        """Open URL in Brave browser (macOS)"""
        import subprocess
        import platform
        
        try:
            system = platform.system()
            if system == 'Darwin':  # macOS
                # Try to open in Brave specifically
                result = subprocess.run(
                    ['open', '-a', 'Brave Browser', url],
                    capture_output=True,
                    timeout=5
                )
                if result.returncode == 0:
                    logger.info(f"Opened URL in Brave: {url}")
                    return True
                else:
                    # Fallback to default browser
                    logger.warning(f"Failed to open in Brave, trying default browser")
                    subprocess.run(['open', url], timeout=5)
                    return True
            elif system == 'Windows':
                # Try Brave on Windows
                brave_paths = [
                    r'C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe',
                    r'C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe'
                ]
                for brave_path in brave_paths:
                    if Path(brave_path).exists():
                        subprocess.run([brave_path, url], timeout=5)
                        logger.info(f"Opened URL in Brave: {url}")
                        return True
                # Fallback
                subprocess.run(['start', url], shell=True, timeout=5)
                return True
            else:  # Linux
                subprocess.run(['brave-browser', url], timeout=5)
                return True
        except Exception as e:
            logger.error(f"Failed to open URL in Brave: {e}", exc_info=True)
            return False
    
    def read_pdf_from_drive(self, file_id: str) -> Optional[str]:
        """Read a PDF file from Google Drive by downloading binary content and extracting text.

        Falls back to Drive /export?mimeType=text/plain only for native Google Docs.
        """
        if not self._ensure_valid_token():
            return None

        headers = {'Authorization': f'Bearer {self.access_token}'}
        media_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
        try:
            response = requests.get(media_url, headers=headers, timeout=30)
            if response.status_code == 200 and response.content:
                pdf_bytes = response.content
                extracted = self._extract_pdf_bytes_text(pdf_bytes)
                if extracted is not None:
                    self.last_error = None
                    return extracted
                # If not a valid PDF (e.g. plain text file), decode UTF-8 as fallback.
                if not pdf_bytes.startswith(b"%PDF"):
                    self.last_error = None
                    return pdf_bytes.decode("utf-8", errors="replace")
                self.last_error = "Downloaded PDF from Drive but could not extract text."
                return None

            # Native Google Workspace documents return 403 fileNotDownloadable on ?alt=media;
            # fall back to /export for native Google Docs.
            export_url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export?mimeType=text/plain"
            export_resp = requests.get(export_url, headers=headers, timeout=30)
            export_resp.raise_for_status()
            self.last_error = None
            return export_resp.text
        except Exception as e:
            self.last_error = f"Failed to read PDF from Drive: {e}"
            logger.error("Failed to read PDF: %s", e, exc_info=True)
            return None

    @staticmethod
    def _extract_pdf_bytes_text(pdf_bytes: bytes) -> Optional[str]:
        """Extract text from raw PDF bytes using pypdf/PyPDF2 or PyMuPDF if available."""
        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
            return None
        try:
            import pypdf  # type: ignore
            reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
            return "\n\n".join((page.extract_text() or "") for page in reader.pages).strip()
        except Exception:
            pass
        try:
            import fitz  # type: ignore
            with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                return "\n\n".join(page.get_text() for page in doc).strip()
        except Exception:
            pass
        try:
            import PyPDF2  # type: ignore
            reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
            return "\n\n".join((page.extract_text() or "") for page in reader.pages).strip()
        except Exception:
            return None
    
    # ==================== Google Calendar Methods ====================
    
    def create_calendar_event(self, summary: str, start_time: datetime, end_time: datetime,
                             description: Optional[str] = None, location: Optional[str] = None,
                             time_zone: Optional[str] = None,
                             recurrence: Optional[Any] = None,
                             reminders: Optional[Any] = None) -> Optional[str]:
        """Create calendar event"""
        if not self._ensure_valid_token():
            return None

        norm_recurrence = _normalize_calendar_recurrence(recurrence)
        norm_reminders = _normalize_calendar_reminders(reminders)

        start_time = _calendar_datetime(start_time, time_zone)
        end_time = _calendar_datetime(end_time, time_zone)
        event: Dict[str, Any] = {
            'summary': summary,
            'start': {
                'dateTime': start_time.isoformat(),
            },
            'end': {
                'dateTime': end_time.isoformat(),
            }
        }
        calendar_zone = time_zone or getattr(start_time.tzinfo, "key", None) or _local_iana_timezone()
        if not calendar_zone and norm_recurrence:
            # Google Calendar API requires an IANA timeZone on start/end for recurring events.
            calendar_zone = "UTC"
        if calendar_zone:
            event['start']['timeZone'] = calendar_zone
            event['end']['timeZone'] = calendar_zone
        
        if description:
            event['description'] = description
        if location:
            event['location'] = location
        if norm_recurrence:
            event['recurrence'] = norm_recurrence
        if norm_reminders is not None:
            event['reminders'] = norm_reminders
        
        url = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
        result = self._make_request('POST', url, json=event)
        
        return result.get('id') if result else None

    def update_calendar_event(
        self,
        event_id: str,
        *,
        summary: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        description: Optional[str] = None,
        location: Optional[str] = None,
        time_zone: Optional[str] = None,
        recurrence: Optional[Any] = None,
        reminders: Optional[Any] = None,
    ) -> bool:
        """Update one primary-calendar event without creating a replacement."""
        if not event_id or not self._ensure_valid_token():
            return False
        from urllib.parse import quote

        norm_recurrence = _normalize_calendar_recurrence(recurrence)
        norm_reminders = _normalize_calendar_reminders(reminders)

        event: Dict[str, Any] = {}
        if summary is not None:
            event["summary"] = summary
        if description is not None:
            event["description"] = description
        if location is not None:
            event["location"] = location
        for key, value in (("start", start_time), ("end", end_time)):
            if value is None:
                continue
            aware = _calendar_datetime(value, time_zone)
            payload = {"dateTime": aware.isoformat()}
            calendar_zone = time_zone or getattr(aware.tzinfo, "key", None)
            if not calendar_zone and norm_recurrence:
                calendar_zone = _local_iana_timezone() or "UTC"
            if calendar_zone:
                payload["timeZone"] = calendar_zone
            event[key] = payload
        if norm_recurrence is not None:
            event["recurrence"] = norm_recurrence
        if norm_reminders is not None:
            event["reminders"] = norm_reminders
        if not event:
            return False
        url = (
            "https://www.googleapis.com/calendar/v3/calendars/primary/events/"
            + quote(str(event_id), safe="")
        )
        return self._make_request("PATCH", url, json=event) is not None

    def update_calendar_events_batch(
        self,
        updates: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Update multiple primary-calendar events in order (one PATCH call each).

        Each dict must include ``event_id`` and at least one mutable field
        (summary, start_time, end_time, description, location, time_zone,
        recurrence, reminders). Returns structured per-item receipts.
        """
        results: List[Dict[str, Any]] = []
        for pos, item in enumerate(updates):
            logical_index = item.get("_batch_index")
            if logical_index is None:
                logical_index = pos
            eid = str(item.get("event_id") or "").strip()
            summary = item.get("summary")
            if not eid:
                results.append(
                    {
                        "index": logical_index,
                        "event_id": "",
                        "summary": summary,
                        "updated": False,
                        "error": "missing event_id",
                    }
                )
                continue
            update_kwargs: Dict[str, Any] = {
                "summary": summary,
                "start_time": item.get("start_time"),
                "end_time": item.get("end_time"),
                "description": item.get("description"),
                "location": item.get("location"),
                "time_zone": item.get("time_zone"),
            }
            if "recurrence" in item:
                update_kwargs["recurrence"] = item.get("recurrence")
            if "reminders" in item:
                update_kwargs["reminders"] = item.get("reminders")
            try:
                ok = self.update_calendar_event(eid, **update_kwargs)
            except ValueError as exc:
                results.append(
                    {
                        "index": logical_index,
                        "event_id": eid,
                        "summary": summary,
                        "updated": False,
                        "error": str(exc),
                    }
                )
                continue
            results.append(
                {
                    "index": logical_index,
                    "event_id": eid,
                    "summary": summary,
                    "updated": bool(ok),
                    "error": None if ok else (str(getattr(self, "last_error", "") or "").strip() or "update failed"),
                }
            )
        return results

    def get_calendar_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        """Get one event from the primary calendar by its event ID."""
        if not event_id or not self._ensure_valid_token():
            return None
        from urllib.parse import quote

        url = (
            "https://www.googleapis.com/calendar/v3/calendars/primary/events/"
            + quote(str(event_id), safe="")
        )
        return self._make_request("GET", url)

    def delete_calendar_event(self, event_id: str, *, delete_series: bool = False) -> bool:
        """Delete one event from the primary calendar by its event ID.

        When ``delete_series=True`` and ``event_id`` is an expanded recurring instance ID
        (e.g. ``masterid_20261213T110000Z`` or ``masterid_20261213``), deletes the master
        series event ID instead so the entire recurring series is removed.
        """
        if not event_id or not self._ensure_valid_token():
            return False

        from urllib.parse import quote

        target_id = str(event_id).strip()
        if delete_series:
            match = re.match(r"^(.+?)_\d{8}(?:T\d{6}Z)?$", target_id)
            if match:
                target_id = match.group(1)

        url = (
            "https://www.googleapis.com/calendar/v3/calendars/primary/events/"
            + quote(target_id, safe="")
        )
        return self._make_request("DELETE", url) is not None

    def delete_calendar_events_batch(
        self,
        event_ids: List[str],
        *,
        delete_series: bool = False,
    ) -> List[Dict[str, Any]]:
        """Delete multiple primary-calendar events in order."""
        results: List[Dict[str, Any]] = []
        for idx, raw_id in enumerate(event_ids):
            eid = str(raw_id or "").strip()
            if not eid:
                results.append(
                    {
                        "index": idx,
                        "event_id": "",
                        "deleted": False,
                        "error": "missing event_id",
                    }
                )
                continue
            ok = (
                self.delete_calendar_event(eid, delete_series=True)
                if delete_series
                else self.delete_calendar_event(eid)
            )
            results.append(
                {
                    "index": idx,
                    "event_id": eid,
                    "deleted": bool(ok),
                    "error": None if ok else (str(getattr(self, "last_error", "") or "").strip() or "delete failed"),
                }
            )
        return results

    def create_calendar_events_batch(
        self,
        events: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Create multiple primary-calendar events in order (bounded concurrent API calls).

        Each dict must include: summary (str), start_time (datetime), end_time (datetime).
        Optional: description, location, time_zone, recurrence, reminders.

        Returns rows: index, summary, event_id (or None), error (or None).
        """
        def _create_one(pos_ev: tuple[int, Dict[str, Any]]) -> Dict[str, Any]:
            pos, ev = pos_ev
            logical_index = ev.get("_batch_index")
            if logical_index is None:
                logical_index = pos
            summary = ev.get("summary")
            st = ev.get("start_time")
            et = ev.get("end_time")
            if not summary or st is None or et is None:
                return {
                    "index": logical_index,
                    "summary": summary,
                    "event_id": None,
                    "error": "missing summary, start_time, or end_time",
                }
            if not isinstance(st, datetime) or not isinstance(et, datetime):
                return {
                    "index": logical_index,
                    "summary": summary,
                    "event_id": None,
                    "error": "start_time and end_time must be datetime instances",
                }
            try:
                eid = self.create_calendar_event(
                    summary,
                    st,
                    et,
                    ev.get("description"),
                    ev.get("location"),
                    ev.get("time_zone"),
                    recurrence=ev.get("recurrence"),
                    reminders=ev.get("reminders"),
                )
            except ValueError as exc:
                return {
                    "index": logical_index,
                    "summary": summary,
                    "event_id": None,
                    "error": str(exc),
                }
            return {
                "index": logical_index,
                "summary": summary,
                "event_id": eid,
                "error": None if eid else "calendar API returned no id",
            }

        indexed = list(enumerate(events))
        if len(indexed) <= 1:
            return [_create_one(item) for item in indexed]
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(indexed))) as pool:
            return list(pool.map(_create_one, indexed))

    def list_calendars(self) -> List[Dict[str, Any]]:
        """List the user's Google Calendars via calendarList."""
        if not self._ensure_valid_token():
            return []
        url = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
        result = self._make_request("GET", url, params={"maxResults": 100})
        if not result or not isinstance(result, dict):
            return []
        return [item for item in (result.get("items") or []) if isinstance(item, dict)]

    def get_calendar_events(
        self,
        time_min: Optional[datetime] = None,
        time_max: Optional[datetime] = None,
        max_results: int = 10,
        single_events: bool = True,
        query: Optional[str] = None,
        summary_contains: Optional[str] = None,
        summary_prefix: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """Get calendar events with automatic pagination and optional summary filters."""
        if not self._ensure_valid_token():
            return None

        target_limit = max(1, min(int(max_results or 10), 2500))
        contains_needle = str(summary_contains or "").strip().lower()
        prefix_needle = str(summary_prefix or "").strip().lower()
        has_client_filter = bool(contains_needle or prefix_needle)

        url = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
        base_params: Dict[str, Any] = {
            'singleEvents': bool(single_events),
        }
        if single_events:
            base_params['orderBy'] = 'startTime'

        if time_min:
            base_params['timeMin'] = _calendar_query_time(time_min)
        if time_max:
            base_params['timeMax'] = _calendar_query_time(time_max)
        if query and str(query).strip():
            base_params['q'] = str(query).strip()

        collected: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        max_pages = 20

        for page_num in range(max_pages):
            remaining = target_limit - len(collected)
            if remaining <= 0:
                break
            page_params = dict(base_params)
            page_params['maxResults'] = 250 if has_client_filter else min(250, remaining)
            if page_token:
                page_params['pageToken'] = page_token

            result = self._make_request('GET', url, params=page_params)
            if result is None:
                if page_num == 0:
                    return None  # API error (e.g., not enabled)
                break

            items = result.get('items', []) or []
            for ev in items:
                if has_client_filter:
                    summary_low = str(ev.get('summary') or '').strip().lower()
                    if prefix_needle and not summary_low.startswith(prefix_needle):
                        continue
                    if contains_needle and contains_needle not in summary_low:
                        continue
                collected.append(ev)
                if len(collected) >= target_limit:
                    break

            page_token = result.get('nextPageToken')
            if not page_token or len(collected) >= target_limit:
                break

        return collected

    def delete_calendar_events_matching(
        self,
        *,
        query: Optional[str] = None,
        summary_contains: Optional[str] = None,
        summary_prefix: Optional[str] = None,
        time_min: Optional[datetime] = None,
        time_max: Optional[datetime] = None,
        single_events: bool = True,
        delete_series: bool = False,
        dry_run: bool = False,
        max_events: int = 500,
    ) -> Dict[str, Any]:
        """Find and delete primary-calendar events matching an explicit filter.

        Requires at least one non-empty filter (``query``, ``summary_contains``,
        or ``summary_prefix``) so an unfiltered wipe is never possible.
        """
        q_clean = str(query or "").strip()
        contains_clean = str(summary_contains or "").strip()
        prefix_clean = str(summary_prefix or "").strip()

        meaningful_filters = [
            f for f in (q_clean, contains_clean, prefix_clean)
            if len(f) >= 2 and f.lower() not in ("*", "all", "everything")
        ]
        if not meaningful_filters:
            raise ValueError(
                "At least one specific filter (query, summary_contains, or summary_prefix "
                "with at least 2 characters) is required for delete_calendar_events_matching."
            )

        cap = max(1, min(int(max_events or 500), 1000))
        api_query = q_clean or prefix_clean or contains_clean

        matched = self.get_calendar_events(
            time_min=time_min,
            time_max=time_max,
            max_results=cap + 1,
            single_events=single_events,
            query=api_query,
            summary_contains=contains_clean or None,
            summary_prefix=prefix_clean or None,
        )
        if matched is None:
            raise RuntimeError(
                str(getattr(self, "last_error", "") or "").strip()
                or "Could not retrieve calendar events."
            )

        has_more = len(matched) > cap
        matched = matched[:cap]

        def _event_start(ev: Dict[str, Any]) -> str:
            start_obj = ev.get("start") or {}
            return str(start_obj.get("dateTime") or start_obj.get("date") or "")

        starts = [s for s in (_event_start(ev) for ev in matched) if s]
        first_start = min(starts) if starts else ""
        last_start = max(starts) if starts else ""
        samples = [
            {
                "id": str(ev.get("id") or ""),
                "summary": str(ev.get("summary") or "No Title"),
                "start": _event_start(ev),
            }
            for ev in matched[:10]
        ]

        # Resolve target IDs; deduplicate master IDs when delete_series=True.
        target_ids: List[str] = []
        seen_ids: set[str] = set()
        for ev in matched:
            raw_id = str(ev.get("id") or "").strip()
            if not raw_id:
                continue
            target_id = raw_id
            if delete_series:
                rec_id = str(ev.get("recurringEventId") or "").strip()
                if rec_id:
                    target_id = rec_id
                else:
                    m = re.match(r"^(.+?)_\d{8}(?:T\d{6}Z)?$", raw_id)
                    if m:
                        target_id = m.group(1)
            if target_id not in seen_ids:
                seen_ids.add(target_id)
                target_ids.append(target_id)

        if dry_run or not target_ids:
            return {
                "dry_run": bool(dry_run),
                "matched": len(matched),
                "target_count": len(target_ids),
                "deleted": 0,
                "failed": 0,
                "has_more": has_more,
                "first_start": first_start,
                "last_start": last_start,
                "samples": samples,
                "errors": [],
            }

        deleted_count = 0
        failed_count = 0
        errors: List[str] = []

        import time

        def _delete_with_backoff(tid: str) -> tuple[bool, str]:
            max_attempts = 4
            for attempt in range(max_attempts):
                ok = (
                    self.delete_calendar_event(tid, delete_series=True)
                    if delete_series
                    else self.delete_calendar_event(tid)
                )
                if ok:
                    return True, ""
                err = str(getattr(self, "last_error", "") or "").strip() or "delete failed"
                err_low = err.lower()
                if "410" in err_low or "resource has been deleted" in err_low or "404" in err_low:
                    return True, ""
                is_rate_limited = (
                    "429" in err_low
                    or "ratelimitexceeded" in err_low
                    or "rate limit" in err_low
                    or ("403" in err_low and "forbidden" in err_low)
                )
                if is_rate_limited and attempt + 1 < max_attempts:
                    time.sleep(min(8.0, 1.0 * (2 ** attempt)))
                    continue
                return False, err
            return False, "delete failed"

        pace_seconds = 0.12 if len(target_ids) > 10 else 0.0
        for idx, tid in enumerate(target_ids):
            if pace_seconds and idx > 0:
                time.sleep(pace_seconds)
            ok, err = _delete_with_backoff(tid)
            if ok:
                deleted_count += 1
            else:
                failed_count += 1
                if len(errors) < 10:
                    errors.append(f"{tid}: {err}")

        return {
            "dry_run": False,
            "matched": len(matched),
            "target_count": len(target_ids),
            "deleted": deleted_count,
            "failed": failed_count,
            "has_more": has_more,
            "first_start": first_start,
            "last_start": last_start,
            "samples": samples,
            "errors": errors,
        }
    
    def get_schedule_tomorrow(self) -> Optional[List[Dict[str, Any]]]:
        """Get schedule for tomorrow"""
        tomorrow = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        time_min = tomorrow
        time_max = tomorrow + timedelta(days=1)
        return self.get_calendar_events(time_min=time_min, time_max=time_max, max_results=50)
    
    def get_schedule_this_week(self) -> Optional[List[Dict[str, Any]]]:
        """Get schedule for this week"""
        today = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        # Get Monday of current week
        days_since_monday = today.weekday()
        monday = today - timedelta(days=days_since_monday)
        next_monday = monday + timedelta(days=7)
        
        return self.get_calendar_events(time_min=monday, time_max=next_monday, max_results=250)
    
    # ==================== Google Docs Methods ====================
    
    def create_doc_from_markdown(self, title: str, markdown_content: str, folder_id: str = "root", preserve_formatting: bool = True) -> Optional[str]:
        """Create Google Doc from markdown content with proper formatting
        
        Args:
            title: Document title
            markdown_content: Markdown content to convert
            folder_id: Google Drive folder ID (default: "root")
            preserve_formatting: If True, preserves headings, bold, lists, etc. If False, uses plain text.
        """
        if not self._ensure_valid_token():
            return None
        
        try:
            # First create empty document
            doc_metadata = {
                'name': title,
                'mimeType': 'application/vnd.google-apps.document',
                'parents': [folder_id]
            }
            
            url = "https://www.googleapis.com/drive/v3/files"
            result = self._make_request('POST', url, json=doc_metadata)
            
            if not result:
                return None
            
            doc_id = result.get('id')
            
            if not preserve_formatting:
                # Simple plain text conversion (original behavior)
                import re
                plain_text = markdown_content
                plain_text = re.sub(r'^#+\s+', '', plain_text, flags=re.MULTILINE)
                plain_text = re.sub(r'\*\*([^*]+)\*\*', r'\1', plain_text)
                plain_text = re.sub(r'\*([^*]+)\*', r'\1', plain_text)
                plain_text = re.sub(r'```[^`]+```', '', plain_text, flags=re.DOTALL)
                plain_text = re.sub(r'`([^`]+)`', r'\1', plain_text)
                plain_text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', plain_text)
                
                return self._insert_plain_text(doc_id, plain_text)
            else:
                # Use formatted conversion with proper styling
                return self._insert_formatted_markdown(doc_id, markdown_content)
            
        except Exception as e:
            logger.error(f"Failed to create doc from markdown: {e}", exc_info=True)
            return None
    
    def _insert_plain_text(self, doc_id: str, plain_text: str) -> Optional[str]:
        """Insert plain text into Google Doc"""
        try:
            docs_url = f"https://docs.googleapis.com/v1/documents/{doc_id}"
            doc_info = self._make_request('GET', docs_url)
            
            if not doc_info:
                self.last_error = self.last_error or f"Document {doc_id} was created, but reading it to insert content failed."
                return None
            
            body_end_index = 1
            if 'body' in doc_info and 'content' in doc_info['body']:
                for element in doc_info['body']['content']:
                    if 'endIndex' in element:
                        body_end_index = max(body_end_index, element['endIndex'])
            
            batch_update_url = f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate"
            requests_list = []
            
            if body_end_index > 2:
                delete_end = max(2, body_end_index - 1)
                if delete_end > 1:
                    requests_list.append({
                        'deleteContentRange': {
                            'range': {
                                'startIndex': 1,
                                'endIndex': delete_end
                            }
                        }
                    })
            
            if plain_text and plain_text.strip():
                requests_list.append({
                    'insertText': {
                        'location': {'index': 1},
                        'text': plain_text
                    }
                })
            
            if requests_list:
                requests_data = {'requests': requests_list}
                update_result = self._make_request('POST', batch_update_url, json=requests_data)
            else:
                logger.warning(f"No content to insert into document {doc_id}")
                update_result = None
            
            if not update_result:
                logger.warning(f"Document {doc_id} created but content insertion failed. Document may be empty.")
                self.last_error = self.last_error or f"Document {doc_id} was created, but inserting plain text content failed."
                return None
            
            return doc_id
        except Exception as e:
            logger.error(f"Failed to insert plain text: {e}", exc_info=True)
            self.last_error = f"Document {doc_id} was created, but inserting plain text failed: {e}"
            return None
    
    def _insert_formatted_markdown(self, doc_id: str, markdown_content: str) -> Optional[str]:
        """Insert formatted markdown into Google Doc with proper styling"""
        import re
        
        try:
            docs_url = f"https://docs.googleapis.com/v1/documents/{doc_id}"
            doc_info = self._make_request('GET', docs_url)
            
            if not doc_info:
                self.last_error = self.last_error or f"Document {doc_id} was created, but reading it to insert content failed."
                return None
            
            body_end_index = 1
            if 'body' in doc_info and 'content' in doc_info['body']:
                for element in doc_info['body']['content']:
                    if 'endIndex' in element:
                        body_end_index = max(body_end_index, element['endIndex'])
            
            batch_update_url = f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate"
            requests_list = []
            
            # Delete default content
            if body_end_index > 2:
                delete_end = max(2, body_end_index - 1)
                if delete_end > 1:
                    requests_list.append({
                        'deleteContentRange': {
                            'range': {
                                'startIndex': 1,
                                'endIndex': delete_end
                            }
                        }
                    })
            
            # Parse markdown and create formatted requests
            lines = markdown_content.split('\n')
            current_index = 1
            
            i = 0
            while i < len(lines):
                line = lines[i]
                stripped = line.strip()
                
                # Headings
                if stripped.startswith('#'):
                    level = len(stripped) - len(stripped.lstrip('#'))
                    text = stripped.lstrip('#').strip()
                    if text:
                        heading_size_map = {1: 20, 2: 18, 3: 16, 4: 14, 5: 12, 6: 11}
                        heading_size = heading_size_map.get(min(level, 6), 11)
                        
                        requests_list.append({
                            'insertText': {
                                'location': {'index': current_index},
                                'text': text + '\n'
                            }
                        })
                        # Apply heading style
                        end_index = current_index + len(text) + 1
                        requests_list.append({
                            'updateParagraphStyle': {
                                'range': {
                                    'startIndex': current_index,
                                    'endIndex': end_index
                                },
                                'paragraphStyle': {
                                    'namedStyleType': f'HEADING_{min(level, 6)}'
                                },
                                'fields': 'namedStyleType'
                            }
                        })
                        current_index = end_index
                
                # Horizontal rules
                elif stripped in ['---', '***', '___']:
                    requests_list.append({
                        'insertText': {
                            'location': {'index': current_index},
                            'text': '\n'
                        }
                    })
                    current_index += 1
                
                # Unordered lists
                elif stripped.startswith('- ') or stripped.startswith('* '):
                    text = stripped[2:].strip()
                    if text:
                        # Remove bold/italic markers for now (can enhance later)
                        text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
                        text = re.sub(r'\*([^*]+)\*', r'\1', text)
                        
                        requests_list.append({
                            'insertText': {
                                'location': {'index': current_index},
                                'text': '• ' + text + '\n'
                            }
                        })
                        current_index += len('• ' + text + '\n')
                
                # Bold text (inline)
                elif '**' in stripped or '__' in stripped:
                    # Simple approach: insert text and apply bold formatting
                    text = stripped
                    # Replace markdown bold with plain text for now
                    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
                    text = re.sub(r'__([^_]+)__', r'\1', text)
                    
                    if text:
                        requests_list.append({
                            'insertText': {
                                'location': {'index': current_index},
                                'text': text + '\n'
                            }
                        })
                        current_index += len(text + '\n')
                
                # Regular paragraph
                elif stripped:
                    # Remove markdown formatting
                    text = stripped
                    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
                    text = re.sub(r'\*([^*]+)\*', r'\1', text)
                    text = re.sub(r'`([^`]+)`', r'\1', text)
                    text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)
                    
                    if text:
                        requests_list.append({
                            'insertText': {
                                'location': {'index': current_index},
                                'text': text + '\n'
                            }
                        })
                        current_index += len(text + '\n')
                
                # Empty line
                else:
                    requests_list.append({
                        'insertText': {
                            'location': {'index': current_index},
                            'text': '\n'
                        }
                    })
                    current_index += 1
                
                i += 1
            
            if requests_list:
                requests_data = {'requests': requests_list}
                update_result = self._make_request('POST', batch_update_url, json=requests_data)
            else:
                logger.warning(f"No content to insert into document {doc_id}")
                update_result = None
            
            if not update_result:
                logger.warning(f"Document {doc_id} created but content insertion failed. Document may be empty.")
                self.last_error = self.last_error or f"Document {doc_id} was created, but inserting formatted markdown failed."
                return None
            
            return doc_id
        except Exception as e:
            logger.error(f"Failed to insert formatted markdown: {e}", exc_info=True)
            self.last_error = f"Document {doc_id} was created, but inserting formatted markdown failed: {e}"
            return None
    
    def _markdown_to_html(self, markdown: str) -> str:
        """Convert markdown to HTML for Google Docs"""
        import re
        
        html = markdown
        
        # Headers
        html = re.sub(r'^### (.*)$', r'<h3>\1</h3>', html, flags=re.MULTILINE)
        html = re.sub(r'^## (.*)$', r'<h2>\1</h2>', html, flags=re.MULTILINE)
        html = re.sub(r'^# (.*)$', r'<h1>\1</h1>', html, flags=re.MULTILINE)
        
        # Bold
        html = re.sub(r'\*\*(.*?)\*\*', r'<b>\1</b>', html)
        
        # Italic
        html = re.sub(r'\*(.*?)\*', r'<i>\1</i>', html)
        
        # Code blocks
        html = re.sub(r'```([^`]+)```', r'<pre>\1</pre>', html, flags=re.DOTALL)
        html = re.sub(r'`([^`]+)`', r'<code>\1</code>', html)
        
        # Links
        html = re.sub(r'\[([^\]]+)\]\(([^\)]+)\)', r'<a href="\2">\1</a>', html)
        
        # Line breaks
        html = html.replace('\n\n', '</p><p>')
        html = '<p>' + html + '</p>'
        
        return html
