const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');

let request, bodyReads, scalarNames, bulkNames, bulkAttachmentNames, progress, moveDuringTitle, mismatch;
let recordsByFolder, folders;
const counts = {};
const oversized = Object.assign(new Error('oversized'), {errorNumber: -1741});
const ref = (kind, id) => ({kind, id: () => id});
const account = {...ref('accounts', 'account'), name: () => 'Account'};
const dates = [new Date('2025-01-01'), new Date('2026-01-01')];
const attachment = {
  ...ref('attachments', 'attachment'), name: () => 'Image', contentIdentifier: () => null, url: () => '',
};

function collection(get, properties) {
  const elements = () => get();
  elements.byId = id => {
    const item = get().find(row => row.id() === id);
    if (!item) throw Error('Missing synthetic record');
    return item;
  };
  for (const property of properties) {
    Object.defineProperty(elements, property, {value: () => get().map(row => row[property]()), configurable: true, writable: true});
  }
  return elements;
}

function note(id, folderID, locked) {
  const row = {folderID, locked, modified: dates[1], ...ref('notes', id),
    container: () => ref('folders', row.folderID),
    passwordProtected: () => row.locked,
    modificationDate: () => row.modified, creationDate: () => dates[0], shared: () => false,
    name: () => { assert.equal(row.locked, false); scalarNames++; return 'Synthetic'; },
    body: () => { assert.equal(row.locked, false); bodyReads++; if (row.onBody) row.onBody(); return '<p>Text</p>'; },
    attachments: collection(() => [attachment, attachment], ['id', 'name', 'contentIdentifier', 'url']),
  };
  Object.defineProperty(row.attachments, 'name', {value: () => { bulkAttachmentNames++; return ['Image', 'Image']; }});
  return row;
}

const noteProperties = ['id', 'container', 'passwordProtected', 'modificationDate', 'creationDate', 'shared'];
function folder(id) {
  const elements = collection(() => recordsByFolder[id], noteProperties);
  elements.creationDate = () => { counts.oversize++; throw oversized; };
  elements.shared = () => mismatch ? [] : recordsByFolder[id].map(row => row.shared());
  elements.whose = query => {
    const predicate = query._and[0];
    const unlockedOnly = query._and[1]?.passwordProtected === false;
    const ids = new Set((predicate._or || [predicate]).map(term => term.id));
    const eligible = () => [...new Map(recordsByFolder[id]
      .filter(row => ids.has(row.id()) && (!unlockedOnly || !row.locked))
      .map(row => [row.id(), row])).values()];
    const selected = collection(eligible, ['id', 'container', 'body']);
    Object.defineProperty(selected, 'name', {value: () => {
      bulkNames++;
      const result = eligible().map(() => 'Synthetic');
      if (moveDuringTitle) moveDuringTitle();
      return result;
    }, configurable: true, writable: true});
    return selected;
  };
  return {...ref('folders', id), name: () => id, container: () => account, folders: () => [], notes: elements};
}

account.folders = () => folders;
const app = {
  accounts: collection(() => [account], ['id', 'name']),
  folders: collection(() => folders, ['id', 'name', 'container', 'notes']),
  notes: collection(() => Object.values(recordsByFolder).flat(), noteProperties),
};
const context = {
  ObjC: {import: () => {}, unwrap: x => x},
  $: {NSString: {stringWithContentsOfFileEncodingError: () => JSON.stringify(request)}},
  Application: () => app,
  Automation: {getDisplayString: row => 'Application("Notes").' + row.kind + '.byId(' + JSON.stringify(row.id()) + ')'},
  console: {log: line => progress.push(line)},
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), context);

const run = (op, options = {}) => {
  request = {op, ...options};
  return JSON.parse(context.run(['unused']));
};
const reset = () => {
  bodyReads = scalarNames = bulkNames = bulkAttachmentNames = counts.oversize = 0;
  progress = [];
  moveDuringTitle = null;
  mismatch = false;
  const good = note('good', 'allowed', false);
  const locked = note('locked', 'allowed', true);
  const alias = note('alias', 'excluded', false);
  folders = ['allowed', 'excluded'].map(folder);
  recordsByFolder = {allowed: [good, locked, alias], excluded: [alias]};
  return {good, locked, alias};
};

const section = {folders: ['allowed'], progress: true};
reset();
const result = run('read', section);
assert.equal(result.records.length, 1);
assert.equal(result.skipped_locked, 1);
assert.equal(bodyReads, 1);
assert.equal(scalarNames, 0);
assert.equal(bulkNames, 1);
assert.equal(bulkAttachmentNames, 1);
assert.ok(counts.oversize > 0);
assert.deepEqual(progress, ['Reading notes: 1 of 1']);
assert.deepEqual(result.records[0], {
  source: 'notes', source_id: 'good', folder_id: 'allowed', title: 'Synthetic', html: '<p>Text</p>',
  created: dates[0].toISOString(), modified: dates[1].toISOString(), shared: false,
  attachments: [{id: 'attachment', name: 'Image', content_id: null, url: '', status: 'native-reference', screening: 'not-performed'}],
  coverage: {body: 'native-html', native_tags: 'unsupported', image_screening: 'deferred'},
});
assert.throws(() => run('read', {...section, expected: {}}), /inventory changed/);

