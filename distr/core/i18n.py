"""Internationalization (i18n) and remote-layout helpers for DecisionsAI.

Supports four primary languages:
- ``en``: English (LTR, default)
- ``es``: Spanish / Español (LTR)
- ``fr``: French / Français (LTR)
- ``ar``: Arabic / العربية (RTL)
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DEFAULT_LANGUAGE = "en"
DEFAULT_REMOTE_CONTROLS_SIDE = "right"
VALID_REMOTE_CONTROLS_SIDES = ("left", "right")

SUPPORTED_LANGUAGES: Dict[str, Dict[str, str]] = {
    "en": {
        "code": "en",
        "name": "English",
        "native_name": "English",
        "dir": "ltr",
        "bcp47": "en-US",
    },
    "es": {
        "code": "es",
        "name": "Spanish",
        "native_name": "Español",
        "dir": "ltr",
        "bcp47": "es-ES",
    },
    "fr": {
        "code": "fr",
        "name": "French",
        "native_name": "Français",
        "dir": "ltr",
        "bcp47": "fr-FR",
    },
    "ar": {
        "code": "ar",
        "name": "Arabic",
        "native_name": "العربية",
        "dir": "rtl",
        "bcp47": "ar-SA",
    },
}

SUPPORTED_LANGUAGE_CODES: tuple[str, ...] = tuple(SUPPORTED_LANGUAGES.keys())

# Keyed translation catalog for DecisionsAI Web UI & Web API.
CATALOG: Dict[str, Dict[str, str]] = {
    "en": {
        # Navigation
        "nav.agents": "Agents",
        "nav.actions": "Actions",
        "nav.snippets": "Snippets",
        "nav.development": "Development",
        "nav.calendar": "Calendar",
        "nav.website": "Website",
        "nav.docs": "Docs",
        "nav.settings": "Settings",
        # Settings tabs
        "settings.title": "Settings",
        "settings.tab.general": "General & Audio",
        "settings.tab.skins": "Skins",
        "settings.tab.audio": "Audio",
        "settings.tab.thirdparty": "Third Party Vendors",
        "settings.tab.llms": "LLMs",
        "settings.tab.shortcuts": "Shortcuts",
        "settings.tab.mcp": "MCP",
        "settings.tab.initiative": "Initiative",
        "settings.tab.monk": "Monk Mode",
        "settings.tab.advanced": "Advanced",
        "settings.tab.logs": "Activity Logs",
        "settings.tab.downloads": "Downloads",
        # Language & Remote settings
        "settings.language.section": "Language & Remote Layout",
        "settings.language.label": "Language",
        "settings.language.desc": "Switch the interface, API messages, and assistant language (Arabic enables RTL layout).",
        "settings.remote_side.label": "Remote Controls Position",
        "settings.remote_side.desc": "Place Snippets, Agent, and Dictation buttons on the right or left of the Remote app (the zoom slider flips to the opposite side in real time).",
        "settings.remote_side.left": "Left",
        "settings.remote_side.right": "Right",
        "settings.remote_side.saved": "Remote controls position updated",
        "settings.language.saved": "Language updated",
        # Common UI controls
        "common.save": "Save",
        "common.save_settings": "Save Settings",
        "common.cancel": "Cancel",
        "common.close": "Close",
        "common.delete": "Delete",
        "common.edit": "Edit",
        "common.add": "Add",
        "common.create": "Create",
        "common.search": "Search",
        "common.loading": "Loading...",
        "common.saving": "Saving...",
        "common.saved": "Saved",
        "common.error": "Error",
        "common.enabled": "Enabled",
        "common.disabled": "Disabled",
        "common.reset": "Reset",
        "common.refresh": "Refresh",
        "common.send": "Send",
        "common.copy": "Copy",
        # Pages & sections
        "page.agents": "Agents",
        "page.actions": "Actions",
        "page.snippets": "Snippets",
        "page.development": "Development",
        "page.calendar": "Calendar",
        "page.workflows": "Workflows",
        "page.automations": "Automations",
        "page.projects": "Projects",
        "page.docs": "Documentation",
        "page.skills": "Skills",
        # API responses
        "api.settings_saved": "Settings saved and oracle updated",
        "api.voice_saved": "Voice selection saved",
        "api.preferences_saved": "Preferences saved",
        "api.invalid_language": "Unsupported language code",
        "api.invalid_remote_side": "Remote controls side must be 'left' or 'right'",
    },
    "es": {
        "nav.agents": "Agentes",
        "nav.actions": "Acciones",
        "nav.snippets": "Fragmentos",
        "nav.development": "Desarrollo",
        "nav.calendar": "Calendario",
        "nav.website": "Sitio web",
        "nav.docs": "Documentación",
        "nav.settings": "Configuración",
        "settings.title": "Configuración",
        "settings.tab.general": "General",
        "settings.tab.skins": "Aspectos",
        "settings.tab.audio": "Audio",
        "settings.tab.thirdparty": "Terceros",
        "settings.tab.llms": "Modelos LLM",
        "settings.tab.shortcuts": "Atajos",
        "settings.tab.mcp": "MCP",
        "settings.tab.initiative": "Iniciativa",
        "settings.tab.monk": "Monk",
        "settings.tab.advanced": "Avanzado",
        "settings.tab.logs": "Registros",
        "settings.tab.downloads": "Descargas",
        "settings.language.section": "Idioma y diseño remoto",
        "settings.language.label": "Idioma",
        "settings.language.desc": "Cambia el idioma de la interfaz, la API y el asistente (el árabe activa el diseño RTL).",
        "settings.remote_side.label": "Posición de controles remotos",
        "settings.remote_side.desc": "Coloca los botones de Fragmentos, Agente y Dictado a la derecha o izquierda en la app remota (el control de zoom cambia al lado opuesto en tiempo real).",
        "settings.remote_side.left": "Izquierda",
        "settings.remote_side.right": "Derecha",
        "settings.remote_side.saved": "Posición de controles remotos actualizada",
        "settings.language.saved": "Idioma actualizado",
        "common.save": "Guardar",
        "common.save_settings": "Guardar configuración",
        "common.cancel": "Cancelar",
        "common.close": "Cerrar",
        "common.delete": "Eliminar",
        "common.edit": "Editar",
        "common.add": "Añadir",
        "common.create": "Crear",
        "common.search": "Buscar",
        "common.loading": "Cargando...",
        "common.saving": "Guardando...",
        "common.saved": "Guardado",
        "common.error": "Error",
        "common.enabled": "Activado",
        "common.disabled": "Desactivado",
        "common.reset": "Restablecer",
        "common.refresh": "Actualizar",
        "common.send": "Enviar",
        "common.copy": "Copiar",
        "page.agents": "Agentes",
        "page.actions": "Acciones",
        "page.snippets": "Fragmentos",
        "page.development": "Desarrollo",
        "page.calendar": "Calendario",
        "page.workflows": "Flujos de trabajo",
        "page.automations": "Automatizaciones",
        "page.projects": "Proyectos",
        "page.docs": "Documentación",
        "page.skills": "Habilidades",
        "api.settings_saved": "Configuración guardada y oráculo actualizado",
        "api.voice_saved": "Selección de voz guardada",
        "api.preferences_saved": "Preferencias guardadas",
        "api.invalid_language": "Código de idioma no compatible",
        "api.invalid_remote_side": "La posición de los controles remotos debe ser 'left' o 'right'",
    },
    "fr": {
        "nav.agents": "Agents",
        "nav.actions": "Actions",
        "nav.snippets": "Extraits",
        "nav.development": "Développement",
        "nav.calendar": "Calendrier",
        "nav.website": "Site web",
        "nav.docs": "Documentation",
        "nav.settings": "Paramètres",
        "settings.title": "Paramètres",
        "settings.tab.general": "Général",
        "settings.tab.skins": "Apparences",
        "settings.tab.audio": "Audio",
        "settings.tab.thirdparty": "Services tiers",
        "settings.tab.llms": "Modèles LLM",
        "settings.tab.shortcuts": "Raccourcis",
        "settings.tab.mcp": "MCP",
        "settings.tab.initiative": "Initiative",
        "settings.tab.monk": "Monk",
        "settings.tab.advanced": "Avancé",
        "settings.tab.logs": "Journaux",
        "settings.tab.downloads": "Téléchargements",
        "settings.language.section": "Langue et disposition distante",
        "settings.language.label": "Langue",
        "settings.language.desc": "Change la langue de l'interface, de l'API et de l'assistant (l'arabe active la disposition RTL).",
        "settings.remote_side.label": "Position des contrôles distants",
        "settings.remote_side.desc": "Place les boutons Extraits, Agent et Dictée à droite ou à gauche dans l'application distante (le curseur de zoom bascule du côté opposé en temps réel).",
        "settings.remote_side.left": "Gauche",
        "settings.remote_side.right": "Droite",
        "settings.remote_side.saved": "Position des contrôles distants mise à jour",
        "settings.language.saved": "Langue mise à jour",
        "common.save": "Enregistrer",
        "common.save_settings": "Enregistrer les paramètres",
        "common.cancel": "Annuler",
        "common.close": "Fermer",
        "common.delete": "Supprimer",
        "common.edit": "Modifier",
        "common.add": "Ajouter",
        "common.create": "Créer",
        "common.search": "Rechercher",
        "common.loading": "Chargement...",
        "common.saving": "Enregistrement...",
        "common.saved": "Enregistré",
        "common.error": "Erreur",
        "common.enabled": "Activé",
        "common.disabled": "Désactivé",
        "common.reset": "Réinitialiser",
        "common.refresh": "Actualiser",
        "common.send": "Envoyer",
        "common.copy": "Copier",
        "page.agents": "Agents",
        "page.actions": "Actions",
        "page.snippets": "Extraits",
        "page.development": "Développement",
        "page.calendar": "Calendrier",
        "page.workflows": "Flux de travail",
        "page.automations": "Automatisations",
        "page.projects": "Projets",
        "page.docs": "Documentation",
        "page.skills": "Compétences",
        "api.settings_saved": "Paramètres enregistrés et oracle mis à jour",
        "api.voice_saved": "Sélection de voix enregistrée",
        "api.preferences_saved": "Préférences enregistrées",
        "api.invalid_language": "Code de langue non pris en charge",
        "api.invalid_remote_side": "La position des contrôles distants doit être 'left' ou 'right'",
    },
    "ar": {
        "nav.agents": "الوكلاء",
        "nav.actions": "الإجراءات",
        "nav.snippets": "المقتطفات",
        "nav.development": "التطوير",
        "nav.calendar": "التقويم",
        "nav.website": "الموقع",
        "nav.docs": "التوثيق",
        "nav.settings": "الإعدادات",
        "settings.title": "الإعدادات",
        "settings.tab.general": "عام",
        "settings.tab.skins": "المظاهر",
        "settings.tab.audio": "الصوت",
        "settings.tab.thirdparty": "جهات خارجية",
        "settings.tab.llms": "النماذج اللغوية",
        "settings.tab.shortcuts": "الاختصارات",
        "settings.tab.mcp": "MCP",
        "settings.tab.initiative": "المبادرة",
        "settings.tab.monk": "Monk",
        "settings.tab.advanced": "متقدم",
        "settings.tab.logs": "السجلات",
        "settings.tab.downloads": "التنزيلات",
        "settings.language.section": "اللغة وتخطيط التطبيق البعيد",
        "settings.language.label": "اللغة",
        "settings.language.desc": "تبديل لغة الواجهة وواجهة البرمجة والمساعد (العربية تفعّل الاتجاه من اليمين إلى اليسار).",
        "settings.remote_side.label": "موضع أزرار التحكم البعيد",
        "settings.remote_side.desc": "ضع أزرار المقتطفات والوكيل والإملاء على اليمين أو اليسار في التطبيق البعيد (ينقلب شريط التكبير إلى الجهة المقابلة فورياً).",
        "settings.remote_side.left": "يسار",
        "settings.remote_side.right": "يمين",
        "settings.remote_side.saved": "تم تحديث موضع أزرار التحكم البعيد",
        "settings.language.saved": "تم تحديث اللغة",
        "common.save": "حفظ",
        "common.save_settings": "حفظ الإعدادات",
        "common.cancel": "إلغاء",
        "common.close": "إغلاق",
        "common.delete": "حذف",
        "common.edit": "تعديل",
        "common.add": "إضافة",
        "common.create": "إنشاء",
        "common.search": "بحث",
        "common.loading": "جارٍ التحميل...",
        "common.saving": "جارٍ الحفظ...",
        "common.saved": "تم الحفظ",
        "common.error": "خطأ",
        "common.enabled": "مفعّل",
        "common.disabled": "معطّل",
        "common.reset": "إعادة تعيين",
        "common.refresh": "تحديث",
        "common.send": "إرسال",
        "common.copy": "نسخ",
        "page.agents": "الوكلاء",
        "page.actions": "الإجراءات",
        "page.snippets": "المقتطفات",
        "page.development": "التطوير",
        "page.calendar": "التقويم",
        "page.workflows": "سير العمل",
        "page.automations": "الأتمتة",
        "page.projects": "المشاريع",
        "page.docs": "التوثيق",
        "page.skills": "المهارات",
        "api.settings_saved": "تم حفظ الإعدادات وتحديث المساعد",
        "api.voice_saved": "تم حفظ اختيار الصوت",
        "api.preferences_saved": "تم حفظ التفضيلات",
        "api.invalid_language": "رمز اللغة غير مدعوم",
        "api.invalid_remote_side": "يجب أن يكون موضع التحكم البعيد 'left' أو 'right'",
    },
}

# Exact English phrase -> localized phrase table for automatic DOM text translation
# across existing templates that don't yet carry explicit data-i18n keys.
PHRASE_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "es": {
        "General Settings": "Configuración general",
        "Startup & Behavior": "Inicio y comportamiento",
        "Voice Settings": "Configuración de voz",
        "Voice Provider": "Proveedor de voz",
        "Playback Speed": "Velocidad de reproducción",
        "Speech Volume": "Volumen de voz",
        "Save General Settings": "Guardar configuración general",
        "New Chat": "Nuevo chat",
        "New Agent": "Nuevo agente",
        "Add Action": "Añadir acción",
        "Add Snippet": "Añadir fragmento",
        "New Snippet": "Nuevo fragmento",
        "No snippets yet": "Aún no hay fragmentos",
        "No actions yet": "Aún no hay acciones",
        "Ticket Boards": "Tableros de tickets",
        "Incoming": "Entrantes",
        "Reports": "Informes",
        "Plan": "Plan",
        "Workflows": "Flujos de trabajo",
        "Automations": "Automatizaciones",
        "Projects": "Proyectos",
        "Chats": "Chats",
        "Online": "En línea",
        "Offline": "Sin conexión",
        "Connected": "Conectado",
        "Disconnected": "Desconectado",
    },
    "fr": {
        "General Settings": "Paramètres généraux",
        "Startup & Behavior": "Démarrage et comportement",
        "Voice Settings": "Paramètres vocaux",
        "Voice Provider": "Fournisseur vocal",
        "Playback Speed": "Vitesse de lecture",
        "Speech Volume": "Volume vocal",
        "Save General Settings": "Enregistrer les paramètres généraux",
        "New Chat": "Nouvelle discussion",
        "New Agent": "Nouvel agent",
        "Add Action": "Ajouter une action",
        "Add Snippet": "Ajouter un extrait",
        "New Snippet": "Nouvel extrait",
        "No snippets yet": "Aucun extrait pour le moment",
        "No actions yet": "Aucune action pour le moment",
        "Ticket Boards": "Tableaux de tickets",
        "Incoming": "Entrants",
        "Reports": "Rapports",
        "Plan": "Plan",
        "Workflows": "Flux de travail",
        "Automations": "Automatisations",
        "Projects": "Projets",
        "Chats": "Discussions",
        "Online": "En ligne",
        "Offline": "Hors ligne",
        "Connected": "Connecté",
        "Disconnected": "Déconnecté",
    },
    "ar": {
        "General Settings": "الإعدادات العامة",
        "Startup & Behavior": "بدء التشغيل والسلوك",
        "Voice Settings": "إعدادات الصوت",
        "Voice Provider": "مزود الصوت",
        "Playback Speed": "سرعة التشغيل",
        "Speech Volume": "مستوى الصوت",
        "Save General Settings": "حفظ الإعدادات العامة",
        "New Chat": "محادثة جديدة",
        "New Agent": "وكيل جديد",
        "Add Action": "إضافة إجراء",
        "Add Snippet": "إضافة مقتطف",
        "New Snippet": "مقتطف جديد",
        "No snippets yet": "لا توجد مقتطفات بعد",
        "No actions yet": "لا توجد إجراءات بعد",
        "Ticket Boards": "لوحات التذاكر",
        "Incoming": "الوارد",
        "Reports": "التقارير",
        "Plan": "الخطة",
        "Workflows": "سير العمل",
        "Automations": "الأتمتة",
        "Projects": "المشاريع",
        "Chats": "المحادثات",
        "Online": "متصل",
        "Offline": "غير متصل",
        "Connected": "متصل",
        "Disconnected": "غير متصل",
    },
}


def normalize_language(value: Optional[str]) -> str:
    """Normalize a language code or Accept-Language header to a supported code."""
    if not value:
        return DEFAULT_LANGUAGE
    raw = str(value).strip().lower()
    if not raw:
        return DEFAULT_LANGUAGE
    # Handle Accept-Language headers like "es-ES,es;q=0.9,en;q=0.8"
    for part in raw.split(","):
        token = part.split(";")[0].strip()
        if not token:
            continue
        primary = token.split("-")[0].split("_")[0]
        if primary in SUPPORTED_LANGUAGES:
            return primary
    return DEFAULT_LANGUAGE


def normalize_remote_controls_side(value: Optional[str]) -> str:
    """Normalize remote controls side to 'left' or 'right' (default 'right')."""
    raw = str(value or "").strip().lower()
    if raw in VALID_REMOTE_CONTROLS_SIDES:
        return raw
    return DEFAULT_REMOTE_CONTROLS_SIDE


def get_ui_language() -> str:
    """Return the persisted UI/profile language from DecisionsAI settings."""
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        return normalize_language(settings.get("ui_language"))
    except Exception:
        return DEFAULT_LANGUAGE


def get_ui_direction(lang: Optional[str] = None) -> str:
    """Return 'rtl' or 'ltr' for the given (or current) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    return SUPPORTED_LANGUAGES[code]["dir"]


