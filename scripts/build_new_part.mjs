#!/usr/bin/env node
/**
 * build_new_part.mjs — regenerate data-part-3.js (the "new additions" part file)
 * from new-videos.json (the append-only additions log).
 *
 * Split layout (since the dramadog/part-4 migration):
 *   - records referencing v.dramadog.app (mirrors/urls) are DRAMADOG records:
 *     they are written to data-part-4.js — the single home for the dramadog
 *     family, kept away from part-3 so it stays under the 25 MiB asset limit
 *   - everything else is written to data-part-3.js as before
 *
 * Merge rules:
 *   - records already inside data-part-3.js / data-part-4.js are kept as-is
 *     (their dateAdded survives)
 *   - records from new-videos.json are merged in; on a slug clash the
 *     new-videos.json version wins (re-adding a slug = updating it)
 *   - slugs already present in data-part-1/2.js are skipped with a warning
 *     (no duplicates)
 *   - records missing dateAdded get today's UTC date stamped automatically —
 *     that is what puts new additions at the top of the site (data.js sorts
 *     dateAdded-first)
 *   - output order: dateAdded desc; same-day ties put the most recently
 *     appended record first, so the video you added last shows as the first card
 *
 * Layout: works both when the data files sit next to scripts/ (GitHub repo root)
 * and when they sit in download/ next to it (dev layout).
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(scriptDir, '..');

const CANDIDATE_DIRS = [root, path.join(root, 'download')];
const dataDir = CANDIDATE_DIRS.find(d => fs.existsSync(path.join(d, 'data-part-1.js')));
if (!dataDir) {
    console.error('ERROR: cannot find data-part-1.js (looked in: ' + CANDIDATE_DIRS.join(', ') + ')');
    process.exit(1);
}
const jsonPath = path.join(dataDir, 'new-videos.json');
if (!fs.existsSync(jsonPath)) {
    console.error('ERROR: ' + jsonPath + ' not found — nothing to add.');
    process.exit(1);
}

const read = f => fs.readFileSync(path.join(dataDir, f), 'utf8');

// dramadog-family detection: the record references the v.dramadog.app host
// anywhere (mirrors[].host, urls[], ...) — those belong in data-part-4.js
const isDd = (r) => { try { return JSON.stringify(r).includes('v.dramadog.app'); } catch { return false; } };

// Parse the record objects inside an existing data-part-*.js push( ... ) block.
// Depth-scans for top-level { ... } objects; only double-quoted strings are
// skipped over so braces/commas inside titles or URLs never break the split.
function parsePartRecords(txt) {
    const body = txt.split('.push(\n', 2)[1];
    if (!body) return [];
    const end = body.lastIndexOf('\n);');
    if (end === -1) return [];
    const src = body.slice(0, end);
    const recs = [];
    let depth = 0, start = -1, inStr = false;
    for (let i = 0; i < src.length; i++) {
        const c = src[i];
        if (inStr) {
            if (c === '\\') { i++; continue; }
            if (c === '"') inStr = false;
            continue;
        }
        if (c === '"') { inStr = true; continue; }
        if (c === '{') { if (depth === 0) start = i; depth++; }
        else if (c === '}') {
            depth--;
            if (depth === 0 && start >= 0) { recs.push(JSON.parse(src.slice(start, i + 1))); start = -1; }
        }
    }
    return recs;
}

// Slugs already in the main catalog (part-1 + part-2) — never duplicate them.
const mainSlugs = new Set();
for (const f of ['data-part-1.js', 'data-part-2.js']) {
    for (const m of read(f).matchAll(/"slug"\s*:\s*"([^"]+)"/g)) mainSlugs.add(m[1]);
}

const existing = parsePartRecords(read('data-part-3.js'));
const p4Path = path.join(dataDir, 'data-part-4.js');
const existing4 = fs.existsSync(p4Path) ? parsePartRecords(fs.readFileSync(p4Path, 'utf8')) : [];
const additions = JSON.parse(read('new-videos.json'));
if (!Array.isArray(additions)) {
    console.error('ERROR: new-videos.json must be an array of records (starting with [ ).');
    process.exit(1);
}

const stamp = new Date().toISOString().slice(0, 19) + 'Z'; // e.g. 2026-11-13T09:15:32Z
const bySlug3 = new Map();   // non-dramadog records  -> data-part-3.js
const bySlug4 = new Map();   // dramadog records      -> data-part-4.js
for (const r of existing) bySlug3.set(r.slug, r);
for (const r of existing4) bySlug4.set(r.slug, r);

let added = 0, updated = 0, skipped = 0;
additions.forEach((r, idx) => {
    if (!r || !r.slug || !r.title) {
        console.warn(`WARN: addition #${idx + 1} in new-videos.json has no slug/title — skipped`);
        skipped++; return;
    }
    if (mainSlugs.has(r.slug)) {
        console.warn(`WARN: "${r.title}" (${r.slug}) is already in the main catalog — skipped`);
        skipped++; return;
    }
    // dramadog additions go to part-4, everything else to part-3
    const dd = isDd(r);
    const bySlug = dd ? bySlug4 : bySlug3;
    // "already known" = the slug exists in EITHER part file — a record whose
    // host family flipped between scrapes is an update, not an addition
    const known = bySlug3.has(r.slug) || bySlug4.has(r.slug);
    // Updates inherit the original add date (from either file); only genuinely
    // new records get stamped.
    const prev = bySlug3.get(r.slug) || bySlug4.get(r.slug);
    if (prev && prev.dateAdded) r.dateAdded = prev.dateAdded;
    if (!r.dateAdded) r.dateAdded = stamp;
    if ((!Array.isArray(r.urls) || r.urls.length === 0) && !r.epsChunk) console.warn(`WARN: "${r.title}" has no episode URLs`);
    if (known) updated++; else added++;
    bySlug.set(r.slug, r);
    // a record that changed family (host switched) must not exist twice
    if (dd) bySlug3.delete(r.slug); else bySlug4.delete(r.slug);
});

// dateAdded desc (full timestamps beat plain dates); ties -> higher id first.
// Both keys are intrinsic to the record, so re-running never reorders anything
// (idempotent output — the Action can rebuild as often as it likes).
const cmp = (a, b) => String(b.dateAdded || b.releaseDate || '').localeCompare(String(a.dateAdded || a.releaseDate || ''))
    || (Number(b.id) || 0) - (Number(a.id) || 0);
const recs3 = [...bySlug3.values()].sort(cmp);
const recs4 = [...bySlug4.values()].sort(cmp);

const emit = (varName, recs) => `window.${varName}=window.${varName}||[];\nwindow.${varName}.push(\n`
    + recs.map(r => JSON.stringify(r, null, 1)).join(',\n') + (recs.length ? ',\n' : '') + '\n);\n';
fs.writeFileSync(path.join(dataDir, 'data-part-3.js'), emit('DB_DRAMAS_P3', recs3));
if (recs4.length || fs.existsSync(p4Path)) {
    fs.writeFileSync(p4Path, emit('DB_DRAMAS_P4', recs4));
}

console.log(`data-part-3.js: ${recs3.length} record(s) — ${added} added, ${updated} updated, ${skipped} skipped (dramadog excluded)`);
if (recs4.length || fs.existsSync(p4Path)) {
    console.log(`data-part-4.js: ${recs4.length} dramadog record(s)`);
}
console.log('First on site: ' + ([...recs3, ...recs4].sort(cmp)[0]
    ? `${[...recs3, ...recs4].sort(cmp)[0].title} [${[...recs3, ...recs4].sort(cmp)[0].dateAdded || [...recs3, ...recs4].sort(cmp)[0].releaseDate || 'no date'}]` : '(empty)'));
