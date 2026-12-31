// 공통 토스트: 서버가 HX-Trigger: {"toast": {"message": "...", "tone": "error"}} 를 보내면 표시한다.
// href가 있으면(새 알림) 누를 수 있는 토스트로 조금 더 오래 보인다.
document.addEventListener("toast", (e) => {
  const region = document.getElementById("toast-region");
  if (!region) return;
  const href = e.detail.href;
  const el = document.createElement(href ? "a" : "div");
  if (href) { el.href = href; el.dataset.noPanel = ""; }
  el.className = "toast" + (e.detail.tone === "error" ? " toast-error" : "");
  el.setAttribute("role", e.detail.tone === "error" ? "alert" : "status");
  el.textContent = e.detail.message;
  region.appendChild(el);
  setTimeout(() => el.remove(), href ? 7000 : e.detail.tone === "error" ? 4000 : 2600);
});

// 4xx 응답도 HX-Trigger(토스트)를 처리하도록 한다. 본문 교체는 HX-Reswap: none으로 막는다.
// 5xx (12/23): 서버가 오류 번호를 담은 토스트를 보낸다. 토스트가 없는 5xx(서버 재시작 중 등)는 기본 문구.
document.addEventListener("htmx:beforeSwap", (e) => {
  const status = e.detail.xhr.status;
  if (status >= 400 && status < 500) {
    e.detail.shouldSwap = status === 422 && !e.detail.xhr.getResponseHeader("HX-Reswap");
    e.detail.isError = false;
  } else if (status >= 500) {
    e.detail.shouldSwap = false;
    e.detail.isError = false;
    if (!e.detail.xhr.getResponseHeader("HX-Trigger")) {
      document.dispatchEvent(new CustomEvent("toast", { detail: {
        message: "서버가 응답하지 못했어요. 잠시 뒤 다시 해 주세요.", tone: "error" } }));
    }
  }
});

// 저장 후 이동(?msg=saved)하면 서버가 #flash에 문구를 실어 보낸다. 표시 후 주소에서 msg를 지운다.
function showFlash() {
  const el = document.getElementById("flash");
  if (!el) return;
  document.dispatchEvent(new CustomEvent("toast", { detail: { message: el.dataset.message } }));
  el.remove();
  const url = new URL(location.href);
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
    history.replaceState(history.state, "", url);
  }
}
document.addEventListener("DOMContentLoaded", showFlash);
document.addEventListener("htmx:afterSettle", showFlash);

// 새 알림 확인 (12/21): 보고 있는 화면만 1분마다 안 읽은 수를 맞추고, 그 사이 온 알림을 토스트로 띄운다.
// 어디까지 띄웠는지는 브라우저에 기억해 창이 여럿이어도 한 번만 뜬다. 실패하면 조용히 다음에 다시 한다.
let noticeAt = 0;
async function checkNotices() {
  const bell = document.querySelector("[data-notice-user]");
  if (!bell || document.hidden) return;
  noticeAt = Date.now();
  const key = `gp-notice-${bell.dataset.noticeUser}`;
  const seen = localStorage.getItem(key);
  try {
    const res = await fetch("/notifications/poll" + (seen === null ? "" : `?after=${seen}`));
    if (!res.ok) return;
    const n = await res.json();
    const already = localStorage.getItem(key) !== seen; // 다른 창이 먼저 띄웠다
    localStorage.setItem(key, n.last);
    document.querySelectorAll("[data-notice-user]").forEach((a) => {
      a.setAttribute("aria-label", `알림, 안 읽음 ${n.unread}건`);
      const count = a.querySelector("[data-notice-count]");
      count.textContent = n.unread > 99 ? "99+" : n.unread;
      count.hidden = !n.unread;
    });
    if (!n.fresh || already) return;
    const one = n.fresh === 1;
    document.dispatchEvent(new CustomEvent("toast", { detail: {
      message: one ? n.title : `새 알림이 ${n.fresh}건 있어요`,
      href: one ? `/notifications/${n.id}/open` : "/notifications",
    } }));
  } catch { /* 연결이 끊겼으면 다음 확인 때 */ }
}
document.addEventListener("DOMContentLoaded", checkNotices);
setInterval(checkNotices, 60000);
document.addEventListener("visibilitychange", () => { if (Date.now() - noticeAt > 60000) checkNotices(); });

