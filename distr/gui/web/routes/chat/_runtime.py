"""Shared runtime helpers and monkeypatch-safe lookups for chat routes."""
from __future__ import annotations

import logging
import sys

from distr.core.db import get_session as _default_get_session
from distr.core.chat_sidebar import validate_chat_skin as _default_validate_chat_skin
from distr.core.settings import load_settings_from_db as _default_load_settings_from_db
from distr.core.workflow.development_threads import is_development_thread as _default_is_development_thread

logger = logging.getLogger("distr.gui.web.routes.chat")


def chat_mod():
    return sys.modules.get("distr.gui.web.routes.chat")


def chat_attr(name: str, default):
    mod = chat_mod()
    return getattr(mod, name, default) if mod is not None else default


def get_session():
    return chat_attr("get_session", _default_get_session)()


def load_settings_from_db():
    return chat_attr("load_settings_from_db", _default_load_settings_from_db)()


def is_development_thread(*args, **kwargs):
    return chat_attr("is_development_thread", _default_is_development_thread)(*args, **kwargs)


def validate_chat_skin(*args, **kwargs):
    return chat_attr("validate_chat_skin", _default_validate_chat_skin)(*args, **kwargs)
