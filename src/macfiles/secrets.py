from __future__ import annotations

import html
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
from collections import deque
from itertools import islice
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import contextmanager
from urllib.parse import unquote

from .common import ToolError, digest, encoded, write_private
from .scan_ledger import ScanLedger


RULES = b"[extend]\nuseDefault = true\n"
COMMON_ARGS = (
    "--config", "{config}", "--gitleaks-ignore-path", "{ignore}", "--report-format", "json",
    "--report-path", "{report}", "--no-banner", "--no-color", "--ignore-gitleaks-allow",
    "--max-decode-depth", "5", "--timeout", "60",
)
DIR_TARGET = "inputs"
ARGV = {
    "stdin": ("stdin", *COMMON_ARGS, "--log-level", "debug"),
    "dir": ("dir", DIR_TARGET, *COMMON_ARGS, "--log-level", "trace", "--max-target-megabytes", "0"),
}
BATCH_VERSION = "8.30.1"
BATCH_BYTES = 64 * 1024 * 1024
BATCH_WORKERS = 3
BINARY_PREFIX_LINES = (1, 2, 3)
LOG_LINE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?:AM|PM)? (TRC|DBG|INF|WRN|ERR|FTL|PNC) (.*)$")
BYTE_SUMMARY = re.compile(r"scanned ~([0-9]{1,20}) bytes \([^()]+\) in \S+(?: \S+)*")
BINARY_SKIP_PATH = re.compile(r"skipping binary file mime_type=application/\S+ path=(\S+)")


def _resolve_gitleaks(executable):
    candidates = [executable] if os.path.dirname(executable) else [
        os.path.join(directory, executable) for directory in os.get_exec_path()
    ]
    for candidate in candidates:
        path = Path(os.path.realpath(candidate))
        if path.name == "gitleaks" and path.is_file() and os.access(path, os.X_OK):
            return str(path)
    raise ToolError("Gitleaks is required; install with brew install gitleaks")


def _scanner_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GITLEAKS_")}
    env["NO_COLOR"] = "1"
    return env


def _diagnostics(trace, finding_count, *, directory=False):
    seen = set()
    scanned = None
    binary = False
    for line in trace.splitlines():
        match = LOG_LINE.fullmatch(line)
        if not match:
            raise ToolError("Unrecognized Gitleaks diagnostic line format")
        level, message = match.groups()
        if level == "TRC" and message.startswith("scanning path path="):
            seen.add(message.removeprefix("scanning path path="))
        if level == "INF" and message.startswith("scanned"):
            count = BYTE_SUMMARY.fullmatch(message)
            if count is None or scanned is not None:
                raise ToolError("Unrecognized or duplicate Gitleaks byte-count diagnostic")
            scanned = int(count[1])
        if level in ("WRN", "ERR", "FTL", "PNC"):
            if not (level == "WRN" and finding_count and message == f"leaks found: {finding_count}"):
                raise ToolError("Unexpected Gitleaks warning or error diagnostic")
        if message.startswith("skipping"):
            if (not directory and level == "DBG" and not binary and
                    message.startswith("skipping binary file mime_type=application/")):
                binary = True
            elif not (directory and level == "TRC" and (
                    message.startswith("skipping finding: ") or
                    re.match(r"skipping [\w.-]+ finding \(.*rule takes precedence", message))):
                raise ToolError("Unexpected Gitleaks skip diagnostic")
    if scanned is None:
        raise ToolError("Missing Gitleaks byte-count diagnostic")
    return seen, scanned, binary


def _complete_traversal(trace, paths, finding_count, byte_count):
    try:
        proof = _diagnostics(trace, finding_count, directory=True)
    except ToolError:
        return False
    return proof == ({str(path) for path in paths}, byte_count, False)


def _binary_skip_hints(trace, labels):
    expected = set(labels)
    skipped = set()
    for line in trace.splitlines():
        diagnostic = LOG_LINE.fullmatch(line)
        if diagnostic and diagnostic[1] == "DBG":
            match = BINARY_SKIP_PATH.fullmatch(diagnostic[2])
            if match and match[1] in expected:
                skipped.add(match[1])
    return skipped