// Ctrl+K / ⌘K → 통합 검색
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    const input = document.getElementById("global-search");
    if (input) { e.preventDefault(); input.focus(); input.select(); }
  }
});

// 확인 창 (12/15): 브라우저 시스템 창(alert·confirm·prompt)을 쓰지 않는다.
// hx-confirm 문구를 화면 안 확인 창으로 묻고, '확인'이면 요청을 보낸다.
function askConfirm(message) {
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "confirm-dialog";
    dlg.setAttribute("aria-label", "확인");
    const p = document.createElement("p");
    p.className = "confirm-message";
    p.textContent = message;
    const row = document.createElement("div");
    row.className = "confirm-actions";
    const no = document.createElement("button");
    no.type = "button";
    no.className = "btn btn-secondary";
    no.textContent = "취소";
    const yes = document.createElement("button");
    yes.type = "button";
    yes.className = "btn btn-primary";
    yes.textContent = "확인";
    row.append(no, yes);
    dlg.append(p, row);
    let answer = false;
    no.addEventListener("click", () => dlg.close());
    yes.addEventListener("click", () => { answer = true; dlg.close(); });
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
    dlg.addEventListener("close", () => { dlg.remove(); resolve(answer); });
    document.body.appendChild(dlg);
    dlg.showModal();
    yes.focus();
  });
}
window.askConfirm = askConfirm;

// 결과 팝업 (12/26): 서버가 HX-Trigger: {"popup": {title, message, href, link}}를 보내면
// 화면 안 창으로 결과만 보인다. 링크(의뢰 보기 등)는 옆 패널로 연다. 원 화면은 그대로 새로 그린다.
document.addEventListener("popup", (e) => {
  const d = e.detail || {};
  const dlg = document.createElement("dialog");
  dlg.className = "confirm-dialog result-dialog";
  dlg.setAttribute("aria-label", d.title || "결과");
  const h = document.createElement("h3");
  h.className = "result-title";
  h.textContent = d.title || "";
  const p = document.createElement("p");
  p.className = "confirm-message";
  p.textContent = d.message || "";
  const row = document.createElement("div");
  row.className = "confirm-actions";
  if (d.href) {
    const a = document.createElement("a");
    a.className = "btn btn-secondary";
    a.href = d.href;
    a.dataset.uiPanel = "";
    a.textContent = d.link || "보기";
    a.addEventListener("click", () => dlg.close());
    row.append(a);
  }
  const ok = document.createElement("button");
  ok.type = "button";
  ok.className = "btn btn-primary";
  ok.textContent = "확인";
  ok.addEventListener("click", () => dlg.close());
  row.append(ok);
  dlg.append(h, p, row);
  dlg.addEventListener("click", (ev) => { if (ev.target === dlg) dlg.close(); });
  dlg.addEventListener("close", () => dlg.remove());
  document.body.appendChild(dlg);
  dlg.showModal();
  ok.focus();
});
document.addEventListener("htmx:confirm", (e) => {
  if (!e.detail.question) return;
  e.preventDefault();
  // 한 양식에 버튼이 둘이면(승인·반려) 누른 버튼의 data-confirm으로 묻는다 (12/21)
  const btn = e.detail.triggeringEvent && e.detail.triggeringEvent.submitter;
  askConfirm((btn && btn.dataset.confirm) || e.detail.question).then((ok) => {
    if (ok) return e.detail.issueRequest(true);
    // 고르면 바로 저장되는 칸(기계 등)은 취소하면 원래 값으로 (12/31)
    const sel = e.detail.triggeringEvent && e.detail.triggeringEvent.target;
    if (sel && sel.tagName === "SELECT" && e.detail.triggeringEvent.type === "change")
      sel.selectedIndex = Math.max([...sel.options].findIndex((o) => o.defaultSelected), 0);
  });
});

