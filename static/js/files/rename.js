// ── Rename ────────────────────────────────────────────────────────────────────
function doRename(filePath, opts = {}) {
    const file = allFiles.find(f => f.path === filePath);
    if (!file || !file.filename) return Promise.resolve({ success: false, error: tr('err_rename') });
    const p = filesPreviews[file.path];
    if (!p?.data) return Promise.resolve({ success: false, error: tr('no_result') });
    const newName = generateFilename(file, p.data.details);
    if (newName === file.filename) return Promise.resolve({ success: true });

    // Désactiver les boutons pendant le rename
    const row = findFileRow(filePath);
    if (row) row.querySelectorAll('.btn-small').forEach(b => b.disabled = true);

    const fail = message => {
        if (row) row.querySelectorAll('.btn-small').forEach(b => b.disabled = false);
        if (!opts.silent) alert(`✗ ${tr('err_rename')}\n${message}`);
        return { success: false, error: message };
    };

    return postJSON('/api/rename', { path: file.path, new_name: newName })
        .then(data => {
            if (!data.success) return fail(data.message);
            applyPathChange(file.path, data.new_path, newName);
            return { success: true };
        })
        .catch(e => fail(e.message));
}

// File à deux workers avec compteur de lot : un rename de groupe (série
// entière, sélection, filtre courant) ne balance pas des centaines de
// requêtes d'un coup comme l'ancien forEach.
async function runBatchQueue(files, workerFn, progressKey) {
    const prog = document.getElementById('files-batch-progress');
    let next = 0, done = 0;
    const failures = [];
    const tick = () => {
        if (prog) {
            prog.hidden = false;
            prog.textContent = progressKey
                .replace('{n}', String(done)).replace('{t}', String(files.length));
        }
    };
    tick();
    const worker = async () => {
        while (next < files.length) {
            const file = files[next++];
            const result = await workerFn(file);
            if (result && result.success) done += 1;
            else failures.push({ filename: file.filename, error: result ? result.error : tr('err_rename') });
            tick();
        }
    };
    await Promise.all(Array.from({ length: Math.min(2, files.length) }, worker));
    if (prog) prog.hidden = true;
    return { done, failures };
}

function batchSummary(res, doneKey) {
    if (!res.failures.length) return;
    const details = res.failures.slice(0, 8)
        .map(item => `${item.filename}: ${item.error}`).join('\n');
    const remainder = res.failures.length > 8 ? `\n… ${res.failures.length - 8} autres` : '';
    alert(`${res.done} ${tr(doneKey)}, ${res.failures.length} échec(s).\n${details}${remainder}`);
}

async function renameAll() {
    const files = filteredFilesList().filter(f => f?.path && f.filename);
    if (!files.length) { alert(tr('err_no_files')); return; }
    const toRename = await ensureFilePreviews(files);
    if (!toRename.length) { alert(tr('err_no_files')); return; }
    const res = await runBatchQueue(toRename, f => doRename(f.path, { silent: true }), tr('files_renaming_progress'));
    batchSummary(res, 'renamed_count');
}

async function renameSelected() {
    const files = [...selectedEpisodePaths]
        .map(path => allFiles.find(f => f.path === path))
        .filter(f => f?.path && f.filename);
    if (!files.length) return;
    const toRename = await ensureFilePreviews(files);
    const res = await runBatchQueue(toRename, f => doRename(f.path, { silent: true }), tr('files_renaming_progress'));
    batchSummary(res, 'renamed_count');
}