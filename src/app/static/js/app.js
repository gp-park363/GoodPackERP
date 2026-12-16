// 공통 토스트: 서버가 HX-Trigger: {"toast": {"message": "...", "tone": "error"}} 를 보내면 표시한다.
document.addEventListener("toast", (e) => {
  const region = document.getElementById("toast-region");
  if (!region) return;
  const el = document.createElement("div");
  el.className = "toast" + (e.detail.tone === "error" ? " toast-error" : "");
  el.setAttribute("role", e.detail.tone === "error" ? "alert" : "status");
  el.textContent = e.detail.message;
  region.appendChild(el);
  setTimeout(() => el.remove(), e.detail.tone === "error" ? 4000 : 2600);
});

// 4xx 응답도 HX-Trigger(토스트)를 처리하도록 한다. 본문 교체는 HX-Reswap: none으로 막는다.
document.addEventListener("htmx:beforeSwap", (e) => {
  if (e.detail.xhr.status >= 400 && e.detail.xhr.status < 500) {
    e.detail.shouldSwap = e.detail.xhr.status === 422 && !e.detail.xhr.getResponseHeader("HX-Reswap");
    e.detail.isError = false;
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

// Ctrl+K / ⌘K → 통합 검색
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    const input = document.getElementById("global-search");
    if (input) { e.preventDefault(); input.focus(); input.select(); }
  }
});

// 인쇄 계획 보드 (M4): 카드를 칸으로 끌어 놓으면 편성·이동, '편성 대기'로 놓으면 편성 해제.
// 서버가 보드 전체(#board)를 다시 그려 보낸다 (오류면 원래 상태 + 빨간 토스트).
function initPlanBoard() {
  const board = document.querySelector("[data-plan-board][data-editable]");
  if (!board || !window.Sortable || !window.htmx) return;
  board.querySelectorAll("[data-plan-cell]").forEach((cell) => {
    if (cell._sortable) return;
    cell._sortable = Sortable.create(cell, {
      group: "plan",
      animation: 150,
      draggable: ".plan-card",
      filter: "a",
      preventOnFilter: false,
      onEnd(evt) {
        if (evt.from === evt.to && evt.oldIndex === evt.newIndex) return;
        const to = evt.to.dataset;
        const values = { wo_id: evt.item.dataset.wo, start: board.dataset.start };
        if (to.pool) values.pool = "1";
        else Object.assign(values, { equipment_id: to.eq, plan_date: to.date, index: evt.newIndex });
        htmx.ajax("POST", "/production/plan/place", { source: board, target: "#board", values });
      },
    });
  });
}
document.addEventListener("DOMContentLoaded", initPlanBoard);
document.addEventListener("htmx:afterSettle", initPlanBoard);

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
document.addEventListener("htmx:confirm", (e) => {
  if (!e.detail.question) return;
  e.preventDefault();
  askConfirm(e.detail.question).then((ok) => { if (ok) e.detail.issueRequest(true); });
});

// 저장 안 한 변경 알림 (12/15): 저장 버튼으로 저장하는 폼을 고친 뒤 탭·링크·패널 닫기로
// 떠나려 하면 화면 안 확인 창으로 묻는다. 칸을 바꾸면 바로 저장되는 폼(hx-trigger change)과
// 조회 폼(GET), data-no-guard 폼은 보지 않는다. 브라우저 새로고침·닫기는 시스템 창이 되어 묻지 않는다.
const dirtyForms = new Set();
function guardedForm(el) {
  const form = el && el.form;
  if (!form || form.hasAttribute("data-no-guard")) return null;
  const method = (form.getAttribute("method") || "").toLowerCase();
  const post = method === "post" || form.hasAttribute("hx-post") || form.hasAttribute("hx-put");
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
