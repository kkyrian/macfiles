from __future__ import annotations

import copy
import fcntl
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .locks import acquire
from .common import ToolError, digest, encoded, private_dir, write_private, write_tree_file
from .config import signature
from .media import extract_inline_images, image_kind
from . import knowledge, generations
from .reuse import Reuse
from .scan_ledger import REFRESH_METADATA


REFRESH_FIELDS = ('refreshed', 'sources', 'refresh_work', 'logical_bytes_without_manifest', 'reading_bytes')


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def record_key(record):
    return record["source"] + "-" + digest(record["source_id"].encode())[:24]


def record_warnings(record):
    warnings = {}
    for field, status in record.get('coverage', {}).items():
        if knowledge.coverage_gap(status):
            label = record['source'] + '.' + field + ':' + status
            warnings[label] = warnings.get(label, 0) + 1
    for item in record.get('attachments', []):
        if item['status'] in ('native-reference', 'local-reference', 'unavailable-locally', 'unsupported-binary-reference'):
            label = record['source'] + '.attachment:' + item['status']
            warnings[label] = warnings.get(label, 0) + 1
    return warnings


def quote_markdown(text):
    # Do not allow source titles to insert active Markdown links, images, or HTML.
    return str(text).replace("\n", " ").replace("\r", " ").translate(
        str.maketrans({c: "\\" + c for c in "\\`*_{}[]()#+-.!|<>"}))


