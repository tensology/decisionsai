"""Root pytest hooks for the whole ``tests/`` tree.

Headless CI often lacks PySide6. Stub minimal Qt *before* ``distr.core.signals`` can
import, and stub ``distr.core.settings`` before code paths that pull GUI deps.

Cost: a few ``sys.modules`` assignments once per pytest process (negligible).
"""

from __future__ import annotations

import os
# Set before native imports; launch with scripts/run_tests.sh to unify dyld loads.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("KMP_INIT_AT_FORK", "FALSE")
# Tests must never initialize Cocoa, even if the parent selected that plugin.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

import multiprocessing
if __import__("sys").platform == "darwin":
    multiprocessing.set_start_method("spawn", force=True)

import sys
import sysconfig
from pathlib import Path
if sys.platform == "darwin":
    _omp_dir = Path(sysconfig.get_path("platlib")) / "sklearn" / ".dylibs"
    if (_omp_dir / "libomp.dylib").is_file():
        # Child interpreters must also select one runtime before native imports.
        _dyld_paths = os.environ.get("DYLD_LIBRARY_PATH", "").split(os.pathsep)
        os.environ["DYLD_LIBRARY_PATH"] = os.pathsep.join(
            [str(_omp_dir), *(p for p in _dyld_paths if p and p != str(_omp_dir))]
        )
import tempfile
import types
from unittest.mock import MagicMock

import pytest

if not ((3, 12, 8) <= tuple(sys.version_info[:3]) < (3, 13, 0)):
    pytest.exit(
        "DecisionsAI tests require Python 3.12.8 or newer within the 3.12 series; "
        f"found {sys.version.split()[0]}. Activate the DecisionsAI environment first.",
        returncode=4,
    )

# Changing the environment and wrapping sqlite3.connect cannot retarget an
# engine or pooled connection that application code already initialized.
_preloaded_storage = sorted(
    name for name in sys.modules
    if name == "distr.core.paths" or name == "distr.core.db" or name.startswith("distr.core.db.")
)
if _preloaded_storage:
    pytest.exit(
        "DecisionsAI storage was imported before test isolation. "
        "Start pytest in a fresh process before importing application storage. "
        f"Preloaded modules: {', '.join(_preloaded_storage)}",
        returncode=4,
    )

class _LiveStorageGuard:
    """Audit before Python file/SQLite access, including already-imported aliases."""

    def __init__(self, database, home_data):
        self.database = os.path.realpath(database)
        self.home_data = os.path.realpath(home_data)
        self.violations = []
        self.enabled = True

    def check(self, value):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return
        value = os.fsdecode(value)
        if value.startswith("file:"):
            from urllib.parse import unquote, urlsplit

            value = unquote(urlsplit(value).path)
        path = os.path.realpath(os.path.expanduser(value))
        if (
            path == self.database
            or path.startswith(self.database + "-")  # SQLite WAL/SHM/journal
            or path == self.home_data
            or path.startswith(self.home_data + os.sep)
        ):
            message = f"Test attempted live Decisions storage access: {path}"
            self.violations.append(message)
            pytest.fail(message, pytrace=False)

    def __call__(self, event, args):
        if not self.enabled:
            return
        if event in {
            "open", "sqlite3.connect", "os.listdir", "os.scandir", "os.mkdir",
            "os.remove", "os.rmdir", "os.chmod", "os.chown", "os.truncate",
            "os.utime", "os.chdir",
        }:
            self.check(args[0])
        elif event in {"os.rename", "os.link"}:
            self.check(args[0])
            self.check(args[1])
        elif event == "os.symlink":
            self.check(args[1])
        elif event == "subprocess.Popen":
            env = args[3] if args[3] is not None else os.environ
            if env.get("HOME"):
                self.check(os.path.join(env["HOME"], ".decisions"))
            if env.get("DECISIONS_DB_DIR"):
                self.check(os.path.join(env["DECISIONS_DB_DIR"], "settings.db"))
            if isinstance(args[1], (list, tuple)):
                for argument in args[1]:
                    self.check(argument)

    def authorize_sqlite(self, action, filename, *unused):
        # ATTACH opens files inside SQLite without a Python `open` event.
        import sqlite3

        if self.enabled and action == sqlite3.SQLITE_ATTACH:
            if filename is None:
                self.violations.append("Test attempted SQLite ATTACH with an unresolved storage path")
                return sqlite3.SQLITE_DENY
            try:
                self.check(filename)
            except pytest.fail.Exception:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK


