'use strict';
const $ = id => document.getElementById(id);
// Text always goes in as text, never as HTML: it comes from outside systems.
const h = (tag, props = {}, ...kids) => {
  const el = Object.assign(document.createElement(tag), props);
  el.append(...kids.flat().filter(k => k !== null && k !== undefined && k !== ''));
  return el;
};

const CATEGORIES = {
  development: 'Proposed development', zoning: 'Zoning and land use', permits: 'Building permits', licenses: 'Business and liquor licenses',
  transport: 'Streets and public space', capital: 'Capital projects', service: 'Service disruptions', enforcement: 'Enforcement', meetings: 'ANC meetings',
};
const AGENCIES = { ABCA: 'ABCA (alcohol and cannabis)', 'ANC 1A': 'ANC 1A', DCOZ: 'Office of Zoning', DDOT: 'DDOT', DLCP: 'DLCP (business licenses)', DMPED: 'DMPED', DOB: 'Department of Buildings' };
const PAGE = 40;
const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(new Date());

const params = new URLSearchParams(location.search);
const state = { smd: /^1A\d\d$/.test(params.get('smd')) ? params.get('smd') : '', cat: params.get('cat') || '', stage: params.get('stage') || '',
  agency: params.get('agency') || '', q: params.get('q') || '', routine: params.has('routine'), id: params.get('id') || '', shown: PAGE, allUp: false };
let data, smds, map, dots, shapes = {};

const parse = iso => new Date(iso + 'T12:00:00');
const fmt = iso => parse(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
const daysTo = iso => Math.round((parse(iso) - parse(today)) / 864e5);
const relative = n => n === 0 ? 'today' : n === 1 ? 'tomorrow' : `in ${n} days`;
const place = n => n.wide ? 'All of ANC 1A' : n.smds.length > 4 ? `${n.smds.length} districts` : n.smds.join(', ');
const inDistrict = n => !state.smd || n.smds.includes(state.smd);

function matches(n, ignoreRoutine) {
  if (!inDistrict(n)) return false;
  if (state.cat && n.category !== state.cat) return false;
  if (state.stage && n.stage !== state.stage) return false;
  if (state.agency && n.agency !== state.agency) return false;
  if (!ignoreRoutine && n.routine && !state.routine) return false;
  if (state.q) {
    const text = [n.title, n.summary, n.address, n.ref, n.applicant, n.status].join(' ').toLowerCase();
    if (!state.q.toLowerCase().split(/\s+/).every(w => text.includes(w))) return false;
  }
  return true;
}

function saveUrl() {
  const p = new URLSearchParams();
  for (const k of ['smd', 'cat', 'stage', 'agency', 'q', 'id']) if (state[k]) p.set(k, state[k]);
  if (state.routine) p.set('routine', '1');
  history.replaceState(null, '', (p.size ? '?' + p : location.pathname) + location.hash);
}

function upcoming() {
  const rows = [];
  for (const n of data.notices.filter(inDistrict)) {
    if (n.deadline >= today) rows.push({ n, date: n.deadline, label: n.deadlineLabel });
    for (const e of n.events || []) if (e.date >= today) rows.push({ n, date: e.date, label: e.label, time: e.time });
  }
  return rows.sort((a, b) => a.date.localeCompare(b.date));
}

function drawUpcoming() {
  const rows = upcoming(), shown = state.allUp ? rows : rows.slice(0, 5);
  $('upcoming').replaceChildren(...shown.map(r => h('li', {},
    h('time', { dateTime: r.date, className: daysTo(r.date) <= 14 ? 'soon' : '' },
      parse(r.date).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }), h('small', {}, relative(daysTo(r.date)))),
    h('div', {}, h('button', { type: 'button', onclick: () => open(r.n.id) }, r.n.title),
      h('p', { className: 'sub' }, [[r.label, r.time].filter(Boolean).join(', '), [place(r.n), r.n.address].filter(Boolean).join(', ')].join(' · '))))));
  if (!rows.length) $('upcoming').append(h('li', { className: 'empty' }, 'No published deadlines or hearings ahead.'));
  $('up-more').hidden = rows.length <= 5;
  $('up-more').textContent = state.allUp ? 'Show fewer' : `Show all ${rows.length}`;
}

