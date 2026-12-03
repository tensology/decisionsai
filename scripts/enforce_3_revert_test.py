#!/usr/bin/env python3
"""Run the relevant suite and a reverted-fix check in isolated Git worktrees."""

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

# Orchestrator host evidence (2026-11-30): framework Python and pytest JUnit pass
# with root/private/dyld/device reads and no Mach lookup permissions.
MACH_LOOKUP_GLOBAL_NAMES = ()

_SECRET_ASSIGNMENT = re.compile(
    r"(?im)^(\s*(?:[\w./-]*:\d+:|\d+[:|])?\s*(?:export\s+)?[\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|pwd|dsn|auth)[\w.-]*\s*[:=]\s*)(\S.*)$"
)
_SECRET_JSON = re.compile(
    r"(?i)([\"'][\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|credential|pwd)[\w.-]*[\"']\s*:\s*)([\"'])[^\"'\n]*\2"
)
_SECRET_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@")
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|sk_(?:live|test)_[a-z0-9]{12,}|xox[baprs]-[a-z0-9-]{12,}|gh[pousr]_[a-z0-9]{12,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)


def redact_secrets(text: str) -> str:
    """Mask secret values in tool output and logs; keep the key names readable."""
    value = str(text or "")
    if not value:
        return value
    value = _SECRET_TOKEN.sub("[redacted]", value)
    value = _SECRET_URL.sub(r"\1[redacted]@", value)
    value = _SECRET_JSON.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]{m.group(2)}", value)
    return _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + "[redacted]", value)


_STOP_SECRET_FIELD = re.compile(r"(?i)key|token|secret|password|auth|sig|cookie|dsn|connection_string")
_STOP_QUERY = re.compile(r"([?&])([^=&#\s]+)=([^&#\s\"']*)")
_STOP_INLINE_SECRET = re.compile(
    r"""(?ix)(["']?\b[\w.-]*(?:key|token|secret|password|auth|sig|dsn|connection_string)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&#,;]+)"""
)
_STOP_AUTH_VALUE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+|\b(?:set-)?cookie\s*[:=][^\r\n]*")
_STOP_CONNECTION = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mssql|mongodb(?:\+srv)?|redis(?:s)?)(?:\+[\w.-]+)?://[^\s\"'<>]+")



def redact_stop_report(value):
    """Standalone copy of the stop-report field rule; no application imports."""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if _STOP_SECRET_FIELD.search(str(key)) or key in {"args", "arguments"}
                else redact_stop_report(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_stop_report(item) for item in value]
    if not isinstance(value, str):
        return value
    value = _STOP_CONNECTION.sub("[REDACTED]", value)
    value = _STOP_AUTH_VALUE.sub("[REDACTED]", value)
    value = _STOP_QUERY.sub(lambda match: f"{match[1]}{match[2]}=[REDACTED]"
                            if _STOP_SECRET_FIELD.search(match[2]) else match[0], value)
    value = _STOP_INLINE_SECRET.sub(lambda match: f"{match[1]}[REDACTED]", value)
    return redact_secrets(value).replace("[redacted]", "[REDACTED]")



class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file=sys.stderr)

    def exit(self, status=0, message=None):
        raise ValueError

    def error(self, message):
        raise ValueError


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=90,
    ).stdout


def is_test(path):
    parts = PurePosixPath(path).parts
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py") or any(
        marker in name for marker in (".test.", ".spec.")
    ) or any(part in {"test", "tests", "__tests__"} for part in parts[:-1])


def is_test_entry_point(path):
    name = PurePosixPath(path).name
    if name.endswith(".py"):
        # Django and pytest discover test modules by name. Support code such
        # as URL fixtures remains part of the checkout but is not run directly.
        return name.startswith("test") or name.endswith("_test.py")
    return is_test(path)