# Install during conftest import, before collection can import application code.
# Protect Alex's home even when the launcher already redirected HOME.
_live_storage_guard = _LiveStorageGuard(
    Path(__file__).resolve().parents[1] / "db" / "settings.db",
    "~/.decisions",
)
sys.addaudithook(_live_storage_guard)
# shortcut: child processes inherit temporary paths, not Python audit hooks;
# commands that hardcode storage internally still need OS-level isolation.

import sqlite3

_sqlite_connect = sqlite3.connect


def _guarded_sqlite_connect(*args, **kwargs):
    connection = _sqlite_connect(*args, **kwargs)
    connection.set_authorizer(_live_storage_guard.authorize_sqlite)
    return connection


sqlite3.connect = sqlite3.dbapi2.connect = _guarded_sqlite_connect

# Preserve the real user Playwright browser cache before isolating HOME so
# Playwright tests can launch the already-installed Chromium binary.
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    _real_home = Path.home()
    for _pw_cache in (
        _real_home / "Library" / "Caches" / "ms-playwright",
        _real_home / ".cache" / "ms-playwright",
    ):
        if _pw_cache.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_pw_cache)
            break

_test_directory = tempfile.TemporaryDirectory(prefix="decisions-tests-")
for _test_subdir in ("db", "data", "home", "models", "evidence", "logs", "token"):
    os.makedirs(os.path.join(_test_directory.name, _test_subdir))
# Inherited launcher settings must not select production. Set before paths/db
# imports cache their constants and construct the shared SQLAlchemy engine.
for _variable, _subdir in {
    "HOME": "home", "DECISIONS_DB_DIR": "db", "DECISIONS_DATA_DIR": "data",
    "DECISIONS_MODELS_DIR": "models", "DECISIONS_EVIDENCE_DIR": "evidence",
    "DECISIONS_SECRETS_DIR": "data/secrets", "DECISIONS_TMP_DIR": "data/tmp",
    "DECISIONS_RECORDINGS_DIR": "data/recordings",
}.items():
    os.environ[_variable] = os.path.join(_test_directory.name, _subdir)
# Agent restart/death log must never hit ~/.decisions/logs from tests.
os.environ["DECISIONS_AGENT_RESTART_LOG"] = os.path.join(
    _test_directory.name, "logs", "agent_death.log",
)
# Lifecycle jsonl is a separate path; isolate it the same way.
os.environ["DECISIONS_LIFECYCLE_LOG"] = os.path.join(
    _test_directory.name, "logs", "runtime_lifecycle.jsonl",
)
os.environ["DECISIONS_TEST_MODE"] = "1"
# If runtime_lifecycle was already imported, retarget the module-level path too.
try:
    from distr.core import runtime_lifecycle as _runtime_lifecycle

    _runtime_lifecycle.LIFECYCLE_LOG = __import__("pathlib").Path(
        os.environ["DECISIONS_LIFECYCLE_LOG"]
    )
except Exception:
    pass
# Tests must never reach the running Decisions app on 127.0.0.1:8765. Without this,
# approval requests (chat_approvals / dev_approvals) posted real Approve/Deny cards
# into Alex's live Chat thread and then waited 15 minutes for a click.
if os.environ.get("DECISIONS_TESTS_ALLOW_LIVE_APP") != "1":
    os.environ["DECISIONS_API_BASE"] = "http://127.0.0.1:9"  # discard port: refused at once
    os.environ.setdefault("DECISIONSAI_INTERNAL_TOKEN_FILE", os.path.join(
        _test_directory.name, "token", "internal_api_token"))
    os.environ.pop("DECISIONSAI_INTERNAL_API_TOKEN", None)
    # Nor Alex's real MemPalace: workflow tests dual-wrote into it and hung on the hub.
    # MemPalace tests opt back in with monkeypatch.setenv(..., "1").
    os.environ.setdefault("DECISIONS_MEMPALACE_MEMORY_BACKEND", "0")


