// 화면 구성 v2: 목록의 상세는 오른쪽 패널, 신규는 팝업으로 연다 (web/erp/ui.py, layout_v2.html).
// 주소·서버 처리는 그대로: 같은 주소를 X-GP-Frame 헤더로 불러오면 서버가 패널·팝업 틀로 감싸 준다.
// 이 파일이 없거나 오류가 나면 링크는 원래대로 화면 이동한다.
(() => {
  if (window.gpUiV2) return; // hx-boost 이동마다 body의 script가 다시 실행된다 → 한 번만
  window.gpUiV2 = true;
  // 패널을 연 채 새로고침 (12/22): 주소는 상세라 서버가 전체 화면으로 그린다. 기록에 남은 아래 화면
  // (gpList)으로 바꿔 읽고 그 위에 패널을 다시 연다 (openFromQuery). 화면을 그리기 전에 옮긴다
  const was = history.state;
  if (was && was.gpPanel) {
    const now = location.pathname + location.search;
    if (was.gpList && was.gpPanel === now && was.gpList !== now) {
      const back = new URL(was.gpList, location.href);
      back.searchParams.set("panel", now);
      sessionStorage.setItem("gp-reopen", now);
      location.replace(back.pathname + back.search);
      return;
    }
    history.replaceState(null, "", location.href); // 되살릴 수 없는 패널 기록은 지운다
  }
  const FRAME = "X-GP-Frame";
  const $ = (sel) => document.querySelector(sel);
  const panel = () => $("#gp-panel");
  const modal = () => $("#gp-modal");
  const scrim = () => $("[data-ui-scrim]");
  const shell = () => $(".v2-shell");
  let dirty = false; // 패널·팝업에서 저장·처리했으면 닫을 때 목록을 새로 읽는다
  // 패널 안에서 다른 화면으로 옮겨 가면 앞 화면을 쌓아 두고 ← 로 돌아간다 (12/17)
  let stack = [];
  let current = null; // 지금 패널 화면 주소
  let goingBack = false;
  let modalUrl = null; // 지금 팝업 화면 주소

  const isOpen = (el) => el && !el.hidden;
  const sync = () => {
    const any = isOpen(panel()) || isOpen(modal());
    if (scrim()) scrim().hidden = !any;
    document.body.classList.toggle("v2-locked", any);
  };
  const cleanUrl = (href) => {
    const u = new URL(href, location.href);
    u.searchParams.delete("msg");
    return u.pathname + u.search;
  };

  // 목록 화면에서 다른 메뉴의 상세(인쇄 사양 확정 → 최근 디자인 등)를 눌러도 오른쪽 패널로 (12/17)
  const listLink = (url) => {
    const tab = shell()?.dataset.tab;
    return !!tab && location.pathname === tab && detailShape(url.pathname) && url.pathname !== location.pathname;
  };
  // 목록(현재 탭) 바로 아래 한 단계 주소면 상세로 본다: /sales/orders → /sales/orders/123
  function isDetail(url) {
    const tab = shell()?.dataset.tab;
    if (!tab || !url.pathname.startsWith(tab + "/")) return false;
    const rest = url.pathname.slice(tab.length + 1);
    return rest !== "" && !rest.includes("/") && rest !== "new";
  }
  const isNew = (url) => url.pathname.endsWith("/new");
  // 상세 주소 모양: /메뉴/목록/식별자 (예: /masterdata/items/24, /sales/quotes/5)
  const detailShape = (path) => {
    const parts = path.split("/").filter(Boolean);
    return parts.length === 3 && !["new", "import", "export"].includes(parts[2]);
  };
  // 전체 화면 상세에서 연결된 다른 상세(품목·고객·견적·발주서 …)를 누르면 오른쪽 패널로 연다 (12/15).
  // 같은 화면의 탭 이동, 파일 받기(hx-boost=false)는 그대로.
  function isLinkedDetail(a, url) {
    if (!detailShape(location.pathname) || !detailShape(url.pathname)) return false;
    if (url.pathname === location.pathname) return false;
    return a.getAttribute("hx-boost") !== "false";
  }
  // 전체 화면 상세에 이 탭 목록에서 왔는가 (브라우저 이동의 referrer로 판단)
  function fromList(link) {
    if (!document.referrer) return false;
    const ref = new URL(document.referrer);
    return ref.origin === location.origin && ref.pathname === new URL(link.href, location.href).pathname;
  }

  function show(el) {
    el.hidden = false;
    sync();
  }
  function hide(el) {
    if (!el) return;
    el.hidden = true;
    el.innerHTML = "";
    if (el === panel()) {
      stack = [];
      current = null;
    }
    sync();
  }
  const pathOf = (href) => new URL(href, location.href).pathname;
  function remember(next) {
    // 다른 화면으로 옮겨 갈 때만 앞 화면을 쌓는다 (같은 화면 저장·탭 이동은 그대로)
    if (current && !goingBack && pathOf(next) !== pathOf(current)) stack.push(current);
    current = next;
  }
  function panelBack() {
    const prev = stack.pop();
    if (!prev || !window.htmx) return;
    goingBack = true;
    current = prev;
    htmx.ajax("GET", prev, { source: panel(), target: panel(), swap: "innerHTML", headers: { [FRAME]: "panel" } });
  }
  function showBack() {
    const btn = panel() && panel().querySelector("[data-ui-panel-back]");
    if (btn) {
      btn.hidden = !stack.length;
      btn.title = stack.length ? "이전 화면으로" : "";
    }
  }

  function openPanel(href, push = true) {
    const el = panel();
    if (!el || !window.htmx) return false;
    el.classList.toggle("is-wide", localStorage.getItem("gp-panel-wide") === "on");
    if (isOpen(el)) remember(cleanUrl(href)); // 패널 위에서 또 열면 앞 화면으로 돌아갈 수 있게
    else {
      stack = [];
      current = cleanUrl(href);
    }
    show(el);
    htmx.ajax("GET", href, { source: el, target: el, swap: "innerHTML", headers: { [FRAME]: "panel" } });
    if (push) {
      const list = location.pathname + location.search;
      history.pushState({ gpPanel: cleanUrl(href), gpList: list }, "", cleanUrl(href));
    }
    return true;
  }
  function openModal(href) {
    const el = modal();
    if (!el || !window.htmx) return false;
    show(el);
    modalUrl = cleanUrl(href);
    htmx.ajax("GET", href, { source: el, target: el, swap: "innerHTML", headers: { [FRAME]: "modal" } });
    return true;
  }
  function afterClose() {
    if (dirty) location.reload();
  }
  function closePanel() {
    if (history.state && history.state.gpPanel) history.back(); // popstate에서 닫는다
    else {
      hide(panel());
      afterClose();
    }
  }
  function closeTop() {
    if (isOpen(modal())) hide(modal());
    else if (isOpen(panel())) closePanel();
  }

  // 같은 화면이 두 대메뉴에 있으면(설비: 기준정보·생산관리) 마지막으로 누른 대메뉴로 보인다 (12/17).
  // 왼쪽 메뉴는 그 메뉴, 탭·하위 메뉴는 지금 대메뉴를 기억한다 (nav.active_item이 읽는다)
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("a");
    if (!a) return;
    const menu = a.dataset.menu || (a.closest(".v2-tabrow, .v2-subtabs") && shell()?.dataset.menu);
    if (menu) document.cookie = `gp-menu=${encodeURIComponent(menu)}; path=/; SameSite=Lax`;
  }, true);

  // 클릭: 신규 → 팝업, 목록의 상세 → 오른쪽 패널 (htmx boost보다 먼저 잡는다)
  document.addEventListener(
    "click",
    (e) => {
      if (e.target.closest("[data-ui-panel-back]")) {
        e.preventDefault();
        panelBack();
        return;
      }
      const close = e.target.closest("[data-ui-close]");
      if (close) {
        e.preventDefault();
        if (close.closest("#gp-modal")) hide(modal());
        else closePanel();
        return;
      }
      const full = e.target.closest("[data-ui-full]");
      if (full) {
        // 전체 화면: 패널 기록을 목록 주소로 바꿔 두고 이동 → 뒤로 가기·'목록으로'가 그 목록(검색 조건 포함)으로
        e.preventDefault();
        e.stopPropagation();
        const list = history.state && history.state.gpList;
        if (list) history.replaceState(null, "", list);
        location.assign(full.href);
        return;
      }
      const back = e.target.closest("[data-ui-back]");
      if (back && fromList(back)) {
        e.preventDefault();
        e.stopPropagation();
        history.back();
        return;
      }
      const toPanel = e.target.closest("[data-ui-to-panel]");
      if (toPanel) {
        // 패널로 보기: 들어온 목록(검색 조건 포함)이 있으면 그 목록 위에 연다
        e.preventDefault();
        e.stopPropagation();
        const target = new URL(fromList(toPanel) ? document.referrer : toPanel.href, location.href);
        target.searchParams.set("panel", new URL(toPanel.href, location.href).searchParams.get("panel"));
        location.assign(target.href);
        return;
      }
      const theme = e.target.closest("[data-ui-theme]");
      if (theme) {
        const dark = shell().classList.toggle("theme-dark");
        document.cookie = `gp-theme=${dark ? "dark" : "light"}; path=/; max-age=31536000; samesite=lax`;
        return;
      }
      const wide = e.target.closest("[data-ui-wide]");
      if (wide) {
        const on = panel().classList.toggle("is-wide");
        localStorage.setItem("gp-panel-wide", on ? "on" : "off");
        return;
      }
      if (e.target.closest("[data-ui-scrim]")) return closeTop();

      const a = e.target.closest("a[href]");
      if (!a || !shell() || e.defaultPrevented || e.button !== 0) return;
      if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      if (a.target === "_blank" || a.hasAttribute("download")) return;
      if (a.closest("[data-no-panel]") || a.matches("[hx-get],[hx-post],[data-hx-get]")) return;
      // 메뉴(왼쪽 메뉴·탭·하위 메뉴)는 늘 화면 이동: /shipping → /shipping/shipments 처럼 목록 아래 주소인
      // 다른 메뉴를 상세로 보고 패널로 열지 않는다 (12/17)
      if (a.closest(".v2-tabrow, .v2-subtabs") || a.classList.contains("v2-nav-link")) return;
      const url = new URL(a.href, location.href);
      if (url.origin !== location.origin) return;
      const inFrame = a.closest("#gp-panel, #gp-modal");
      let opened = false;
      // 패널 안에서 자기 hx-target이 있는 양식·표 속 링크(견적의 제품 등): 그대로 두면 htmx가 화면 전체를
      // 그 칸에 끼워 넣는다 → 패널 화면을 바꾸고 '이전 화면'으로 돌아오게 한다 (12/21).
      // data-ui-panel 링크(고객 하위 정보의 엑셀 일괄 등록 등)도 같게 (12/22)
      const holder = a.closest("[hx-target]");
      if (inFrame && inFrame.id === "gp-panel" && holder !== inFrame && holder !== a && (detailShape(url.pathname) || a.hasAttribute("data-ui-panel"))) {
        e.preventDefault();
        e.stopPropagation();
        window.gpGuard(inFrame).then((ok) => { if (ok) openPanel(url.pathname + url.search, false); });
        return;
      }
      if ((isNew(url) || a.hasAttribute("data-ui-modal")) && !a.closest("#gp-modal")) opened = openModal(url.pathname + url.search);
      else if (!inFrame && (isDetail(url) || isLinkedDetail(a, url) || listLink(url) || a.hasAttribute("data-ui-panel"))) opened = openPanel(url.pathname + url.search);
      if (opened) {
        e.preventDefault();
        e.stopPropagation();
      }
    },
    true,
  );

  // 조회 폼을 팝업으로 (data-ui-modal, 12/15): 견적의 '기존 제품 사양 변경' 등
  document.addEventListener(
    "submit",
    (e) => {
      const form = e.target.closest("form[data-ui-modal]");
      if (!form || !shell() || form.closest("#gp-modal")) return;
      const url = new URL(form.getAttribute("action") || location.pathname, location.href);
      url.search = new URLSearchParams(new FormData(form)).toString();
      if (openModal(url.pathname + url.search)) {
        e.preventDefault();
        e.stopPropagation();
      }
    },
    true,
  );

  // 패널·팝업을 겨냥한 요청(그 안의 링크·폼 boost 포함)에는 틀 헤더를 붙인다.
  // 자기 hx-target이 따로 있는 부분 요청(탭 내용, 검색 결과 등)은 그대로 둔다.
  document.addEventListener("htmx:configRequest", (e) => {
    // 패널 안의 주소 쌓기(탭 등 hx-push-url)는 바꾸기로: 닫기·뒤로 한 번에 목록으로 돌아간다.
    // htmx는 push가 false면 hx-replace-url을 보지 않으므로, 주소는 beforeSwap에서 직접 바꾼다 (12/20)
    const pushing = e.detail.elt && e.detail.elt.closest && e.detail.elt.closest("[hx-push-url]");
    if (pushing && pushing.id !== "gp-panel" && pushing.closest("#gp-panel") && pushing.getAttribute("hx-push-url") === "true") {
      pushing.setAttribute("hx-push-url", "false");
      pushing.setAttribute("data-ui-replace", "");
    }
    const t = e.detail.target;
    if (t && t.id === "gp-panel") e.detail.headers[FRAME] = "panel";
    if (t && t.id === "gp-modal") e.detail.headers[FRAME] = "modal";
  });

  document.addEventListener("htmx:beforeSwap", (e) => {
    const t = e.detail.target;
    const xhr = e.detail.xhr;
    if (!t || xhr.status >= 400) return;
    const verb = (e.detail.requestConfig && e.detail.requestConfig.verb) || "get";
    // 패널 안의 탭·단계를 누르면 주소도 그 탭으로 (새로고침·공유·이전 화면 시 같은 탭)
    const from = e.detail.requestConfig && e.detail.requestConfig.elt;
    if (verb === "get" && from && from.closest("#gp-panel [data-ui-replace]") && isOpen(panel())) {
      const url = cleanUrl(e.detail.pathInfo.finalRequestPath);
      remember(url);
      history.replaceState({ ...history.state, gpPanel: url }, "", url);
    }
    if (verb !== "get" && (t.id === "gp-panel" || t.id === "gp-modal")) dirty = true;
    // 패널 안에서 칸만 바꾸는 처리(엑셀 일괄 등록 등, data-ui-dirty)도 닫을 때 목록을 새로 읽는다 (12/22)
    if (verb !== "get" && t.matches && t.matches("[data-ui-dirty]") && t.closest("#gp-panel, #gp-modal")) dirty = true;
    // 팝업에서 저장 → 서버가 상세로 보냄(리다이렉트) → 팝업을 닫고 그 상세를 패널로 연다
    if (t.id === "gp-modal" && verb !== "get" && xhr.responseURL) {
      const to = new URL(xhr.responseURL);
      const from = new URL(e.detail.requestConfig.path, location.href);
      if (to.pathname !== from.pathname) {
        e.detail.shouldSwap = false;
        hide(modal());
        // 지금 보고 있는 화면으로 돌아오면(견적에서 연 새 제품 등) 그 화면을 새로 읽는다 (12/15)
        if (isOpen(panel()) && current && to.pathname === pathOf(current)) {
          goingBack = true; // 패널 화면 그대로 새로 읽기 (쌓지 않음)
          htmx.ajax("GET", current, { source: panel(), target: panel(), swap: "innerHTML", headers: { [FRAME]: "panel" } });
        } else if (to.pathname === location.pathname) location.assign(to.href);
        else if (!openPanel(to.pathname + to.search)) location.assign(to.href);
      }
    }
  });

  // 패널 안에서 다른 화면으로 옮겨 가면 주소도 맞춘다 (새로고침·공유 시 같은 화면)
  document.addEventListener("htmx:afterSwap", (e) => {
    const t = e.detail.target;
    // 팝업 안에서 다시 조회하면(판 구성의 고객 고르기 등) 그 주소가 지금 팝업 화면이다
    if (t && t.id === "gp-modal" && e.detail.requestConfig.verb === "get" && e.detail.xhr.responseURL)
      modalUrl = cleanUrl(e.detail.xhr.responseURL);
    if (!t || t.id !== "gp-panel" || !e.detail.xhr.responseURL) return;
    const url = cleanUrl(e.detail.xhr.responseURL);
    remember(url);
    goingBack = false;
    if (history.state && history.state.gpPanel && url !== location.pathname + location.search)
      history.replaceState({ ...history.state, gpPanel: url }, "", url);
    const first = t.querySelector(".panel-body");
    if (first) first.scrollTop = 0;
  });

  // 본문(패널 아래 화면)이 지금 어느 주소의 화면인가. htmx가 화면을 바꿀 때마다 맞춘다 (12/22)
  const here = () => location.pathname + location.search;
  let shown = here();
  ["htmx:pushedIntoHistory", "htmx:replacedInHistory", "htmx:historyRestore"].forEach((name) =>
    document.addEventListener(name, (e) => { if (e.detail && e.detail.path) shown = cleanUrl(e.detail.path); }));

  // 뒤로·앞으로: 패널 열고 닫기. capture로 htmx 기록 복원(window.onpopstate)보다 먼저 처리한다
  window.addEventListener("popstate", (e) => {
    if (!shell()) return;
    if (e.state && e.state.gpPanel) {
      e.stopImmediatePropagation();
      openPanel(e.state.gpPanel, false);
    } else if (isOpen(panel())) {
      e.stopImmediatePropagation();
      hide(modal());
      hide(panel());
      afterClose();
    } else if (!(e.state && e.state.htmx) && here() !== shown) {
      // htmx가 되살릴 수 없는 기록(새로고침 전 목록 등): 주소만 바뀌고 화면이 그대로 남지 않게 새로 읽는다
      e.stopImmediatePropagation();
      location.reload();
    }
  }, true);

  // 저장 버튼을 아래 닫기 옆으로 (12/17): 패널·팝업·전체 화면 모두. 버튼은 form 속성으로 원래
  // 양식에 붙어 있어 눌러도 양식 그대로 보낸다. 본문이 바뀌면(htmx 부분 교체) 다시 옮긴다.
  let formSeq = 0;
  function liftSave(frame) {
    const slot = frame && frame.querySelector("[data-foot-slot]");
    if (!slot) return;
    // 양식이 바뀌어 사라진 버튼은 뺀다
    slot.querySelectorAll("[data-foot-save]").forEach((btn) => {
      if (!btn.form || !frame.contains(btn.form)) btn.remove();
    });
    frame.querySelectorAll("[data-foot-save]").forEach((btn) => {
      if (slot.contains(btn)) return;
      const form = btn.form || btn.closest("form");
      if (!form || btn.closest("[hidden]")) return;
      if (!form.id) form.id = `gp-foot-form-${++formSeq}`;
      const wrap = btn.parentElement;
      btn.setAttribute("form", form.id);
      // 같은 id로 새로 그려진 양식(htmx 교체)이면 앞서 옮긴 버튼은 뺀다: 저장 버튼이 둘 생기지 않게 (12/26)
      slot.querySelectorAll("[data-foot-save]").forEach((old) => {
        if (old.getAttribute("form") === form.id) old.remove();
      });
      if (!form.matches(".on-phone")) btn.classList.add("pc-only"); // 휴대폰에서는 현장 입력만 (v2-mobile.css)
      slot.appendChild(btn);
      if (wrap && wrap !== form && !wrap.children.length && !wrap.textContent.trim()) wrap.hidden = true;
    });
    const bar = frame.querySelector("[data-page-foot]"); // 전체 화면: 저장이 있을 때만 보인다
    if (bar) bar.hidden = !slot.children.length;
  }
  // 휴대폰 카드 목록 (.table-cards, 12/21): 칸 이름은 표 제목 줄에서 가져온다. 빈 칸은 카드에서 뺀다
  function labelCards() {
    document.querySelectorAll("table.table-cards").forEach((table) => {
      const heads = table.tHead ? [...table.tHead.rows[0].cells].map((th) => th.textContent.trim()) : [];
      [...table.tBodies].forEach((body) => [...body.rows].forEach((tr) => [...tr.cells].forEach((td) => {
        const head = heads[td.cellIndex];
        if (head && !td.dataset.label && td.colSpan === 1 && !td.matches(".card-head, .card-form")) td.dataset.label = head;
        td.classList.toggle("is-blank", !td.textContent.trim() && !td.querySelector("input, select, img, svg"));
      })));
    });
  }
  document.addEventListener("DOMContentLoaded", labelCards);
  document.addEventListener("htmx:afterSwap", labelCards);

  const liftPage = () => liftSave($(".v2-main"));
  document.addEventListener("DOMContentLoaded", liftPage);
  document.addEventListener("htmx:afterSettle", (e) => {
    const t = e.detail.target;
    const frame = t && t.closest && t.closest("#gp-panel, #gp-modal, .v2-main");
    if (frame) liftSave(frame);
    if (frame && frame.id === "gp-panel") showBack();
    else if (t === document.body) liftPage();
  });

  // 목록?panel=/상세주소 로 들어오면 그 상세를 패널로 연다 ('패널로 보기')
  function openFromQuery() {
    if (!shell()) return;
    const url = new URL(location.href);
    const target = url.searchParams.get("panel");
    if (!target) return;
    url.searchParams.delete("panel");
    const list = url.pathname + url.search;
    history.replaceState(history.state, "", list);
    shown = list;
    if (!target.startsWith("/") || target.startsWith("//")) return;
    // 새로고침으로 다시 여는 패널: 이 목록에서 연 다른 메뉴 상세(견적의 품목 등)도 열고, 기록은 원래처럼
    // 한 칸 (패널 상세 주소 · 아래 화면). 닫으면 앞 기록으로 돌아간다
    const reopen = sessionStorage.getItem("gp-reopen") === target;
    sessionStorage.removeItem("gp-reopen");
    if (reopen && detailShape(new URL(target, location.href).pathname)) {
      openPanel(target, false);
      history.replaceState({ gpPanel: target, gpList: list }, "", target);
    } else if (isDetail(new URL(target, location.href))) openPanel(target);
  }
  // 이 스크립트는 body 안에서 htmx(defer)보다 먼저 실행된다 → htmx 초기화 뒤에 연다
  document.addEventListener("DOMContentLoaded", () => setTimeout(openFromQuery, 0));
  document.addEventListener("htmx:afterSettle", (e) => {
    if (e.detail.target === document.body) openFromQuery();
  });

  // 다른 창에서 기준정보를 등록하고 돌아오면 열려 있던 화면의 고르기 목록만 새로 읽는다 (12/21).
  // 같은 주소를 다시 불러와 목록(검색 고르기·선택 칸·여러 개 선택·단가표)만 바꾸고, 입력하던 값은 그대로 둔다.
  const LISTS = ".combo, .multi-pick, select, [data-live]";
  const formUrl = (f) => (f && (f.getAttribute("hx-post") || (f.getAttribute("method") === "post" && f.getAttribute("action")))) || "";
  function liveLists(root) {
    const found = new Map(); // 같은 칸을 찾는 열쇠 → 칸
    const seen = {};
    root.querySelectorAll(LISTS).forEach((el) => {
      const field = el.matches("select") ? el : el.querySelector("input[type=hidden], select, input");
      const form = field && field.form;
      // 조회 조건의 선택 칸은 보지 않는다
      if (el.matches("select") && !formUrl(form) && !el.hasAttribute("hx-post")) return;
      const kind = el.matches("select") ? "select" : el.matches(".combo") ? "combo" : el.matches(".multi-pick") ? "multi" : "data";
      const key = [kind, formUrl(form), el.getAttribute("hx-post") || "", field ? field.name : ""].join("|");
      seen[key] = (seen[key] || 0) + 1;
      found.set(`${key}|${seen[key]}`, el);
    });
    return found;
  }
  const optionKey = (sel) => [...sel.options].map((o) => `${o.value}=${o.text.trim()}`).join("\n");
  function updateSelect(el, fresh) {
    if (el.multiple || el.querySelector("template") || optionKey(el) === optionKey(fresh)) return;
    const value = el.value;
    const picked = el.selectedOptions[0];
    el.innerHTML = fresh.innerHTML;
    el.value = value;
    if (picked && el.value !== value) { // 고른 값이 새 목록에 없어도 말없이 바뀌지 않게
      el.append(picked);
      el.value = value;
    }
  }
  function updateCombo(el, fresh) {
    if (el.dataset.options === fresh.dataset.options) return;
    const data = Alpine.$data(el);
    const opts = JSON.parse(fresh.dataset.options || "[]");
    const codes = new Set(opts.map((o) => o[0]));
    const kept = data.opts.filter((o) => (data.multi ? data.picked.includes(o[0]) : o[0] === data.value) && !codes.has(o[0]));
    el.dataset.options = fresh.dataset.options;
    data.opts = [...opts, ...kept];
    // 목록에 없어 글자로만 남아 있던 이름이 이제 등록됐으면 그 항목을 고른 것으로 본다
    if (!data.multi && data.text.trim() && !data.opts.some((o) => o[0] === data.value)) {
      const hit = data.opts.filter((o) => o[1] === data.text.trim());
      if (hit.length === 1) data.set(hit[0][0]);
    }
  }
  function updateMulti(el, fresh) {
    const have = new Set([...el.querySelectorAll("input[type=checkbox]")].map((x) => x.value));
    fresh.querySelectorAll("input[type=checkbox]").forEach((x) => {
      if (have.has(x.value)) return;
      x.checked = false;
      el.querySelectorAll(":scope > .text-sub").forEach((none) => none.remove()); // '고를 …이 없어요'
      el.append(document.importNode(x.closest("label"), true));
    });
  }
  // data-live="prices": x-data 가운데 서버 자료인 칸 이름. 입력 상태(고른 값·직접 입력)는 두고 이것만 바꾼다
  function updateData(el, fresh) {
    const next = Alpine.evaluate(el, fresh.getAttribute("x-data"));
    const data = Alpine.$data(el);
    el.dataset.live.split(" ").forEach((name) => { data[name] = next[name]; });
  }
  async function refreshLists(root, urlOf, frameName) {
    if (!root || !liveLists(root).size) return;
    const url = urlOf();
    try {
      const res = await fetch(url, { cache: "no-store", headers: frameName ? { [FRAME]: frameName } : {} });
      if (!res.ok || res.redirected) return; // 로그인이 풀렸거나 없어진 화면
      const doc = new DOMParser().parseFromString(await res.text(), "text/html");
      if (urlOf() !== url || !root.isConnected) return; // 그 사이 다른 화면으로 갔다
      if (window.gpFreshLists) window.gpFreshLists(root, doc); // 견적의 이름 검색 칸 (quote.js)
      const fresh = liveLists(frameName ? doc.body : doc.querySelector(".v2-main") || doc.body);
      liveLists(root).forEach((el, key) => {
        const other = fresh.get(key);
        if (!other) return;
        if (el.matches("select")) updateSelect(el, other);
        else if (el.matches(".combo")) updateCombo(el, other);
        else if (el.matches(".multi-pick")) updateMulti(el, other);
        else updateData(el, other);
      });
    } catch { /* 연결이 끊겼으면 다음에 돌아올 때 */ }
  }
  let wasAway = false;
  let refreshing = false;
  async function onReturn() {
    if (!wasAway || refreshing || document.hidden || !window.Alpine) return;
    wasAway = false;
    refreshing = true;
    const here = () => location.pathname + location.search;
    const jobs = [];
    if (isOpen(modal())) jobs.push(refreshLists(modal(), () => modalUrl, "modal"));
    if (isOpen(panel())) jobs.push(refreshLists(panel(), () => current, "panel"));
    else jobs.push(refreshLists($(".v2-main"), here));
    await Promise.all(jobs);
    refreshing = false;
  }
  window.addEventListener("blur", () => { wasAway = true; });
  window.addEventListener("focus", onReturn);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) wasAway = true;
    else onReturn();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && (isOpen(modal()) || isOpen(panel()))) {
      if (document.activeElement && document.activeElement.closest("input, textarea, select")) return;
      // 견적의 작은 창(근거·공급사·배치)이 위에 떠 있으면 그 창만 닫힌다
      if ([...document.querySelectorAll(".qs-modal")].some((m) => m.getClientRects().length)) return;
      // 저장 안 한 변경이 있으면 먼저 묻는다 (app.js gpGuard)
      if (window.gpGuard) window.gpGuard().then((ok) => { if (ok) closeTop(); });
      else closeTop();
    }
  });
})();