// 저장 안 한 변경 알림 (12/15): 저장 버튼으로 저장하는 폼을 고친 뒤 탭·링크·패널 닫기로
// 떠나려 하면 화면 안 확인 창으로 묻는다. 칸을 바꾸면 바로 저장되는 폼(hx-trigger change)과
// 조회 폼(GET), data-no-guard 폼은 보지 않는다. 브라우저 새로고침·닫기는 시스템 창이 되어 묻지 않는다.
const dirtyForms = new Set();
function guardedForm(el) {
  const form = el && el.form;
  if (!form || form.hasAttribute("data-no-guard")) return null;
  const method = (form.getAttribute("method") || "").toLowerCase();
  // 줄마다 고치는 표(data-batch, 아래 [저장]으로 한 번에)도 본다 (12/28)
  const post = method === "post" || form.hasAttribute("hx-post") || form.hasAttribute("hx-put")
    || form.hasAttribute("data-batch");
  if (!post) return null;
  if ((form.getAttribute("hx-trigger") || "").includes("change")) return null;
  if (el.closest("[hx-trigger*='change']")) return null;
  return form;
}
function markDirty(e) {
  const form = guardedForm(e.target);
  if (form) dirtyForms.add(form);
}
document.addEventListener("input", markDirty, true);
document.addEventListener("change", markDirty, true);
function dirtyIn(scope) {
  for (const f of [...dirtyForms]) if (!f.isConnected) dirtyForms.delete(f);
  return [...dirtyForms].filter((f) => !scope || scope.contains(f));
}
window.gpDirty = (scope) => dirtyIn(scope).length > 0;
window.gpMarkDirty = (form) => { if (form) dirtyForms.add(form); };
window.gpGuard = async (scope) => {
  const forms = dirtyIn(scope);
  if (!forms.length) return true;
  const ok = await askConfirm("저장하지 않은 변경 사항이 있어요.\n저장하지 않고 이동할까요?");
  if (ok) forms.forEach((f) => dirtyForms.delete(f));
  return ok;
};
// 저장(보내기)하면 그 폼은 깨끗하다
function clearOnSave(form) {
  if (form) dirtyForms.delete(form);
}
document.addEventListener("submit", (e) => clearOnSave(e.target), true);
document.addEventListener("htmx:beforeRequest", (e) => {
  const elt = e.detail.elt;
  if (e.detail.requestConfig.verb === "get") return; // 양식 안에서 조회만 하는 버튼·칸은 저장이 아니다
  if (elt && elt.tagName === "FORM") clearOnSave(elt);
  else if (elt && elt.form) clearOnSave(elt.form);
});
// 떠나는 클릭: 링크·탭, 패널 닫기·바깥, 전체 화면 등. 고친 폼 안의 클릭(저장 버튼 등)은 그대로
const LEAVE = "a[href], [data-ui-close], [data-ui-scrim], [data-ui-full], [data-ui-back], [data-ui-to-panel]";
window.addEventListener(
  "click",
  (e) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    const el = e.target.closest(LEAVE);
    if (!el || el.target === "_blank" || el.hasAttribute("download")) return;
    if (el.closest("form") && dirtyForms.has(el.closest("form"))) return;
    if (el.matches("a[href^='#']")) return;
    if (!window.gpDirty()) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    window.gpGuard().then((ok) => { if (ok) el.click(); });
  },
  true,
);