@pytest.fixture(scope="session")
def live_storage_guard():
    return _live_storage_guard


@pytest.fixture(autouse=True)
def _fail_on_live_storage_access():
    """A swallowed failure or background-thread attempt still fails its test."""
    before = len(_live_storage_guard.violations)
    yield
    violations = _live_storage_guard.violations[before:]
    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


@pytest.fixture(scope="module")
def isolated_decisions_storage(tmp_path_factory):
    """Rebind Session itself so previously imported get_session aliases stay safe."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from distr.core import db, paths

    root = tmp_path_factory.mktemp("decisions-storage")
    home = root / "home"
    home.mkdir()
    database = root / "settings.db"
    engine = create_engine(f"sqlite:///{database}", connect_args={"check_same_thread": False})
    db.Base.metadata.create_all(engine)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("HOME", str(home))
            patch.setenv("DECISIONS_DB_DIR", str(root))
            patch.setattr(paths, "DB_DIR", str(root))
            patch.setattr(db, "DB_DIR", str(root))
            patch.setattr(db, "db_path", str(database))
            patch.setattr(db, "engine", engine)
            patch.setattr(db, "Session", sessionmaker(bind=engine, expire_on_commit=False))
            yield root
    finally:
        engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def _isolate_workspace_memory(tmp_path_factory):
    """Fixture workflow IDs can overlap with IDs in the user's workspace."""
    from distr.core.workspace_memory import paths

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(paths, "WORKSPACES_ROOT", tmp_path_factory.mktemp("decisions-workspaces"))
        yield


# ---------------------------------------------------------------------------
# Settings — many tests import code that touches DB-backed settings first.
# ---------------------------------------------------------------------------
if "distr.core.settings" not in sys.modules:
    _settings_stub = MagicMock()
    _settings_stub.load_settings_from_db = MagicMock(return_value={})
    _settings_stub.save_settings_to_db = MagicMock()
    sys.modules["distr.core.settings"] = _settings_stub


_QTCORE_IMPORT_NAMES = (
    "QObject",
    "Signal",
    "Slot",
    "QTimer",
    "QThread",
    "QUrl",
    "QCoreApplication",
    "QMetaObject",
    "Qt",
    "Q_ARG",
    "QByteArray",
)


def _qtcore_complete(mod: object | None) -> bool:
    """Real installs must expose everything Telegram + GUI stubs import at module level."""
    if mod is None:
        return False
    return all(hasattr(mod, name) for name in _QTCORE_IMPORT_NAMES)


def _qtwebsockets_complete() -> bool:
    try:
        import PySide6.QtWebSockets as ws  # noqa: PLC0415
    except ImportError:
        return False
    return hasattr(ws, "QWebSocket")


