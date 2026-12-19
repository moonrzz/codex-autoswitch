(() => {
  "use strict";

  const state = {
    bridgeReady: false,
    onTop: true,
    items: [],
    activeIndex: 0,
    // step: 0 = email, 1 = password, 2 = totp, 3 = ready-to-complete
    step: 0,
    copiedSteps: { email: false, password: false, totp: false },
    totp: null, // { has_totp, code, next_code, remaining_sec, period, valid_until }
    lastCockpitCount: null,
    pollTimer: null,
    tickTimer: null,
    lastFetchedSlot: null
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatCode(code) {
    const s = String(code || "").trim();
    if (s.length === 6) return `${s.slice(0, 3)} ${s.slice(3)}`;
    return s || "--- ---";
  }

  async function callApi(method, ...args) {
    if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api[method] !== "function") {
      return { ok: false, error: "桌面窗口桥接未就绪" };
    }
    try {
      const res = await window.pywebview.api[method](...args);
      if (res && typeof res === "object" && "ok" in res) return res;
      return { ok: true, data: res };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  function setStatus(message, tone = "info") {
    const el = $("status-strip");
    if (!el) return;
    el.textContent = message;
    el.className = "status-strip";
    if (tone === "warn") el.classList.add("is-warn");
    else if (tone === "ok") el.classList.add("is-ok");
    else if (tone === "err") el.classList.add("is-err");
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme === "light" ? "light" : "dark");
  }

  function renderPinState() {
    const btn = $("btn-pin-toggle");
    const lbl = $("pin-label");
    if (btn) btn.classList.toggle("is-pinned", Boolean(state.onTop));
    if (lbl) lbl.textContent = state.onTop ? "已置顶" : "未置顶";
  }

  function renderCockpitCount(count, delta = 0) {
    const pill = $("cockpit-count-pill");
    if (!pill) return;
    if (count === null || count === undefined) {
      pill.textContent = "-- 号";
      pill.className = "pill pill-neutral tabular";
      return;
    }
    if (delta > 0) {
      pill.textContent = `${count} 号 (+${delta})`;
      pill.className = "pill pill-done tabular";
    } else {
      pill.textContent = `${count} 号`;
      pill.className = "pill pill-neutral tabular";
    }
  }

  function currentItem() {
    if (!state.items.length) return null;
    if (state.activeIndex < 0 || state.activeIndex >= state.items.length) {
      state.activeIndex = 0;
    }
    return state.items[state.activeIndex];
  }

  function resetAccountStep() {
    state.step = 0;
    state.copiedSteps = { email: false, password: false, totp: false };
    state.totp = null;
    state.lastFetchedSlot = null;
  }

  function renderTotpDisplay() {
    const item = currentItem();
    const codeBtn = $("totp-code-display");
    const fill = $("totp-progress-fill");
    const remEl = $("totp-remaining-text");
    const nextBtn = $("btn-copy-next-totp");
    const copyBtn = $("btn-copy-totp");

    if (!item || !item.has_totp) {
      if (codeBtn) {
        codeBtn.textContent = "未配置 2FA";
        codeBtn.disabled = true;
      }
      if (copyBtn) copyBtn.disabled = true;
      if (fill) {
        fill.style.width = "0%";
        fill.className = "totp-fill";
      }
      if (remEl) remEl.textContent = "该账号未提供 TOTP 密钥（仅两步复制）";
      if (nextBtn) nextBtn.classList.add("hidden");
      return;
    }

    if (codeBtn) codeBtn.disabled = false;
    if (copyBtn) copyBtn.disabled = false;

    const t = state.totp;
    if (!t || !t.has_totp) {
      if (codeBtn) codeBtn.textContent = "--- ---";
      if (remEl) remEl.textContent = "计算中…";
      if (nextBtn) nextBtn.classList.add("hidden");
      return;
    }

    const period = Math.max(1, Number(t.period || 30));
    const nowSec = Date.now() / 1000;
    const validUntil = Number(t.valid_until || 0);
    const liveRem = validUntil > 0 ? Math.max(0, Math.ceil(validUntil - nowSec)) : Number(t.remaining_sec || 0);
    const pct = Math.max(0, Math.min(100, (liveRem / period) * 100));

    if (codeBtn) codeBtn.textContent = formatCode(t.code);
    if (fill) {
      fill.style.width = `${pct.toFixed(1)}%`;
      fill.className = "totp-fill";
      if (liveRem <= 5) fill.classList.add("tone-crit");
      else if (liveRem <= 10) fill.classList.add("tone-warn");
    }
    if (remEl) {
      remEl.textContent = liveRem <= 5
        ? `即将刷新（剩 ${liveRem}s）`
        : `实时有效 · 剩 ${liveRem}s / ${period}s`;
    }
    if (nextBtn) {
      if (liveRem <= 7 && t.next_code) {
        nextBtn.textContent = `下一码 ${formatCode(t.next_code)}`;
        nextBtn.classList.remove("hidden");
      } else {
        nextBtn.classList.add("hidden");
      }
    }
  }

  function renderStreamCta() {
    const item = currentItem();
    const cta = $("btn-stream-cta");
    if (!cta || !item) return;

    cta.className = "btn stream-cta";
    if (state.step === 0) {
      cta.classList.add("btn-primary");
      cta.textContent = "① 一键复制邮箱 → 下一步密码";
    } else if (state.step === 1) {
      cta.classList.add("btn-primary");
      cta.textContent = item.has_totp
        ? "② 一键复制密码 → 下一步 2FA"
        : "② 一键复制密码 → 完成授权";
    } else if (state.step === 2 && item.has_totp) {
      cta.classList.add("btn-primary");
      const codeStr = state.totp && state.totp.code ? ` (${formatCode(state.totp.code)})` : "";
      cta.textContent = `③ 一键复制实时 2FA 码${codeStr}`;
    } else {
      cta.classList.add("btn-healthy");
      const hasMore = state.items.some((it, idx) => idx !== state.activeIndex && !it.done);
      cta.textContent = hasMore
        ? "✓ 标记完成 · 同步新号并切下一个"
        : "✓ 标记完成 · 同步 Cockpit 新号";
    }
  }

  function renderStepsHighlight() {
    const item = currentItem();
    const rEmail = $("step-row-email");
    const rPwd = $("step-row-password");
    const rTotp = $("step-row-totp");

    if (rEmail) {
      rEmail.classList.toggle("is-active", state.step === 0);
      rEmail.classList.toggle("is-copied", Boolean(state.copiedSteps.email));
    }
    if (rPwd) {
      rPwd.classList.toggle("is-active", state.step === 1);
      rPwd.classList.toggle("is-copied", Boolean(state.copiedSteps.password));
    }
    if (rTotp) {
      rTotp.classList.toggle("is-active", state.step === 2 && Boolean(item && item.has_totp));
      rTotp.classList.toggle("is-copied", Boolean(state.copiedSteps.totp));
    }

    $("mark-email")?.classList.toggle("hidden", !state.copiedSteps.email);
    $("mark-password")?.classList.toggle("hidden", !state.copiedSteps.password);
    $("mark-totp")?.classList.toggle("hidden", !state.copiedSteps.totp);
  }

  function renderQueueList() {
    const card = $("queue-list-card");
    const list = $("queue-list");
    const toggleDoneBtn = $("btn-toggle-done");
    const item = currentItem();

    if (!card || !list) return;
    if (state.items.length < 2) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    if (toggleDoneBtn && item) {
      toggleDoneBtn.textContent = item.done ? "标为待授权" : "标记当前已完成";
    }
    list.innerHTML = state.items.map((it, idx) => {
      const cls = ["queue-item"];
      if (idx === state.activeIndex) cls.push("is-selected");
      if (it.done) cls.push("is-done");
      const badge = it.done ? "✓" : (it.has_totp ? "2FA" : "两步");
      return `
        <button type="button" class="${cls.join(" ")}" data-queue-idx="${idx}">
          <span class="tabular">#${idx + 1}</span>
          <span class="queue-item-email mono">${escapeHtml(it.email)}</span>
          <span class="pill ${it.done ? "pill-done" : "pill-neutral"}">${badge}</span>
        </button>
      `;
    }).join("");
  }

  function renderAll() {
    const hasItems = state.items.length > 0;
    $("stream-panel")?.classList.toggle("hidden", !hasItems);
    $("btn-collapse-paste")?.classList.toggle("hidden", !hasItems);
    $("btn-parse-append")?.classList.toggle("hidden", !hasItems);

    if (!hasItems) {
      $("paste-panel")?.classList.remove("hidden");
      $("queue-list-card")?.classList.add("hidden");
      return;
    }

    const item = currentItem();
    const doneCount = state.items.filter((it) => it.done).length;
    const counter = $("queue-counter");
    if (counter) counter.textContent = `第 ${state.activeIndex + 1} / ${state.items.length} 个`;
    const doneEl = $("done-counter");
    if (doneEl) {
      doneEl.classList.toggle("hidden", doneCount === 0);
      doneEl.textContent = `已完成 ${doneCount}`;
    }

    const prevBtn = $("btn-prev-acc");
    const nextBtn = $("btn-next-acc");
    if (prevBtn) prevBtn.disabled = state.activeIndex <= 0;
    if (nextBtn) nextBtn.disabled = state.activeIndex >= state.items.length - 1;

    const emailHeader = $("active-email");
    const valEmail = $("val-email");
    if (emailHeader) emailHeader.textContent = item.note ? `${item.email} · ${item.note}` : item.email;
    if (valEmail) valEmail.textContent = item.email;

    const statusPill = $("active-status-pill");
    if (statusPill) {
      statusPill.textContent = item.done ? "已完成" : "待授权";
      statusPill.className = `pill ${item.done ? "pill-done" : "pill-accent"}`;
    }

    renderTotpDisplay();
    renderStepsHighlight();
    renderStreamCta();
    renderQueueList();
  }

  async function refreshActiveTotp(force = false) {
    const item = currentItem();
    if (!item || !item.has_totp || !state.bridgeReady) {
      state.totp = null;
      renderTotpDisplay();
      renderStreamCta();
      return;
    }
    const nowSlot = Math.floor(Date.now() / 1000 / Number((state.totp && state.totp.period) || 30));
    if (!force && state.totp && state.lastFetchedSlot === nowSlot) {
      renderTotpDisplay();
      return;
    }
    const res = await callApi("get_totp", state.activeIndex);
    if (res.ok && res.data) {
      state.totp = res.data;
      state.lastFetchedSlot = Math.floor(Date.now() / 1000 / Number(res.data.period || 30));
      renderTotpDisplay();
      renderStreamCta();
    }
  }

  function startTimers() {
    if (state.tickTimer) window.clearInterval(state.tickTimer);
    state.tickTimer = window.setInterval(() => {
      const item = currentItem();
      if (!item || !item.has_totp) return;
      if (state.totp && state.totp.valid_until) {
        if (Date.now() / 1000 >= Number(state.totp.valid_until)) {
          refreshActiveTotp(true);
          return;
        }
      }
      renderTotpDisplay();
    }, 250);
  }

  async function handleParse(append) {
    const input = $("paste-input");
    const errBox = $("parse-errors");
    if (!input) return;
    const raw = input.value || "";
    if (!raw.trim()) {
      if (errBox) {
        errBox.textContent = "请先粘贴至少一行账号信息（邮箱----密码----TOTP密钥）";
        errBox.classList.remove("hidden");
      }
      return;
    }

    const res = await callApi("load_queue", raw, Boolean(append));
    if (!res.ok) {
      if (errBox) {
        errBox.textContent = res.error || "解析失败";
        errBox.classList.remove("hidden");
      }
      return;
    }

    const data = res.data || {};
    const errors = Array.isArray(data.errors) ? data.errors : [];
    if (errBox) {
      if (errors.length > 0) {
        errBox.innerHTML = errors.map((e) => escapeHtml(e)).join("<br>");
        errBox.classList.remove("hidden");
      } else {
        errBox.classList.add("hidden");
      }
    }

    const prevCount = state.items.length;
    state.items = Array.isArray(data.items) ? data.items : [];

    // Immediately wipe plaintext textarea once at least 1 valid item is parsed!
    if (Number(data.added_count || 0) > 0) {
      input.value = "";
      if (!append) {
        state.activeIndex = 0;
        resetAccountStep();
      } else if (prevCount === 0) {
        state.activeIndex = 0;
        resetAccountStep();
      }
      if (errors.length === 0) {
        $("paste-panel")?.classList.add("hidden");
      }
      renderAll();
      await refreshActiveTotp(true);
      setStatus(`已载入 ${data.added_count} 个账号（输入框已清空）· 按 Space 或大按钮复制邮箱`, "ok");
    } else {
      renderAll();
    }
  }

  async function copyField(field, advanceStep) {
    const item = currentItem();
    if (!item) return;
    const res = await callApi("copy_field", state.activeIndex, field);
    if (!res.ok) {
      setStatus(res.error || "复制失败", "err");
      return;
    }
    const d = res.data || {};
    if (field === "email") {
      state.copiedSteps.email = true;
      if (advanceStep) state.step = 1;
      setStatus("✓ 已复制邮箱 · 请切到浏览器 Ctrl+V 回车", "ok");
    } else if (field === "password") {
      state.copiedSteps.password = true;
      if (advanceStep) state.step = item.has_totp ? 2 : 3;
      setStatus("✓ 已复制密码 · 请切到浏览器 Ctrl+V 回车", "ok");
    } else if (field === "totp" || field === "next_totp") {
      state.copiedSteps.totp = true;
      if (advanceStep) state.step = 3;
      const rem = d.remaining_sec;
      if (field === "totp" && rem !== null && rem !== undefined && rem <= 4) {
        setStatus(`✓ 已复制 2FA (${formatCode(d.code)}) · 仅剩 ${rem}s，如过期请点下一码`, "warn");
      } else {
        setStatus(`✓ 已复制 ${d.label || "2FA 码"} (${formatCode(d.code)}) · 剩 ${rem ?? "--"}s`, "ok");
      }
    }
    renderStepsHighlight();
    renderStreamCta();
  }

  async function handleCompleteAndSync() {
    const item = currentItem();
    if (!item) return;
    const markRes = await callApi("mark_done", state.activeIndex, true);
    if (markRes.ok && markRes.data) {
      state.items = Array.isArray(markRes.data.items) ? markRes.data.items : state.items;
      const nextIdx = markRes.data.next_index;
      if (nextIdx !== null && nextIdx !== undefined) {
        state.activeIndex = Number(nextIdx);
        resetAccountStep();
      }
      renderAll();
      await refreshActiveTotp(true);
    }
    await handleSyncCockpit(true);
  }

  async function handleStreamCta() {
    const item = currentItem();
    if (!item) return;
    if (state.step === 0) {
      await copyField("email", true);
    } else if (state.step === 1) {
      await copyField("password", true);
    } else if (state.step === 2 && item.has_totp) {
      await refreshActiveTotp(true);
      await copyField("totp", true);
    } else {
      await handleCompleteAndSync();
    }
  }

  async function selectAccount(idx) {
    if (idx < 0 || idx >= state.items.length) return;
    state.activeIndex = idx;
    resetAccountStep();
    renderAll();
    await refreshActiveTotp(true);
    setStatus(`已切换至第 ${idx + 1} 个账号 · 按大按钮复制邮箱`, "info");
  }

  async function handleSyncCockpit(fromComplete = false) {
    const btn = $("btn-sync-cockpit");
    if (btn) btn.disabled = true;
    try {
      const res = await callApi("sync_cockpit_now");
      if (res.ok && res.data) {
        const count = Number(res.data.account_count ?? 0);
        const delta = state.lastCockpitCount !== null ? count - state.lastCockpitCount : 0;
        state.lastCockpitCount = count;
        renderCockpitCount(count, delta);
        if (delta > 0) {
          setStatus(`✓ 同步完成：Cockpit 新增 +${delta} 个账号（共 ${count} 号）！`, "ok");
        } else if (fromComplete) {
          setStatus(`已标记完成并同步 Cockpit（当前 ${count} 号）`, "ok");
        } else {
          setStatus(`Cockpit 已同步（当前共 ${count} 号）`, "info");
        }
      } else {
        setStatus(res.error || "同步 Cockpit 失败", "warn");
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function handleClearAll() {
    const input = $("paste-input");
    if (input) input.value = "";
    const errBox = $("parse-errors");
    if (errBox) errBox.classList.add("hidden");
    const res = await callApi("clear_all", true);
    state.items = [];
    state.activeIndex = 0;
    resetAccountStep();
    renderAll();
    const clipNote = res.ok && res.data && res.data.clipboard_cleared ? "并已清除剪贴板敏感内容" : "";
    setStatus(`已销毁全部内存凭据${clipNote}`, "ok");
  }

  async function handleTogglePin() {
    const next = !state.onTop;
    const res = await callApi("set_on_top", next);
    if (res.ok && res.data) {
      state.onTop = Boolean(res.data.on_top);
      renderPinState();
      setStatus(state.onTop ? "窗口已保持置顶" : "已取消窗口置顶", "info");
    }
  }

  function bindEvents() {
    $("btn-pin-toggle")?.addEventListener("click", handleTogglePin);
    $("btn-parse-replace")?.addEventListener("click", () => handleParse(false));
    $("btn-parse-append")?.addEventListener("click", () => handleParse(true));
    $("btn-collapse-paste")?.addEventListener("click", () => {
      $("paste-panel")?.classList.add("hidden");
    });
    $("btn-show-paste")?.addEventListener("click", () => {
      $("paste-panel")?.classList.remove("hidden");
      $("paste-input")?.focus();
    });

    $("paste-input")?.addEventListener("keydown", (e) => {
      if (e.ctrlKey && e.key === "Enter") {
        e.preventDefault();
        handleParse(false);
      }
    });

    $("btn-stream-cta")?.addEventListener("click", handleStreamCta);
    $("btn-copy-email")?.addEventListener("click", () => copyField("email", true));
    $("btn-copy-password")?.addEventListener("click", () => copyField("password", true));
    $("btn-copy-totp")?.addEventListener("click", async () => {
      await refreshActiveTotp(true);
      await copyField("totp", true);
    });
    $("totp-code-display")?.addEventListener("click", async () => {
      await refreshActiveTotp(true);
      await copyField("totp", true);
    });
    $("btn-copy-next-totp")?.addEventListener("click", () => copyField("next_totp", true));

    $("btn-prev-acc")?.addEventListener("click", () => selectAccount(state.activeIndex - 1));
    $("btn-next-acc")?.addEventListener("click", () => selectAccount(state.activeIndex + 1));

    $("btn-toggle-done")?.addEventListener("click", async () => {
      const item = currentItem();
      if (!item) return;
      const res = await callApi("mark_done", state.activeIndex, !item.done);
      if (res.ok && res.data) {
        state.items = Array.isArray(res.data.items) ? res.data.items : state.items;
        renderAll();
      }
    });

    $("queue-list")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-queue-idx]");
      if (!btn) return;
      const idx = Number(btn.dataset.queueIdx);
      if (Number.isInteger(idx)) selectAccount(idx);
    });

    $("btn-sync-cockpit")?.addEventListener("click", () => handleSyncCockpit(false));
    $("btn-clear-all")?.addEventListener("click", handleClearAll);

    // Keyboard shortcuts when not typing in textarea
    document.addEventListener("keydown", (e) => {
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "TEXTAREA" || tag === "INPUT") return;
      if (!state.items.length) return;
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        handleStreamCta();
      } else if (e.key === "1") {
        e.preventDefault();
        copyField("email", true);
      } else if (e.key === "2") {
        e.preventDefault();
        copyField("password", true);
      } else if (e.key === "3") {
        e.preventDefault();
        refreshActiveTotp(true).then(() => copyField("totp", true));
      }
    });
  }

  async function initBridge() {
    state.bridgeReady = true;
    const res = await callApi("get_init_state");
    if (res.ok && res.data) {
      applyTheme(res.data.theme || "dark");
      state.onTop = Boolean(res.data.on_top ?? true);
      state.items = Array.isArray(res.data.items) ? res.data.items : [];
      if (res.data.cockpit_account_count !== null && res.data.cockpit_account_count !== undefined) {
        state.lastCockpitCount = Number(res.data.cockpit_account_count);
        renderCockpitCount(state.lastCockpitCount, 0);
      }
      renderPinState();
      renderAll();
      if (state.items.length > 0) {
        $("paste-panel")?.classList.add("hidden");
        await refreshActiveTotp(true);
      } else {
        $("paste-input")?.focus();
      }
    }
    startTimers();
  }

  document.addEventListener("DOMContentLoaded", () => {
    bindEvents();
    if (window.pywebview && window.pywebview.api) {
      initBridge();
    } else {
      window.addEventListener("pywebviewready", initBridge, { once: true });
    }
  });
})();
