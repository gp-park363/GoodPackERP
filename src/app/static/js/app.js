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