def _install_pyqt6_stub() -> None:
    """Headless-friendly Qt: enough for ``TelegramWebSocketManager`` import chain."""
    qtcore = types.ModuleType("PySide6.QtCore")
    qtcore._decisions_stub = True

    class QObject:
        """Placeholder QObject base."""

        def __init__(self, parent=None) -> None:
            self._parent = parent

    class _StubSignal:
        """No ``__slots__`` — tests may ``monkeypatch`` ``.emit`` on bound signals."""

        def __init__(self, *type_args) -> None:
            self._slots: list = []

        def connect(self, slot, *args, **kwargs):
            self._slots.append(slot)

        def disconnect(self, slot=None):
            if slot is None:
                self._slots.clear()
            else:
                self._slots = [s for s in self._slots if s is not slot]

        def emit(self, *args):
            for cb in list(self._slots):
                if callable(cb):
                    cb(*args)

    def Signal(*types):
        return _StubSignal(*types)

    def Slot(*types, **kwargs):
        def wrap(fn):
            return fn

        if types and callable(types[0]) and len(types) == 1 and not kwargs:
            return types[0]
        return wrap

    def Property(*args, **kwargs):  # noqa: N802  — Qt naming
        """Minimal decorator so oracle/widgets using ``@Property`` import under stubs."""

        def deco(fn):
            return fn

        if args and callable(args[0]) and len(args) == 1 and not kwargs:
            return args[0]
        return deco

    class QParallelAnimationGroup:
        def __init__(self, *a, **k) -> None:
            pass

    class QPropertyAnimation:
        def __init__(self, *a, **k) -> None:
            pass

    class QEasingCurve:
        def __init__(self, *a, **k) -> None:
            pass

    class QPoint:
        """Minimal QPoint for ``QRect.center()`` used by chat bubble positioning."""

        __slots__ = ("_x", "_y")

        def __init__(self, x: int = 0, y: int = 0) -> None:
            self._x, self._y = int(x), int(y)

        def x(self) -> int:
            return self._x

        def y(self) -> int:
            return self._y

    class QRect:
        """Enough geometry for ``ChatBubbleWidget`` clamp tests."""

        __slots__ = ("_x", "_y", "_w", "_h")

        def __init__(self, x: int = 0, y: int = 0, w: int = 0, h: int = 0, *a, **k) -> None:
            self._x, self._y, self._w, self._h = int(x), int(y), int(w), int(h)

        def left(self) -> int:
            return self._x

        def top(self) -> int:
            return self._y

        def right(self) -> int:
            return self._x + self._w - 1 if self._w > 0 else self._x

        def bottom(self) -> int:
            return self._y + self._h - 1 if self._h > 0 else self._y

        def center(self):
            return QPoint(self._x + self._w // 2, self._y + self._h // 2)

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

    class QRectF:
        """Minimal rect for ``ChatBubbleWidget.paintEvent``."""

        __slots__ = ("_x", "_y", "_w", "_h")

        def __init__(self, x=0.0, y=0.0, w=0.0, h=0.0, *a, **k) -> None:
            self._x, self._y = float(x), float(y)
            self._w, self._h = float(w), float(h)

        def adjusted(self, dx1, dy1, dx2, dy2):
            return QRectF(
                self._x + float(dx1),
                self._y + float(dy1),
                self._w - float(dx1) + float(dx2),
                self._h - float(dy1) + float(dy2),
            )

        @property
        def bottom(self):
            return self._y + self._h

    class QSize:
        def __init__(self, *a, **k) -> None:
            pass

    class QPointF:
        def __init__(self, x=0.0, y=0.0, *a, **k) -> None:
            self._x, self._y = float(x), float(y)

    class QTimer:
        def __init__(self, parent=None) -> None:
            self.timeout = MagicMock()

        def setSingleShot(self, _single: bool) -> None:
            pass

        def start(self, *_args, **_kwargs) -> None:
            pass

        def stop(self) -> None:
            pass

        @staticmethod
        def singleShot(_ms: int, _callback) -> None:
            """Headless no-op; scripts/tests patch where timing matters."""

    class QThread:
        def __init__(self, parent=None) -> None:
            pass

        def start(self) -> None:
            pass

        def wait(self, timeout=None) -> bool:
            return True

    class QUrl:
        """Enough for chat/browser tests that inspect schemes without full Qt."""

        def __init__(self, url: str = "") -> None:
            self._url = url or ""

        def scheme(self) -> str:
            u = self._url
            if "://" in u:
                return u.split(":", 1)[0].lower()
            if ":" in u:
                return u.split(":", 1)[0].lower()
            return ""

        def toString(self) -> str:
            return self._url

        def isEmpty(self) -> bool:
            return len(self._url) == 0

    class QCoreApplication:
        _instance = None

        def __init__(self, argv=None) -> None:
            QCoreApplication._instance = self
            self._argv = argv or []

        def quit(self) -> None:
            pass

        def exec(self) -> int:
            return 0

        @staticmethod
        def instance():
            return QCoreApplication._instance

    class Qt:
        """Subset of enums referenced by ``distr.gui.oracle`` and chat tests."""

        class ConnectionType:
            QueuedConnection = 1

        class WidgetAttribute:
            WA_TranslucentBackground = 120
            WA_TransparentForMouseEvents = 121
            WA_ShowWithoutActivating = 98

        class WindowType:
            FramelessWindowHint = 0x00000001
            WindowStaysOnTopHint = 0x00000020
            Tool = 0x00000004

        class PenStyle:
            NoPen = 0
            SolidLine = 1

        class AlignmentFlag:
            AlignCenter = 0x00000084
            AlignLeft = 0x00000001
            AlignTop = 0x00000020

        class TextFlag:
            TextWordWrap = 0x0200

        class AspectRatioMode:
            KeepAspectRatio = 1
            KeepAspectRatioByExpanding = 2

        class TransformationMode:
            SmoothTransformation = 2

        class PenCapStyle:
            RoundCap = 0x00000020

        class PenJoinStyle:
            RoundJoin = 0x00000080

        class MouseButton:
            LeftButton = 1
            RightButton = 2

    class QMetaObject:
        @staticmethod
        def invokeMethod(target, slot_name, connection_type, *qargs) -> bool:
            return False

    def Q_ARG(typ, value):  # noqa: N802
        return None

    class QByteArray(bytes):
        """Enough for isinstance checks; behaves like bytes."""

    qtcore.QObject = QObject
    qtcore.Signal = Signal
    qtcore.Slot = Slot
    qtcore.Property = Property
    qtcore.QParallelAnimationGroup = QParallelAnimationGroup
    qtcore.QPropertyAnimation = QPropertyAnimation
    qtcore.QEasingCurve = QEasingCurve
    qtcore.QRect = QRect
    qtcore.QRectF = QRectF
    qtcore.QSize = QSize
    qtcore.QPointF = QPointF
    qtcore.QTimer = QTimer
    qtcore.QThread = QThread
    qtcore.QUrl = QUrl
    qtcore.QCoreApplication = QCoreApplication
    qtcore.QMetaObject = QMetaObject
    qtcore.Qt = Qt
    qtcore.Q_ARG = Q_ARG
    qtcore.QByteArray = QByteArray
    qtcore.QPoint = QPoint

    pyqt_pkg = types.ModuleType("PySide6")
    pyqt_pkg.__path__ = []
    pyqt_pkg._decisions_stub_pkg = True
    sys.modules["PySide6"] = pyqt_pkg
    sys.modules["PySide6.QtCore"] = qtcore

    qt_widgets = types.ModuleType("PySide6.QtWidgets")

    class QWidget:
        """Headless QWidget with geometry + attributes for ``ChatBubbleWidget`` tests."""

        def __init__(self, parent=None, *args, **kwargs) -> None:
            self._parent = parent
            flags = 0
            if args:
                flags = int(args[0])
            self._window_flags = flags
            self._attrs: dict[int, bool] = {}
            self._visible = False
            self._x = 0
            self._y = 0
            self._w = 100
            self._h = 100

        def setAttribute(self, attr, on=True) -> None:
            self._attrs[int(attr)] = bool(on)

        def testAttribute(self, attr) -> bool:
            return self._attrs.get(int(attr), False)

        def windowFlags(self):
            return self._window_flags

        def setFixedSize(self, w, h) -> None:
            self._w, self._h = int(w), int(h)

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

        def x(self) -> int:
            return self._x

        def y(self) -> int:
            return self._y

        def move(self, x, y) -> None:
            self._x, self._y = int(x), int(y)

        def show(self) -> None:
            self._visible = True

        def hide(self) -> None:
            self._visible = False

        def close(self) -> None:
            self._visible = False

        def update(self) -> None:
            pass

        def isVisible(self) -> bool:
            return self._visible

    class QMainWindow(QWidget):
        """Stub base for ``OracleWindow`` MI — MagicMock breaks metaclass resolution."""

    class QScreen:
        def availableGeometry(self):
            return QRect(0, 0, 1920, 1080)

    class QApplication:
        _instance = None

        def __init__(self, argv=None) -> None:
            QApplication._instance = self
            self._argv = list(argv) if argv is not None else []

        @staticmethod
        def instance():
            return QApplication._instance

        def primaryScreen(self):
            return QScreen()

    qt_widgets.QWidget = QWidget
    qt_widgets.QMainWindow = QMainWindow
    qt_widgets.QApplication = QApplication

    _widget_exports = (
        "QGraphicsDropShadowEffect",
        "QHBoxLayout",
        "QInputDialog",
        "QLabel",
        "QLineEdit",
        "QListWidget",
        "QListWidgetItem",
        "QMenu",
        "QMessageBox",
        "QPushButton",
        "QScrollArea",
        "QStackedWidget",
        "QTextBrowser",
        "QVBoxLayout",
    )
    for _name in _widget_exports:
        setattr(qt_widgets, _name, MagicMock(name=_name))
    sys.modules["PySide6.QtWidgets"] = qt_widgets

    qt_gui = types.ModuleType("PySide6.QtGui")

    class QFont:
        def __init__(self, family="", pointSize=-1, *args, **kwargs) -> None:
            self.family = family
            self.pointSize = pointSize

    class _BoundingRect:
        """QFontMetrics.boundingRect returns a rect with ``width()`` / ``height()``."""

        def __init__(self, width: int, height: int) -> None:
            self._w = width
            self._h = height

        def width(self) -> int:
            return self._w

        def height(self) -> int:
            return self._h

    class QFontMetrics:
        def __init__(self, font) -> None:
            self._font = font

        def horizontalAdvance(self, text: str) -> int:
            if not text:
                return 0
            return len(text) * 7

        def boundingRect(self, x, y, w, h, flags, text):  # noqa: ARG002
            text = text or ""
            usable = max(int(w), 40) if w else 260
            adv = min(max(len(text) * 7, 40), usable)
            cpl = max(usable // 7, 1)
            lines = max(1, (len(text) + cpl - 1) // cpl) if text else 1
            return _BoundingRect(adv, 14 * lines)

    class QPainterPath:
        def addRoundedRect(self, *a, **k) -> None:
            return None

        def moveTo(self, *a) -> None:
            return None

        def lineTo(self, *a) -> None:
            return None

        def closeSubpath(self) -> None:
            return None

        def united(self, other):
            return self

    class QPen:
        def __init__(self, *a, **k) -> None:
            pass

    class QPainter:
        class RenderHint:
            Antialiasing = 1

        def __init__(self, device=None) -> None:
            pass

        def setRenderHint(self, *a, **k) -> None:
            pass

        def setPen(self, *a) -> None:
            pass

        def setBrush(self, *a) -> None:
            pass

        def setFont(self, *a) -> None:
            pass

        def drawPath(self, *a) -> None:
            pass

        def drawText(self, *a) -> None:
            pass

        def end(self) -> None:
            pass

    qt_gui.QFont = QFont
    qt_gui.QFontMetrics = QFontMetrics
    qt_gui.QPainterPath = QPainterPath
    qt_gui.QPen = QPen
    qt_gui.QPainter = QPainter

    class QTextDocument:
        class ResourceType:
            UnknownResource = 0

    qt_gui.QTextDocument = QTextDocument

    _gui_exports = (
        "QAction",
        "QBrush",
        "QColor",
        "QContextMenuEvent",
        "QCursor",
        "QDesktopServices",
        "QGuiApplication",
        "QIcon",
        "QImage",
        "QImageReader",
        "QMouseEvent",
        "QMovie",
        "QPixmap",
        "QRegion",
        "QShortcut",
    )
    for _name in _gui_exports:
        _clean = _name.strip()
        setattr(qt_gui, _clean, MagicMock(name=_clean))
    sys.modules["PySide6.QtGui"] = qt_gui

    class _WsSignal:
        def connect(self, *a, **k) -> None:
            pass

        def emit(self, *a, **k) -> None:
            pass

    class QWebSocket:
        def __init__(self) -> None:
            self.connected = _WsSignal()
            self.disconnected = _WsSignal()
            self.textMessageReceived = _WsSignal()
            self.binaryMessageReceived = _WsSignal()
            self.error = _WsSignal()
            self.sslErrors = _WsSignal()

        def sendTextMessage(self, *a, **k) -> None:
            pass

        def sendBinaryMessage(self, *a, **k) -> None:
            pass

        def setProxy(self, *a, **k) -> None:
            pass

    qt_ws = types.ModuleType("PySide6.QtWebSockets")
    qt_ws.QWebSocket = QWebSocket
    sys.modules["PySide6.QtWebSockets"] = qt_ws

    qt_net = types.ModuleType("PySide6.QtNetwork")

    class QNetworkProxy:
        class ProxyType:
            NoProxy = 0

        def __init__(self, *a, **k) -> None:
            pass

    class QNetworkProxyFactory:
        @staticmethod
        def setUseSystemConfiguration(_enable: bool) -> None:
            pass

    qt_net.QNetworkProxy = QNetworkProxy
    qt_net.QNetworkProxyFactory = QNetworkProxyFactory
    qt_net.QSslConfiguration = MagicMock()
    qt_net.QSslSocket = MagicMock()
    qt_net.QSsl = MagicMock()
    sys.modules["PySide6.QtNetwork"] = qt_net


def _ensure_pyqt_minimal_stubs() -> None:
    """Prefer real PySide6 when complete; else stub enough for imports + Telegram package."""
    qc = sys.modules.get("PySide6.QtCore")
    if qc is not None and getattr(qc, "_decisions_stub", False):
        return

    real_core = None
    try:
        import PySide6.QtCore as real_core  # noqa: PLC0415
    except ImportError:
        pass

    if _qtcore_complete(real_core) and _qtwebsockets_complete():
        return

    for key in list(sys.modules.keys()):
        if key == "PySide6" or key.startswith("PySide6."):
            del sys.modules[key]

    _install_pyqt6_stub()


_ensure_pyqt_minimal_stubs()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: warm_tool_cache(), real fuzzy matching — slower; optional deps only",
    )
    config.addinivalue_line(
        "markers",
        "llm_verification: Ollama-backed assertions in tests/verification/test_tool_routing.py (slow; may fail if model mis-picks tools)",
    )
    config.addinivalue_line(
        "markers",
        "e2e_playwright: Browser UI tests (e.g. workflows page) — require local server + Chromium; excluded from default pytest run via pytest.ini",
    )


# ---------------------------------------------------------------------------
# Event-loop isolation — a test that exits while asyncio still marks a loop as
# running on the main thread (an interrupted run_until_complete, a stubbed
# Qt/pipecat runner, a manual _set_running_loop) makes every later
# asyncio.run() fail with "cannot be called from a running event loop".
# Clear the stale marker after each test and name the leaking test.
# ---------------------------------------------------------------------------
_LOOP_LEAK_LOG = os.environ.get("DECISIONS_TEST_LOOP_LEAK_LOG", "")


@pytest.fixture(autouse=True)
def _reset_leaked_running_loop(request):
    import asyncio
    import threading

    yield
    if threading.current_thread() is not threading.main_thread():
        return
    # pytest-playwright's sync API keeps its own loop legitimately running on the main
    # thread for the whole session; clearing it breaks every later Browser.new_context.
    if {"page", "context", "browser", "playwright"} & set(request.fixturenames):
        return
    leaked = asyncio._get_running_loop()
    if leaked is None:
        return
    asyncio._set_running_loop(None)
    if _LOOP_LEAK_LOG:
        try:
            with open(_LOOP_LEAK_LOG, "a", encoding="utf-8") as fh:
                fh.write(request.node.nodeid + "\n")
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _restore_logging_state():
    """Undo logging changes a test leaves behind.

    setup_logging()/setup_worker_logging() set ``distr`` (and every other logger)
    to propagate=False and add handlers. Tests that ran them left caplog blind to
    distr.* records for the rest of the session, so unrelated "warning is logged"
    tests failed only in the full suite.
    """
    import logging

    manager = logging.root.manager
    disable = manager.disable
    root = logging.getLogger()
    root_handlers, root_level = list(root.handlers), root.level
    snapshot = {
        name: (lg.propagate, list(lg.handlers), lg.level, lg.disabled)
        for name, lg in list(manager.loggerDict.items())
        if isinstance(lg, logging.Logger)
    }
    yield
    changed = False
    for name, lg in list(manager.loggerDict.items()):
        if not isinstance(lg, logging.Logger):
            continue
        before = snapshot.get(name)
        if before is None:
            if name == "distr" or name.startswith("distr."):
                if not lg.propagate or lg.disabled:
                    lg.propagate, lg.disabled, changed = True, False, True
            continue
        propagate, handlers, level, disabled = before
        if (lg.propagate, lg.level, lg.disabled) != (propagate, level, disabled) or lg.handlers != handlers:
            lg.propagate, lg.disabled = propagate, disabled
            lg.handlers = handlers
            lg.setLevel(level)
            changed = True
    if root.handlers != root_handlers or root.level != root_level:
        root.handlers = root_handlers
        root.setLevel(root_level)
        changed = True
    if manager.disable != disable:
        logging.disable(disable)
        changed = True
    if changed:
        manager._clear_cache()


# --- Playwright: one sync Playwright per module, not per session -------------
# pytest-playwright keeps a session-scoped sync Playwright (and its event loop)
# alive from the first `page` test to the end of the run. Many of our modules
# start their own sync_playwright(); after a `page` test those failed with
# "Sync API inside the asyncio loop" / "no running event loop", and the session
# browser's own teardown then errored on whichever test ran last. Module scope
# stops the shared loop before the next module starts.
try:
    from playwright.sync_api import sync_playwright as _sync_playwright
except Exception:  # pragma: no cover - playwright not installed
    _sync_playwright = None

if _sync_playwright is not None:

    @pytest.fixture(scope="module")
    def playwright():
        with _sync_playwright() as pw:
            yield pw

    @pytest.fixture(scope="module")
    def browser_type(playwright, browser_name):
        return getattr(playwright, browser_name or "chromium")

    @pytest.fixture(scope="module")
    def launch_browser(browser_type_launch_args, browser_type, connect_options):
        def launch(**kwargs):
            options = {**browser_type_launch_args, **kwargs}
            if connect_options:
                return browser_type.connect(**connect_options)
            return browser_type.launch(**options)
        return launch

    @pytest.fixture(scope="module")
    def browser(launch_browser):
        browser = launch_browser()
        yield browser
        browser.close()

    @pytest.fixture(scope="module")
    def browser_context_args(pytestconfig, playwright, device, base_url, _pw_artifacts_folder):
        # Same as pytest-playwright's, at module scope because it needs `playwright`.
        context_args = {}
        if device:
            context_args.update(playwright.devices[device])
        if base_url:
            context_args["base_url"] = base_url
        if pytestconfig.getoption("--video") in ["on", "retain-on-failure"]:
            context_args["record_video_dir"] = _pw_artifacts_folder.name
        return context_args


@pytest.fixture(autouse=True)
def _reset_fishaudio_transport():
    """Keep Fish Audio warm HTTP/WS sessions from leaking across tests."""
    yield
    try:
        from distr.core.agent.services.tts import fishaudio_client as fc

        fc.reset_fishaudio_transport()
        fc._warm_ws = None
        fc._warm_ws_cm = None
        fc._warm_ws_key = None
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _fresh_telegram_seen_callbacks():
    """Callback ids are remembered on disk; tests reuse small ids, so start each clean."""
    from pathlib import Path

    base = os.environ.get("DECISIONS_DB_DIR")
    if base:
        (Path(base) / "telegram_seen_callbacks.json").unlink(missing_ok=True)
    yield
