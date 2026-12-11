"""Conservative source fingerprints; unknown layouts use the ordinary native reader."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import pickle
import re
import sqlite3
from pathlib import Path
from typing import NamedTuple

from .common import ToolError, digest, encoded
from .config import hierarchy, select
from .store import record_key

ROOT = Path.home() / 'Library/Group Containers/group.com.apple.notes'
LEGACY_STORE = Path.home() / 'Library/Containers/com.apple.notes/Data/Library/notes/NotesV7.storedata'
LEGACY_SCHEMA = '2cc33cf3d6b65d3242bd2b4cdf4768dab624f8e9ce8ae8fa4cdff54ed3bffa5b'
LEGACY_TABLES = ('ZACCOUNT', 'ZATTACHMENT', 'ZFOLDER', 'ZNOTE', 'ZNOTEBODY',
                 'ZOFFLINEACTION', 'Z_PRIMARYKEY', 'Z_METADATA', 'Z_MODELCACHE')
EWS_ID = re.compile(r'x-coredata://[^/]+/EWSNote/p[1-9][0-9]*')
SCHEMA = '139ea56a2b4d18fceafdd328c89d03bedec7e8761566e71b941e837b70210835'
RELATIONS = ('ZNOTE', 'ZNOTE1', 'ZNOTEUSINGTITLEFORNOTETITLE', 'ZPARENTATTACHMENT',
             'ZPARENTATTACHMENT1', 'ZATTACHMENT', 'ZATTACHMENT1', 'ZMEDIA', 'ZTITLESOURCEATTACHMENT')


def fingerprint(rows):
    # Encode trusted SQLite scalar tuples only; never deserialize pickle data.
    return hashlib.sha256(pickle.dumps(tuple(rows), protocol=5)).hexdigest()


def assets(root):
    # ctime detects writes even if the user restores mtime. Include availability, replacement,
    # removal and permission changes. No excluded attachment content is read.
    rows = []
    def walk(directory, prefix):
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise ValueError('Unsupported native asset symlink')
                name = prefix + '/' + entry.name
                st = entry.stat(follow_symlinks=False)
                rows.append((name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode))
                if entry.is_dir(follow_symlinks=False):
                    walk(entry.path, name)
    for name in ('Accounts', 'Thumbnails'):
        base = root / name
        if base.is_symlink():
            raise ValueError('Unsupported native asset symlink')
        if base.exists():
            walk(base, name)
        else:
            rows.append((name, None))
    return fingerprint(sorted(rows))


def store_uuid(db):
    row = db.execute('SELECT Z_UUID FROM Z_METADATA').fetchone()
    if not row or not isinstance(row[0], str) or not row[0].strip():
        raise ValueError('Missing Notes store identity')
    return row[0]


class LegacyEvidence(NamedTuple):
    fingerprint: str
    content: str


def legacy_evidence(snapshot, candidates, media, path=None):
    """Verify the attachment-free, top-level Exchange shape in NotesV7."""
    path = LEGACY_STORE if path is None else path
    if path.is_symlink():
        raise ValueError('Unsupported legacy Notes store symlink')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('BEGIN')
        cols = {table: [row[1] for row in db.execute('PRAGMA table_info(' + table + ')')]
                for table in LEGACY_TABLES}
        if digest(json.dumps(cols, sort_keys=True).encode()) != LEGACY_SCHEMA:
            raise ValueError('Unsupported legacy Notes schema')
        if any(db.execute('SELECT 1 FROM ' + table + ' LIMIT 1').fetchone()
               for table in ('ZATTACHMENT', 'ZOFFLINEACTION')):
            return {}
        uuid = store_uuid(db)
        entities = dict(db.execute('SELECT Z_NAME,Z_ENT FROM Z_PRIMARYKEY'))

        def pk(ref, entity):
            match = re.fullmatch(r'x-coredata://([^/]+)/' + entity + r'/p([1-9][0-9]*)', ref)
            return int(match[2]) if match and match[1].lower() == uuid.lower() else None

        folders = {row['id']: row for row in snapshot['folders']}
        results = {}
        for sid in candidates:
            live = snapshot['notes'][sid]
            if live['locked']:
                continue
            folder = folders[live['folder_id']]
            note_id = pk(sid, 'EWSNote')
            folder_id = pk(folder['id'], 'EWSFolder')
            account_id = pk(folder['account_id'], 'EWSAccount')
            if None in (note_id, folder_id, account_id) or folder['parent_id'] is not None:
                continue
            note = db.execute('SELECT Z_ENT,ZBODY,ZFOLDER,Z6_FOLDER FROM ZNOTE WHERE Z_PK=?',
                              (note_id,)).fetchone()
            account = db.execute(
                'SELECT Z_ENT,ZENABLED,ZROOTFOLDER,Z6_ROOTFOLDER,ZTRASHFOLDER FROM ZACCOUNT WHERE Z_PK=?',
                (account_id,)).fetchone()
            if (not note or note[0] != entities['EWSNote'] or not note[1] or
                    note[2:] != (folder_id, entities['EWSFolder']) or
                    not account or account[0] != entities['EWSAccount'] or account[1] != 1 or
                    not account[2] or account[2] == folder_id or account[4] in (folder_id, account[2])):
                continue
            folder_refs = ('SELECT Z_ENT,ZACCOUNT,Z1_ACCOUNT,ZPARENT,Z6_PARENT,ZTRASHACCOUNT,Z1_TRASHACCOUNT '
                           'FROM ZFOLDER WHERE Z_PK=?')
            leaf = db.execute(folder_refs, (folder_id,)).fetchone()
            root = db.execute(folder_refs, (account[2],)).fetchone()
            if (not leaf or not root or leaf[:5] != (entities['EWSFolder'], account_id, account[0], account[2], account[3]) or
                    root[:3] != (account[3], account_id, account[0]) or
                    root[0] != entities['EWSFolder'] or any(leaf[5:7]) or any(root[3:7])):
                continue
            bodies = db.execute('SELECT Z_PK,Z_ENT,Z10_NOTE FROM ZNOTEBODY WHERE ZNOTE=?',
                                (note_id,)).fetchall()
            if bodies != [(note[1], entities['NoteBody'], entities['EWSNote'])]:
                continue
            owners = db.execute('SELECT Z_PK FROM ZNOTE WHERE ZBODY=?', (note[1],)).fetchall()
            if owners != [(note_id,)]:
                continue
            # Neither the title nor the selected body is read until ancestry,
            # entity, lock, deletion boundaries and the one-to-one backlink pass.
            data = db.execute('SELECT * FROM ZNOTE WHERE Z_PK=?', (note_id,)).fetchone()
            blob = db.execute('SELECT * FROM ZNOTEBODY WHERE Z_PK=?', (note[1],)).fetchone()
            if not isinstance(blob[cols['ZNOTEBODY'].index('ZHTMLSTRING')], str):
                continue
            title = data[cols['ZNOTE'].index('ZTITLE')]
            html = blob[cols['ZNOTEBODY'].index('ZHTMLSTRING')]
            results[sid] = LegacyEvidence(
                digest(encoded(['ews-v7-v2', fingerprint((data, blob, account, root, leaf)), live, media])),
                digest(encoded([title, html])))
        return results


def evidence(snapshot, selected, root=ROOT, *, include_legacy=True):
    """Hash selected note rows/blobs and their attachment dependency components in one SQL view."""
    path = root / 'NoteStore.sqlite'
    if path.is_symlink():
        raise ValueError('Unsupported native store symlink')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('BEGIN')
        cols = {k: [r[1] for r in db.execute('PRAGMA table_info(' + k + ')')]
                for k in ('ZICCLOUDSYNCINGOBJECT', 'ZICNOTEDATA', 'ZICLOCATION')}
        if digest(json.dumps(cols, sort_keys=True).encode()) != SCHEMA:
            raise ValueError('Unsupported Notes schema')
        uuid = store_uuid(db)
        entities = dict(db.execute('SELECT Z_NAME,Z_ENT FROM Z_PRIMARYKEY'))
        native = {key: value for key, value in snapshot['notes'].items()
                  if value['folder_id'] in selected and not value['locked']}
        ids, unsupported = {}, {}
        for key in native:
            match = re.fullmatch(r'x-coredata://([^/]+)/ICNote/p(\d+)', key)
            if not match or match[1].lower() != uuid.lower():
                unsupported[key] = None
                continue  # Legacy/other-account stores always use a fresh native body.
            ids[int(match[2])] = key
        # Relationship-only inventory comes before any selected content query.
        fields = ['Z_PK', 'Z_ENT', 'ZISPASSWORDPROTECTED', 'ZFOLDER', 'ZMARKEDFORDELETION', 'ZNOTEDATA', 'ZLOCATION', *RELATIONS]
        graph = {}
        entity_by_id, state_by_id, links = {}, {}, {}
        for row in db.execute('SELECT ' + ','.join(fields) + ' FROM ZICCLOUDSYNCINGOBJECT'):
            pk, entity, locked, folder, deleted, data_pk, location_pk, *targets = row
            entity_by_id[pk] = entity
            state_by_id[pk] = (locked, folder, deleted)
            links[pk] = (data_pk, location_pk)
            graph.setdefault(pk, set())
            for target in targets:
                if target is not None:
                    graph[pk].add(target)
                    graph.setdefault(target, set()).add(pk)
        for pk, key in ids.items():
            locked, folder, deleted = state_by_id.get(pk, (True, None, True))
            expected = re.fullmatch(r'x-coredata://([^/]+)/ICFolder/p(\d+)', native[key]['folder_id'])
            if locked or deleted or not expected or expected[1].lower() != uuid.lower() or folder != int(expected[2]):
                raise ValueError('Note lock or containment changed')
        # Validate ancestry in the same SQL transaction before selected content access.
        for folder in snapshot['folders']:
            match = re.fullmatch(r'x-coredata://([^/]+)/ICFolder/p(\d+)', folder['id'])
            if not match or match[1].lower() != uuid.lower():
                continue
            row = db.execute('SELECT ZPARENT,ZACCOUNT8,ZMARKEDFORDELETION FROM ZICCLOUDSYNCINGOBJECT WHERE Z_PK=?', (int(match[2]),)).fetchone()
            parent = folder['parent_id'] or folder['account_id']
            expected = re.fullmatch(r'x-coredata://([^/]+)/(ICFolder|ICAccount)/p(\d+)', parent)
            if not row or row[2] or not expected or expected[1].lower() != uuid.lower() or (row[0] if folder['parent_id'] else row[1]) != int(expected[3]):
                raise ValueError('Folder ancestry changed')
        media = assets(root)
        results = dict(unsupported)
        for pk, key in ids.items():
            if entity_by_id.get(pk) != entities.get('ICNote'):
                raise ValueError('Invalid note identity')
            pending, owned = [pk], set()
            while pending:
                item = pending.pop()
                if item not in owned:
                    owned.add(item)
                    pending.extend(graph.get(item, ()))
            # A dependency crossing an excluded or locked note cannot authorize reading it.
            if any(entity_by_id.get(item) == entities.get('ICNote') and item not in ids for item in owned):
                raise ValueError('Unselected note dependency')
            for item in owned:
                for table, column, ref in (('ZICNOTEDATA', 'ZNOTE', links.get(item, (None, None))[0]),
                                           ('ZICLOCATION', 'ZATTACHMENT', links.get(item, (None, None))[1])):
                    if ref is not None:
                        back = db.execute('SELECT ' + column + ' FROM ' + table + ' WHERE Z_PK=?', (ref,)).fetchone()
                        if back != (item,):
                            raise ValueError('Inconsistent native dependency')
            placeholders = ','.join('?' for _ in owned)
            values = list(db.execute('SELECT * FROM ZICCLOUDSYNCINGOBJECT WHERE Z_PK IN (' + placeholders + ') ORDER BY Z_PK', sorted(owned)))
            note_row = next(r for r in values if r[0] == pk)
            if note_row[cols['ZICCLOUDSYNCINGOBJECT'].index('ZISPASSWORDPROTECTED')]:
                raise ValueError('Note lock changed')
            data = list(db.execute('SELECT * FROM ZICNOTEDATA WHERE ZNOTE IN (' + placeholders + ') ORDER BY Z_PK', sorted(owned)))
            locations = list(db.execute('SELECT * FROM ZICLOCATION WHERE ZATTACHMENT IN (' + placeholders + ') ORDER BY Z_PK', sorted(owned)))
            # Native hierarchy/modified metadata catches uncommitted scripting changes. The
            # complete data blob catches edits and downloads without a timestamp increment.
            parts = [fingerprint(values), fingerprint(data), fingerprint(locations), native[key]]
            parts.append(media)  # Conservative: native rendering can use cached local assets.
            results[key] = digest(encoded(parts))
        legacy = [sid for sid in unsupported if EWS_ID.fullmatch(sid)] if include_legacy else []
        if legacy:
            try:
                results.update(legacy_evidence(snapshot, legacy, media))
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                pass  # Unknown Exchange layouts still get a guarded native body read.
        return results


def body_rows(result, ids):
    rows = result['records']
    if {r['source_id'] for r in rows} != set(ids) or len(rows) != len(ids):
        raise ToolError('Selective native reader returned unexpected identities')
    return rows


def check_snapshot(reader, expected, read_calls):
    if read_calls != 1 and reader.invoke_delta({'op': 'snapshot'}) != expected:
        raise ToolError('Notes changed during source check; retry')


def read(reader, section, previous):
    before = reader.invoke_delta({'op': 'snapshot'})
    folders = hierarchy(before)
    selected = select(section, folders, notes=True)
    # Inventory counts describe siblings, not this note or its rendering.
    for folder in folders.values():
        folder.pop("note_count", None)
    native = evidence(before, selected)
    # Folder/account names affect output paths even if the note's own row did not change.
    inputs = {sid: digest(encoded([fp, folders[before['notes'][sid]['folder_id']]])) if fp is not None else None for sid, fp in native.items()}
    retained, ids = {}, []
    for sid, value in inputs.items():
        key = record_key({'source': 'notes', 'source_id': sid})
        prior = previous.get(key)
        if value is not None and prior and prior[2].get('native_input') == value:
            retained[key] = prior
        else:
            ids.append(sid)
    result = reader.invoke_delta({'op': 'read', 'ids': sorted(ids), 'folders': sorted(selected), 'expected': before}) if ids else {'records': []}
    read_calls = result.get('read_calls', int(bool(ids)))
    check_snapshot(reader, before, read_calls)
    rows = body_rows(result, ids)
    checked = evidence(before, selected)
    missing = object()
    changed = {sid for sid in native.keys() | checked.keys()
               if checked.get(sid, missing) != native.get(sid, missing)}
    if changed:
        if not all(EWS_ID.fullmatch(sid) for sid in changed):
            raise ToolError('Notes data or assets changed during refresh; retry')

        # Exchange evidence is optional. Use guarded native results for the
        # whole Exchange cohort on a race, and seed no legacy receipts this run.
        exchange = {sid for sid in native.keys() | checked.keys() if EWS_ID.fullmatch(sid)}
        fallback = reader.invoke_delta({'op': 'read', 'ids': sorted(exchange),
                                        'folders': sorted(selected), 'expected': before})
        fallback_calls = fallback.get('read_calls', 1)
        check_snapshot(reader, before, fallback_calls)
        rows = sorted([row for row in rows if row['source_id'] not in exchange] +
                      body_rows(fallback, exchange), key=lambda row: row['source_id'])
        read_calls += fallback_calls
        for sid in exchange:
            retained.pop(record_key({'source': 'notes', 'source_id': sid}), None)
            inputs[sid] = None

        # The fallback extended the read window. Recheck the non-Exchange
        # database evidence after the native reader's final snapshot guard.
        last = evidence(before, selected, include_legacy=False)
        if last != (native | dict.fromkeys(exchange)):
            raise ToolError('Notes data or assets changed during refresh; retry')
    for row in rows:
        if row['folder_id'] != before['notes'][row['source_id']]['folder_id'] or row['folder_id'] not in selected:
            raise ToolError('Note escaped selected folders')
        row['folder'] = folders[row['folder_id']]
        proof = native.get(row['source_id'])
        if isinstance(proof, LegacyEvidence) and (row['attachments'] or
                digest(encoded([row['title'], row['html']])) != proof.content):
            # A fresh JXA read can still publish. Differences from the legacy
            # storage shape must never authorize a later body-free refresh.
            inputs[row['source_id']] = None
    detail = {'selected_folders': len(selected), 'skipped_locked': sum(n['locked'] and n['folder_id'] in selected for n in before['notes'].values()),
              'content_read_calls': read_calls, 'native_records_read': len(rows), 'native_records_reused': len(retained)}
    return rows, detail, retained, {record_key({'source': 'notes', 'source_id': sid}): fp for sid, fp in inputs.items() if fp is not None}
