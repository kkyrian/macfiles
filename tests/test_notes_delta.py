import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from macfiles import notes_delta as delta
from macfiles.common import ToolError, digest, encoded
from macfiles.config import hierarchy
from macfiles.store import record_key


def nid(pk, kind='ICNote'):
    return f'x-coredata://test-store/{kind}/p{pk}'


def snapshot():
    folder = nid(10, 'ICFolder')
    return {'accounts': [{'id': nid(20, 'ICAccount'), 'name': 'Synthetic'}],
            'folders': [{'id': folder, 'name': 'Notes', 'account_id': nid(20, 'ICAccount'), 'parent_id': None, 'note_count': 2}],
            'notes': {nid(pk): {'id': nid(pk), 'folder_id': folder, 'locked': False, 'modified': '2026-09-12T00:00:00.000Z'} for pk in (1, 2)}}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(delta, 'LEGACY_STORE', self.root / 'NotesV7.storedata'))
        self.path = self.root / 'NoteStore.sqlite'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        columns = ['Z_PK INTEGER PRIMARY KEY', 'Z_ENT INTEGER', 'ZISPASSWORDPROTECTED INTEGER', 'ZFOLDER INTEGER',
                   'ZMARKEDFORDELETION INTEGER', 'ZPARENT INTEGER', 'ZACCOUNT8 INTEGER', 'ZNOTEDATA INTEGER', 'ZLOCATION INTEGER',
                   *[r + ' INTEGER' for r in delta.RELATIONS], 'ZTITLE TEXT']
        self.db.execute('CREATE TABLE ZICCLOUDSYNCINGOBJECT (' + ','.join(columns) + ')')
        self.db.execute('CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB)')
        self.db.execute('CREATE TABLE ZICLOCATION (Z_PK INTEGER PRIMARY KEY, ZATTACHMENT INTEGER, ZPLACEMARKDATA BLOB)')
        self.db.execute('CREATE TABLE Z_METADATA (Z_UUID TEXT)')
        self.db.execute("INSERT INTO Z_METADATA VALUES ('test-store')")
        self.db.execute('CREATE TABLE Z_PRIMARYKEY (Z_NAME TEXT, Z_ENT INTEGER)')
        self.db.executemany('INSERT INTO Z_PRIMARYKEY VALUES (?,?)', [('ICNote', 1), ('ICAttachment', 2), ('ICMedia', 3)])
        for pk in (1, 2):
            self.db.execute('INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZFOLDER,ZNOTEDATA,ZTITLE) VALUES (?,1,10,?,?)', (pk, 100+pk, 'Note '+str(pk)))
            self.db.execute('INSERT INTO ZICNOTEDATA VALUES (?,?,?)', (100+pk, pk, b'body'))
        self.db.execute('INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,ZACCOUNT8) VALUES (10,20)')
        self.db.execute('INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZNOTE,ZMEDIA,ZLOCATION,ZTITLE) VALUES (30,2,1,31,40,?)', ('image',))
        self.db.execute('INSERT INTO ZICCLOUDSYNCINGOBJECT (Z_PK,Z_ENT,ZTITLE) VALUES (31,3,?)', ('media',))
        self.db.execute('INSERT INTO ZICLOCATION VALUES (40,30,?)', (b'location',))
        self.db.commit()
        schema = {k: [r[1] for r in self.db.execute('PRAGMA table_info(' + k + ')')] for k in ('ZICCLOUDSYNCINGOBJECT','ZICNOTEDATA','ZICLOCATION')}
        self.schema = patch.object(delta, 'SCHEMA', digest(json.dumps(schema, sort_keys=True).encode()))
        self.schema.start(); self.addCleanup(self.schema.stop)
        self.snap = snapshot()

    def evidence(self):
        return delta.evidence(self.snap, {nid(10, 'ICFolder')}, self.root)

    def test_body_change_without_timestamp_changes_only_affected_note(self):
        before = self.evidence()
        self.db.execute('UPDATE ZICNOTEDATA SET ZDATA=? WHERE ZNOTE=1', (b'changed without timestamp',)); self.db.commit()
        after = self.evidence()
        self.assertNotEqual(before[nid(1)], after[nid(1)])
        self.assertEqual(before[nid(2)], after[nid(2)])

    def test_attachment_media_location_changes_invalidate_owner(self):
        for sql in ("UPDATE ZICCLOUDSYNCINGOBJECT SET ZTITLE='new' WHERE Z_PK=30",
                    "UPDATE ZICCLOUDSYNCINGOBJECT SET ZTITLE='new' WHERE Z_PK=31",
                    "UPDATE ZICLOCATION SET ZPLACEMARKDATA=x'01' WHERE Z_PK=40"):
            before = self.evidence(); self.db.execute(sql); self.db.commit(); after = self.evidence()
            self.assertNotEqual(before[nid(1)], after[nid(1)])
            self.assertEqual(before[nid(2)], after[nid(2)])

    def test_local_asset_write_and_delete_invalidate_without_native_timestamp(self):
        (self.root/'Accounts').mkdir(); path=self.root/'Accounts/image'; path.write_bytes(b'old')
        before=self.evidence(); path.write_bytes(b'new'); self.assertNotEqual(before,self.evidence())
        before=self.evidence(); path.unlink(); self.assertNotEqual(before,self.evidence())

    def test_locked_and_moved_notes_are_rejected_before_content_query(self):
        original=sqlite3.connect; statements=[]
        def connect(*args, **kwargs):
            db=original(*args, **kwargs); db.set_trace_callback(statements.append); return db
        for sql in ('UPDATE ZICCLOUDSYNCINGOBJECT SET ZISPASSWORDPROTECTED=1 WHERE Z_PK=1',
                    'UPDATE ZICCLOUDSYNCINGOBJECT SET ZISPASSWORDPROTECTED=0,ZFOLDER=99 WHERE Z_PK=1'):
            self.db.execute(sql); self.db.commit(); statements.clear()
            with patch.object(delta.sqlite3,'connect',side_effect=connect), self.assertRaises(ValueError): self.evidence()
            self.assertFalse(any('SELECT *' in s for s in statements))

    def test_bad_backlink_unknown_schema_and_cross_selection_dependency_reject(self):
        self.db.execute('UPDATE ZICNOTEDATA SET ZNOTE=NULL WHERE Z_PK=101'); self.db.commit()
        with self.assertRaisesRegex(ValueError,'dependency'): self.evidence()
        self.db.execute('UPDATE ZICNOTEDATA SET ZNOTE=1 WHERE Z_PK=101'); self.db.commit()
        self.snap['notes'].pop(nid(2)); self.db.execute('UPDATE ZICCLOUDSYNCINGOBJECT SET ZNOTEUSINGTITLEFORNOTETITLE=2 WHERE Z_PK=1'); self.db.commit()
        with self.assertRaisesRegex(ValueError,'Unselected'): self.evidence()
        self.db.execute('ALTER TABLE ZICNOTEDATA ADD COLUMN NEW_FIELD BLOB'); self.db.commit()
        with self.assertRaisesRegex(ValueError,'schema'): self.evidence()

    def test_legacy_source_has_no_reusable_fingerprint(self):
        self.snap['notes'][nid(3,'EWSNote')] = dict(self.snap['notes'][nid(1)],id=nid(3,'EWSNote'))
        self.assertIsNone(self.evidence()[nid(3,'EWSNote')])

    def test_legacy_store_errors_preserve_coredata_evidence(self):
        legacy = nid(3, 'EWSNote')
        self.snap['notes'][legacy] = dict(self.snap['notes'][nid(1)], id=legacy)
        for error in (ValueError('Missing Notes store identity'), sqlite3.OperationalError()):
            with patch.object(delta, 'legacy_evidence', side_effect=error):
                result = self.evidence()
            self.assertIsNone(result.pop(legacy))
            self.assertTrue(all(result.values()))


class LegacyEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'NotesV7.storedata'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE ZACCOUNT (Z_PK, Z_ENT, ZENABLED, ZROOTFOLDER, Z6_ROOTFOLDER, ZTRASHFOLDER, Z_OPT);
            CREATE TABLE ZATTACHMENT (Z_PK);
            CREATE TABLE ZFOLDER (Z_PK, Z_ENT, ZACCOUNT, Z1_ACCOUNT, ZPARENT, Z6_PARENT,
                                  ZTRASHACCOUNT, Z1_TRASHACCOUNT, Z_OPT);
            CREATE TABLE ZNOTE (Z_PK, Z_ENT, ZBODY, ZFOLDER, Z6_FOLDER, ZTITLE, Z_OPT);
            CREATE TABLE ZNOTEBODY (Z_PK, Z_ENT, ZNOTE, Z10_NOTE, ZHTMLSTRING, Z_OPT);
            CREATE TABLE ZOFFLINEACTION (Z_PK);
            CREATE TABLE Z_PRIMARYKEY (Z_NAME, Z_ENT);
            CREATE TABLE Z_METADATA (Z_UUID);
            CREATE TABLE Z_MODELCACHE (Z_CONTENT);
            INSERT INTO Z_METADATA VALUES ('test-store');
            INSERT INTO Z_PRIMARYKEY VALUES ('EWSAccount',2),('EWSFolder',7),('EWSNote',11),('NoteBody',13);
            INSERT INTO ZACCOUNT VALUES (20,2,1,9,7,8,0);
            INSERT INTO ZFOLDER VALUES (9,7,20,2,NULL,NULL,NULL,NULL,0),(10,7,20,2,9,7,NULL,NULL,0);
            INSERT INTO ZNOTE VALUES (1,11,30,10,7,'Synthetic',0);
            INSERT INTO ZNOTEBODY VALUES (30,13,1,11,'<p>Example</p>',0);
        """)
        schema = {table: [r[1] for r in self.db.execute('PRAGMA table_info(' + table + ')')]
                  for table in delta.LEGACY_TABLES}
        schema_patch = patch.object(delta, 'LEGACY_SCHEMA', digest(json.dumps(schema, sort_keys=True).encode()))
        schema_patch.start()
        self.addCleanup(schema_patch.stop)
        self.sid = nid(1, 'EWSNote')
        fid = nid(10, 'EWSFolder')
        aid = nid(20, 'EWSAccount')
        self.snap = {'accounts': [{'id': aid, 'name': 'Synthetic'}],
                     'folders': [{'id': fid, 'name': 'Notes', 'account_id': aid, 'parent_id': None}],
                     'notes': {self.sid: {'id': self.sid, 'folder_id': fid, 'locked': False}}}

    def evidence(self):
        return delta.legacy_evidence(self.snap, [self.sid], 'media', self.path)

    def test_exact_body_bytes_change_proof_without_native_timestamp_change(self):
        first = self.evidence()[self.sid]
        self.db.execute("UPDATE ZNOTEBODY SET ZHTMLSTRING='<p>Modified</p>'")
        self.db.commit()
        self.assertNotEqual(self.evidence()[self.sid], first)

    def test_attachments_pending_actions_bad_containment_and_duplicate_backlinks_defer_to_jxa(self):
        for statement in (
                'INSERT INTO ZATTACHMENT VALUES (1)',
                'INSERT INTO ZOFFLINEACTION VALUES (1)',
                'UPDATE ZNOTE SET ZFOLDER=8',
                'UPDATE ZNOTE SET Z6_FOLDER=6',
                'UPDATE ZACCOUNT SET ZENABLED=0',
                'UPDATE ZACCOUNT SET ZTRASHFOLDER=10',
                'UPDATE ZFOLDER SET ZTRASHACCOUNT=20 WHERE Z_PK=10',
                'UPDATE ZFOLDER SET ZTRASHACCOUNT=20 WHERE Z_PK=9',
                'UPDATE ZFOLDER SET Z6_PARENT=6 WHERE Z_PK=10',
                "UPDATE Z_METADATA SET Z_UUID='different-store'",
                'UPDATE ZFOLDER SET ZACCOUNT=21 WHERE Z_PK=9',
                "INSERT INTO ZNOTE VALUES (2,11,30,10,7,'Synthetic other owner',0)",
                "INSERT INTO ZNOTEBODY VALUES (31,13,1,11,'Synthetic extra',0)"):
            with self.subTest(statement=statement):
                self.db.execute('SAVEPOINT fixture')
                self.db.execute(statement)
                # The second connection must see the altered fixture.
                altered = self.path.with_name('altered.storedata')
                with sqlite3.connect(altered) as target:
                    target.executescript('\n'.join(self.db.iterdump()))
                self.db.execute('ROLLBACK TO fixture')
                self.db.execute('RELEASE fixture')
                self.assertEqual(delta.legacy_evidence(self.snap, [self.sid], 'media', altered), {})
                altered.unlink()

    def test_bad_legacy_ancestry_is_rejected_before_reading_content(self):
        self.db.execute('UPDATE ZFOLDER SET ZACCOUNT=21 WHERE Z_PK=9')
        self.db.commit()
        calls = []
        connect = sqlite3.connect

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(calls.append)
            return db

        with patch.object(delta.sqlite3, 'connect', side_effect=traced):
            self.assertEqual(self.evidence(), {})
        self.assertTrue(any('FROM ZFOLDER WHERE' in sql for sql in calls))
        self.assertFalse(any('ZHTMLSTRING' in sql or 'SELECT * FROM ZNOTE' in sql for sql in calls))

    def test_locked_note_and_schema_drift_are_rejected(self):
        self.snap['notes'][self.sid]['locked'] = True
        self.assertEqual(self.evidence(), {})
        self.db.execute('ALTER TABLE ZNOTE ADD COLUMN ZUNKNOWN')
        self.db.commit()
        with self.assertRaisesRegex(ValueError, 'Unsupported legacy Notes schema'):
            self.evidence()

    def test_account_and_folder_bookkeeping_does_not_invalidate_but_unsaved_edit_does(self):
        original = self.evidence()
        self.assertIn(self.sid, original)
        self.db.executescript('UPDATE ZACCOUNT SET Z_OPT=Z_OPT+1; UPDATE ZFOLDER SET Z_OPT=Z_OPT+1;')
        self.assertEqual(self.evidence(), original)
        self.snap['notes'][self.sid]['modified'] = 'synthetic unsaved edit'
        self.assertNotEqual(self.evidence(), original)

    def test_note_and_body_row_versions_are_still_part_of_the_evidence(self):
        for table in ('ZNOTE', 'ZNOTEBODY'):
            with self.subTest(table=table):
                before = self.evidence()[self.sid]
                self.db.execute(f'UPDATE {table} SET Z_OPT=Z_OPT+1')
                self.db.commit()
                after = self.evidence()[self.sid]
                self.assertEqual(before.content, after.content)
                self.assertNotEqual(before.fingerprint, after.fingerprint)

    def test_legacy_folder_must_also_be_top_level_in_native_snapshot(self):
        self.assertIn(self.sid, self.evidence())
        self.snap['folders'][0]['parent_id'] = nid(9, 'EWSFolder')
        self.assertEqual(self.evidence(), {})

    def test_missing_empty_and_null_store_identity_is_unsupported(self):
        for statement in ('UPDATE Z_METADATA SET Z_UUID=NULL',
                          "UPDATE Z_METADATA SET Z_UUID=''",
                          'DELETE FROM Z_METADATA'):
            with self.subTest(statement=statement):
                self.db.execute(statement)
                self.db.commit()
                with self.assertRaisesRegex(ValueError, 'Missing Notes store identity'):
                    self.evidence()

    def test_exchange_evidence_change_on_either_side_rereads_exchange_and_keeps_cloud_proof(self):
        raw, eid = copy.deepcopy(self.snap), self.sid
        cloud = snapshot()
        raw['notes'].update(cloud['notes'])
        raw['folders'].extend(cloud['folders'])
        raw['accounts'].extend(cloud['accounts'])
        proven = self.evidence()
        cloud_proofs = {nid(pk): f'cloud-{pk}' for pk in (1, 2)}
        good = cloud_proofs | proven
        missing = cloud_proofs | {eid: None}

        class Reader:
            def __init__(self):
                self.requests = []
            def invoke_delta(self, request):
                if request['op'] == 'snapshot':
                    return raw
                self.requests.append(request['ids'])
                return {'records': [{'source': 'notes', 'source_id': sid, 'folder_id': n['folder_id'],
                                     'title': 'Synthetic', 'html': '<p>Example</p>', 'attachments': []}
                                    for sid in request['ids'] for n in [raw['notes'][sid]]]}

        with patch.object(delta, 'evidence', return_value=good):
            rows, _, _, proofs = delta.read(Reader(), {'include': 'all', 'exclude': []}, {})
        previous = {record_key(row): (row, '', {'native_input': proofs[record_key(row)]}) for row in rows}
        for first, second, expected in [
                (good, missing, [[eid]]),
                (missing, good, [[eid], [eid]]),
                (good, good | {eid: delta.LegacyEvidence('changed', 'changed')}, [[eid]])]:
            with self.subTest(expected=expected):
                reader = Reader()
                with patch.object(delta, 'evidence', side_effect=[first, second, missing]) as check:
                    rows, detail, retained, fresh = delta.read(reader, {'include': 'all', 'exclude': []}, previous)
                self.assertEqual(reader.requests, expected)
                self.assertEqual([row['source_id'] for row in rows], [eid])
                self.assertEqual(detail['content_read_calls'], len(expected))
                self.assertEqual(len(retained), 2)
                self.assertNotIn(record_key(rows[0]), fresh)
                self.assertEqual(check.call_args.kwargs, {'include_legacy': False})

        with patch.object(delta, 'evidence', side_effect=[good, missing, missing | {nid(1): 'raced'}]):
            with self.assertRaisesRegex(ToolError, 'Notes data or assets changed'):
                delta.read(Reader(), {'include': 'all', 'exclude': []}, previous)

    def test_sharded_exchange_fallback_rechecks_native_snapshot(self):
        raw = copy.deepcopy(self.snap)
        seed = raw['notes'][self.sid]
        raw['notes'] = {sid: dict(seed, id=sid) for sid in (nid(i, 'EWSNote') for i in range(1, 51))}
        prior = dict.fromkeys(raw['notes'], delta.LegacyEvidence('before', 'same'))
        changed = copy.deepcopy(raw)
        changed['notes'][self.sid]['modified'] = 'updated after a shard finished'

        class Reader:
            def __init__(self):
                self.snapshots = iter([raw, raw, changed])
                self.requests = []

            def invoke_delta(self, request):
                if request['op'] == 'snapshot':
                    return next(self.snapshots)
                self.requests.append(request['ids'])
                return {'read_calls': 4, 'records': [
                    {'source': 'notes', 'source_id': sid, 'folder_id': seed['folder_id']}
                    for sid in request['ids']]}

        folder = hierarchy(raw)[seed['folder_id']]
        previous = {}
        for sid in raw['notes']:
            key = record_key({'source': 'notes', 'source_id': sid})
            previous[key] = ({}, '', {'native_input': digest(encoded([prior[sid], folder]))})
        reader = Reader()
        with patch.object(delta, 'evidence', side_effect=[prior, dict.fromkeys(prior)]):
            with self.assertRaisesRegex(ToolError, 'Notes changed during source check'):
                delta.read(reader, {'include': 'all', 'exclude': []}, previous)
        self.assertEqual(reader.requests, [sorted(prior)])

    def test_legacy_receipt_requires_native_content_parity_before_body_free_refresh(self):
        sid, raw = self.sid, self.snap

        class Reader:
            def __init__(self, title, attachments=()):
                self.title = title
                self.attachments = list(attachments)
                self.body_reads = 0
            def invoke_delta(self, request):
                if request['op'] == 'snapshot':
                    return raw
                self.body_reads += 1
                return {'records': [{'source': 'notes', 'source_id': sid, 'folder_id': raw['notes'][sid]['folder_id'],
                                     'title': self.title, 'html': '<p>Example</p>', 'attachments': self.attachments}]}

        section = {'include': 'all', 'exclude': []}
        with patch.object(delta, 'evidence', return_value=self.evidence()):
            rows, _, _, proofs = delta.read(Reader('Mismatch'), section, {})
            self.assertEqual(proofs, {})
            self.assertEqual(len(rows), 1)
            _, _, _, proofs = delta.read(Reader('Synthetic', [{'id': 'fixture'}]), section, {})
            self.assertEqual(proofs, {})
            rows, _, _, proofs = delta.read(Reader('Synthetic'), section, {})
            key = record_key(rows[0])
            reader = Reader('Synthetic')
            rows, _, retained, _ = delta.read(reader, section, {key: (rows[0], '', {'native_input': proofs[key]})})
            self.assertEqual(reader.body_reads, 0)
            self.assertEqual(rows, [])
            self.assertIn(key, retained)


class DeltaReaderTests(unittest.TestCase):
    def test_unchanged_retained_changed_and_legacy_read_and_deleted_dropped(self):
        raw=snapshot(); legacy=nid(3,'EWSNote'); raw['notes'][legacy]=dict(raw['notes'][nid(1)],id=legacy)
        folder=hierarchy(raw)[nid(10,'ICFolder')]; folder.pop('note_count')
        key=record_key({'source':'notes','source_id':nid(1)})
        prior={key:({'source':'notes','source_id':nid(1)},'old',{'native_input':digest(encoded(['same',folder]))}), 'deleted':({},'',{})}
        inputs={nid(1):'same',nid(2):'changed',legacy:None}
        class Reader:
            def invoke_delta(self, request):
                if request['op']=='snapshot': return copy.deepcopy(raw)
                self.ids=request['ids']
                return {'records':[{'source':'notes','source_id':sid,'folder_id':nid(10,'ICFolder')} for sid in request['ids']]}
        reader=Reader()
        with patch.object(delta,'evidence',return_value=inputs):
            rows,detail,retained,proofs=delta.read(reader,{'include':'all','exclude':[]},prior)
        self.assertEqual(set(reader.ids),{nid(2),legacy}); self.assertEqual(set(retained),{key})
        self.assertEqual(len(rows),2); self.assertEqual(detail['native_records_reused'],1)
        self.assertNotIn(record_key({'source':'notes','source_id':legacy}),proofs)

    def test_sibling_deletion_does_not_reread_unchanged_bodies(self):
        raw = snapshot()
        calls = []
        class Reader:
            def invoke_delta(self, request):
                if request['op'] == 'snapshot': return copy.deepcopy(raw)
                calls.append(request['ids'])
                return {'records': [{'source':'notes','source_id':sid,'folder_id':nid(10,'ICFolder')} for sid in request['ids']]}
        with patch.object(delta, 'evidence', side_effect=lambda *args: {sid:'same' for sid in raw['notes']}):
            rows, _, _, proofs = delta.read(Reader(), {'include':'all','exclude':[]}, {})
            previous = {record_key(r): (r, 'safe markdown', {'native_input':proofs[record_key(r)]}) for r in rows}
            self.assertTrue(all('note_count' not in r['folder'] for r in rows))
            raw['notes'].pop(nid(2))
            raw['folders'][0]['note_count'] = 1
            calls.clear()
            rows, detail, retained, _ = delta.read(Reader(), {'include':'all','exclude':[]}, previous)
        self.assertEqual(calls, [])
        self.assertEqual(rows, [])
        self.assertEqual(set(retained), {record_key({'source':'notes','source_id':nid(1)})})
        self.assertEqual(detail['native_records_reused'], 1)

    def test_data_race_aborts(self):
        raw=snapshot()
        class Reader:
            def invoke_delta(self, request):
                return raw if request['op']=='snapshot' else {'records':[{'source':'notes','source_id':sid,'folder_id':nid(10,'ICFolder')} for sid in request['ids']]}
        with patch.object(delta,'evidence',side_effect=[{nid(1):'old'},{nid(1):'new'}]), self.assertRaisesRegex(ToolError,'changed'):
            delta.read(Reader(),{'include':'all','exclude':[]},{})

    def test_parallel_read_rechecks_snapshot_after_all_shards(self):
        raw = snapshot()
        changed = copy.deepcopy(raw)
        changed['notes'][nid(1)]['locked'] = True

        class Reader:
            def __init__(self, after):
                self.snapshots = iter([raw, after])
            def invoke_delta(self, request):
                if request['op'] == 'snapshot':
                    return next(self.snapshots)
                return {'read_calls': 4,
                        'records': [{'source': 'notes', 'source_id': sid, 'folder_id': nid(10, 'ICFolder')}
                                    for sid in request['ids']]}

        inputs = {nid(1): 'same', nid(2): 'same'}
        with patch.object(delta, 'evidence', return_value=inputs):
            _, detail, _, _ = delta.read(Reader(raw), {'include': 'all', 'exclude': []}, {})
            self.assertEqual(detail['content_read_calls'], 4)
            with self.assertRaisesRegex(ToolError, 'Notes changed during source check'):
                delta.read(Reader(changed), {'include': 'all', 'exclude': []}, {})