def suite_for(root, touched, pattern):
    if pattern and "{module}" not in pattern:
        raise ValueError
    test_files = [
        path for path in git(root, "ls-files", "-z").split("\0")
        if path and is_test_entry_point(path) and (root / path).is_file()
    ]
    modules = set()
    patterns = []
    for item in touched:
        parts = list(PurePosixPath(item).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        if item.endswith(".py"):
            modules.update(".".join(parts[index:]) for index in range(len(parts)))
        if pattern:
            patterns.append(re.compile(pattern.replace("{module}", re.escape(PurePosixPath(item).stem)), re.MULTILINE))
    relevant = []
    for path in test_files:
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        if pattern:
            matches = any(regex.search(text) for regex in patterns)
        else:
            imports = set()
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            package = list(PurePosixPath(path).parent.parts)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    prefix = package[:len(package) - node.level + 1] if node.level else []
                    module = ".".join(prefix + ([node.module] if node.module else []))
                    imports.add(module)
                    imports.update(".".join(filter(None, (module, alias.name))) for alias in node.names)
            matches = any(imported == module or imported.startswith(module + ".")
                          for module in modules for imported in imports)
        if matches:
            relevant.append(path)
    return relevant


def test_id(case, tests):
    """Recover pytest node IDs from JUnit's dotted module and class names."""
    classname, name = case.get("classname", ""), case.get("name")
    if not name:
        raise ValueError
    for path in sorted({test.split("::", 1)[0] for test in tests}, key=len, reverse=True):
        module = path.removesuffix(".py").replace("/", ".")
        if classname == module or classname.startswith(module + "."):
            classes = classname[len(module):].strip(".").replace(".", "::")
            return "::".join(part for part in (path, classes, name) if part)
    raise ValueError


def scratch_environment(temp):
    """Keep user state, credentials, proxies and pytest plugins out of checks."""
    temp = Path(temp).resolve()
    home = temp / "home"
    home.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items() if key in {
        "PATH", "DYLD_LIBRARY_PATH", "KMP_DUPLICATE_LIB_OK", "OMP_NUM_THREADS", "KMP_INIT_AT_FORK",
        "QT_QPA_PLATFORM", "LANG", "LC_ALL", "SYSTEMROOT",
    }}
    env.update(HOME=str(home), TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp),
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return env


def isolated_command(argv, temp):
    """Confine untrusted checks to scratch files, without network or live state."""
    temp = Path(temp).resolve()
    env = scratch_environment(temp)
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file():
        program = Path(argv[0]).name
        if program in {"node", "npm", "npx"}:
            # Homebrew Node otherwise tries to read host OpenSSL policy outside the sandbox.
            env["OPENSSL_CONF"] = "/dev/null"
        framework_python = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
        executable = shutil.which(argv[0]) or argv[0]
        if framework_python.is_file() and Path(executable).resolve() == Path(sys.executable).resolve():
            # Avoid the wrapper's posix_spawn under the no-fork profile; retain the venv.
            env["__PYVENV_LAUNCHER__"] = sys.executable
            argv = [str(framework_python), *argv[1:]]
        # Allow installed runtimes to load; client files and user state are not readable.
        # Homebrew Python extensions link to libraries outside sys.base_prefix.
        reads = ["/System", "/usr", "/bin", "/sbin", "/Library/Frameworks", "/opt/homebrew/opt", "/opt/homebrew/Cellar",
                 str(Path(sys.prefix).resolve()), str(Path(sys.base_prefix).resolve()), str(temp)]
        if program in {"npm", "npx"}:
            reads.append("/opt/homebrew/lib/node_modules/npm")
        rules = "\n".join('(allow file-read* (subpath ' + json.dumps(path) + '))' for path in reads)
        mach_rules = "\n".join('(allow mach-lookup (global-name ' + json.dumps(name) + '))'
                               for name in MACH_LOOKUP_GLOBAL_NAMES)
        # shortcut: deny macOS forks to prevent escaped descendants; use a PID namespace/VM for subprocess-based tests.
        profile = ('(version 1) (deny default) (allow process-exec) (allow sysctl-read)\n'
                   '(allow file-read-metadata)\n' + rules + '\n'
                   # Framework Python needs root/dyld/device reads to start.
                   '(allow file-read* (literal "/") (literal "/private") '
                   '(subpath "/private/var/db/dyld") (subpath "/dev"))\n' + mach_rules + '\n'
                   '(allow file-write* (subpath ' + json.dumps(str(temp)) + ') (literal "/dev/null"))')
        return ["/usr/bin/sandbox-exec", "-p", profile, *argv], env
    if sys.platform.startswith("linux") and shutil.which("bwrap"):
        args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--proc", "/proc", "--dev", "/dev"]
        for path in dict.fromkeys(["/usr", "/bin", "/sbin", "/lib", "/lib64", str(Path(sys.prefix).resolve()),
                                   str(Path(sys.base_prefix).resolve())]):
            if Path(path).exists():
                args.extend(("--ro-bind", path, path))
        return [*args, "--bind", str(temp), str(temp), "--", *argv], env
    raise OSError("No supported OS confinement for untrusted verification commands.")


