import os
import sys
import warnings
warnings.filterwarnings("ignore", message=".*DecompressionBomb.*")


STARTUP_HELP = """\
Usage:
  bin/start.py [--skip-kill-existing]
  bin/start.py --backup-database PATH
  bin/start.py --verify-database-backup PATH
  bin/start.py --restore-database PATH --yes

Options:
  -h, --help                    Show this help and exit without starting DecisionsAI.
  --skip-kill-existing          Start without stopping another DecisionsAI process.
  --backup-database PATH        Create and verify a database backup.
  --verify-database-backup PATH Verify an existing database backup.
  --restore-database PATH --yes Restore a verified backup after explicit confirmation.
"""


# Help must be handled before any environment bootstrap, native-library import,
# duplicate-process cleanup, or GUI initialization.  Operator inspection must
# never have the side effect of stopping or starting the application.
if __name__ == "__main__" and any(flag in sys.argv[1:] for flag in ("-h", "--help")):
    print(STARTUP_HELP, end="")
    raise SystemExit(0)

if __name__ == "__main__" and "--bundle-self-test" in sys.argv:
    import json
    from pathlib import Path
    import PySide6.QtCore
    import sqlite3
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    print(json.dumps({"frozen": bool(getattr(sys, "frozen", False)),
                      "executable": sys.executable, "resource_root": str(root),
                      "python": sys.version.split()[0], "qt": PySide6.QtCore.qVersion(),
                      "assets": (root / "assets").is_dir()}))
    raise SystemExit(0)

# On Windows, prevent ALL child processes from flashing a console window.
# This patches subprocess.Popen to always use CREATE_NO_WINDOW.
if sys.platform == 'win32':
    import subprocess
    _orig_popen_init = subprocess.Popen.__init__
    def _patched_popen_init(self, *args, **kwargs):
        if kwargs.get('creationflags', 0) == 0 and not kwargs.get('shell', False):
            kwargs['creationflags'] = 0x08000000  # CREATE_NO_WINDOW
        _orig_popen_init(self, *args, **kwargs)
    subprocess.Popen.__init__ = _patched_popen_init

# On Windows, import onnxruntime FIRST before any other heavy packages.
# PyTorch and other native libraries can pollute the DLL search path,
# causing onnxruntime_pybind11_state to fail with "DLL load failed".
# Loading onnxruntime before torch ensures its DLLs are found correctly.
if sys.platform == 'win32':
    try:
        import onnxruntime  # noqa: F401 — must load before torch
    except ImportError:
        pass

# Fix Windows console encoding — cp1252 can't handle emoji in log messages
# Only do this in the main process, not in multiprocessing spawn workers
# pythonw.exe sets stdout/stderr to None — guard against that
if sys.platform == 'win32' and __name__ == '__main__':
    import io
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    elif hasattr(sys.stdout, 'buffer'):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    if sys.stderr is None:
        sys.stderr = io.StringIO()
    elif hasattr(sys.stderr, 'buffer'):
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    os.environ.setdefault('PYTHONIOENCODING', 'utf-8')

# On Windows, explicitly add onnxruntime's DLL directory to the search path
# and import it FIRST, before PyTorch or other native libraries can pollute
# the DLL search order and cause onnxruntime_pybind11_state to fail.
if sys.platform == 'win32':
    try:
        import importlib.util
        _ort_spec = importlib.util.find_spec('onnxruntime')
        if _ort_spec and _ort_spec.submodule_search_locations:
            _ort_dir = _ort_spec.submodule_search_locations[0]
            _capi_dir = os.path.join(_ort_dir, 'capi')
            # Add both the package dir and capi dir so Windows finds the native DLLs
            if os.path.isdir(_capi_dir):
                os.add_dll_directory(_capi_dir)
            if os.path.isdir(_ort_dir):
                os.add_dll_directory(_ort_dir)
        import onnxruntime  # noqa: F401 — must load before torch
    except (ImportError, OSError):
        pass