def _check_stop(stop):
    if stop is not None and stop.is_set():
        raise ToolError("Secret scan cancelled; nothing published")


def _run_cancellable(argv, options, stop, text):
    _check_stop(stop)
    timeout = options.pop("timeout")
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.PIPE if text is not None else None, **options) as child:
        finished = threading.Event()

        def cancel_child():
            while not finished.wait(.1):
                if stop.is_set():
                    child.kill()
                    return

        # A single communicate call owns the pipe. Retrying a timed-out
        # communicate on POSIX can strand input that has yet to be written.
        watcher = threading.Thread(target=cancel_child)
        try:
            watcher.start()
            stdout, stderr = child.communicate(text, timeout=timeout)
            _check_stop(stop)
            return subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)
        except BaseException:
            child.kill()
            raise
        finally:
            finished.set()
            if watcher.ident is not None:
                watcher.join()


class NeedsRedaction(Exception):
    """A staged optimistic pass found a secret and must rerun normal redaction."""


class Scanner:
    # Advance when code changes scan coverage or finding semantics without
    # changing the detector binary, argument templates or rules.
    VERDICT_CONTRACT = 2

    def __init__(self, executable=None):
        executable = executable or os.environ.get("MACFILES_GITLEAKS", "gitleaks")
        self.executable = _resolve_gitleaks(executable)
        self.binary_hash = digest(Path(self.executable).read_bytes())
        try:
            version = subprocess.run([self.executable, "version"], capture_output=True,
                                     encoding="utf-8", env=_scanner_env(), timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ToolError("Cannot identify the Gitleaks binary") from None
        if version.returncode or not version.stdout.strip():
            raise ToolError("Cannot identify the Gitleaks binary")
        self.version = version.stdout.strip()
        self.redactions = 0
        self._clean_inputs = set()
        self.identity = digest(encoded({
            "binary": self.binary_hash, "version": version.stdout, "rules": digest(RULES),
            "argv": ARGV, "batch_version": BATCH_VERSION, "binary_prefix_lines": BINARY_PREFIX_LINES,
            "verdict_contract": self.VERDICT_CONTRACT,
        }))
        self.ledger = ScanLedger(self.identity, self._clean_inputs)
        self._pending = None
        self._batch_supported = version.stdout.strip() == BATCH_VERSION

    def _scan(self, mode, directory, *, stop=None, **kwargs):
        argv = [arg.format(config=str(Path(directory) / "rules.toml"),
                           report=str(Path(directory) / "report.json"), ignore=directory)
                for arg in ARGV[mode]]
        argv = [self.executable, *argv]
        options = dict(encoding="utf-8", cwd=directory, env=_scanner_env(), timeout=65)
        if stop is None:
            return subprocess.run(argv, capture_output=True, **options, **kwargs)
        return _run_cancellable(argv, options, stop, kwargs.get("input"))

    def findings(self, text, *, scope=None):
        if not text:
            return []
        fingerprint = hashlib.sha256(text.encode()).digest()
        self.ledger.observe(fingerprint, scope)
        if fingerprint in self._clean_inputs:
            return []
        if self._pending is not None:
            self._pending[fingerprint] = text
            return []  # Staging only; verify_pending must succeed before publication.
        rows = self._checked_stdin(text)
        if not rows:
            self._clean_inputs.add(fingerprint)
        return rows

    def _checked_stdin(self, text, stop=None):
        options = {} if stop is None else {"stop": stop}
        rows, binary = self._scan_stdin(text, **options)
        if binary:
            for prefix_lines in BINARY_PREFIX_LINES:
                rows, binary = self._scan_stdin("\n" * prefix_lines + text, **options)
                if not binary:
                    break
            if binary:
                raise ToolError("Secret scanner still skipped the shifted input; nothing published")
            for row in rows:
                for field in ("StartLine", "EndLine"):
                    line = row.get(field) if isinstance(row, dict) else None
                    if type(line) is not int or line <= prefix_lines:
                        raise ToolError("Secret scanner returned invalid shifted locations")
                    row[field] = line - prefix_lines
        return rows

    def _scan_stdin(self, text, *, stop=None):
        _check_stop(stop)
        # The clean report alone cannot prove Gitleaks actually read the text.
        with tempfile.TemporaryDirectory(prefix="macfiles-scan-") as directory:
            (Path(directory) / "rules.toml").write_bytes(RULES)
            report = Path(directory) / "report.json"
            write_private(report, b"")
            try:
                result = self._scan("stdin", directory, stop=stop, input=text)
                rows = json.loads(report.read_text())
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise ToolError("Secret scanner failed or returned an invalid report; nothing published") from None
        if result.returncode not in (0, 1) or not isinstance(rows, list) or (result.returncode == 1 and not rows):
            raise ToolError("Secret scanner exit/report mismatch")
        proof = _diagnostics(result.stderr, len(rows))
        if proof == (set(), 0, True) and not rows:
            return rows, True
        if proof != (set(), len(text.encode("utf-8")), False):
            raise ToolError("Gitleaks byte-count or stdin traversal did not match the complete input; nothing published")
        return rows, False

    def save_ledger(self, store):
        if digest(Path(self.executable).read_bytes()) != self.binary_hash:
            raise ToolError("Secret scanner changed during verification; retry")
        self.ledger.save(store)

    @contextmanager
    def staged_batch(self):
        if self._pending is not None:
            raise ToolError('Nested scanner batch')
        self._pending = {}
        try:
            yield
            if self._pending:
                raise ToolError('Unverified scanner batch; nothing published')
        finally:
            self._pending = None

    def can_batch(self):
        return self._batch_supported

    def verify_pending(self):
        if self._pending is None or not self._pending:
            return
        pending, self._pending = self._pending, {}
        if not self.can_batch():
            if self._verify_separately(pending):
                raise NeedsRedaction()
            return
        batches = self._batches(pending)
        first = next(batches)
        second = next(batches, None)
        if second is None:
            found, clean = self._verify_batch(first)
            self._clean_inputs.update(clean)
        else:
            # A running worker owns its scanner workspace. Only this thread
            # merges verdicts, and it signals every worker before joining on failure.
            found = False
            stop = threading.Event()
            with ThreadPoolExecutor(max_workers=BATCH_WORKERS) as workers:
                try:
                    jobs = deque([workers.submit(self._verify_batch, first, stop),
                                  workers.submit(self._verify_batch, second, stop)])
                    del first, second
                    for batch in batches:
                        if len(jobs) == BATCH_WORKERS:
                            positive, clean = jobs.popleft().result()
                            found |= positive
                            self._clean_inputs.update(clean)
                        jobs.append(workers.submit(self._verify_batch, batch, stop))
                    for job in jobs:
                        positive, clean = job.result()
                        found |= positive
                        self._clean_inputs.update(clean)
                except BaseException:
                    stop.set()
                    raise
        if found:
            raise NeedsRedaction()

    @staticmethod
    def _batches(pending, limit=None):
        limit = BATCH_BYTES if limit is None else limit
        batch, size = {}, 0
        for key, value in pending.items():
            data = value.encode()
            if batch and size + len(data) > limit:
                yield batch
                batch, size = {}, 0
            batch[key] = data
            size += len(data)
        if batch:
            yield batch

    def findings_many(self, texts, *, batch_bytes, scopes=None):
        """Verify independent complete inputs and return one report per input."""
        if self._pending is not None:
            raise ToolError("Cannot resolve reports inside a staged batch")
        if scopes is None and len(texts) <= 1:
            return [self.findings(text) for text in texts]
        scopes = [None] * len(texts) if scopes is None else scopes
        if not self.can_batch():
            return [self.findings(text, scope=scope) for text, scope in zip(texts, scopes, strict=True)]
        fingerprints, pending = [], {}
        for text, scope in zip(texts, scopes, strict=True):
            key = hashlib.sha256(text.encode()).digest() if text else None
            fingerprints.append(key)
            if key is not None:
                self.ledger.observe(key, scope)
                if key not in self._clean_inputs:
                    pending[key] = text
        if not pending:
            return [[] for _ in fingerprints]
        batches = iter(self._batches(pending, batch_bytes))
        reports = {}
        stop = threading.Event()
        with ThreadPoolExecutor(max_workers=BATCH_WORKERS) as workers:
            try:
                jobs = deque()
                for batch in batches:
                    jobs.append(workers.submit(self._batch_reports, batch, stop))
                    if len(jobs) == BATCH_WORKERS:
                        reports.update(jobs.popleft().result())
                for job in jobs:
                    reports.update(job.result())
            except BaseException:
                stop.set()
                raise
        if reports.keys() != pending.keys():
            raise ToolError("Secret scanner returned missing or unexpected input reports")
        self._clean_inputs.update(key for key, findings in reports.items() if not findings)
        return [reports.get(key, []) for key in fingerprints]

    def _batch_reports(self, pending, stop):
        complete, rows, labels, skipped = self._directory_report(pending, stop)
        if complete:
            groups = {label: [] for label in labels}
            for row in rows:
                if (not isinstance(row, dict) or not isinstance(row.get('File'), str)
                        or row['File'] not in groups):
                    break
                groups[row['File']].append(row)
            else:
                return {key: groups[label] for key, label in zip(pending, labels)}
        if len(pending) == 1:
            key, data = next(iter(pending.items()))
            return {key: self._checked_stdin(data.decode(), stop)}
        # A failed run supplies no verdicts. Its binary skip lines only route retries.
        if skipped:
            results, remaining = {}, {}
            for (key, data), label in zip(pending.items(), labels, strict=True):
                if label in skipped:
                    results[key] = self._checked_stdin(data.decode(), stop)
                else:
                    remaining[key] = data
            if remaining:
                results.update(self._batch_reports(remaining, stop))
            return results
        middle = len(pending) // 2
        entries = iter(pending.items())
        left = dict(islice(entries, middle))
        results = self._batch_reports(left, stop)
        results.update(self._batch_reports(dict(entries), stop))
        return results

    def _directory_report(self, pending, stop):
        _check_stop(stop)
        # Directory and stdin share a reader, but pipe reads can move the fragment boundaries.
        # Separate files keep one input from affecting another input's boundaries.
        # Logs must show every file visited, with no skipped/error path. Retry incomplete proofs on smaller batches.
        with tempfile.TemporaryDirectory(prefix='macfiles-scan-') as directory:
            root = Path(directory)
            data = root / DIR_TARGET
            data.mkdir(mode=0o700)
            config = root / 'rules.toml'
            config.write_bytes(RULES)
            report = root / 'report.json'
            write_private(report, b'')
            paths = []
            for index, text in enumerate(pending.values()):
                _check_stop(stop)
                path = data / (str(index) + '.txt')
                write_private(path, text)
                paths.append(path)
            try:
                # The stable relative target stays outside path-sensitive allowlists.
                result = self._scan("dir", directory, stop=stop)
                rows = json.loads(report.read_text())
            except (OSError, ValueError, subprocess.TimeoutExpired):
                raise ToolError('Batch secret scanner failed; nothing published') from None
            if result.returncode not in (0, 1) or not isinstance(rows, list) or (result.returncode == 1 and not rows):
                raise ToolError('Batch secret scanner exit/report mismatch')
            labels = [str(Path(data.name) / path.name) for path in paths]
            complete = _complete_traversal(result.stderr, labels, len(rows), sum(map(len, pending.values())))
            try:
                complete = complete and all(path.read_bytes() == expected
                                            for path, expected in zip(paths, pending.values()))
            except OSError:
                complete = False
        _check_stop(stop)
        skipped = set() if complete else _binary_skip_hints(result.stderr, labels)
        return complete, rows, labels, skipped

    def _verify_batch(self, pending, stop=None):
        reports = self._batch_reports(pending, stop)
        clean = {key for key, rows in reports.items() if not rows}
        return len(clean) != len(pending), clean

    def _verify_separately(self, pending):
        self._pending = None
        scope = self.ledger.scope
        self.ledger.scope = None
        try:
            found = False
            for value in pending.values():
                found |= bool(self.findings(value))
            return found
        finally:
            self._pending = {}
            self.ledger.scope = scope

    def corpus(self, value):
        strings = []

        def gather(v):
            if isinstance(v, str):
                strings.append(v)
            elif isinstance(v, dict):
                for k, item in v.items():
                    gather(k)
                    gather(item)
            elif isinstance(v, list):
                for item in v:
                    gather(item)

        gather(value)
        strings = list(dict.fromkeys(strings))
        lines, owners = [], []
        for index, s in enumerate(strings):
            for variant in dict.fromkeys([s, html.unescape(unquote(s))]):
                parts = ("value = " + variant).split("\n")
                lines.extend(parts)
                owners.extend([{index} for _ in parts])
        structured = encoded(value).decode().split("\n")
        lines.extend(structured)
        by_string = {s: i for i, s in enumerate(strings)}
        decoder = json.JSONDecoder()
        for line in structured:
            # Pretty JSON puts each scalar value on one line. Parse it once instead of
            # serializing every source string again for every line of a large record.
            part = line.lstrip()
            owner = -1
            if part.startswith('"'):
                scalar, end = decoder.raw_decode(part)
                tail = part[end:].lstrip()
                if tail.startswith(":"):
                    part = tail[1:].lstrip()
                    scalar = decoder.raw_decode(part)[0] if part.startswith('"') else None
                if isinstance(scalar, str):
                    owner = by_string[scalar]
            owners.append({owner})
        return strings, lines, owners, len(lines) - len(structured)

    def sanitize(self, value):
        strings, lines, owners, offset = self.corpus(value)
        findings = self.findings("\n".join(lines))
        # Also scan the exact output independently: detector context/fragment boundaries differ.
        for row in self.findings(encoded(value).decode()):
            row = dict(row)
            row["StartLine"] += offset
            row["EndLine"] += offset
            findings.append(row)
        if not findings:
            return value
        secrets, blocked = set(), set()
        for row in findings:
            secret = row.get("Secret")
            start, end = row.get("StartLine"), row.get("EndLine")
            if not isinstance(secret, str) or not secret or not isinstance(start, int) or not isinstance(end, int):
                raise ToolError("Secret scanner finding was incomplete")
            if start < 1 or end < start or end > len(owners):
                raise ToolError("Secret scanner returned invalid locations")
            affected = set().union(*owners[start-1:end])
            if -1 in affected:
                raise ToolError("Cannot safely locate a structured secret; nothing published")
            for i in affected:
                if secret in strings[i]:
                    secrets.add(secret)
                else:
                    # Raw occurrences elsewhere do not make this encoded occurrence safe.
                    blocked.add(i)
        replacements = {}
        for i, s in enumerate(strings):
            out = "[REDACTED: encoded secret]" if i in blocked else s
            for secret in sorted(secrets, key=len, reverse=True):
                out = out.replace(secret, "[REDACTED]")
            replacements[s] = out
        self.redactions += len(findings)

        def transform(v):
            if isinstance(v, str):
                return replacements[v]
            if isinstance(v, list):
                return [transform(item) for item in v]
            if isinstance(v, dict):
                out = {transform(k): transform(item) for k, item in v.items()}
                if len(out) != len(v):
                    raise ToolError("Redaction would collide metadata keys")
                return out
            return v

        result = transform(value)
        # The serialized representation is a separate detector input, not merely a transport.
        if self.findings("\n".join(self.corpus(result)[1])) or self.findings(encoded(result).decode()):
            raise ToolError("Final secret verification failed; nothing published")
        return result