function details(n) {
  const c = { ...(data.contacts[n.contact] || {}) };
  if (n.contactEmail) c.email = n.contactEmail;
  const row = (k, v, cls) => v ? [h('dt', {}, k), h('dd', { className: cls || '' }, v)] : [];
  const site = [c.phone && h('a', { href: 'tel:' + c.phone }, c.phone), c.email && h('a', { href: 'mailto:' + c.email }, c.email)].filter(Boolean);
  const range = n.category === 'capital' ? 'Estimated schedule' : 'In effect';
  const smdMail = n.smds.length === 1 ? n.smds[0] : '';
  return h('div', { className: 'body' },
    n.summary ? h('p', {}, n.summary) : null,
    h('dl', {},
      row('Status', n.status), row(n.deadlineLabel || 'Deadline', n.deadline && h('span', { className: n.deadline >= today ? 'due' : '' }, fmt(n.deadline))),
      (n.events || []).flatMap(e => row(e.label, h('span', {}, [fmt(e.date), e.time, e.where].filter(Boolean).join(', '), ' ', e.url ? h('a', { href: e.url }, 'Join or watch') : ''))),
      row('Applicant', n.applicant), row(n.deadline ? 'Posted' : n.stage === 'decided' && !n.decided ? 'Date' : 'Filed', n.posted && fmt(n.posted)), row('Issued', n.decided && fmt(n.decided)),
      n.effective ? row(range, [fmt(n.effective), n.expires && fmt(n.expires)].filter(Boolean).join(' to ')) : row(n.category === 'development' ? 'Estimated completion' : 'Expires', n.expires && fmt(n.expires)),
      row('Location', n.address && n.address + (n.places ? ` and ${n.places - 1} more` : '')), row('Districts', n.wide ? 'All' : n.smds.join(', ')),
      row('Reference', n.ref, 'ref'), row('Questions', h('span', {}, c.name, ...site.flatMap(s => [' · ', s])))),
    h('div', { className: 'actions' },
      h('a', { href: n.url }, 'Agency source'),
      n.wide ? '' : h('a', { href: `mailto:${smdMail || '1A'}@anc.dc.gov?subject=${encodeURIComponent(n.title + (n.address ? ', ' + n.address : ''))}` }, smdMail ? `Email your commissioner (${smdMail})` : 'Email ANC 1A'),
      h('button', { type: 'button', className: 'link', onclick: e => copyLink(n, e.target) }, 'Copy link')));
}

async function copyLink(n, button) {
  const url = `${location.origin}${location.pathname}?id=${encodeURIComponent(n.id)}`;
  try { await navigator.clipboard.writeText(url); button.textContent = 'Copied'; } catch { prompt('Copy this link', url); }
}

function card(n) {
  const el = h('details', { open: n.id === state.id });
  const dueSoon = n.deadline >= today ? `${n.deadlineLabel} ${fmt(n.deadline)}` : '';
  el.append(h('summary', {}, h('h3', {}, n.title), h('span', { className: 'date' }, n.posted ? fmt(n.posted) : ''),
    h('p', { className: 'sub' }, h('span', { className: 'smd' }, place(n)), [n.address && ' · ' + n.address, n.status && ' · ' + n.status].filter(Boolean).join(''),
      dueSoon ? [' · ', h('span', { className: 'due' }, dueSoon)] : null)));
  const li = h('li', { className: n.id === state.id ? 'on' : '' }, el);
  li.dataset.id = n.id;
  if (el.open) el.append(details(n));
  el.addEventListener('toggle', () => {
    if (el.open && !el.querySelector('.body')) el.append(details(n));
    if (el.open && state.id !== n.id) { state.id = n.id; mark(n); saveUrl(); }
  });
  return li;
}

function mark(n) {
  document.querySelectorAll('.items .on').forEach(x => x.classList.remove('on'));
  document.querySelector(`.items [data-id="${CSS.escape(n.id)}"]`)?.classList.add('on');
  if (map && n.at) L.popup({ autoPanPadding: [20, 20] }).setLatLng(n.at).setContent(h('span', {}, n.title)).openOn(map);
}

/* Bring one notice into view, loosening filters only if they hide it. */
function open(id) {
  const n = data.notices.find(x => x.id === id);
  if (!n) return;
  if (!matches(n)) {
    Object.assign(state, { cat: '', stage: '', agency: '', q: '', routine: state.routine || !!n.routine });
    if (!inDistrict(n)) state.smd = '';
  }
  state.id = id;
  state.shown = Math.max(state.shown, data.notices.filter(x => matches(x)).indexOf(n) + 1);
  draw();
  const li = document.querySelector(`.items [data-id="${CSS.escape(id)}"]`);
  li?.scrollIntoView({ block: 'center' });
  li?.querySelector('summary').focus({ preventScroll: true });
  mark(n);
}

