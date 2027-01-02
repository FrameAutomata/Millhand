// Looks a list of postings up at their employers, with career-ops' own code.
// Run by pipeline/employer_posting.py, which decides what the answers mean:
//
//   node pipeline/employer_lookup.mjs <career-ops folder>   < postings.json
//
// postings.json: [{ id, url, company, title, origin }]. One JSON line per posting:
//   { id, verdict, match, live, url, board, listed, near, jobs, error }
// `jobs` is every job on that board with the matched title, each with its location,
// because career-ops returns the first one and an employer often lists one title for
// several countries; for one the posting links to, where its hiring system says it is.
// `text` is the job's description, read for the first few, and `closed` says its own
// page or API calls it closed.
//
// Reads only. Everything from a posting stays data: it arrives on stdin and is
// never part of a command.
import { pathToFileURL } from 'node:url';
import { resolve, join } from 'node:path';

const [, , root, workers = '6', budgetMs = '240000'] = process.argv;
const from = (file) => import(pathToFileURL(join(resolve(root), file)).href);
const { confirmAtEmployer, makeBoardLister, titleTokens } = await from('confirm-at-employer.mjs');
const { fetchResponse } = await from('providers/_http.mjs');
const { fetchJdViaKnownApi, normalizeLeverJob } = await from('browser-extract.mjs');
const { fetchJdFromPage } = await from('lib/jd-page-fetch.mjs');

const MAX_HOPS = 6;
const MAX_TEXTS = 4;
const TEXT_CAP = 20000;
const stopAt = Date.now() + Number(budgetMs);

const lister = makeBoardLister();
const boards = new Map();
const listBoard = (url, company) => {
  if (!boards.has(url)) boards.set(url, lister(url, company).catch(() => null));
  return boards.get(url);
};

// Where a short link ends (Indeed gives Greenhouse's grnh.se links). Each hop goes
// through career-ops' fetch, which refuses a private address.
async function follow(link) {
  let url = link;
  for (let hop = 0; hop < MAX_HOPS; hop++) {
    let next = '';
    try {
      const res = await fetchResponse(url, { redirect: 'manual', timeoutMs: 10000 });
      next = res.status >= 300 && res.status < 400 ? res.headers.get('location') || '' : '';
      await res.body?.cancel?.();
    } catch { return url; }
    if (!next) return url;
    try { next = new URL(next, url); } catch { return url; }
    if (next.protocol !== 'https:' && next.protocol !== 'http:') return url;
    url = next.href;
  }
  return url;
}

// Every place in the lines career-ops puts above a description it read from a hiring
// system's API. Not from an employer's own page, where career-ops may give the first place
// alone and a remote job's may be the head office; nor for a text cut at the cap, as the
// other places are left out then; nor for Lever's jobs on a career-ops that reads one
// place of them.
const allOfLever = /\bB\b/.test(normalizeLeverJob?.({ text: 'x', descriptionPlain: 'x', categories: { location: 'A', allLocations: ['A', 'B'] } }, '')?.text || '');
const placeOf = (url, text) => text.length > TEXT_CAP - 1000 || (!allOfLever && /^https?:\/\/[^/]*\blever\.co\//.test(url)) ? ''
  : text.split('\n\n', 1)[0].split('\n').map((line) => /^(?:Additional locations|Location): (.+)$/.exec(line)?.[1]).filter(Boolean).join(' | ');

async function read(url) {
  const NOTHING = { title: '', text: '', closed: false };
  const seen = (r) => ({ title: r.title || '', text: r.closed ? '' : r.text || '', closed: Boolean(r.closed) });
  try {
    const known = await fetchJdViaKnownApi(url, TEXT_CAP);
    if (known?.text || known?.closed) return { ...seen(known), place: placeOf(url, known.text || '') };
  } catch { /* the page itself is tried next */ }
  try { return seen((await fetchJdFromPage(url, TEXT_CAP)) || NOTHING); } catch { return NOTHING; }
}

const bare = (url) => { try { const u = new URL(url); return u.host + u.pathname.replace(/\/+$/, ''); } catch { return ''; } };

async function lookUp(p) {
  const origin = p.origin ? await follow(p.origin) : '';
  const r = await confirmAtEmployer({ url: p.url, company: p.company, title: p.title, origin }, { listBoard });
  // A link the posting itself gives names one job, so its board is not read: some
  // employers list hundreds.
  const linked = r.match === 'origin' || r.verdict === 'employer_url';
  const listed = r.board && !linked ? await listBoard(r.board, p.company) : null;
  const all = Array.isArray(listed) ? listed : [];
  const hit = all.find((j) => bare(j.url) === bare(r.employerUrl));
  const title = hit?.title || (r.match === 'exact' ? p.title : '');
  const key = titleTokens(title).join(' ');
  const found = !r.employerUrl ? []
    : linked ? [{ url: r.employerUrl }]
    : all.filter((j) => key && titleTokens(j.title).join(' ') === key);
  const jobs = [];
  for (const j of found) {
    const page = jobs.length < MAX_TEXTS ? await read(j.url) : {};
    jobs.push({ url: j.url, title: j.title || page.title || '', location: String(j.location || page.place || ''),
      text: page.text || '', closed: page.closed || false });
  }
  return { verdict: r.verdict, match: r.match, live: r.live, url: r.employerUrl, board: r.board,
    listed: Array.isArray(listed) ? all.length : null, near: r.near.map((n) => n.title), jobs };
}

let input = '';
for await (const chunk of process.stdin) input += chunk;
const queue = JSON.parse(input);
await Promise.all(Array.from({ length: Number(workers) }, async () => {
  while (queue.length) {
    const p = queue.shift();
    let out;
    if (Date.now() > stopAt) out = { error: 'out of time' };
    else try { out = await lookUp(p); } catch (e) { out = { error: String(e?.message || e).slice(0, 200) }; }
    process.stdout.write(`${JSON.stringify({ id: p.id, ...out })}\n`);
  }
}));
process.exit(0);
