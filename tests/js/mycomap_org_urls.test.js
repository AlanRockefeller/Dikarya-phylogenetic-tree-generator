const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../../app/templates/sequence_entry.html'), 'utf8');
const start = html.indexOf('    function isValidMycomapUrl(url) {');
assert.ok(start >= 0);
const end = html.indexOf('    // Alan 8/14/26 - Import a single sequence from a MycoMap sequence record URL.', start);
assert.ok(end > start);
// isValidMycomapUrl() judges the repaired link, so load normalizeMycomapUrl()
// and the constants it reads as well.
const constStart = html.indexOf('    const MYCOMAP_LEADING_JUNK');
const constEnd = html.indexOf('    checkMycomapState();', constStart);
// Start at mycomapUrlHasExplicitPort(), the helper declared just before
// normalizeMycomapUrl() that both it and isValidMycomapUrl() call.
const normStart = html.indexOf('    function mycomapUrlHasExplicitPort(url) {');
assert.ok(constStart >= 0 && constEnd > constStart && normStart > constEnd);
const context = {URL};
vm.runInNewContext(
    html.slice(constStart, constEnd).replace(/\bconst /g, 'var ')
    + html.slice(normStart, start) + html.slice(start, end),
    context,
);

test('Tree Builder accepts the supported org result pages', () => {
    for (const url of [
        'https://mycomap.org/mycoblast/648539',
        'https://www.mycomap.org/blast-results/332221330/761935',
        'https://mycomap.org/admin/blast-results/332221330/761935',
        // Repaired rather than refused (2026-11-18): the path alone names the result.
        'http://mycomap.org/mycoblast/1',
        'https://mycomap.org/mycoblast/1?redirect=evil',
        'https://mycomap.com/genetics/blast-search/r42/',
    ]) assert.equal(context.isValidMycomapUrl(url), true, url);
});

test('Tree Builder rejects org lookalikes and unrelated paths', () => {
    for (const url of [
        'https://mycomap.org.evil.test/mycoblast/1',
        'https://mycomap.org/other/1',
        'https://mycomap.org/sequences/0',
        // A sequence page is one sequence, not a BLAST result (isMycomapSequenceUrl).
        'https://mycomap.org/sequences/909151',
        'https://mycomap.org/mycoblast/nope',
    ]) assert.equal(context.isValidMycomapUrl(url), false, url);
});

test('Tree Builder sends a MycoMap.org sequence page to the one-sequence import', () => {
    for (const url of [
        'https://mycomap.org/sequences/909151',
        'https://www.mycomap.org/sequences/909151/',
        'mycomap.org/sequences/909151?tab=blast',
    ]) assert.equal(context.isMycomapSequenceUrl(url), true, url);
    for (const url of [
        'https://mycomap.org/sequences/0',
        'https://mycomap.org.evil.test/sequences/909151',
        'https://evil@mycomap.org/sequences/909151',
        'https://mycomap.org/mycoblast/909151',
    ]) assert.equal(context.isMycomapSequenceUrl(url), false, url);
});
