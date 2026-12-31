// 견적 화면 (12/31 box_cals 이식): 바로 계산, 이름 검색 칸, 줄 더하기, 칼사이즈 표, 확정 팝업.
// 확인 창·토스트·저장 안 한 변경은 app.js 것을 쓴다. Alpine보다 먼저 읽어야 한다 (base.html).
(() => {
const token = () => { try { return JSON.parse(document.body.getAttribute('hx-headers') || '{}')['X-CSRF-Token'] || ''; } catch { return ''; } };

// 견적 시트의 두 창은 위에 붙은 머리글 바로 아래에 멈춘다. 머리글 높이는 버튼 줄 수에 따라 다르다
const headSize = new ResizeObserver(([x]) => {
  document.documentElement.style.setProperty('--qs-top', `${Math.round(x.target.getBoundingClientRect().height) + 60}px`);
});
function watchHead() {
  headSize.disconnect();
  const head = document.querySelector('.v2-head');
  if (head && document.getElementById('quote-sheet')) headSize.observe(head);
}
document.addEventListener('DOMContentLoaded', watchHead);
document.addEventListener('htmx:afterSettle', watchHead);

// 박스 스펙: 배치를 고르면 저장할 것이 생긴다. 사이즈 칸의 Enter는 저장이 아니라 계산
document.addEventListener('htmx:beforeRequest', (e) => {
  const p = e.detail.requestConfig.parameters;
  if (p && (p.pick || p.turn)) window.gpMarkDirty(e.target.closest('form[method="post"]'));
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && e.target.matches('.qs-spec .input-num')) {
    e.preventDefault();
    e.target.dispatchEvent(new Event('change', { bubbles: true }));
  }
});

// 공급사 단가 창에서 고른 값을 칸에 넣기
window.qsSet = (name, value) => {
  const el = document.querySelector(`[name="${name}"]`);
  if (!el) return;
  el.value = value;
  el.dispatchEvent(new Event('change', { bubbles: true }));
};

// 바로 계산: 견적 시트에서 고치면 저장하지 않고 다시 계산해 data-recalc 자리만 바꿔 넣는다 (라우터 preview)
const live = { seq: 0, timer: 0, html: null, typing: null, away: false };  // typing = 지금 고치는 중인 칸
// 종류를 바꾸면 앞 종류의 단가는 지운다 (비우면 기준 단가)
const PRICE_OF = [
  [/^(o\d+-(?:sheet|liner|back))_item$/, ['_price']],
  [/^(o\d+-coat-\d+)$/, ['-price']],
  [/^(o\d+-pp-\d+-)detail$/, ['price']],
  [/^(o\d+-)print_method$/, ['front_print-price']],
  [/^(o\d+-)back_method$/, ['back_print-price']],
  [/^(o\d+-x-\d+-)part$/, ['price', 'basis']],
];
function clearPrices(el) {
  const set = (name) => { const p = el.form.elements[name]; if (p) p.value = ''; };
  for (const [re, ends] of PRICE_OF) { const m = (el.name || '').match(re); if (m) ends.forEach((k) => set(m[1] + k)); }
}
function liveStop() { clearTimeout(live.timer); live.seq++; live.html = null; document.getElementById('sheet-pane')?.classList.remove('is-busy'); }
function liveNote(text) {
  for (const p of document.querySelectorAll('.qs-costs .qs-stale')) {
    p.hidden = false; p.classList.add('is-error'); p.textContent = `${text} 금액은 고치기 전 값이에요.`;
  }
}
async function liveRun() {
  liveStop();
  const form = document.getElementById('quote-main');
  const pane = document.getElementById('sheet-pane');
  if (!pane?.querySelector('[data-recalc]')) return;
  const n = live.seq;
  live.away = false;
  pane.classList.add('is-busy');
  let ok = false, status = 0, text = '';
  try {
    const r = await fetch(form.getAttribute('hx-post').replace(/save$/, 'preview'), { method: 'POST', headers: { 'X-CSRF-Token': token() },
      body: new URLSearchParams([...new FormData(form)].filter(([, v]) => typeof v === 'string')) });
    ({ ok, status } = r);
    text = await r.text();
  } catch { /* 아래에서 알린다 */ }
  if (n !== live.seq) return;
  pane.classList.remove('is-busy');
  if (!ok) { liveNote(status >= 400 && status < 500 ? text : '다시 계산하지 못했어요.'); return; }
  live.html = text;
  liveShow();
}
function liveShow() {
  if (live.html === null || live.typing) return;  // 다음 칸에 넣는 중이면 그 칸을 떠날 때
  const doc = new DOMParser().parseFromString(live.html, 'text/html');
  live.html = null;
  const at = document.activeElement;
  const inside = at?.closest('[data-recalc]');
  const same = (el) => el.tagName === at.tagName && el.name === at.name && (!['radio', 'checkbox'].includes(at.type) || el.value === at.value) && el.getAttribute('aria-label') === at.getAttribute('aria-label');
  const [from, to, y] = [at?.selectionStart, at?.selectionEnd, window.scrollY];
  for (const now of doc.querySelectorAll('[data-recalc]')) {
    const old = document.getElementById(now.id);
    if (!old) continue;
    const top = old.scrollTop;
    old.replaceChildren(...now.childNodes);
    htmx.process(old);
    old.scrollTop = top;
  }
  if (inside) {
    const el = [...document.getElementById(inside.id).querySelectorAll(at.tagName)].find(same);
    el?.focus({ preventScroll: true });
    if (el && from != null) el.setSelectionRange(from, to);
  }
  window.scrollTo(window.scrollX, y);
}
document.addEventListener('change', (e) => {
  if (!e.target.closest?.('#quote-main')) return;
  if (!e.target.closest('#sheet-pane')) { live.away = true; return; }  // 박스·기본 정보는 견적 시트로 올 때
  if (live.typing === e.target) live.typing = null;
  clearPrices(e.target);
  liveStop();
  live.timer = setTimeout(liveRun, 150);
});
document.addEventListener('click', (e) => {
  if (e.target.closest('.qs-knife-grid, .qs-turn')) live.away = true;
  if (live.away && e.target.closest('[data-tab="sheet"]')) liveRun();
});
const typing = (e) => { if (e.target.closest?.('#sheet-pane') && (e.type === 'input' || e.target.matches('select, .combo-text'))) live.typing = e.target; };
document.addEventListener('input', typing);
document.addEventListener('pointerdown', typing);
document.addEventListener('keydown', (e) => { if (e.key !== 'Tab' && e.key !== 'Shift') typing(e); });
document.addEventListener('focusout', (e) => setTimeout(() => { if (live.typing === e.target) live.typing = null; liveShow(); }, 200));
document.addEventListener('htmx:beforeRequest', (e) => { if (e.detail.requestConfig.verb === 'post') liveStop(); });

// 목록(_lists.html)은 화면에 한 번만 있다. 화면을 옮기면 새 목록을 읽는다
const lists = new WeakMap();
function listOf(id) {
  const el = document.getElementById('list-' + id);
  if (!el) return [];
  if (!lists.has(el)) lists.set(el, JSON.parse(el.textContent));
  return lists.get(el);
}

// 다른 창에서 고객·원지 등을 등록하고 돌아왔을 때 (ui-v2.js refreshLists): 목록만 새것으로 바꾸고 넣던 값은 둔다
window.gpFreshLists = (root, doc) => {
  for (const el of root.querySelectorAll('script[id^="list-"], #quote-addresses')) {
    const fresh = doc.getElementById(el.id);
    if (!fresh || fresh.textContent === el.textContent) continue;
    el.textContent = fresh.textContent;
    lists.delete(el);
  }
  for (const el of root.querySelectorAll('[x-data="quoteAddress"]')) Alpine.$data(el).all = JSON.parse(document.getElementById('quote-addresses').textContent);
  // 목록에 없어 글자로만 남아 있던 이름이 이제 등록됐으면 그 항목을 고른 것으로 본다
  for (const el of root.querySelectorAll('[x-data="listCombo"]')) {
    const d = Alpine.$data(el), t = d.text.trim();
    if (!t || d.opts.some((o) => o[0] === d.value)) continue;
    const hit = d.opts.filter((o) => o[1] === t);
    if (hit.length === 1) d.set(hit[0][0]);
  }
};

document.addEventListener('alpine:init', () => {
  // 이름으로 검색해 고르기: 화면에는 이름, 서버로는 코드가 간다
  Alpine.data('listCombo', () => ({
    text: '', value: '', open: false, active: 0,
    get opts() { return this.$root.dataset.list.split(' ').flatMap(listOf); },
    init() { this.value = this.$refs.val.value; this.text = this.$root.dataset.label || this.value; },
    get hits() {
      const norm = (s) => s.toLowerCase().replace(/\s+/g, '');
      const picked = this.opts.find((o) => o[0] === this.value);
      const q = picked && picked[1] === this.text ? '' : norm(this.text);
      return this.opts.filter((o) => norm(o[1] + o[0]).includes(q)).slice(0, 50);
    },
    set(v) {
      this.value = this.$refs.val.value = v;
      this.$refs.val.dispatchEvent(new Event('change', { bubbles: true }));
    },
    typed() {
      this.open = true; this.active = 0;
      const t = this.text.trim();
      const exact = this.opts.filter((o) => o[1] === t || o[0] === t);
      this.value = this.$refs.val.value = exact.length === 1 ? exact[0][0] : t;
    },
    pick(o) { if (o) { this.text = o[1]; this.open = false; this.set(o[0]); } },
    key(e) {
      if (e.key === 'ArrowDown') { this.open = true; this.active = Math.min(this.active + 1, this.hits.length - 1); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { this.active = Math.max(this.active - 1, 0); e.preventDefault(); }
      else if (e.key === 'Enter' && this.open && this.hits.length) { this.pick(this.hits[this.active]); e.preventDefault(); }
      else if (e.key === 'Escape') this.open = false;
    },
    leave() { this.open = false; if (!this.text.trim() && this.value) this.set(''); },
  }));

  // 인쇄·코팅·후가공 줄 더하기와 빼기. 숨긴 줄은 값을 비워 저장되지 않게 한다
  Alpine.data('qsRows', (shown, max) => ({
    on: [...Array(shown).keys()],
    row(i) { return this.$root.querySelector(`[data-row="${i}"]`); },
    changed(el) { el.dispatchEvent(new Event('change', { bubbles: true })); },
    add() {
      const i = [...Array(max).keys()].find((n) => !this.on.includes(n));
      if (i === undefined) return;
      this.on.push(i);
      this.$nextTick(() => {
        const sel = this.row(i).querySelector('select');
        if (sel.dataset.first) { sel.value = sel.dataset.first; this.changed(sel); }
        sel.focus();
      });
    },
    // 별도 청구: 항목을 고르면 준비비 기준 단가. 직접 넣은 금액은 두고, 채운 금액만 바꾼다
    fillRate(sel) {
      const a = sel.closest('.qs-row').querySelector('[name$="-amount"]');
      const rate = sel.selectedOptions[0]?.dataset.rate ?? '';
      if (!a.value || a.value === a.dataset.filled) a.value = a.dataset.filled = rate;
    },
    drop(i) {
      this.on = this.on.filter((n) => n !== i);
      for (const el of this.row(i).querySelectorAll('input, select')) {
        if (el.type === 'checkbox') el.checked = false; else if (el.tagName === 'SELECT') el.selectedIndex = 0; else el.value = '';
      }
      this.changed(this.row(i).querySelector('select'));
    },
  }));

  // 견적 등록: 고른 고객의 납품 주소만
  Alpine.data('quoteAddress', () => ({
    cust: '', picked: '', all: [],
    init() {
      this.cust = this.$root.dataset.cust;
      this.picked = this.$root.dataset.address;
      this.all = JSON.parse(document.getElementById('quote-addresses').textContent);
    },
    get mine() { return this.all.filter((a) => a[1] === this.cust); },
  }));

  // 확정: 안 고르기 + 수량 → 단가
  Alpine.data('quoteConfirm', (id) => ({
    opts: [], res: {}, together: true, timer: null, seq: 0,
    init() {
      this.opts = JSON.parse(document.getElementById('confirm-data').textContent);
      // 합판: 시트 매수가 서로 다르면(예전에 저장한 안) 첫 박스에 맞춘다
      const sheets = (b) => Math.ceil(b.qty / b.up);
      for (const o of this.opts) if (new Set(o.boxes.filter((b) => !b.parent).map(sheets)).size > 1) this.typed(o, 0, o.boxes[0].qty);
      if (this.opts.length === 1) this.opts[0].on = true;
      this.price();
    },
    won: (v) => (v == null ? '-' : Number(v).toLocaleString('ko-KR')),
    // 확인 창: 단가가 0원인 공정·종이가 있으면 함께 보인다 (막지는 않는다)
    get ask() {
      const zero = this.opts.filter((o) => o.on && o.zero.length).map((o) => `${o.name}: ${o.zero.join(', ')}`);
      return (zero.length ? `단가가 0원인 것이 있어요.\n${zero.join('\n')}\n\n` : '') + '고른 안으로 견적을 확정할까요?';
    },
    get total() {
      return this.opts.filter((o) => o.on).flatMap((o) => o.boxes.map((b) => (this.res[o.id + '-' + b.item]?.price || 0) * b.qty)).reduce((a, b) => a + b, 0);
    },
    typed(o, i, v) {
      const n = parseInt(String(v).replace(/,/g, '')) || 0;
      o.boxes[i].qty = n;
      const sheets = Math.ceil(n / o.boxes[i].up);
      o.boxes.forEach((b, j) => { if (j !== i && !b.parent) b.qty = sheets * b.up; });
      this.price();
    },
    // 박스에 넣는 패드 = 박스 수량 × 박스당 장수. 고른 안의 박스를 먼저 본다
    pads() {
      const all = [...this.opts].sort((a, b) => !!b.on - !!a.on).flatMap((o) => o.boxes);
      for (const b of all) if (b.parent) b.qty = (all.find((x) => x.item === b.parent)?.qty || 0) * b.per;
    },
    price() {
      this.pads();
      clearTimeout(this.timer);
      this.timer = setTimeout(async () => {
        const p = new URLSearchParams();
        for (const o of this.opts.filter((x) => x.on)) {
          p.set('pick-' + o.id, '1');
          for (const b of o.boxes) p.set(`qty-${o.id}-${b.item}`, b.qty || 0);
        }
        if (this.together && this.opts.filter((o) => o.on).length > 1) p.set('together', '1');
        const n = ++this.seq;
        const r = await fetch(`/sales/quotes/${id}/confirm/prices?` + p);
        if (r.ok && n === this.seq) this.res = await r.json();
      }, 200);
    },
  }));
});

// 배치표: 대국전·하드롱·외주 가운데 고른 것만 보인다. 아무것도 안 고르면 모두. 표를 다시 그려도 남는다
const onlyPress = {};
function showOnly(head) {
  const grid = head.parentNode.querySelector('.qs-knife-grid');
  if (!grid) return;
  const chosen = onlyPress[head.dataset.only] || new Set();
  const keys = [...head.querySelectorAll('[data-press]')];
  for (const k of keys) {
    k.disabled = !grid.querySelector(`td .qs-${k.dataset.press}`);
    k.setAttribute('aria-pressed', !k.disabled && chosen.has(k.dataset.press));
  }
  const on = keys.filter((k) => k.getAttribute('aria-pressed') === 'true').map((k) => `.qs-${k.dataset.press}`);
  // 한 조합에 판형마다 배치가 있으면 고른 판형에서 하나만: 이미 고른 것, 없으면 시트가 작은 것
  const fits = (td) => {
    const all = [...td.querySelectorAll('button')];
    const can = on.length ? all.filter((b) => b.matches(on.join())) : all;
    const one = can.find((b) => b.matches('.is-picked')) || can[0];
    if (one) all.forEach((b) => { b.hidden = b !== one; });
    return !on.length || !!one;
  };
  const cols = [];
  for (const tr of grid.tBodies[0].rows) {
    const tds = [...tr.cells].slice(1);
    const ok = tds.map(fits);
    ok.forEach((v, i) => { cols[i] ||= v; tds[i].classList.toggle('is-off', !v); });
    tr.hidden = !ok.some(Boolean);
  }
  for (const tr of grid.rows) [...tr.cells].slice(1).forEach((c, i) => { c.hidden = !cols[i]; });
}
document.addEventListener('click', (e) => {
  const k = e.target.closest('[data-only] [data-press]');
  if (!k) return;
  const head = k.closest('[data-only]');
  const chosen = (onlyPress[head.dataset.only] ||= new Set());
  if (!chosen.delete(k.dataset.press)) chosen.add(k.dataset.press);
  showOnly(head);
});
const showOnlyAll = () => document.querySelectorAll('[data-only]').forEach(showOnly);
document.addEventListener('DOMContentLoaded', showOnlyAll);
document.addEventListener('htmx:afterSettle', showOnlyAll);

// 속성 창과 금액 창은 따로 스크롤한다. 저장해서 화면을 다시 그려도 보던 자리를 지킨다
const PANES = '.qs-attrs, .qs-costs';
const paneTop = {};
const pageAt = { y: null, tab: '' };
const tabNow = () => document.querySelector('#quote-main [name="tab"]')?.value;
document.addEventListener('htmx:beforeSwap', (e) => { if (e.detail.target?.id === 'quote-sheet') Object.assign(pageAt, { y: window.scrollY, tab: tabNow() }); });
document.addEventListener('scroll', (e) => { if (e.target.matches?.(PANES) && e.target.offsetParent) paneTop[e.target.id] = e.target.scrollTop; }, true);
document.addEventListener('htmx:afterSettle', () => {
  for (const p of document.querySelectorAll(PANES)) if (paneTop[p.id]) p.scrollTop = paneTop[p.id];
  if (pageAt.y !== null && pageAt.tab === tabNow()) window.scrollTo(window.scrollX, pageAt.y);
  pageAt.y = null;
});
// 아래쪽 칸의 고르는 목록이 창에 가리면 그만큼 올려 보인다
const listInView = (e) => {
  const pane = e.target.matches?.('.combo-text') && e.target.closest(PANES);
  if (pane) setTimeout(() => {
    const list = e.target.closest('.combo')?.querySelector('.combo-list');
    if (!list?.offsetHeight) return;
    const over = list.getBoundingClientRect().bottom - pane.getBoundingClientRect().bottom + 8;
    if (over > 0) pane.scrollTop += over;
  }, 80);
};
for (const t of ['focusin', 'click', 'input']) document.addEventListener(t, listInView);
})();