class Store:
    def __init__(self, root: Path, *, private_worker=False):
        self.private_worker = private_worker
        self.reuse_links = not private_worker
        self.root = root.absolute()
        self.internal = self.root / "state"
        self.current = self.internal / "current"
        self.stage = self.internal / "staging/combined"
        self.previous = self.internal / "previous"
        self.knowledge = self.root / "copies"
        self.legacy = []

    def __enter__(self):
        resolved = self.root.resolve()
        if any((p / ".git").exists() for p in [resolved, *resolved.parents]):
            raise ToolError("Export data must live outside Git repositories")
        generations.initialize(self.root)
        self.lock = os.open(self.internal / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            acquire(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as error:
            os.close(self.lock)
            if isinstance(error, BlockingIOError):
                raise ToolError("Another macfiles operation is running") from None
            raise
        try:
            for path in (self.current, self.stage, self.previous):
                if path.is_symlink():
                    raise ToolError("Unexpected symlink in managed data")
            if not self.private_worker:
                self.reconcile()
                generations.prune(self.root)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *args):
        os.close(self.lock)

    def remove(self, path):
        if path not in [self.current, self.stage, self.previous, *self.legacy]:
            raise ToolError("Refusing unmanaged deletion")
        generations.remove(path)

    @staticmethod
    def source_policy(config, source):
        return digest(encoded([config[source], config["attachments"] if source == "notes" else None]))

    def reconcile(self, config=None):
        """The live tokens, never a cached current pointer, choose the private snapshots."""
        live = {k: v for k, v in generations.live_generations(self.root).items() if k in ("notes", "reminders")}
        for source, generation in list(live.items()):
            try:
                meta = json.loads((generation / "source.json").read_text())
                if meta["source"] != source:
                    raise ValueError()
                if config is not None and meta["policy"] != self.source_policy(config, source):
                    generations.remove(self.knowledge / source)
                    del live[source]
            except (OSError, ValueError, KeyError, TypeError):
                generations.remove(self.knowledge / source)
                del live[source]
        tokens = {source: generation.name for source, generation in live.items()}
        try:
            if json.loads((self.current / "tokens.json").read_text()) == tokens:
                return
        except (OSError, ValueError):
            pass
        self.remove(self.current)
        self.remove(self.previous)
        if not live:
            return
        private_dir(self.current)
        private_dir(self.current / "records")
        private_dir(self.current / "reading")
        records, stats, proofs, environments, warnings = [], {}, {}, {}, {}
        scans = None
        base, refresh = None, None
        for source, generation in live.items():
            snapshot = generation / "snapshot"
            manifest = json.loads((snapshot / "manifest.json").read_text())
            facts = json.loads((snapshot / "refresh.json").read_text())
            base, refresh = manifest, facts
            entries = [entry for entry in manifest["records"] if entry["source"] == source]
            records.extend(entries)
            stats[source] = facts["sources"].get(source, {})
            for path in (snapshot / "records").glob(source + "-*.json"):
                os.link(path, self.current / "records" / path.name, follow_symlinks=False)
            # The public folder is the authority for the reading bytes, too.
            generations.clone(self.knowledge / source, self.current / "reading" / source)
            (self.current / "reading" / source / ".generation").unlink(missing_ok=True)
            try:
                receipt = json.loads((snapshot / "reuse.json").read_text())
                environments[source] = receipt.get("environments", {}).get(source)
                proofs.update({k: v for k, v in receipt["records"].items() if k.startswith(source + "-")})
            except (OSError, ValueError, KeyError):
                pass
            warnings.update({k: v for k, v in manifest.get("coverage_warnings", {}).items() if k.startswith(source + ".")})
            try:
                ledger = json.loads((snapshot / "scans.json").read_text())
                # Check the original binding before merging exact detector verdicts.
                checksum = ledger.pop("checksum")
                if checksum != digest(encoded(ledger)) or ledger["manifest"] != digest((snapshot / "manifest.json").read_bytes()) or ledger.get("refresh_metadata") != digest((snapshot / "refresh.json").read_bytes()):
                    raise ValueError()
                if scans is None:
                    scans = dict(ledger, references={})
                if scans["identity"] == ledger["identity"]:
                    scans["references"].update({k: v for k, v in ledger["references"].items() if k.startswith(source + "-")})
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if config is not None:
            for name in ("notes", "reminders"):
                if config[name]["enabled"] and name not in stats:
                    stats[name] = {"state": "not-refreshed", "checked_at": None}
        base = dict(base, records=records, counts={s: sum(e["source"] == s for e in records) for s in ("notes", "reminders")}, coverage_warnings=warnings)
        if config is not None:
            base["policy"] = signature(config)
        base["records"].sort(key=lambda r: (str(r.get("modified") or ""), r["record_id"]), reverse=True)
        raw = encoded(base)
        refresh = dict(refresh, sources=stats, manifest_sha256=digest(raw))
        write_private(self.current / "manifest.json", raw)
        write_private(self.current / "refresh.json", encoded(refresh))
        if proofs or any((g / "snapshot/reuse.json").exists() for g in live.values()):
            write_private(self.current / "reuse.json", encoded({"environments": environments, "records": proofs}))
        # This guide is private; the separately scanned guides swap with each public folder.
        write_private(self.current / "reading/README.md", knowledge.readme(base).encode())
        if scans is not None:
            scans["manifest"] = digest(raw)
            scans["refresh_metadata"] = digest(encoded(refresh))
            write_private(self.current / "scans.json", encoded(dict(scans, checksum=digest(encoded(scans)))))
        write_private(self.current / "tokens.json", encoded(tokens))

    def revoke(self, sources=("notes", "reminders")):
        if not self.private_worker:
            # Resolve tokens before removal. Never recover a hidden directory from private state.
            try:
                generations.live_generations(self.root)
            except ToolError:
                pass  # A damaged token cannot prevent immediate revocation.
            for source in sources:
                generations.remove(self.knowledge / source)
        for path in (self.current, self.stage, self.previous):
            self.remove(path)
        if not self.private_worker:
            generations.prune(self.root)

    def prepare(self, config):
        expected = signature(config)
        self.remove(self.stage)
        self.remove(self.previous)
        if (self.current / "reading").is_symlink():
            self.revoke()
            raise ToolError("Unexpected reading symlink; reading copies revoked")
        if not self.private_worker:
            self.reconcile(config)
            generations.prune(self.root)
        elif self.current.exists():
            try:
                prior = json.loads((self.current / "manifest.json").read_text())
                if prior.get("policy") != expected:
                    self.remove(self.current)
            except (OSError, ValueError):
                self.remove(self.current)
        return expected

    def commit_stage(self, config, scanner, source=None, policy_guard=None):
        if self.private_worker:
            self.remove(self.current)
            self.stage.rename(self.current)
            return
        manifest = json.loads((self.stage / "manifest.json").read_text())
        names = [source] if source in ("notes", "reminders") else [name for name in ("notes", "reminders")
                   if config[name]["enabled"] or (self.knowledge / name).exists() or any(r["source"] == name for r in manifest["records"])]
        if not names:
            self.remove(self.current)
            self.stage.rename(self.current)
            write_private(self.current / "tokens.json", encoded({}))
            return
        for name in names:
            generation = generations.new_generation(self.root)
            generations.clone(self.stage, generation / "snapshot")
            write_private(generation / "source.json", encoded({"source": name, "policy": self.source_policy(config, name)}))
            reading = self.internal / "staging" / generation.name
            source_tree = self.stage / "reading" / name
            if source_tree.exists():
                generations.clone(source_tree, reading)
            else:
                private_dir(reading)
            # Each source owns its guide and check time. No private refresh JSON is exposed.
            facts = json.loads((self.stage / "refresh.json").read_text())
            checked = facts.get("sources", {}).get(name, {}).get("checked_at") or facts["refreshed"]
            guide = knowledge.source_readme(manifest, name, checked)
            if scanner.findings(guide):
                raise ToolError("Reading guide failed secret verification")
            # Unlink a cloned guide before writing, so no verified hard link is changed.
            (reading / "README.md").unlink(missing_ok=True)
            write_private(reading / "README.md", guide.encode())
            if hasattr(scanner, "verify_pending"):
                scanner.verify_pending()
            if policy_guard and not policy_guard():
                self.revoke()
                raise ToolError("Config changed during publication; export revoked")
            generations.publish(self.root, name, reading, generation)
        self.remove(self.stage)
        self.remove(self.current)
        self.reconcile(config)
        generations.prune(self.root)

    def load(self, config):
        self.prepare(config)
        try:
            raw = self.read_private_bytes(Path("manifest.json"))
            manifest = json.loads(raw)
        except (OSError, ValueError):
            raise ToolError("No current export for this configuration; run refresh") from None
        if not isinstance(manifest, dict):
            self.revoke()
            raise ToolError("Invalid export manifest; run refresh")
        if manifest.get("version") != 3:
            raise ToolError("Export format changed; run macfiles refresh")
        try:
            refresh = json.loads(self.read_private_bytes(REFRESH_METADATA))
            if (not isinstance(refresh, dict) or refresh.pop("manifest_sha256", None) != digest(raw)
                    or set(refresh) != set(REFRESH_FIELDS) or refresh.keys() & manifest.keys()):
                raise ValueError()
        except (OSError, ValueError):
            raise ToolError("Missing or invalid refresh metadata; run macfiles refresh --full") from None
        return manifest | refresh

    def status(self, config):
        try:
            manifest = self.load(config)
        except ToolError:
            manifest = {"state": "not-refreshed"}
        try:
            attempt_path = self.internal / "last-attempt.json"
            if attempt_path.is_symlink():
                raise ToolError("Unexpected refresh-status symlink; restore private state before retrying")
            attempt = json.loads(attempt_path.read_text())
        except (OSError, ValueError):
            attempt = None
        result = {"export": manifest, "last_attempt": attempt, "path": str(self.knowledge)}
        if manifest.get("version") == 3:
            result["refresh_metadata_path"] = str(self.current / REFRESH_METADATA)
        return result

    def publish(self, records, config, scanner, source_stats, policy_guard=None, full=False, retained=None, native_inputs=None, preserved=None, refreshed_source=None, retry_redaction=True):
        from .secrets import Scanner, NeedsRedaction
        records = list(records)
        if full and type(scanner) is Scanner:
            scanner._clean_inputs.clear()
        # Optimistic work remains in private staging until every exact detector input passes.
        if type(scanner) is Scanner and scanner._pending is None:
            before = scanner.redactions
            try:
                with scanner.staged_batch():
                    return self._publish(records, config, scanner, source_stats, policy_guard, full, retained, native_inputs, preserved, refreshed_source)
            except NeedsRedaction:
                scanner.redactions = before
                if not retry_redaction:
                    raise
        return self._publish(records, config, scanner, source_stats, policy_guard, full, retained, native_inputs, preserved, refreshed_source)

    def _publish(self, records, config, scanner, source_stats, policy_guard=None, full=False, retained=None, native_inputs=None, preserved=None, refreshed_source=None):
        retained = retained or {}
        preserved = preserved or {}
        native_inputs = native_inputs or {}
        records = list(records) + [{'source': row[0]['source'], 'source_id': row[0]['source_id']} for row in retained.values()]
        policy = self.prepare(config)
        started = time.perf_counter()
        sources = (set(source_stats) | {row['source'] for row in records}) - preserved.keys()
        reuse = Reuse(self, scanner, policy, sources, full)
        ledger = getattr(scanner, "ledger", None)
        if ledger is not None:
            ledger.begin(self.current, full)
        private_dir(self.stage)
        private_dir(self.stage / "records")
        private_dir(self.stage / "assets")
        private_dir(self.stage / "reading")
        index, used, finalized = [], set(), []
        cached, fingerprints, redactions = {}, {}, {}
        reused = 0
        try:
            for original in records:
                record = copy.deepcopy(original)
                key = record_key(record)
                if key in used:
                    raise ToolError("Duplicate record identity; nothing published")
                used.add(key)
                if key in retained:
                    if ledger is not None:
                        ledger.select(key, "source", retain=True)
                    safe, markdown, receipt = copy.deepcopy(retained[key])
                    cached[key] = (copy.deepcopy(safe), markdown, receipt)
                    fingerprints[key] = receipt['input']
                    before = scanner.redactions
                    scanner.redactions += receipt['source_redactions']
                    for attachment in safe.get('attachments', []):
                        if attachment.get('path'):
                            old_path = Path('reading') / attachment['path']
                            target = Path('assets') / (attachment['sha256'] + Path(attachment['path']).suffix)
                            if not (self.stage / target).exists():
                                content = self.read_private_bytes(old_path)
                                if digest(content) != attachment['sha256']:
                                    raise ToolError('Retained attachment changed; retry')
                                self.put(target, content)
                            attachment['path'] = str(target)
                else:
                    if record["source"] == "notes" and isinstance(record.get("html"), str):
                        record.setdefault("attachments", [])
                        def publish_inline(raw, extension):
                            identity = digest(raw)
                            attachment = {"id": "inline-" + identity, "origin": "native-html-inline-image",
                                          "sha256": identity, "bytes": len(raw), "status": "native-reference",
                                          "screening": "image-screening-deferred"}
                            if config["attachments"] == "copy-local-images":
                                relative = Path("assets") / (identity + extension)
                                if not (self.stage / relative).exists():
                                    self.put(relative, raw)
                                attachment.update({"status": "copied-local-image", "path": str(relative)})
                            record["attachments"].append(attachment)
                            return "macfiles-inline:" + identity
                        record["html"] = extract_inline_images(record["html"], publish_inline)
                    for attachment in record.get("attachments", []):
                        local = attachment.pop("_local_path", None)
                        if local and config["attachments"] == "copy-local-images":
                            self.copy_image(attachment, Path(local))
                        elif local:
                            # Explicit local path is usable provenance, but only for included attachments.
                            attachment["local_reference"] = local
                    fingerprints[key] = digest(encoded(record))
                    prior = reuse.get(key, fingerprints[key])
                    before = scanner.redactions
                    if ledger is not None:
                        ledger.select(key, "source", retain=bool(prior))
                    if prior:
                        safe, _, receipt = prior
                        cached[key] = (copy.deepcopy(safe), prior[1], prior[2])
                        scanner.redactions += receipt['source_redactions']
                        # Cached records carry final reading paths; this phase uses staged asset paths.
                        for attachment in safe.get('attachments', []):
                            if attachment.get('path'):
                                attachment['path'] = str(Path('assets') / (attachment['sha256'] + Path(attachment['path']).suffix))
                    else:
                        try:
                            safe = scanner.sanitize(record)
                        except ToolError as error:
                            raise ToolError(f"{key}: {error}") from None
                redactions[key] = scanner.redactions - before
                if safe["source"] != original["source"] or safe["source_id"] != original["source_id"]:
                    raise ToolError("Scanner changed native identity; nothing published")
                finalized.append(safe)
                index.append({"record_id": key, "source": safe["source"], "title": safe["title"],
                              "created": safe.get("created"), "modified": safe.get("modified")})
            index.sort(key=lambda r: (str(r.get("modified") or ""), r["record_id"]), reverse=True)
            by_key = dict(zip([record_key(r) for r in records], finalized))
            # Visible-text redaction changes HTML and coverage only. Resolve paths
            # first so each note can scan visible text and render in one pass.
            readable_paths = knowledge.paths(by_key)
            native_paths = {(r['source'], r['source_id'].casefold()): readable_paths[k] for k, r in by_key.items()}
            entries = {r['record_id']: r for r in index}
            notes_total = sum(row['source'] == 'notes' for row in records
                              if record_key(row) not in retained)
            notes_prepared = 0
            for key, safe in by_key.items():
                document = readable_paths[key]
                for attachment in safe.get("attachments", []):
                    if attachment.get("path"):
                        old_path = Path(attachment["path"])
                        target = knowledge.asset_path(document, attachment)
                        if not (self.stage / "reading" / target).exists():
                            self.put(Path("reading") / target, (self.stage / old_path).read_bytes())
                        attachment["path"] = str(target)
                parent_id = safe.get("rich", {}).get("parent_id")
                parent = native_paths.get(("reminders", parent_id.casefold())) if parent_id else None
                prior = cached.get(key)
                tree = None
                if prior is None and safe["source"] == "notes":
                    if ledger is not None:
                        ledger.select(key, "source")
                    before = scanner.redactions
                    tree = knowledge.redact_visible_html(safe, scanner)
                    redactions[key] += scanner.redactions - before
                data = None
                if prior and safe == prior[0]:
                    previous = self.read_private_bytes(Path('records') / (key + '.json'))
                    if digest(previous) == prior[2]['record_hash']:
                        data = previous
                if data is None:
                    data = encoded(safe)
                record_hash = digest(data)
                render_input = digest(encoded([record_hash, str(document), str(parent) if parent else None]))
                before = scanner.redactions
                render_reused = prior and prior[2].get('render_input') == render_input
                if ledger is not None:
                    ledger.select(key, "markdown", retain=bool(render_reused))
                if render_reused:
                    markdown = prior[1]
                    scanner.redactions += prior[2]['render_redactions']
                    reused += 1
                else:
                    markdown = knowledge.render(safe, document, parent, soup=tree)
                    del tree
                    # Conversion can expose secrets previously separated by markup. Scan the final view too.
                    markdown = scanner.sanitize(markdown)
                    if scanner.findings(markdown):
                        raise ToolError("Markdown failed secret verification")
                    knowledge.verify_markdown(markdown, scanner, {
                        knowledge.relative_link(a["path"], document) for a in safe.get("attachments", []) if a.get("path")})
                markdown_bytes = markdown.encode()
                markdown_hash = digest(markdown_bytes)
                self.put(Path("reading") / document, markdown_bytes)
                record_reused = prior and prior[2].get('record_hash') == record_hash
                if ledger is not None:
                    ledger.select(key, "record", retain=bool(record_reused))
                if not record_reused and scanner.findings(data.decode()):
                    raise ToolError("Serialized record failed secret verification")
                self.put(Path("records") / (key + ".json"), data)
                reuse.new[key] = {'input': fingerprints[key], 'record_hash': record_hash,
                                  'document': str(document), 'markdown_hash': markdown_hash,
                                  'render_input': render_input, 'source_redactions': redactions[key],
                                  'render_redactions': scanner.redactions - before}
                if key in native_inputs:
                    reuse.new[key]['native_input'] = native_inputs[key]
                entry = entries[key]
                account, locations = knowledge.location(safe)
                entry.update({"path": str(document), "bytes": len(markdown_bytes),
                              "location": " / ".join([account, *locations])})
                if safe["source"] == "reminders":
                    meta = knowledge.metadata(safe)
                    entry.update({k: meta[k] for k in ("completed", "due") if k in meta})
                reuse.new[key].update(warnings=record_warnings(safe),
                    files={str(Path('records') / (key + '.json')): record_hash,
                           str(Path('reading') / document): markdown_hash,
                           **{str(Path('reading') / a['path']): a['sha256']
                              for a in safe.get('attachments', []) if a.get('path')}})
                entry['verification'] = digest(encoded({k: reuse.new[key][k] for k in ('files', 'warnings')}))
                reuse.new[key]['entry_hash'] = digest(encoded(entry))
                if notes_total >= 25 and safe['source'] == 'notes' and key not in retained:
                    notes_prepared += 1
                    if notes_prepared % 25 == 0 or notes_prepared == notes_total:
                        print(f'Preparing notes: {notes_prepared} of {notes_total}', file=sys.stderr, flush=True)
            shutil.rmtree(self.stage / "assets")
            preserved_warnings = {}
            preserved_directories = {''}
            for name, (_, _, frozen_rows) in preserved.items():
                for entry, safe, proof, files in frozen_rows:
                    key = entry['record_id']
                    if key in reuse.new or entry['source'] != name:
                        raise ToolError('Conflicting retained source identities')
                    index.append(entry)
                    reuse.new[key] = proof
                    if ledger is not None:
                        ledger.preserve((key,), ledger.previous)
                    scanner.redactions += proof['source_redactions'] + proof['render_redactions']
                    for path, data in files.items():
                        if not (self.stage / path).exists():
                            write_tree_file(self.stage, path, data, preserved_directories)
                        elif (self.stage / path).read_bytes() != data:
                            raise ToolError('Conflicting retained source paths')
                    for label, count in (proof['warnings'] if safe is None else record_warnings(safe)).items():
                        preserved_warnings[label] = preserved_warnings.get(label, 0) + count
            index.sort(key=lambda r: (str(r.get('modified') or ''), r['record_id']), reverse=True)
            reuse.save({name: value[1] for name, value in preserved.items()})
            warnings = dict(preserved_warnings)
            for record in finalized:
                for field, status in record.get("coverage", {}).items():
                    if knowledge.coverage_gap(status):
                        label = record["source"] + "." + field + ":" + status
                        warnings[label] = warnings.get(label, 0) + 1
                for item in record.get("attachments", []):
                    if item["status"] in ("native-reference", "local-reference", "unavailable-locally", "unsupported-binary-reference"):
                        label = record["source"] + ".attachment:" + item["status"]
                        warnings[label] = warnings.get(label, 0) + 1
            manifest = {"version": 2, "policy": policy, "refreshed": utcnow(), "records": index,
                        "counts": {s: sum(r["source"] == s for r in index) for s in ("notes", "reminders")},
                        "sources": source_stats, "redaction_findings": scanner.redactions,
                        "coverage_warnings": warnings, "image_screening": "not-performed",
                        "state": "ready-with-coverage-limits" if warnings else "ready"}
            manifest['refresh_work'] = {'records_checked': len(records), 'records_reused': reused,
                                        'records_rebuilt': len(records) - reused, 'full': full,
                                        'build_seconds': round(time.perf_counter() - started, 3)}
            if refreshed_source:
                manifest['refresh_work']['source'] = refreshed_source
            if any(v.get('state') == 'not-refreshed' for v in source_stats.values()):
                manifest['state'] = 'partially-refreshed'
            manifest = self.write_metadata(manifest, scanner)
            if manifest.get("policy") != policy or {r.get("record_id") for r in manifest["records"]} != used | {row[0]['record_id'] for value in preserved.values() for row in value[2]}:
                raise ToolError("Scanner changed generated export identities; nothing published")
            if any(not (self.stage / "records" / (r["record_id"] + ".json")).is_file() for r in manifest["records"]):
                raise ToolError("Manifest points to missing records")
            if any(not (self.stage / "reading" / r["path"]).is_file() for r in manifest["records"]):
                raise ToolError("Manifest points to missing Markdown files")
            if policy_guard and not policy_guard():
                self.revoke()
                raise ToolError("Config changed during publication; export revoked")
            if hasattr(scanner, 'verify_pending'):
                scanner.verify_pending()
            if policy_guard and not policy_guard():
                self.revoke()
                raise ToolError('Config changed during scanning; export revoked')
            if refreshed_source and not (self.stage / 'reuse.json').is_file():
                raise ToolError('Exporter changed during publication; retry')
            if (self.stage / 'reuse.json').exists() and not reuse.current():
                raise ToolError('Exporter changed during scanning; retry')
            if ledger is not None:
                scanner.save_ledger(self)
            self.commit_stage(config, scanner, refreshed_source, policy_guard)
            self.attempt("success")
            return manifest
        except BaseException:
            self.remove(self.stage)
            raise

    def write_metadata(self, manifest, scanner):
        """Stage and verify the stable index, reading guide and refresh facts."""
        ledger = getattr(scanner, "ledger", None)
        if ledger is not None:
            ledger.scope = None if self.private_worker else "metadata"
        refresh = {key: manifest[key] for key in REFRESH_FIELDS[:3]}
        stable = {key: value for key, value in manifest.items() if key not in refresh}
        stable["version"] = 3
        guide = knowledge.readme(stable)
        if not self.private_worker and scanner.findings(guide):
            raise ToolError("Reading guide failed secret verification")
        self.put(Path("reading/README.md"), guide.encode())

        data = encoded(stable)
        if not self.private_worker:
            # The corpus includes strings in traversal order. Cold merge and
            # direct warm publication must scan the same canonical ordering.
            stable = json.loads(data)
            if scanner.sanitize(stable) != stable:
                raise ToolError("Merged export metadata failed secret verification")
        if not self.private_worker and scanner.findings(data.decode()):
            raise ToolError("Merged export metadata failed secret verification")

        root_bytes = sum(path.stat().st_size for path in self.stage.rglob("*") if path.is_file())
        reading_bytes = sum(path.stat().st_size for path in
                            (self.stage / "reading").rglob("*") if path.is_file())
        refresh["manifest_sha256"] = digest(data)
        size = 0
        # Both byte counts include the refresh file itself.
        while True:
            refresh["logical_bytes_without_manifest"] = root_bytes + size
            refresh["reading_bytes"] = reading_bytes + size
            status = encoded(refresh)
            if len(status) == size:
                break
            size = len(status)
        if not self.private_worker and (
                scanner.sanitize(json.loads(status)) != refresh or scanner.findings(status.decode())):
            raise ToolError("Merged export metadata failed secret verification")
        self.put(REFRESH_METADATA, status)
        self.put(Path("manifest.json"), data)
        return stable | {key: refresh[key] for key in REFRESH_FIELDS}

    def put(self, relative, data):
        if relative.is_absolute() or ".." in relative.parts:
            raise ToolError("Unsafe generated path; nothing published")
        private_dir(self.stage)
        old = str(self.current)
        parent = self.stage
        for part in relative.parts[:-1]:
            old = os.path.join(old, part)
            if os.path.islink(old):
                raise ToolError("Unexpected symlink in previous export")
            parent = parent / part
            private_dir(parent)
        old = os.path.join(old, relative.name)
        new = parent / relative.name
        if os.path.islink(old):
            raise ToolError("Unexpected symlink in previous export")
        if self.reuse_links and os.path.isfile(old):
            with open(old, 'rb') as stream:
                unchanged = stream.read() == data
            if unchanged:
                os.link(old, new, follow_symlinks=False)
                return
        write_private(new, data)

    def copy_image(self, attachment, source):
        if source.is_symlink() or not source.is_file():
            raise ToolError("Attachment file changed or became unavailable")
        raw = source.read_bytes()
        import hashlib
        if hashlib.sha512(raw).hexdigest() != attachment.get("sha512", "").lower():
            raise ToolError("Attachment hash changed during copy")
        extension = image_kind(raw)
        if not extension:
            attachment["status"] = "unsupported-binary-reference"
            attachment["local_reference"] = str(source)
            return
        relative = Path("assets") / (digest(raw) + extension)
        if not (self.stage / relative).exists():
            self.put(relative, raw)
        attachment.update({"status": "copied-local-image", "path": str(relative), "bytes": len(raw),
                           "sha256": digest(raw), "screening": "image-screening-deferred"})

    def record(self, key, config):
        entry = self.entry(key, config)
        path = Path("records") / (entry["record_id"] + ".json")
        return json.loads(self.read_private(path))

    def entry(self, key, config):
        manifest = self.load(config)
        requested = str(key)
        prefix = str(self.knowledge) + "/"
        if requested.startswith(prefix):
            requested = requested[len(prefix):]
        native_keys = {record_key({"source": source, "source_id": requested}) for source in ("notes", "reminders")}
        matches = [r for r in manifest["records"] if requested in (r["record_id"], r["path"]) or r["record_id"] in native_keys]
        if len(matches) != 1:
            raise ToolError("Unknown record path or ID; search copies/ for its current path")
        return matches[0]

    def read_private_bytes(self, relative):
        if relative.is_absolute() or '..' in relative.parts:
            raise ToolError('Unexpected record path; refresh the export')
        if relative.parts[:1] == ("reading",) and len(relative.parts) > 1 and relative.parts[1] in ("notes", "reminders") and not self.private_worker:
            path = str(self.knowledge)
            parts = relative.parts[1:]
        else:
            path = str(self.current)
            parts = relative.parts
        for part in parts:
            path = os.path.join(path, part)
            if os.path.islink(path):
                raise ToolError('Unexpected record symlink; refresh the export')
        with open(path, 'rb') as stream:
            return stream.read()

    def read_private(self, relative):
        return self.read_private_bytes(relative).decode()

    def markdown(self, entry):
        return self.read_private(Path("reading") / entry["path"])

    def attempt(self, state, error=None):
        attempt = {"state": state, "at": utcnow()}
        if error:
            attempt["error"] = error
        write_private(self.internal / "last-attempt.json", encoded(attempt))