def get_remote_controls_side() -> str:
    """Return the persisted remote controls side ('right' default, or 'left')."""
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        return normalize_remote_controls_side(settings.get("remote_controls_side"))
    except Exception:
        return DEFAULT_REMOTE_CONTROLS_SIDE


def resolve_request_language(request: Any = None) -> str:
    """Resolve active language for an HTTP request: query > header > saved profile."""
    if request is not None:
        try:
            q_lang = request.query_params.get("lang") if hasattr(request, "query_params") else None
            if q_lang:
                return normalize_language(q_lang)
        except Exception:
            pass
    saved = get_ui_language()
    if saved != DEFAULT_LANGUAGE:
        return saved
    if request is not None:
        try:
            header = request.headers.get("accept-language") if hasattr(request, "headers") else None
            if header:
                return normalize_language(header)
        except Exception:
            pass
    return saved


def translate(key: str, lang: Optional[str] = None, default: Optional[str] = None, **kwargs: Any) -> str:
    """Translate a catalog key for the given (or active) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    text = CATALOG.get(code, {}).get(key)
    if text is None:
        text = CATALOG[DEFAULT_LANGUAGE].get(key)
    if text is None:
        text = default if default is not None else key
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def get_catalog(lang: Optional[str] = None) -> Dict[str, Any]:
    """Return the full client i18n payload for the given (or active) language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    messages = dict(CATALOG[DEFAULT_LANGUAGE])
    messages.update(CATALOG.get(code, {}))
    phrases: Dict[str, str] = {}
    if code != DEFAULT_LANGUAGE:
        # Include English catalog values as automatic phrase fallbacks too
        for k, en_val in CATALOG[DEFAULT_LANGUAGE].items():
            loc_val = messages.get(k)
            if loc_val and loc_val != en_val:
                phrases[en_val] = loc_val
        phrases.update(PHRASE_TRANSLATIONS.get(code, {}))
    return {
        "language": code,
        "dir": SUPPORTED_LANGUAGES[code]["dir"],
        "meta": SUPPORTED_LANGUAGES[code],
        "languages": list(SUPPORTED_LANGUAGES.values()),
        "messages": messages,
        "phrases": phrases,
    }


def list_supported_languages() -> List[Dict[str, str]]:
    """Return ordered metadata for all supported languages."""
    return list(SUPPORTED_LANGUAGES.values())


def llm_language_instruction(lang: Optional[str] = None) -> str:
    """Return a concise LLM system-prompt instruction for the selected language."""
    code = normalize_language(lang) if lang is not None else get_ui_language()
    if code == DEFAULT_LANGUAGE:
        return ""
    meta = SUPPORTED_LANGUAGES[code]
    return (
        f"Language preference: The user's interface language is {meta['name']} ({meta['native_name']}). "
        f"Respond naturally in {meta['name']} by default unless the user explicitly asks or writes in another language. "
        "Keep code, file paths, commands, and technical identifiers unchanged."
    )


def get_stt_language_code(lang: Optional[str] = None) -> str:
    """Return the ISO-639-1 language code for STT/TTS hints."""
    return normalize_language(lang) if lang is not None else get_ui_language()