# Fix for macOS: DYLD_LIBRARY_PATH is searched BEFORE @rpath by the dynamic
# linker.  If Homebrew's /opt/homebrew/lib contains libc10.dylib (symlinked
# from its own PyTorch for Python 3.14), torch's @rpath-based libc10 is
# shadowed and we get _PyDict_GetItemRef symbol errors.
#
# IMPORTANT: dyld reads DYLD_* vars at process start and caches them.
# Changing os.environ after launch has NO effect on dlopen().  We must
# detect the conflict and re-exec ourselves with the fixed environment.
if sys.platform == 'darwin' and not os.environ.get('_DECISIONS_DYLD_FIXED'):
    def _has_libc10(directory):
        """Check if a directory contains libc10.dylib (PyTorch conflict)."""
        try:
            return os.path.exists(os.path.join(directory, 'libc10.dylib'))
        except OSError:
            return False

    _dyld_val = os.environ.get('DYLD_LIBRARY_PATH', '')
    _needs_reexec = False
    if _dyld_val:
        _safe = []
        _conflicting = []
        for _p in _dyld_val.split(':'):
            if _p:
                (_conflicting if _has_libc10(_p) else _safe).append(_p)
        if _conflicting:
            _needs_reexec = True
            # Keep only non-conflicting paths in DYLD_LIBRARY_PATH
            if _safe:
                os.environ['DYLD_LIBRARY_PATH'] = ':'.join(_safe)
            else:
                os.environ.pop('DYLD_LIBRARY_PATH', None)
            # Demote conflicting paths to DYLD_FALLBACK_LIBRARY_PATH (searched after @rpath)
            _fb = os.environ.get('DYLD_FALLBACK_LIBRARY_PATH', '')
            _fb_parts = [_p for _p in _fb.split(':') if _p] if _fb else []
            for _cp in _conflicting:
                if _cp not in _fb_parts:
                    _fb_parts.append(_cp)
            os.environ['DYLD_FALLBACK_LIBRARY_PATH'] = ':'.join(_fb_parts)

    if _needs_reexec:
        # Mark that we've fixed the env so we don't loop
        os.environ['_DECISIONS_DYLD_FIXED'] = '1'
        # Re-exec with the same Python and args so dyld picks up the new env
        os.execv(sys.executable, [sys.executable] + sys.argv)

# Suppress huggingface_hub "Fetching N files" tqdm progress bars (cache validation noise)
os.environ.setdefault('HF_HUB_DISABLE_PROGRESS_BARS', '1')
# Before any transformers/sentence_transformers import: avoids fork+tokenizers deadlock spam in logs.
os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')

# Fix for Qt WebEngine rendering on macOS - must be set BEFORE any Qt imports
if sys.platform == 'darwin':
    os.environ.setdefault('QT_MAC_WANTS_LAYER', '1')

import multiprocessing

# freeze_support() MUST be called at module level before any other code on Windows
# to handle the multiprocessing spawn bootstrap correctly.
multiprocessing.freeze_support()

if __name__ == "__main__" and getattr(sys, "frozen", False):
    import socket
    with socket.socket() as probe:
        probe.settimeout(0.3)
        if probe.connect_ex(("127.0.0.1", int(os.environ.get("DECISIONS_WEB_PORT", "8765")))) == 0:
            print("DecisionsAI is already running on this port. Quit it explicitly before opening another copy.")
            raise SystemExit(0)
    os.environ["DECISIONS_DOCK_APP"] = "1"
    os.environ["DECISIONS_AI_SKIP_MODEL_PREFETCH"] = "1"
    os.environ.setdefault("DECISIONS_MEMPALACE_MEMORY_BACKEND", "0")




def _run_database_maintenance_if_requested():
    """Expose verified database maintenance through the bundled executable."""
    operations = {
        "--backup-database": "backup",
        "--verify-database-backup": "verify",
        "--restore-database": "restore",
    }
    selected = [(flag, action) for flag, action in operations.items() if flag in sys.argv]
    if not selected:
        return False
    if len(selected) != 1:
        raise SystemExit("Choose exactly one database maintenance operation")
    flag, action = selected[0]
    try:
        path = sys.argv[sys.argv.index(flag) + 1]
    except IndexError as exc:
        raise SystemExit(f"{flag} requires a file path") from exc
    if action == "restore" and "--yes" not in sys.argv:
        raise SystemExit("--restore-database requires --yes")

    import json
    from distr.core.database_backup import (
        create_database_backup,
        restore_database_backup,
        validate_database_backup,
    )

    if action == "backup":
        result = create_database_backup(path)
    elif action == "verify":
        result = validate_database_backup(path)
    else:
        result = restore_database_backup(path)
    print(json.dumps(result, indent=2, sort_keys=True))
    return True

# On Windows, force child processes to use pythonw.exe too so they don't flash
# a console window when spawned.
if sys.platform == 'win32':
    _pythonw = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    if os.path.exists(_pythonw):
        multiprocessing.set_executable(_pythonw)

