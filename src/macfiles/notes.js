// Notes inventory, full and selective reads through JXA. Open changes only the visible selection.
ObjC.import("Foundation");

function refID(ref) {
    var text = Automation.getDisplayString(ref);
    var match = text.match(/^Application\("Notes"\)\.(accounts|folders|notes|attachments)\.byId\(("(?:[^"\\]|\\.)*")\)$/);
    if (!match) throw Error("Unsupported native reference");
    return JSON.parse(match[2]);
}

function stable(value) {
    return JSON.stringify(value, function(key, item) {
        if (!item || typeof item !== "object" || Array.isArray(item)) return item;
        var sorted = Object.create(null);
        Object.keys(item).sort().forEach(k => sorted[k] = item[k]);
        return sorted;
    });
}

function same(left, right) { return stable(left) === stable(right); }

// Fall back only for an oversized Apple Event, and only for that property. All other
// errors and unexpected shapes fail the read. Date objects stay native until normalized.
function column(elements, property, ids, convert, scalar = elements) {
    var values;
    try {
        values = elements[property]();
    } catch (error) {
        if (error.errorNumber !== -1741) throw error;
        values = ids.map(id => scalar.byId(id)[property]());
    }
    if (!Array.isArray(values) || values.length !== ids.length) throw Error("Native property shape changed");
    return convert ? values.map(convert) : values;
}

function date(value) { return value.toISOString(); }

function noteMetadata(elements, details) {
    var ids = elements.id();
    var containers = column(elements, "container", ids, refID);
    var locked = column(elements, "passwordProtected", ids);
    var modified = column(elements, "modificationDate", ids, date);
    var created = details ? column(elements, "creationDate", ids, date) : [];
    var shared = details ? column(elements, "shared", ids) : [];
    if (!same(ids, elements.id())) throw Error("Native note inventory changed");
    return ids.map((id, n) => {
        if (typeof id !== "string" || typeof locked[n] !== "boolean" ||
            (details && typeof shared[n] !== "boolean")) throw Error("Invalid note metadata");
        var row = {id: id, folder_id: containers[n], locked: locked[n], modified: modified[n]};
        if (details) {
            row.created = created[n];
            row.shared = shared[n];
        }
        return row;
    });
}

function snapshot(app) {
    var accounts = app.accounts.id(), accountNames = column(app.accounts, "name", accounts);
    var folders = app.folders.id(), folderNames = column(app.folders, "name", folders);
    var parents = column(app.folders, "container", folders, refID);
    var counts = column(app.folders, "notes", folders, x => x.length);
    var metadata = noteMetadata(app.notes, false);
    if (!same(folders, app.folders.id()) || !same(accounts, app.accounts.id())) throw Error("Native inventory changed");
    function owner(id, seen) {
        if (accounts.indexOf(id) >= 0) return id;
        if (seen.indexOf(id) >= 0 || folders.indexOf(id) < 0) throw Error("Invalid native hierarchy");
        return owner(parents[folders.indexOf(id)], seen.concat([id]));
    }
    var notes = Object.create(null);
    for (var meta of metadata) {
        if (notes[meta.id] && !same(notes[meta.id], meta)) throw Error("Conflicting native aliases");
        notes[meta.id] = meta;
    }
    return {
        accounts: accounts.map((id, a) => ({id: id, name: accountNames[a]})),
        folders: folders.map((id, f) => ({id: id, name: folderNames[f], account_id: owner(id, []),
            parent_id: accounts.indexOf(parents[f]) >= 0 ? null : parents[f], note_count: counts[f]})),
        notes: notes
    };
}

// Keep recursive inventory for the guarded reader, including accounts where app-level
// enumeration may differ. Titles below always use the physically selected folders.
function inventory(app, references = new Map()) {
    var accounts = app.accounts(), accountRows = [], folderRows = [];
    function walk(folder, accountID) {
        var id = folder.id();
        if (references.has(id)) return;
        references.set(id, folder);
        var containerID = refID(folder.container());
        folderRows.push({id: id, name: folder.name(), account_id: accountID,
            parent_id: containerID === accountID ? null : containerID, note_count: folder.notes.id().length});
        for (var child of folder.folders()) walk(child, accountID);
    }
    for (var account of accounts) {
        var id = account.id();
        accountRows.push({id: id, name: account.name()});
        for (var folder of account.folders()) walk(folder, id);
    }
    return {accounts: accountRows, folders: folderRows};
}

function attachmentRecords(note) {
    var elements = note.attachments;
    var ids = elements.id();
    if (!ids.length) return [];
    var names = column(elements, "name", ids);
    var contentIDs = column(elements, "contentIdentifier", ids);
    var urls = column(elements, "url", ids);
    if (!same(ids, elements.id())) throw Error("Native attachment inventory changed");
    var seen = new Set(), rows = [];
    ids.forEach((id, n) => {
        if (seen.has(id)) return;
        seen.add(id);
        rows.push({id: id, name: names[n], content_id: contentIDs[n], url: urls[n],
            status: "native-reference", screening: "not-performed"});
    });
    return rows;
}

function titles(folder, fid, metadata, wanted) {
    var names = new Map();
    // Scope to exact candidate IDs and let Notes apply the lock predicate on
    // every name request. Keep the request below the Apple Event size limit.
    if (!same(noteMetadata(folder.notes, true), metadata)) throw Error("Note changed before title read");
    for (var start = 0; start < wanted.length; start += 40) {
        var ids = wanted.slice(start, start + 40).map(row => row.id);
        var predicates = ids.map(id => ({id: id}));
        var unlocked = folder.notes.whose({_and: [
            predicates.length === 1 ? predicates[0] : {_or: predicates}, {passwordProtected: false}
        ]});
        if (!same(ids, unlocked.id()) || column(unlocked, "container", ids, refID, folder.notes).some(id => id !== fid))
            throw Error("Note changed before title read");
        var values;
        try {
            values = unlocked.name();
        } catch (error) {
            if (error.errorNumber !== -1741) throw error;
            continue; // Guarded per-note fallback for the name property.
        }
        if (!Array.isArray(values) || values.length !== ids.length || !same(ids, unlocked.id()))
            throw Error("Note changed during title read");
        ids.forEach((id, n) => names.set(id, values[n]));
    }
    if (!same(noteMetadata(folder.notes, true), metadata)) throw Error("Note changed during title read");
    return names;
}

function readNote(folder, row, names) {
    var note = folder.notes.byId(row.id);
    if (refID(note.container()) !== row.folder_id) throw Error("Note crossed selection boundary");
    var title = names.get(row.id);
    if (!names.has(row.id)) {
        if (note.passwordProtected()) throw Error("Note crossed selection boundary");
        title = note.name();
    }
    // Notes resolves the unlocked predicate as part of the body event itself.
    // Check the original folder-scoped reference again after reading its attachments.
    var unlocked = folder.notes.whose({_and: [{id: row.id}, {passwordProtected: false}]});
    var html;
    try {
        var bodies = unlocked.body();
        if (!Array.isArray(bodies) || bodies.length !== 1 || typeof bodies[0] !== "string")
            throw Error("Note crossed selection boundary");
        html = bodies[0];
    } catch (error) {
        if (error.errorNumber !== -1741) throw error;
        // A one-item list can overflow even when the original scalar body fits.
        if (note.passwordProtected() || refID(note.container()) !== row.folder_id)
            throw Error("Note crossed selection boundary");
        html = note.body();
    }
    var record = {source: "notes", source_id: row.id, folder_id: row.folder_id,
        title: title, html: html, created: row.created,
        modified: row.modified, shared: row.shared, attachments: attachmentRecords(note),
        coverage: {body: "native-html", native_tags: "unsupported", image_screening: "deferred"}};
    if (note.passwordProtected() || refID(note.container()) !== row.folder_id ||
        date(note.modificationDate()) !== row.modified) throw Error("Note changed during export");
    return record;
}

function run(argv) {
    var text = ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, null));
    var request = JSON.parse(text);
    var app = Application("Notes");
    if (request.op === "inventory") return JSON.stringify(inventory(app));
    if (request.op === "snapshot") return JSON.stringify(snapshot(app));
    if (request.op === "open") {
        app.show(app.notes.byId(request.id));
        return JSON.stringify({opened: true});
    }
    var selective = request.op === "read-selected";
    if (!selective && request.op !== "read") throw Error("Unsupported operation");
    var walkedFolders = new Map();
    if (selective) {
        if (!request.expected || !same(snapshot(app), request.expected))
            throw Error("Notes changed before selective read");
    } else {
        var observed = inventory(app, walkedFolders).folders;
        if (request.expected) {
            if (observed.length !== Object.keys(request.expected).length) throw Error("Folder inventory changed");
            for (var row of observed) {
                var expected = request.expected[row.id];
                if (!expected || row.parent_id !== expected.parent_id || row.account_id !== expected.account_id || row.name !== expected.name)
                    throw Error("Folder ancestry changed before content read");
            }
        }
    }
    var requested = new Set(request.ids), found = new Set(), batches = [], records = [], locked = 0, total = 0;
    var relevant = selective ? new Set(request.ids.map(id => {
        var row = request.expected.notes[id];
        if (!row || row.locked || request.folders.indexOf(row.folder_id) < 0)
            throw Error("Invalid selected note boundary");
        return row.folder_id;
    })) : new Set(request.folders);
    for (var fid of relevant) {
        var folder = selective ? app.folders.byId(fid) : walkedFolders.get(fid);
        if (!folder) throw Error("Selected folder missing");
        var metadata = noteMetadata(folder.notes, true);
        var wanted = [];
        for (var row of metadata) {
            if (row.folder_id !== fid || found.has(row.id)) continue;
            found.add(row.id);
            if (row.locked) { locked++; continue; }
            if (selective && !requested.has(row.id)) continue;
            if (selective && !same(request.expected.notes[row.id],
                {id: row.id, folder_id: fid, locked: row.locked, modified: row.modified})) {
                throw Error("Note crossed selection boundary");
            }
            wanted.push(row);
        }
        if (wanted.length) batches.push({folder: folder, fid: fid, metadata: metadata, wanted: wanted});
        total += wanted.length;
    }
    if (selective && (total !== requested.size || total !== request.ids.length)) throw Error("Invalid selected note");
    for (var batch of batches) {
        var names = titles(batch.folder, batch.fid, batch.metadata, batch.wanted);
        for (var row of batch.wanted) {
            records.push(readNote(batch.folder, row, names));
            if (request.progress && (records.length % 25 === 0 || records.length === total))
                console.log("Reading notes: " + records.length + " of " + total);
        }
    }
    if (selective) {
        if (!same(snapshot(app), request.expected)) throw Error("Notes changed during selective read");
        var byID = new Map(records.map(record => [record.source_id, record]));
        records = request.ids.map(id => byID.get(id));
    }
    return JSON.stringify({records: records, skipped_locked: locked});
}