function drawList() {
  const hits = data.notices.filter(n => matches(n));
  const routine = data.notices.filter(n => n.routine && matches(n, true)).length;
  $('items').replaceChildren(...hits.slice(0, state.shown).map(card));
  if (!hits.length) $('items').append(h('li', { className: 'empty', style: 'background:none;border:0' }, 'No notices match these filters.'));
  $('count').textContent = `${hits.length.toLocaleString()} notice${hits.length === 1 ? '' : 's'}${state.smd ? ` in SMD ${state.smd}` : ''}.`;
  $('routine').hidden = !routine;
  $('routine').textContent = state.routine ? 'Hide routine items' : `Show ${routine} routine items (moving trucks, steel plates, rental renewals)`;
  $('clear').hidden = !(state.cat || state.stage || state.agency || state.q);
  $('more').hidden = hits.length <= state.shown;
  $('more').textContent = `Show more (${(hits.length - state.shown).toLocaleString()} left)`;
  if (map) {
    dots.clearLayers();
    for (const n of hits) if (n.at) {
      const active = n.deadline >= today || (n.events || []).some(e => e.date >= today);
      L.circleMarker(n.at, { radius: active ? 8 : 5, weight: 1.5, color: '#fff', fillColor: active ? '#c8632f' : n.stage === 'proposed' ? '#b08968' : '#5d6876', fillOpacity: .9 })
        .bindTooltip(h('span', {}, n.title)).on('click', e => { L.DomEvent.stopPropagation(e); open(n.id); }).addTo(dots);
    }
  }
}

function draw() {
  for (const b of $('smds').children) b.setAttribute('aria-pressed', String(b.value === state.smd));
  for (const k of ['cat', 'stage', 'agency', 'q']) if ($(k).value !== state[k]) $(k).value = state[k];
  const area = state.smd || 'all';
  $('sub-name').textContent = state.smd ? 'SMD ' + state.smd : 'all of ANC 1A';
  $('sub-rss').href = `feeds/${area}.xml`;
  $('sub-ics').href = new URL(`feeds/${area}.ics`, location.href).href.replace(/^https?:/, 'webcal:');
  for (const [id, s] of Object.entries(shapes)) s.setStyle({ fillOpacity: id === state.smd ? .16 : .02, weight: id === state.smd ? 3 : 1.2 });
  drawUpcoming(); drawList(); saveUrl();
}

function pick(smd) {
  Object.assign(state, { smd, shown: PAGE, allUp: false, id: '' });
  draw();
  if (map) { map.closePopup(); map.fitBounds(smd ? shapes[smd].getBounds() : L.featureGroup(Object.values(shapes)).getBounds(), { padding: [12, 12] }); }
}

function drawMap() {
  map = L.map('map', { scrollWheelZoom: false });
  L.tileLayer('https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/DC_Basemap_LightGray_WebMercator/MapServer/tile/{z}/{y}/{x}', { maxZoom: 19, attribution: 'DC GIS' }).addTo(map);
  for (const s of smds) {
    shapes[s.id] = L.polygon(s.rings, { color: '#7a1f2b', fillColor: '#7a1f2b' }).bindTooltip(s.id.slice(2), { permanent: true, direction: 'center', className: 'smd-label' })
      .on('click', () => pick(state.smd === s.id ? '' : s.id)).addTo(map);
  }
  dots = L.layerGroup().addTo(map);
  map.fitBounds((state.smd ? shapes[state.smd] : L.featureGroup(Object.values(shapes))).getBounds(), { padding: [12, 12] });
}

function smdAt(lat, lng) {
  return smds.find(s => {
    let hit = false;
    for (const r of s.rings) for (let i = 0; i < r.length - 1; i++) {
      const [y1, x1] = r[i], [y2, x2] = r[i + 1];
      if ((y1 > lat) !== (y2 > lat) && lng < (x2 - x1) * (lat - y1) / (y2 - y1) + x1) hit = !hit;
    }
    return hit;
  })?.id;
}

