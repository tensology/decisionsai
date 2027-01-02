"""Verification receipts come from completed tools, never the model's claims."""
from __future__ import annotations

import re
import shlex
from pathlib import PurePath


_CHECK = re.compile(
    r"\b(?:pytest\b|(?:npm|pnpm|yarn)\s+(?:test\b|run\s+(?:test|check|smoke|lint|typecheck|build)[\w:.-]*)"
    r"|(?:python[\d.]*\s+(?:-m\s+(?:pytest|unittest)|manage\.py\s+(?:test|check|makemigrations)"
    r"|(?:[^\s;|&]*/)?test_[^\s;|&]+\.py))"
    r"|node\s+[^\s;|&]*(?:check|test|smoke|probe)[^\s;|&]*|(?:ruff\s+check|mypy|pyright|tsc)\b)"
)
_VERIFIER_SCRIPT = re.compile(r"(?:^|/)(?:verify|check)[_-][^/]+\.(?:py|m?js)$")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")


def _executed_shell_body(command: str) -> str:
    """Unwrap the shell invocation emitted by the Codex command tool."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) == 3 and PurePath(argv[0]).name in {"sh", "bash", "zsh"} and argv[1] in {"-c", "-lc"}:
        return argv[2]
    return command


def check_keys(command: str) -> list[str]:
    # Inspect executed argv, not quoted text in echo/grep/cat or a model report.
    try:
        lexer = shlex.shlex(_executed_shell_body(command), posix=True, punctuation_chars=';&|<>\n')
        lexer.whitespace = ' \t\r'
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token and all(char in ';&|\n' for char in token):
            segments.append([])
        else:
            segments[-1].append(token)
    keys = []
    for args in segments:
        while args:
            if args[0] == 'env':
                args = args[1:]
                while len(args) > 1 and args[0] in {'-u', '--unset'} and _ENV_NAME.fullmatch(args[1]):
                    args = args[2:]
            elif re.match(r'^[A-Za-z_][A-Za-z_0-9]*=', args[0]):
                args = args[1:]
            elif args[0] == 'timeout' and len(args) > 2 and re.fullmatch(r'[\d.]+[smhd]?', args[1]):
                args = args[2:]
            elif args[:2] == ['rtk', 'proxy']:
                args = args[2:]
            else:
                break
        if not args:
            continue
        args[0] = PurePath(args[0]).name
        if len(args) > 2 and re.fullmatch(r'python[\d.]*', args[0]) and PurePath(args[1]).name == 'manage.py':
            candidate = [args[0], 'manage.py', *args[2:]]
        else:
            candidate = args
        is_verifier = (
            len(args) > 1
            and re.fullmatch(r"(?:python[\d.]*|node)", args[0])
            and _VERIFIER_SCRIPT.search(args[1])
        )
        if not is_verifier and not _CHECK.match(' '.join(candidate)):
            continue
        # Redirection and output filters do not identify a different check.
        end = next((i for i, arg in enumerate(args) if any(c in arg for c in '<>')), len(args))
        args = args[:end]
        # Output destinations do not change the check; test targets and filters do.
        # shortcut: unnamed outputs need a temp/evidence/report/output path; add argv schemas for other destinations.
        output_flag = re.compile(r"^--(?:output(?:-dir|-file)?|report(?:-dir|-file)?|evidence(?:-dir|-path)?|artifacts(?:-dir)?|junitxml|html)$")
        normalized = []
        skip_value = False
        script_index = None
        if (re.fullmatch(r"(?:python[\d.]*|node)", args[0]) and len(args) > 1
                and args[1] != "-m" and PurePath(args[1]).name != "manage.py"):
            script_index = next((i for i, arg in enumerate(args[1:], 1)
                                 if re.search(r"\.(?:py|m?js)$", arg)), None)
        for index, arg in enumerate(args):
            if skip_value:
                skip_value = False
                continue
            flag = arg.split('=', 1)[0]
            if output_flag.fullmatch(flag):
                skip_value = '=' not in arg
                continue
            if (script_index is not None and index > script_index
                    and not args[index - 1].startswith('-') and not arg.startswith('-')
                    and re.match(r"^(?:/tmp/|/private/tmp/|[^ ]*/(?:evidence|reports?|outputs?)/)", arg)
                    and not re.search(r"\.(?:py|[cm]?js)(?:::.*)?$", arg)):
                continue
            normalized.append(arg)
        key = shlex.join(normalized).removesuffix(' 2')
        if key not in keys:
            keys.append(key)
    return keys


def tool_exit_code(result: dict) -> int | None:
    for value in (result, result.get('structuredContent'), result.get('structured_content'), result.get('details')):
        if isinstance(value, dict):
            for key in ('exit_code', 'exitCode', 'code'):
                if type(value.get(key)) is int:
                    return value[key]
    return None


def verification_instruction(instruction: str) -> str:
    """Exclude the Development wrapper, whose evidence guidance is not a task requirement."""
    text = str(instruction or '')
    if text.lstrip().startswith('[DECISIONS DEVELOPMENT THREAD]'):
        _, marker, current = text.rpartition('\nCurrent user instruction:\n')
        if marker:
            text = current.split('\n\nAttached files for this turn:', 1)[0]
    return text.split('\n\nRetained proposal conversation evidence', 1)[0]


class VerificationReceipts:
    def __init__(self, instruction: str = ''):
        self.commands: dict[str, str] = {}
        self.checks: dict[str, dict] = {}
        self.history: list[dict] = []
        text = verification_instruction(instruction).lower()
        health_check = bool(re.search(r'\b(?:health[ -]?check|quote health|daily quote)\b', text))
        self.required = [name for name, pattern in (
            ('tests', r'\b(?:tests?|pytest|regressions?)\b'),
            ('acceptance', r'\b(?:check|confirm|verify)\b[^.\n]*\bacceptance criteri(?:on|a)\b'),
            # Hyphenated script names and "in the browser" / "browser downloads"
            # are not verification requirements.
            ('build', r'\b(?:production\s+build|build\s+check|run\s+(?:the\s+|a\s+|our\s+)?(?:production\s+)?build)(?![\w-])'),
            ('lint', r'\blint\b'),
            ('typecheck', r'\b(?:typecheck|typescript checks?|type checks?)\b'),
            ('browser', r'\b(?:playwright|e2e|browser\s+(?:check|tests?|spec)s?|run\s+(?:the\s+|a\s+)?browser(?:\s+check)?)\b'),
        ) if re.search(pattern, text)]
        if health_check:
            # A daily health check can produce HTTP/page checks, not a UI code review.
            self.required = [name for name in self.required if name != 'browser']

    @staticmethod
    def categories(key: str) -> set[str]:
        return {name for name, pattern in (
            ('tests', r'pytest|(?:\btest|:test)|smoke|playwright'),
            ('acceptance', r'(?:\s|/)(?:verify|check)[_-][^\s/]+\.(?:py|m?js)\b|\b(?:test|pytest|playwright)\b'),
            ('build', r'build'), ('lint', r'lint|ruff'),
            ('typecheck', r'typecheck|tsc|mypy|pyright'),
            ('browser', r'smoke|playwright|e2e|browser'),
        ) if re.search(pattern, key)}

    def observe(self, event) -> None:
        details = event.details
        call_id = str(details.get('call_id') or '')
        command = str(details.get('command') or '')
        if command:
            self.commands[call_id] = command
        if event.kind.value != 'tool_completed':
            return
        command = _executed_shell_body(command or self.commands.get(call_id, ''))
        keys = check_keys(command)
        if not keys:
            return
        code = details.get('exit_code')
        status = 'passed' if type(code) is int and code == 0 else 'failed' if (
            type(code) is int or details.get('status') == 'error'
        ) else 'unknown'
        if status == 'passed' and '|' in command and not (
            details.get('pipefail') is True or re.search(r'\bset\s+(?:-e\s+)?-o\s+pipefail\b', command)
        ):
            status = 'unknown'
        if status == 'passed' and ('||' in command or (';' in command and not details.get('errexit'))):
            status = 'unknown'
        # Store only the check identity, excluding environment assignments.
        for key in keys:
            receipt = {'check': key, 'status': status, 'exit_code': code}
            self.history.append(receipt)
            self.checks[key] = receipt

    def report(self) -> dict:
        rows = list(self.checks.values())
        covered = set().union(*(self.categories(r['check']) for r in rows if r['status'] == 'passed'))
        missing = [name for name in self.required if name not in covered]
        status = 'not_run' if not rows else 'failed' if any(r['status'] == 'failed' for r in rows) else (
            'unknown' if any(r['status'] == 'unknown' for r in rows) else 'passed'
        )
        if missing and status == 'passed':
            status = 'incomplete'
        return {'status': status, 'checks': rows, 'history': list(self.history), 'required': self.required, 'missing': missing}