# Fix for macOS multiprocessing spawn issues with semaphores
# Must be done BEFORE any other multiprocessing usage
if sys.platform == 'darwin':
    try:
        multiprocessing.set_start_method('spawn', force=False)
    except RuntimeError:
        pass  # Already set

# Add project root to Python path (one directory up from bin/)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from distr.core.launch_env import bootstrap_gui_launch_environment

    if not getattr(sys, "frozen", False):
        bootstrap_gui_launch_environment()
except Exception:
    pass

# Load .env file if it exists
try:
    from dotenv import load_dotenv
    env_path = os.path.join(PROJECT_ROOT, '.env')
    if os.path.exists(env_path):
        load_dotenv(env_path)
except ImportError:
    # python-dotenv not installed, try simple manual parsing
    env_path = os.path.join(PROJECT_ROOT, '.env')
    if os.path.exists(env_path):
        with open(env_path, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    os.environ.setdefault(key.strip(), value.strip())

# Suppress MallocStackLogging warnings on macOS - MUST be set before any other imports
# This prevents macOS from logging memory allocation tracking messages
if sys.platform == 'darwin':
    # Completely remove the variable rather than setting to "0" to prevent warnings
    if "MallocStackLogging" in os.environ:
        del os.environ["MallocStackLogging"]
    if "MallocStackLoggingDirectory" in os.environ:
        del os.environ["MallocStackLoggingDirectory"]


    # Import AppKit only on macOS
    try:
        import AppKit
        from distr.core.dock_app import is_dock_app, wants_dock_icon

        info = AppKit.NSBundle.mainBundle().infoDictionary()
        if wants_dock_icon():
            if isinstance(info, dict):
                info.pop("LSUIElement", None)
        else:
            info["LSUIElement"] = "1"
    except ImportError:
        print("Warning: AppKit (PyObjC) not found. Install with: pip install pyobjc")
        print("Continuing anyway...")

def kill_existing_decisions_processes():
    """Check for and kill any existing Decisions processes before starting"""
    import subprocess
    import platform
    
    system = platform.system()
    killed_count = 0
    
    try:
        if system == 'Darwin':  # macOS
            # Find processes running bin/start.py or distr/app.py
            try:
                # Find PIDs of processes containing our script paths
                ps_output = subprocess.check_output(
                    ['ps', 'aux'], 
                    stderr=subprocess.DEVNULL,
                    text=True
                )
                
                # Look for processes that match our application
                lines = ps_output.split('\n')
                pids_to_kill = []
                
                for line in lines:
                    # Skip header line
                    if 'PID' in line and 'COMMAND' in line:
                        continue
                    
                    # Check if this line contains our script paths
                    if 'bin/start.py' in line or 'distr/app.py' in line:
                        # Extract PID (second column in ps aux)
                        parts = line.split()
                        if len(parts) > 1:
                            try:
                                pid = int(parts[1])
                                # Don't kill ourselves
                                if pid != os.getpid():
                                    pids_to_kill.append(pid)
                            except (ValueError, IndexError):
                                continue
                
                # Kill the processes
                for pid in pids_to_kill:
                    try:
                        # Try graceful termination first
                        os.kill(pid, 15)  # SIGTERM
                        killed_count += 1
                        print(f"Terminated existing Decisions process (PID: {pid})")
                    except ProcessLookupError:
                        # Process already gone
                        pass
                    except PermissionError:
                        # Try with kill command
                        try:
                            subprocess.run(['kill', str(pid)], check=False, 
                                         stderr=subprocess.DEVNULL, 
                                         stdout=subprocess.DEVNULL)
                            killed_count += 1
                            print(f"Terminated existing Decisions process (PID: {pid})")
                        except:
                            pass
                
                # Wait a moment for processes to terminate
                if killed_count > 0:
                    import time
                    time.sleep(1)
                    
                    # Force kill any that are still running
                    for pid in pids_to_kill:
                        try:
                            # Check if process still exists
                            os.kill(pid, 0)  # Signal 0 just checks if process exists
                            # Still running, force kill
                            os.kill(pid, 9)  # SIGKILL
                            print(f"Force killed Decisions process (PID: {pid})")
                        except ProcessLookupError:
                            # Already gone, good
                            pass
                        except PermissionError:
                            try:
                                subprocess.run(['kill', '-9', str(pid)], check=False,
                                             stderr=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL)
                            except:
                                pass
                        except:
                            pass
                            
            except subprocess.CalledProcessError:
                pass
            except Exception:
                # Silently fail - don't block startup if we can't check
                pass
                
        elif system == 'Windows':
            # On Windows, skip killing other python processes — too risky as it
            # can kill the multiprocessing Manager server or other unrelated processes.
            pass
                
        else:  # Linux/Unix
            # Similar to macOS but use pgrep if available
            try:
                # Try pgrep first (more reliable)
                try:
                    pgrep_output = subprocess.check_output(
                        ['pgrep', '-f', 'bin/start.py'],
                        stderr=subprocess.DEVNULL,
                        text=True
                    )
                    pids = [int(pid.strip()) for pid in pgrep_output.strip().split('\n') if pid.strip()]
                    
                    # Also check for distr/app.py
                    try:
                        pgrep_output2 = subprocess.check_output(
                            ['pgrep', '-f', 'distr/app.py'],
                            stderr=subprocess.DEVNULL,
                            text=True
                        )
                        pids.extend([int(pid.strip()) for pid in pgrep_output2.strip().split('\n') if pid.strip()])
                    except:
                        pass
                    
                    # Remove duplicates and current PID
                    pids = list(set([p for p in pids if p != os.getpid()]))
                    
                    for pid in pids:
                        try:
                            os.kill(pid, 15)  # SIGTERM
                            killed_count += 1
                            print(f"Terminated existing Decisions process (PID: {pid})")
                        except ProcessLookupError:
                            pass
                        except PermissionError:
                            try:
                                subprocess.run(['kill', str(pid)], check=False,
                                             stderr=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL)
                                killed_count += 1
                            except:
                                pass
                    
                    if killed_count > 0:
                        import time
                        time.sleep(1)
                        
                        # Force kill any remaining
                        for pid in pids:
                            try:
                                os.kill(pid, 0)  # Check if exists
                                os.kill(pid, 9)  # SIGKILL
                            except:
                                pass
                                
                except FileNotFoundError:
                    # pgrep not available, use ps like macOS
                    ps_output = subprocess.check_output(
                        ['ps', 'aux'],
                        stderr=subprocess.DEVNULL,
                        text=True
                    )
                    
                    lines = ps_output.split('\n')
                    pids_to_kill = []
                    
                    for line in lines:
                        if 'bin/start.py' in line or 'distr/app.py' in line:
                            parts = line.split()
                            if len(parts) > 1:
                                try:
                                    pid = int(parts[1])
                                    if pid != os.getpid():
                                        pids_to_kill.append(pid)
                                except (ValueError, IndexError):
                                    continue
                    
                    for pid in pids_to_kill:
                        try:
                            os.kill(pid, 15)
                            killed_count += 1
                            print(f"Terminated existing Decisions process (PID: {pid})")
                        except:
                            pass
                    
                    if killed_count > 0:
                        import time
                        time.sleep(1)
                        
            except Exception:
                pass
    
    except Exception:
        # Silently fail - don't block startup
        pass
    
    if killed_count > 0:
        print(f"Killed {killed_count} existing Decisions process(es)")

# Main execution block
if __name__ == "__main__":
    if _run_database_maintenance_if_requested():
        raise SystemExit(0)
    from distr.core.rubicon_arm64_fix import apply_rubicon_arm64_fix

    apply_rubicon_arm64_fix()
    from distr.app.main import run
    skip_kill = (
        "--skip-kill-existing" in sys.argv
        or bool(getattr(sys, "frozen", False))
        or os.environ.get("DECISIONS_RESTARTING") == "1"
    )
    if skip_kill:
        try:
            from distr.core.app_restart import clear_restart_pending

            clear_restart_pending()
        except Exception:
            pass
        if wants_dock_icon():
            os.environ.setdefault("DECISIONS_DOCK_APP", "1")
        print("Starting Decisions (restart launch — skipping duplicate-process cleanup)...")
    else:
        kill_existing_decisions_processes()
        print("Starting Decisions...")
    _singleton_lock = None
    if "--skip-kill-existing" not in sys.argv:
        try:
            from distr.core.instance_lock import acquire_single_instance_lock

            _singleton_lock = acquire_single_instance_lock(
                "decisions-app",
                os.path.expanduser("~/.decisions/run"),
                activate_file="activate.request",
                log=print,
            )
            if _singleton_lock is None:
                print("DecisionsAI is already running; activation requested. Exiting cleanly.")
                raise SystemExit(0)
        except SystemExit:
            raise
        except Exception:
            pass
    try:
        from distr.core.harness_stack import schedule_harness_stack_setup

        if os.environ.get("DECISIONS_INSTALL_IDE_PLUGINS") == "1":
            schedule_harness_stack_setup()
    except Exception:
        pass
    run()