def isolated_run(argv, worktree, temp, timeout=900, *, capture=False, cancellation_event=None, fallback=False):
    if cancellation_event is not None and cancellation_event.is_set():
        raise InterruptedError("Verification cancelled before launch.")
    if fallback:
        env = scratch_environment(temp)
    else:
        argv, env = isolated_command(argv, temp)
    process = subprocess.Popen(
        argv, cwd=worktree, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE if capture else subprocess.DEVNULL, start_new_session=True,
    )
    output, readers, overflow = [bytearray(), bytearray()], [], threading.Event()

    def drain(stream, buffer):
        try:
            while chunk := stream.read(65536):
                if len(buffer) + len(chunk) > 1024 * 1024:
                    overflow.set()
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    return
                buffer.extend(chunk)
        except OSError:
            overflow.set()
        finally:
            stream.close()

    if capture:
        for stream, buffer in zip((process.stdout, process.stderr), output):
            thread = threading.Thread(target=drain, args=(stream, buffer), daemon=True)
            thread.start()
            readers.append(thread)
    try:
        if cancellation_event is None:
            process.wait(timeout=timeout)
        else:
            deadline = time.monotonic() + timeout
            while True:
                if cancellation_event.is_set():
                    raise InterruptedError("Verification cancelled.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    process.wait(timeout=min(.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        for thread in readers:
            thread.join(timeout=5)
    if overflow.is_set() or any(thread.is_alive() for thread in readers):
        raise OSError("Verification output exceeded its bounded capture or did not close.")
    return subprocess.CompletedProcess(argv, process.returncode,
        output[0].decode(errors="replace") if capture else None,
        output[1].decode(errors="replace") if capture else None)


def confinement_probe(temp):
    """Return a safe startup reason when OS confinement is unavailable."""
    try:
        result = isolated_run([sys.executable, "-c", "pass"], temp, temp, timeout=10, capture=True)
    except (OSError, subprocess.SubprocessError) as error:
        return "Confinement probe failed: " + type(error).__name__
    if result.returncode:
        return f"Confinement probe exited {result.returncode}"
    return None


def test_exit(worktree, command, tests, temp, *, timeout=900, fallback=None):
    if fallback is None:
        fallback = confinement_probe(temp) is not None
    argv = [arg for token in command for arg in (tests if token == "{tests}" else (token,))]
    # shortcut: runners must accept --junitxml, add an adapter when another runner is required.
    receipt = temp / "runner.xml"
    receipt.unlink(missing_ok=True)
    argv.append("--junitxml=" + str(receipt))
    process = isolated_run(argv, worktree, temp, timeout=timeout, capture=True, fallback=fallback)
    code = process.returncode
    if code not in (0, 1) or not receipt.is_file():
        # Report only fixed startup reasons; arbitrary child output can contain client data.
        output = (process.stderr or "") + (process.stdout or "")
        reason = next((text for text in (
            "sandbox_apply: Operation not permitted", "No module named pytest",
            "Library not loaded", "Permission denied",
        ) if text in output), "runner startup or JUnit generation failed")
        message = f"Test runner exited {code} without usable JUnit: {reason}"
        print(message, file=sys.stderr)
        raise ValueError(message)
    tree = ET.parse(receipt)
    outcomes = []
    for case in tree.iter("testcase"):
        if case.find("error") is not None:
            raise ValueError
        outcomes.append((test_id(case, tests), "failed" if case.find("failure") is not None
                         else "skipped" if case.find("skipped") is not None else "passed"))
    if not outcomes or (code == 1) != any(status == "failed" for _, status in outcomes):
        raise ValueError
    return code, outcomes


def check(args, fields):
    deadline = time.monotonic() + 900

    def run_tests(worktree, command, tests, temp):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 900)
        return test_exit(worktree, command, tests, temp, timeout=remaining, fallback=fallback)

    command = shlex.split(args.test_cmd)
    if command.count("{tests}") != 1 or command[0] == "{tests}":
        raise ValueError
    if any(test.startswith("-") for test in args.named_test):
        raise ValueError
    fields["execution_config"] = {"command": args.test_cmd, "named": list(args.named_test)}
    if args.import_regex is not None:
        fields["execution_config"]["import_regex"] = args.import_regex
    if any(not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) for sha in (args.base_commit, args.fix_commit)):
        raise ValueError
    repo = Path(args.repo_path).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="enforce-revert-") as directory:
        temp = Path(directory)
        isolated, fixed, reverted = (temp / name for name in ("repo", "fixed", "reverted"))
        git(temp, "clone", "--quiet", "--shared", "--no-checkout", "--", str(repo), str(isolated))
        base = git(isolated, "rev-parse", "--verify", args.base_commit + "^{commit}").strip()
        fix = git(isolated, "rev-parse", "--verify", args.fix_commit + "^{commit}").strip()
        fields.update(base_commit=base, fix_commit=fix)
        changed = git(isolated, "diff", "--name-only", "--no-renames", "-z", base, fix).split("\0")
        touched = [path for path in changed if path and not is_test(path)]
        fields["touched_modules"] = touched
        git(isolated, "worktree", "add", "--quiet", "--detach", str(fixed), fix)
        fields["clean_candidate_before"] = not bool(git(fixed, "status", "--porcelain"))
        if not fields["clean_candidate_before"]:
            return 2
        relevant = suite_for(fixed, touched, args.import_regex)
        fields.update(relevant_test_files=relevant, suite_total=0)
        if not relevant:
            return 2
        named = list(dict.fromkeys(args.named_test))
        if any(test.split("::", 1)[0] not in relevant or "::" not in test for test in named):
            return 1
        reason = confinement_probe(temp)
        fallback = reason is not None
        fields["confinement"] = "fallback-scratch" if fallback else "sandbox-exec" if sys.platform == "darwin" else "bwrap"
        if fallback:
            # shortcut: scrubbed scratch execution is not OS isolation; use a VM for hostile tests.
            fields["confinement_probe_reason"] = reason
        result, outcomes = run_tests(fixed, command, relevant, temp)
        fields.update(suite_passed=result == 0, suite_total=len(outcomes),
                      suite_test_names=[name for name, _ in outcomes],
                      suite_passed_count=sum(status == "passed" for _, status in outcomes))
        git(isolated, "worktree", "add", "--quiet", "--detach", str(reverted), fix)
        base_paths = set(git(isolated, "ls-tree", "-r", "--name-only", "-z", base).split("\0"))
        for path in touched:
            if path in base_paths:
                git(reverted, "restore", "--source=" + base, "--staged", "--worktree", "--", path)
            else:
                (reverted / path).unlink(missing_ok=True)
        for test in named:
            fixed_result, fixed_cases = run_tests(fixed, command, [test], temp)
            if fixed_result == 1 or not all(status == "passed" for _, status in fixed_cases):
                continue
            result, reverted_cases = run_tests(reverted, command, [test], temp)
            passed_names = {name for name, status in fixed_cases if status == "passed"}
            if result == 1 and any(name in passed_names and status == "failed" for name, status in reverted_cases):
                fields["named_failed_when_reverted"].extend(
                    name for name, status in reverted_cases if name in passed_names and status == "failed"
                )
    return int(not (fields["suite_passed"] and fields["named_failed_when_reverted"]))


def main():
    parser = Parser(description=__doc__)
    for arg in ("repo_path", "base_commit", "fix_commit"):
        parser.add_argument(arg)
    parser.add_argument("--test-cmd", required=True)
    parser.add_argument("--named-test", required=True, action="append")
    parser.add_argument("--import-regex")
    fields = {"base_commit": None, "fix_commit": None, "touched_modules": [], "relevant_test_files": [], "suite_passed": None,
              "suite_total": None, "suite_test_names": [], "suite_passed_count": 0, "named_failed_when_reverted": [],
              "clean_candidate_before": None}
    try:
        code = check(parser.parse_args(), fields)
    except (OSError, ValueError, re.error, ET.ParseError, subprocess.SubprocessError):
        code = 2
    print(("Suite passed and a named test failed on revert.", "The suite or negative-control test failed verification.",
           "Required test evidence was unavailable.")[code], file=sys.stderr)
    print(json.dumps(redact_stop_report({"check": "revert_test", "result": ("pass", "fail", "blocked")[code],
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields})))
    return code


if __name__ == "__main__":
    sys.exit(main())