for (const op of ['read', 'read-selected']) {
  for (const change of [
    row => row.locked = true,
    row => row.folderID = 'excluded',
    row => row.modified = new Date('2026-01-02'),
  ]) {
    const {good} = reset();
    const expected = run('snapshot');
    const args = op === 'read' ? section : {...section, ids: ['good'], expected};
    good.onBody = () => change(good);
    assert.throws(() => run(op, args), /Note changed during export/);
    assert.equal(bodyReads, 1);

    reset();
    const before = run('snapshot');
    moveDuringTitle = () => change(recordsByFolder.allowed[0]);
    assert.throws(() => run(op, {...section, ids: ['good'], ...(op === 'read-selected' && {expected: before})}),
      /Note changed during title read/);
    assert.equal(bodyReads, 0);
  }
}
const {good} = reset();
const expected = run('snapshot');
assert.equal(Object.keys(expected.notes).length, 3); // Native aliases collapse.
assert.deepEqual(run('read-selected', {...section, ids: ['good'], expected}).records, result.records);
assert.throws(() => run('read-selected', {...section, ids: ['locked'], expected}), /boundary/);
assert.throws(() => run('read-selected', {...section, ids: ['alias'], expected}), /boundary/);
good.locked = true;
assert.throws(() => run('read-selected', {...section, ids: ['good'], expected}), /changed before/);

reset();
mismatch = true;
assert.throws(() => run('read', section), /shape changed/);
assert.equal(bulkNames, 0);
assert.equal(bodyReads, 0);

reset();
const normalWhose = folders[0].notes.whose;
folders[0].notes.whose = query => Object.defineProperty(normalWhose(query), 'name', {value: () => { throw oversized; }});
assert.deepEqual(run('read', section).records, result.records);
assert.equal(scalarNames, 1);

// The filtered body event must re-apply the lock predicate after the title was read.
const bodyGuard = reset().good;
const originalWhose = folders[0].notes.whose;
folders[0].notes.whose = query => {
  const selected = originalWhose(query);
  const body = selected.body;
  selected.body = () => { bodyGuard.locked = true; return body(); };
  return selected;
};
assert.throws(() => run('read', section), /boundary/);
assert.equal(bodyReads, 0);

// If the one-note vector is too large, the individually guarded scalar still works.
reset();
const eligibleBody = folders[0].notes.whose;
folders[0].notes.whose = query => Object.assign(eligibleBody(query), {body: () => { throw oversized; }});
assert.deepEqual(run('read', section).records, result.records);
assert.equal(bodyReads, 1);

// An ancestry mismatch must fail even when every expected folder ID is present.
reset();
const ancestry = Object.fromEntries(run('inventory').folders.map(row => [row.id, row]));
ancestry.allowed.parent_id = 'moved-parent';
assert.throws(() => run('read', {...section, expected: ancestry}), /ancestry changed/);
assert.equal(bodyReads, 0);
assert.equal(bulkNames, 0);

// The alias encountered first cannot suppress the same note in its physical folder.
reset();
const multiple = run('read', {folders: ['allowed', 'excluded']});
assert.deepEqual(multiple.records.map(row => [row.source_id, row.folder_id]),
  [['good', 'allowed'], ['alias', 'excluded']]);
assert.equal(bodyReads, 2);

// Reuse the account walk's reference if the app-level collection cannot resolve it.
reset();
const appById = app.folders.byId;
try {
  app.folders.byId = () => { throw Error('Unavailable app-level reference'); };
  assert.deepEqual(run('read', section).records, result.records);
} finally {
  app.folders.byId = appById;
}

reset();
const failure = Object.assign(new Error('Permission denied'), {errorNumber: -1728});
folders[0].notes.creationDate = () => { throw failure; };
assert.throws(() => run('read', section), error => error === failure);
assert.equal(bodyReads, 0);

// This is a scalar fallback on the physical folder, since live whose().byId() fails.
reset();
const filter = folders[0].notes.whose;
folders[0].notes.whose = query => Object.assign(filter(query), {
  container: () => { throw oversized; },
  byId: () => { throw Error('Cannot resolve byId on a filtered set'); },
});
assert.deepEqual(run('read', section).records, result.records);

reset();
recordsByFolder.excluded.push(note('good', 'excluded', false));
assert.throws(() => run('snapshot'), /Conflicting native aliases/);

reset();
const originalIDs = folders[0].notes.id;
let idsRead = 0;
// Inventory calls id() once for the folder count before the first property vector.
folders[0].notes.id = () => ++idsRead === 3 ? originalIDs().reverse() : originalIDs();
assert.throws(() => run('read', section), /Native note inventory changed/);
assert.equal(bodyReads, 0);

