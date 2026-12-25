// Exercise the shipped viewer's comparisons without mounting the virtualized grid.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../../app/static/js/alignment_viewer.js'), 'utf8');
const document = { getElementById: () => ({ querySelector() {} }) };
const viewer = vm.runInNewContext(source.replace('    closeBtn.addEventListener', `
    return { state, computeGapProfile, computeRowCoverage, buildVisibleColumnIndexes, computeConsensus, cellClass };
    closeBtn.addEventListener`), { document });

function compare(sequences, ref, gaps, columns, counts) {
    const rows = sequences.map(sequence => ({ sequence }));
    Object.assign(viewer.state, { alignmentLength: sequences[0].length, variableOnly: true, showGapDiffs: gaps });
    const profile = viewer.state.gapProfile = gaps ? viewer.computeGapProfile(rows, ref) : null;
    const visible = viewer.buildVisibleColumnIndexes(rows, ref);
    assert.deepEqual([...visible], columns);
    viewer.computeConsensus(rows, visible, ref);
    assert.equal(viewer.state.variableColumnCount, columns.length);
    const stats = viewer.computeRowCoverage(rows, ref, profile);
    assert.deepEqual(rows.map(row => [stats.get(row).diffs, stats.get(row).shared]), counts);
}

// Missing ends never count. The insertion and deletion are internal to both reads.
compare(['.A-CG.', 'TACC.T'], '.A-CG.', false, [], [[0, 3], [0, 2]]);
compare(['.A-CG.', 'TACC.T'], '.A-CG.', true, [2, 4], [[0, 3], [2, 4]]);
// Even differing bases across a reference gap are ignored with the option off.
compare(['ACA', 'AGA'], 'A-A', false, [], [[0, 2], [0, 2]]);
// A gap/base tie counts for both rows. A gap majority marks only the insertion.
compare(['A-A', 'AWA'], null, true, [1], [[1, 3], [1, 3]]);
compare(['A-A', 'A.A', 'ACA'], null, true, [1], [[0, 2], [0, 2], [1, 3]]);
// U matches T. Disjoint IUPAC sets conflict. Compatible ambiguity is unknown.
compare(['UAWNW?'], 'tWSCCT', false, [2, 4], [[2, 3]]);
assert.match(viewer.cellClass('w', 'S'), /is-diff/);
assert.doesNotMatch(viewer.cellClass('W', 'T'), /is-diff|av-match/);
assert.match(viewer.cellClass('u', 'T'), /av-match/);
