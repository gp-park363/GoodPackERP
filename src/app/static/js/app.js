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