async function findAddress(e) {
  e.preventDefault();
  const words = { ST: 'STREET', AVE: 'AVENUE', RD: 'ROAD', PL: 'PLACE', CT: 'COURT', TER: 'TERRACE', 'N.W.': 'NW' };
  const raw = $('addr').value.toUpperCase().split(',')[0].replace(/[^A-Z0-9 .]/g, '').trim().split(/\s+/);
  const text = raw.map(w => words[w] || words[w.replace(/\.$/, '')] || w.replace(/\./g, '')).join(' ');
  if (!/^\d+ \w/.test(text)) { $('found').textContent = 'Start with a street number, e.g. 1400 Irving St NW.'; return; }
  $('found').textContent = 'Looking…';
  try {
    const q = new URLSearchParams({ f: 'json', where: `ADDRESS LIKE '${text}%'`, outFields: 'ADDRESS', outSR: 4326, returnGeometry: true, resultRecordCount: 20 });
    const r = await (await fetch('https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/Location_WebMercator/MapServer/0/query?' + q)).json();
    if (r.error) throw Error(r.error.message);
    const found = r.features.map(f => ({ name: f.attributes.ADDRESS, smd: smdAt(f.geometry.y, f.geometry.x) }));
    const hit = found.find(f => f.smd);
    if (hit) { pick(hit.smd); $('found').textContent = `${hit.name} is in SMD ${hit.smd}.`; }
    else $('found').textContent = found.length ? `${found[0].name} is outside ANC 1A.` : 'No District address matches that.';
  } catch { $('found').textContent = 'The address lookup is not responding. Pick your district on the map instead.'; }
}

function setup() {
  const button = (value, label) => h('button', { type: 'button', value, onclick: () => pick(value) }, label);
  $('smds').append(button('', 'All 1A'), ...smds.map(s => button(s.id, s.id)));
  const have = k => new Set(data.notices.map(n => n[k]));
  const fill = (el, all, names, present) => el.append(new Option(all, ''), ...Object.entries(names).filter(([k]) => present.has(k)).map(([k, v]) => new Option(v, k)));
  fill($('cat'), 'All subjects', CATEGORIES, have('category'));
  fill($('agency'), 'All agencies', AGENCIES, have('agency'));
  if (!CATEGORIES[state.cat]) state.cat = '';
  if (!AGENCIES[state.agency]) state.agency = '';
  if (!['proposed', 'decided', 'event'].includes(state.stage)) state.stage = '';
  for (const k of ['cat', 'stage', 'agency']) $(k).onchange = e => { state[k] = e.target.value; state.shown = PAGE; draw(); };
  let wait;
  $('q').oninput = e => { clearTimeout(wait); wait = setTimeout(() => { state.q = e.target.value.trim(); state.shown = PAGE; drawList(); saveUrl(); }, 150); };
  $('routine').onclick = () => { state.routine = !state.routine; draw(); };
  $('clear').onclick = () => { Object.assign(state, { cat: '', stage: '', agency: '', q: '', shown: PAGE }); draw(); };
  $('more').onclick = () => { state.shown += PAGE; drawList(); };
  $('up-more').onclick = () => { state.allUp = !state.allUp; drawUpcoming(); };
  $('find').onsubmit = findAddress;

  const made = new Date(data.generated), old = (Date.now() - made) / 36e5 > 50;
  const bad = data.sources.filter(s => !s.ok).length;
  $('updated').textContent = `· Updated ${made.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })}` + (old ? ' (out of date)' : bad ? ` · ${bad} source${bad > 1 ? 's' : ''} not responding` : '');
  $('sources').append(...data.sources.map(s => h('li', {}, h('a', { href: s.url }, s.label), ` (${s.count}) `,
    s.ok ? '' : h('span', { className: 'bad' }, s.checked ? `Not responding. Last read ${new Date(s.checked).toLocaleDateString('en-US')}.` : 'Not responding.'))));
}

(async () => {
  try {
    const get = async f => { const r = await fetch(f, { cache: 'no-cache' }); if (!r.ok) throw Error(f); return r.json(); };
    [data, smds] = await Promise.all([get('data/notices.json'), get('data/smds.json')]);
  } catch {
    $('items').append(h('li', { className: 'empty' }, 'Notices could not be loaded. Please try again shortly.'));
    return;
  }
  if (!smds.some(s => s.id === state.smd)) state.smd = '';
  setup();
  if (window.L) drawMap();
  draw();
  if (state.id) open(state.id);
})();