// 이름으로 검색해 고르기 (12/15): 화면에는 '이름 (코드)', 서버로는 코드가 간다.
// <div class="combo" x-data="combo" data-options='[["코드","이름"], ...]' data-multi?>
//   <input type="hidden" name="..." value="코드"> <input class="input combo-text"> ...
// 목록에서 고르지 않고 친 글자는 그대로 보내 서버가 이름으로 찾는다 (없으면 칸 오류).
document.addEventListener('alpine:init', () => {
  // 딸린 줄 표 (12/31, 단가 구간·전지 크기): 줄은 ; 칸은 : 로 이어 숨은 칸 하나에 담는다
  Alpine.data('rowTable', () => ({
    rows: [], kinds: [], next: 0,
    init() {
      this.kinds = JSON.parse(this.$el.dataset.kinds || '[]');
      this.rows = this.$refs.val.value.split(/[;\n]/).filter(s => s.trim()).map(s => this.row(s.split(':')));
    },
    row(cells) {
      return { id: this.next++, cells: this.kinds.map((k, i) => {
        const v = (cells[i] || '').trim();
        return k === 'bool' ? v.toUpperCase() === 'Y' : v;
      }) };
    },
    add() {
      this.rows.push(this.row([]));
      this.$nextTick(() => { const tr = this.$root.querySelector('tbody tr:last-of-type'); if (tr) tr.querySelector('input').focus(); });
    },
    drop(i) { this.rows.splice(i, 1); this.sync(); },
    sync() {
      const text = c => c === true ? 'Y' : c === false ? '' : String(c).replace(/[;:\n]/g, ' ').trim();
      this.$refs.val.value = this.rows.map(r => r.cells.map(text).join(':')).filter(s => /[^:]/.test(s)).join('; ');
      this.$refs.val.dispatchEvent(new Event('change', { bubbles: true }));
    },
  }));
  Alpine.data('combo', () => ({
    opts: [], text: '', value: '', open: false, active: 0, multi: false, picked: [],
    init() {
      this.opts = JSON.parse(this.$el.dataset.options || '[]');
      this.multi = 'multi' in this.$el.dataset;
      const v = this.value = this.$refs.val.value.trim();
      if (this.multi) {
        this.picked = v.split(',').map(s => s.trim()).filter(Boolean);
      } else {
        const hit = this.opts.find(o => o[0] === v);
        this.text = hit ? hit[1] : (this.$el.dataset.label || v);
      }
    },
    nameOf(code) { const o = this.opts.find(x => x[0] === code); return o ? o[1] : code; },
    get code() {
      if (this.multi) return '';
      const o = this.opts.find(x => x[0] === this.value);
      return o && o[1] !== o[0] ? o[0] : '';
    },
    get hits() {
      const q = this.text.trim().toLowerCase().replace(/\s+/g, '');
      const pool = this.multi ? this.opts.filter(o => !this.picked.includes(o[0])) : this.opts;
      if (!q) return pool.slice(0, 50);
      return pool.filter(o => (o[1] + o[0]).toLowerCase().replace(/\s+/g, '').includes(q)).slice(0, 50);
    },
    set(value) {
      this.value = this.$refs.val.value = value;
      this.$refs.val.dispatchEvent(new Event('change', { bubbles: true }));
    },
    typed() {
      this.open = true; this.active = 0;
      if (this.multi) return;
      const t = this.text.trim();
      const exact = this.opts.filter(o => o[1] === t || o[0] === t);
      this.value = this.$refs.val.value = exact.length === 1 ? exact[0][0] : t;
    },
    pick(o) {
      if (!o) return;
      if (this.multi) {
        this.picked.push(o[0]); this.text = '';
        this.set(this.picked.join(', '));
      } else {
        this.text = o[1]; this.open = false;
        this.set(o[0]);
      }
    },
    drop(code) {
      this.picked = this.picked.filter(c => c !== code);
      this.set(this.picked.join(', '));
    },
    key(e) {
      if (e.key === 'ArrowDown') { this.open = true; this.active = Math.min(this.active + 1, this.hits.length - 1); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { this.active = Math.max(this.active - 1, 0); e.preventDefault(); }
      else if (e.key === 'Enter' && this.open && this.hits.length) { this.pick(this.hits[this.active]); e.preventDefault(); }
      else if (e.key === 'Escape') { this.open = false; }
    },
    leave() {
      this.open = false;
      if (!this.multi && this.text.trim() === '' && this.value !== '') this.set('');
    },
  }));
});

// 버튼 팝업(details > .menu-pop)은 화면 안에 띄운다: 아래가 모자라면 위로, 좌우는 화면 안으로 (12/16).
// 오른쪽 패널은 버튼이 맨 아래(panel-foot)에 있어 아래로 열면 보이지 않았다.
function placeMenuPop(d) {
  const pop = d.querySelector(":scope > .menu-pop");
  if (!pop) return;
  if (!d.open) { pop.classList.remove("menu-pop-fixed"); pop.style.top = pop.style.left = pop.style.maxHeight = ""; return; }
  const btn = d.querySelector(":scope > summary").getBoundingClientRect();
  const gap = 6, pad = 8, vw = window.innerWidth, vh = window.innerHeight;
  pop.classList.add("menu-pop-fixed");
  const w = pop.offsetWidth, h = pop.offsetHeight;
  const below = vh - btn.bottom - gap - pad, above = btn.top - gap - pad;
  let top;
  if (h <= below || below >= above) { top = btn.bottom + gap; pop.style.maxHeight = below + "px"; }
  else { top = Math.max(pad, btn.top - gap - h); pop.style.maxHeight = above + "px"; }
  let left = btn.right - w;  // 버튼 오른쪽 끝에 맞춘다
  left = Math.min(Math.max(pad, left), vw - w - pad);
  pop.style.top = top + "px";
  pop.style.left = left + "px";
}
document.addEventListener("toggle", (e) => {
  if (e.target instanceof HTMLDetailsElement) placeMenuPop(e.target);
}, true);
const replaceOpenPops = () => document.querySelectorAll("details[open]").forEach(placeMenuPop);
window.addEventListener("resize", replaceOpenPops);
document.addEventListener("scroll", replaceOpenPops, true);

// 부자재·부속품 발주 (12/16): 그 공급사 단가 먼저, 없으면 기준 단가 → [단가, 출처]
window.poSuggest = (prices, partner, item) => {
  const own = (prices.partner[partner] || {})[item];
  if (own !== undefined) return [own, "공급사 단가"];
  const std = prices.base[item];
  if (std !== undefined) return [std, "기준 단가 (다른 공급사)"];
  return ["", item ? "단가 없음" : ""];
};

// 공지 띠 (12/22, _announce.html): 닫은 공지는 이 브라우저에 기억해 다시 안 보인다.
// 열쇠에 수정 시각이 들어 있어 관리자가 고치면 다시 보인다. hx-boost 이동은 body를 바꾸므로 다시 본다.
// 고정 공지(data-pinned)는 닫으면 이 화면에서만 숨기고 기억하지 않는다 → 다음 화면에서 다시 보인다
const ANNOUNCE_KEY = "gp-announce-closed";
function closedAnnounces() {
  try { return JSON.parse(localStorage.getItem(ANNOUNCE_KEY) || "[]"); } catch { return []; }
}
function showAnnounces() {
  const closed = new Set(closedAnnounces());
  document.querySelectorAll("[data-announce]").forEach((el) => { el.hidden = !("pinned" in el.dataset) && closed.has(el.dataset.announce); });
}
document.addEventListener("DOMContentLoaded", showAnnounces);
document.addEventListener("htmx:afterSettle", (e) => { if (e.detail.target === document.body) showAnnounces(); });
document.addEventListener("click", (e) => {
  const btn = e.target.closest && e.target.closest("[data-announce-close]");
  if (!btn) return;
  const el = btn.closest("[data-announce]");
  el.hidden = true;
  if ("pinned" in el.dataset) return;
  const live = new Set([...document.querySelectorAll("[data-announce]")].map((x) => x.dataset.announce));
  // 지금 화면에 없는 지난 공지는 기억에서 뺀다 (쌓이지 않게)
  const keep = closedAnnounces().filter((k) => live.has(k));
  keep.push(el.dataset.announce);
  localStorage.setItem(ANNOUNCE_KEY, JSON.stringify(keep));
});

// 화면 자동 갱신 (12/22): data-live 영역(생산 화면 등)은 보이는 동안 30초마다, 다른 창에서 돌아오면 바로
// 같은 주소를 다시 읽어 그 영역과 위쪽 상태 칸만 바꾼다. 입력 중이면(칸에 커서·고친 폼·펼친 입력·확인 창·
// 처리 중 요청·글자 선택) 바꾸지 않고 다음 차례로 미룬다.
(() => {
  const EVERY = 30000;
  function busy(area) {
    if (window.gpDirty(area)) return true;
    if (area.querySelector("[data-live-hold]")) return true; // 줄을 늘리는 입력 폼 (포장 파렛트, 12/23)
    const a = document.activeElement;
    if (a && a !== document.body && area.contains(a) && a.matches("input, select, textarea, [contenteditable]")) return true;
    if (area.querySelector("details[open], .htmx-request")) return true;
    if (document.querySelector("dialog.confirm-dialog[open]")) return true;
    const sel = window.getSelection && window.getSelection();
    return !!(sel && String(sel).trim() && sel.anchorNode && area.contains(sel.anchorNode));
  }
  function visible(area) {
    const frame = area.closest("#gp-panel, #gp-modal");
    if (frame && frame.hidden) return false;
    return !area.closest("[hidden]");
  }
  async function refresh(area) {
    if (!area.isConnected || busy(area) || !visible(area)) return;
    // 본문은 지금 주소(검색·필터로 바뀐 것 포함), 패널·팝업은 그 화면을 연 주소
    const frame = area.closest("#gp-panel, #gp-modal");
    const url = new URL((frame && area.dataset.liveUrl) || location.href, location.href);
    url.searchParams.delete("msg");
    const headers = { "X-GP-Live": "1" }; // 보통 화면 그대로 (부분 응답 아님)
    if (frame) headers["X-GP-Frame"] = frame.id === "gp-panel" ? "panel" : "modal";
    let html;
    try {
      const res = await fetch(url.pathname + url.search, { headers, credentials: "same-origin" });
      if (!res.ok || res.redirected) return;
      html = await res.text();
    } catch (_) {
      return; // 연결이 끊기면 다음 차례에
    }
    if (!area.isConnected || busy(area)) return;
    const doc = new DOMParser().parseFromString(html, "text/html");
    const fresh = doc.querySelector(`[data-live="${CSS.escape(area.dataset.live)}"]`);
    if (!fresh) return;
    const next = document.importNode(fresh, true);
    area.replaceWith(next);
    const scope = frame || document;
    const status = scope.querySelector("[data-page-status]");
    const newStatus = doc.querySelector("[data-page-status]");
    if (status && newStatus) status.innerHTML = newStatus.innerHTML;
    if (window.htmx) htmx.process(next);
    next.dispatchEvent(new CustomEvent("htmx:afterSwap", {
      bubbles: true, detail: { target: next, elt: next, requestConfig: { verb: "get" }, xhr: {} },
    }));
  }
  const all = () => document.querySelectorAll("[data-live]").forEach(refresh);
  setInterval(() => { if (document.visibilityState === "visible") all(); }, EVERY);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") all(); });
  window.gpLiveRefresh = all;
})();

// 실적 입력: 양품을 넣으면 불량 = 투입(또는 예상) − 양품 (12/23). 불량은 다시 고칠 수 있다.
// 양품 칸: data-auto-defect="불량 칸 이름", data-total="고정 수" 또는 data-total-from="투입 칸 이름"
// data-total-extra = 앞서 투입하고 아직 처리 안 한 수량 (실적 나눠 넣기, 더해서 계산)
// 중간 실적 저장(name=part 버튼)은 자동으로 채운 불량을 0으로: 남은 수량은 다음에 이어서 (12/23)
(() => {
  const num = (v) => parseFloat(String(v || "").replace(/,/g, "")) || 0;
  let filling = false;
  function fill(good) {
    const form = good.form;
    if (!form) return;
    const defect = form.elements[good.dataset.autoDefect];
    if (!defect) return;
    const from = good.dataset.totalFrom ? form.elements[good.dataset.totalFrom] : null;
    const total = (from ? num(from.value) : num(good.dataset.total)) + num(good.dataset.totalExtra);
    defect.value = String(Math.max(total - num(good.value), 0));
    defect.dataset.autoFilled = "1";
    filling = true;
    defect.dispatchEvent(new Event("input", { bubbles: true }));
    filling = false;
  }
  document.addEventListener("input", (e) => {
    const t = e.target;
    if (!(t instanceof HTMLInputElement) || !t.form) return;
    if (t.dataset.autoDefect) return fill(t);
    if (!filling && t.dataset.autoFilled) delete t.dataset.autoFilled; // 직접 고침
    t.form.querySelectorAll(`[data-auto-defect][data-total-from="${CSS.escape(t.name)}"]`).forEach(fill);
  });
  document.addEventListener("submit", (e) => {
    const by = e.submitter;
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    const part = (by && by.name === "part") || (form.elements.part && form.elements.part.type === "hidden");
    if (!part) return;
    form.querySelectorAll("[data-auto-defect]").forEach((good) => {
      const defect = form.elements[good.dataset.autoDefect];
      if (defect && defect.dataset.autoFilled) defect.value = "0";
    });
  }, true);
})();

// 포털 다크 모드 (12/23): 위 바의 달·해 버튼. 쿠키 gp-theme은 ERP와 같다.
// html 클래스는 hx-boost 이동에도 남으므로, 화면이 바뀔 때 포털 화면인지·쿠키를 보고 다시 맞춘다 (로그인 화면은 밝게).
function syncPortalTheme() {
  const dark = /(?:^|;\s*)gp-theme=dark(?:;|$)/.test(document.cookie);
  document.documentElement.classList.toggle("portal-dark", dark && !!document.querySelector(".portal-top"));
}
document.addEventListener("htmx:afterSettle", (e) => { if (e.detail.target === document.body) syncPortalTheme(); });
document.addEventListener("click", (e) => {
  if (!e.target.closest("[data-portal-theme]")) return;
  const dark = !document.documentElement.classList.contains("portal-dark");
  document.cookie = `gp-theme=${dark ? "dark" : "light"}; path=/; max-age=31536000; samesite=lax`;
  syncPortalTheme();
});

// 줄마다 고치는 표 (12/26): 칸을 바꿔도 바로 저장하지 않는다. 바뀐 줄만 표시해 두고 아래 [저장]을
// 누르면 바뀐 줄을 차례로 보낸다(각 줄의 data-batch-row 주소). 다 보내면 data-batch-target을
// data-batch-reload로 다시 읽는다. 한 줄이라도 실패하면 거기서 멈추고 그 줄을 표시한다.
function batchDirty(e) {
  const row = e.target.closest && e.target.closest("[data-batch-row]");
  if (row && row.closest("form[data-batch]")) row.classList.add("is-dirty");
}
document.addEventListener("input", batchDirty, true);
document.addEventListener("change", batchDirty, true);
function batchToast(message, tone) {
  document.dispatchEvent(new CustomEvent("toast", { detail: { message, tone } }));
}
document.addEventListener("submit", async (e) => {
  const form = e.target;
  if (!form.matches || !form.matches("form[data-batch]")) return;
  e.preventDefault();
  e.stopPropagation(); // hx-boost가 양식을 GET으로 보내지 않게 (먼저 잡는다)
  const rows = [...form.querySelectorAll("[data-batch-row].is-dirty")];
  if (!rows.length) { batchToast("바뀐 칸이 없어요"); return; }
  const target = form.dataset.batchTarget || "#tab";
  let token = "";
  try { token = JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || ""; } catch { /* 없음 */ }
  let lastHtml = "";
  for (const row of rows) {
    const body = new URLSearchParams();
    row.querySelectorAll("input[name], select[name], textarea[name]").forEach((el) => {
      if (el.disabled || ((el.type === "checkbox" || el.type === "radio") && !el.checked)) return;
      body.append(el.name, el.value);
    });
    const extra = row.dataset.batchVals ? JSON.parse(row.dataset.batchVals) : {};
    Object.entries(extra).forEach(([k, v]) => body.append(k, v));
    let res;
    try {
      res = await fetch(row.dataset.batchRow, {
        method: "POST", body,
        headers: { "HX-Request": "true", "HX-Target": target.replace("#", ""), "X-CSRF-Token": token },
      });
    } catch {
      window.gpMarkDirty(form); // 못 보낸 줄이 남았다: 떠날 때 다시 묻는다
      batchToast("서버에 닿지 못했어요. 잠시 뒤 다시 해 주세요.", "error");
      return;
    }
    if (!res.ok) {
      window.gpMarkDirty(form);
      row.classList.add("is-error");
      let msg = "저장하지 못한 줄이 있어요. 표시한 줄을 확인해 주세요.";
      try { msg = JSON.parse(res.headers.get("HX-Trigger") || "{}").toast.message || msg; } catch { /* 기본 문구 */ }
      batchToast(msg, "error");
      return;
    }
    row.classList.remove("is-dirty", "is-error");
    lastHtml = await res.text();
  }
  // 다시 읽을 주소가 있으면 읽고, 없으면 마지막 응답(지금 상태를 그린 조각)으로 바꾼다
  const reload = form.dataset.batchReload;
  if (reload && window.htmx) await htmx.ajax("GET", reload, { target, swap: "innerHTML" });
  else if (window.htmx && document.querySelector(target)) {
    htmx.swap(document.querySelector(target), lastHtml, { swapStyle: form.dataset.batchSwap || "innerHTML" });
  } else location.reload();
  batchToast(`${rows.length}줄을 저장했어요`);
}, true);

// htmx가 보내지 않는 POST 양식(hx-boost="false", 파일 올리기 등, 12/30): 브라우저가 그냥 보내면
// CSRF 머리(X-CSRF-Token)가 없어 서버가 막는다 → 여기서 fetch로 보내고 결과를 따른다.
// 성공 = 서버가 보낸 주소로 이동(HX-Redirect·303), 오류 = 토스트, 화면을 다시 그린 응답 = 그 화면으로.
document.addEventListener("submit", async (e) => {
  const form = e.target;
  if (!(form instanceof HTMLFormElement) || e.defaultPrevented) return;
  if ((form.getAttribute("method") || "get").toLowerCase() !== "post") return;
  if (form.getAttribute("hx-boost") !== "false" || form.matches("[data-batch]")) return;
  e.preventDefault();
  const q = form.getAttribute("hx-confirm");
  if (q && !(await askConfirm(q))) return;
  let token = "";
  try { token = JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || ""; } catch { /* 없음 */ }
  const by = e.submitter;
  const body = new FormData(form, by && by.form === form ? by : undefined);
  if (by) by.disabled = true;
  let res;
  try {
    res = await fetch(form.action, {
      method: "POST", body,
      headers: { "HX-Request": "true", "HX-Boosted": "true", "X-CSRF-Token": token },
    });
  } catch {
    if (by) by.disabled = false;
    batchToast("서버에 닿지 못했어요. 잠시 뒤 다시 해 주세요.", "error");
    return;
  }
  const go = res.headers.get("HX-Redirect");
  if (go) { location.assign(go); return; }
  let toast = null;
  try { toast = JSON.parse(res.headers.get("HX-Trigger") || "{}").toast || null; } catch { /* 없음 */ }
  if (!res.ok && (toast || res.headers.get("HX-Reswap") === "none")) {
    if (by) by.disabled = false;
    batchToast((toast && toast.message) || "저장하지 못했어요.", "error");
    return;
  }
  if (res.redirected) { location.assign(res.url); return; }
  // 화면을 다시 그린 응답(칸 오류 422 등): hx-boost처럼 body를 바꾼다
  const html = await res.text();
  if (window.htmx && html.includes("<body")) {
    htmx.swap(document.body, html, { swapStyle: "innerHTML" });
    if (res.ok) history.pushState(null, "", res.url);
    if (toast) batchToast(toast.message, toast.tone);
  } else if (res.ok) location.reload();
  else { if (by) by.disabled = false; batchToast("저장하지 못했어요.", "error"); }
});