for (const boundaryChange of [
  row => row.locked = true,
  row => row.folderID = 'excluded',
]) {
  const move = reset().good;
  const elements = folders[0].notes;
  const ids = elements.id;
  const whose = elements.whose;
  let collectedTitles = false, postTitleReads = 0;
  elements.whose = query => {
    const selected = whose(query);
    const name = selected.name;
    selected.name = () => { collectedTitles = true; return name(); };
    return selected;
  };
  elements.id = () => {
    const value = ids();
    // The metadata surrounding titles agreed. Change the note just after the
    // last ID read, before the readNote reference is resolved.
    if (collectedTitles && ++postTitleReads === 2) boundaryChange(move);
    return value;
  };
  assert.throws(() => run('read', section), /Note crossed selection boundary/);
  assert.equal(bodyReads, 0);
  assert.equal(bulkNames, 1);
}

// Changes in another record are invisible to the per-body guards on this one.
const finalRace = reset();
const beforeRace = run('snapshot');
finalRace.good.onBody = () => { finalRace.alias.modified = new Date('2026-01-02'); };
assert.throws(() => run('read-selected', {...section, ids: ['good'], expected: beforeRace}),
  /Notes changed during selective read/);
assert.equal(bodyReads, 1);

const wrongCount = reset();
recordsByFolder.allowed = [wrongCount.locked, wrongCount.alias];
recordsByFolder.excluded.push(wrongCount.good);
const beforeCount = run('snapshot');
assert.ok(beforeCount.notes.good);
assert.throws(() => run('read-selected', {...section, ids: ['good'], expected: beforeCount}),
  /Invalid selected note/);
assert.equal(bodyReads, 0);

reset();
const duplicate = run('snapshot');
assert.throws(() => run('read-selected', {...section, ids: ['good', 'good'], expected: duplicate}),
  /Invalid selected note/);
assert.equal(bodyReads, 0);

// The element vector can include repeated references even if the native query
// resolves a unique object for that ID.
const repeated = reset().good;
recordsByFolder.allowed.push(repeated);
assert.deepEqual(run('read', section).records, result.records);
assert.equal(bodyReads, 1);

reset();
const originalShared = folders[0].notes.shared;
let metadataReads = 0;
folders[0].notes.shared = () => {
  const values = originalShared();
  if (++metadataReads === 2) values[0] = true;
  return values;
};
assert.throws(() => run('read', section), /before title read/);
assert.equal(bulkNames, 0);
assert.equal(bodyReads, 0);

for (const changeOn of [1, 2]) {
  reset();
  const whose = folders[0].notes.whose;
  folders[0].notes.whose = query => {
    const selected = whose(query);
    const id = selected.id;
    let reads = 0;
    selected.id = () => ++reads === changeOn ? ['drifted'] : id();
    return selected;
  };
  assert.throws(() => run('read', section),
    changeOn === 1 ? /before title read/ : /during title read/);
  assert.equal(bulkNames, changeOn - 1);
  assert.equal(bodyReads, 0);
}

reset();
const folderQuery = folders[0].notes.whose;
folders[0].notes.whose = query => Object.assign(folderQuery(query), {
  container: () => [ref('folders', 'excluded')],
});
assert.throws(() => run('read', section), /before title read/);
assert.equal(bulkNames, 0);
assert.equal(bodyReads, 0);

const changedAttachments = reset().good.attachments;
const stableAttachments = changedAttachments.id;
let attachmentReads = 0;
changedAttachments.id = () => ++attachmentReads === 2 ? ['another', 'attachment'] : stableAttachments();
assert.throws(() => run('read', section), /Native attachment inventory changed/);
assert.equal(bodyReads, 1);

// Oversize can coincide with a lock or move after the regular body guard.
for (const change of [row => row.locked = true, row => row.folderID = 'excluded']) {
  const row = reset().good;
  row.body = () => { bodyReads++; return '<p>Must remain unread</p>'; };
  const whose = folders[0].notes.whose;
  folders[0].notes.whose = query => Object.assign(whose(query), {
    body: () => { change(row); throw oversized; },
  });
  assert.throws(() => run('read', section), /Note crossed selection boundary/);
  assert.equal(bodyReads, 0);
}

// The note can lock after the oversized title vector and its validation.
const scalarTitle = reset().good;
scalarTitle.name = () => { scalarNames++; return 'Must remain unread'; };
const scalarTitleElements = folders[0].notes;
const beforeScalarIDs = scalarTitleElements.id;
const beforeScalarQuery = scalarTitleElements.whose;
let titleOverflowed = false, titleIDs = 0;
scalarTitleElements.whose = query => Object.assign(beforeScalarQuery(query), {
  name: () => { titleOverflowed = true; throw oversized; },
});
scalarTitleElements.id = () => {
  const values = beforeScalarIDs();
  if (titleOverflowed && ++titleIDs === 2) scalarTitle.locked = true;
  return values;
};
assert.throws(() => run('read', section), /Note crossed selection boundary/);
assert.equal(scalarNames, 0);
assert.equal(bodyReads, 0);

reset();
const bodyQuery = folders[0].notes.whose;
folders[0].notes.whose = query => Object.assign(bodyQuery(query), {
  body: () => { throw failure; },
});
assert.throws(() => run('read', section), error => error === failure);
assert.equal(bodyReads, 0);
