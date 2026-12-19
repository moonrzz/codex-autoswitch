/* ==========================================================================
   Codex 自动切号助手 · Desktop WebView2 Frontend Controller
   Zero external dependencies · Strict pywebview.api contract
   ========================================================================== */

(function () {
  "use strict";

  const RING_CIRCUMFERENCE = 2 * Math.PI * 26; // r = 26 -> ~163.36
  const DEMO_MODE = new URLSearchParams(window.location.search).get("demo") === "1";

  const ICONS = {
    sun: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></svg>',
    moon: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>',
    play: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="6 3 20 12 6 21 6 3"/></svg>',
    square: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>',
    check: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>',
    radar: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><line x1="12" y1="3" x2="12" y2="12"/><line x1="12" y1="12" x2="18.36" y2="8.36"/></svg>',
    plugOff: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22v-5"/><path d="M9 8V2"/><path d="M15 8V2"/><path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/></svg>',
    inbox: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>',
    toastSuccess: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>',
    toastError: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>',
    toastWarning: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    toastInfo: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>'
  };

  const state = {
    bridgeReady: false,
    demoActive: false,
    activeView: "overview",
    activeLogTab: "live",
    logLevel: "ALL",
    snapshot: null,
    logs: [],
    logPath: "",
    theme: "dark",
    mdChartRange: "24h",
    settingsDirty: false,
    pendingAccountRefresh: new Set(),
    poolRefreshing: false,
    syncingNow: false,
    watcherBusy: false,
    modalOpen: false,
    modalOnConfirm: null,
    pollTimer: null,
    logTimer: null,
    tickTimer: null
  };

  /* ========================================================================
     Formatting & Safety Helpers
     ======================================================================== */

  function escapeHtml(value) {
    if (value === null || value === undefined) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toEpochMs(value) {
    if (value === null || value === undefined || value === "") return null;
    if (typeof value === "number" && Number.isFinite(value)) {
      if (value <= 0) return null;
      return value > 1e12 ? value : value * 1000;
    }
    if (typeof value === "string") {
      const num = Number(value);
      if (Number.isFinite(num) && num > 0) {
        return num > 1e12 ? num : num * 1000;
      }
      const parsed = Date.parse(value);
      return Number.isNaN(parsed) ? null : parsed;
    }
    return null;
  }

  function pad2(n) {
    return String(Math.floor(n)).padStart(2, "0");
  }

  function formatClock(epochVal) {
    const ms = toEpochMs(epochVal);
    if (!ms) return "--:--";
    const d = new Date(ms);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function formatClockSeconds(epochVal) {
    const ms = toEpochMs(epochVal);
    if (!ms) return "--:--:--";
    const d = new Date(ms);
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }

  function formatMonthDayTime(epochVal) {
    const ms = toEpochMs(epochVal);
    if (!ms) return "--";
    const d = new Date(ms);
    return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function formatRelativePast(epochVal) {
    const ms = toEpochMs(epochVal);
    if (!ms) return "从未";
    const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (diffSec < 5) return "刚刚";
    if (diffSec < 60) return `${diffSec} 秒前`;
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins} 分钟前`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours} 小时前`;
    const days = Math.floor(hours / 24);
    return `${days} 天前`;
  }

  function formatCountdown(epochVal) {
    const ms = toEpochMs(epochVal);
    if (!ms) return null;
    const diffSec = Math.floor((ms - Date.now()) / 1000);
    if (diffSec <= 0) return "已到重置点";
    const days = Math.floor(diffSec / 86400);
    const hours = Math.floor((diffSec % 86400) / 3600);
    const mins = Math.floor((diffSec % 3600) / 60);
    if (days > 0) return `${days}d ${hours}h`;
    if (hours > 0) return `${hours}h ${mins}m`;
    return `${Math.max(1, mins)}m`;
  }

  function quotaTone(pct) {
    if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return "muted";
    const val = Number(pct);
    if (val >= 50) return "healthy";
    if (val >= 20) return "warning";
    return "critical";
  }

  function clampPct(pct) {
    if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return 0;
    return Math.max(0, Math.min(100, Math.round(Number(pct))));
  }

  function shortUuid(id) {
    if (!id) return "--";
    const s = String(id);
    if (s.length <= 14) return s;
    return `${s.slice(0, 8)}…${s.slice(-4)}`;
  }

  function basenamePath(fullPath) {
    if (!fullPath) return "未知工作区";
    const cleaned = String(fullPath).replace(/[\\/]+$/, "");
    if (!cleaned) return String(fullPath);
    const parts = cleaned.split(/[\\/]/);
    return parts[parts.length - 1] || cleaned;
  }

  function getAccountDisplay(acc) {
    if (!acc) return "--";
    return acc.email_masked || acc.masked_email || acc.id || "--";
  }

  function resolveAccountLabel(accountId) {
    if (!accountId) return "--";
    const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts))
      ? state.snapshot.accounts
      : [];
    const found = accounts.find((a) => a && a.id === accountId);
    return found ? getAccountDisplay(found) : shortUuid(accountId);
  }

  /* ========================================================================
     Demo Fallback (ONLY when ?demo=1 and window.pywebview is absent)
     ======================================================================== */

  function createDemoBridge() {
    const now = Math.floor(Date.now() / 1000);
    const urlParams = new URLSearchParams(window.location.search);
    const initialTheme = urlParams.get("theme") === "light" ? "light" : "dark";
    let demoConfig = {
      poll_interval_sec: 5.0,
      cooldown_before_switch_sec: 15.0,
      cooldown_jitter_sec: 10.0,
      min_switch_interval_sec: 180.0,
      max_switches_per_hour: 4,
      min_candidate_hourly_percent: 15,
      min_candidate_weekly_percent: 10,
      prefer_reset_credits: true,
      refresh_top_candidates: 2,
      continue_prompt: "继续",
      proactive_switch_only_percent: null,
      allowed_account_ids: ["codex_acc_01", "codex_acc_02", "codex_acc_03"],
      excluded_account_ids: [],
      launch_desktop_on_switch: true,
      focus_thread_window: true,
      continue_all_interrupted_threads: true,
      pool_mode: "manual",
      cockpit_sync_interval_sec: 30.0,
      minimize_to_tray: true,
      ui_theme: initialTheme,
      degradation_enabled: true,
      degradation_target_model: "gpt-6.3-astra",
      degradation_reasoning_effort: "low",
      degradation_probe_profile: "review",
      degradation_cache_ttl_min: 0,
      degradation_check_after_switch: true,
      degradation_avoid_degraded: true,
      degradation_scan_delay_sec: 8.0,
      modeldial_status_enabled: true,
      modeldial_status_interval_min: 10,
      api_pool_auto_sync: true,
      api_pool_remove_excluded: true,
      api_pool_require_verified: false
    };

    let demoAccounts = [
      {
        id: "codex_acc_01",
        email_masked: "al***@example.com",
        plan: "Plus",
        tags: ["主力"],
        quota_status: "available",
        quota_updated_at: now - 40,
        hourly_remaining: 78,
        hourly_reset_at: now + 3 * 3600 + 34 * 60,
        weekly_remaining: 64,
        weekly_reset_at: now + 4 * 86400,
        reset_credits_available: 0
      },
      {
        id: "codex_acc_02",
        email_masked: "bo***@example.com",
        plan: "Pro",
        tags: [],
        quota_status: "available",
        quota_updated_at: now - 120,
        hourly_remaining: 100,
        hourly_reset_at: now + 4 * 3600 + 50 * 60,
        weekly_remaining: 92,
        weekly_reset_at: now + 5 * 86400,
        reset_credits_available: 1
      },
      {
        id: "codex_acc_03",
        email_masked: "ca***@example.com",
        plan: "Plus",
        tags: [],
        quota_status: "available",
        quota_updated_at: now - 210,
        hourly_remaining: 38,
        hourly_reset_at: now + 2 * 3600 + 15 * 60,
        weekly_remaining: 45,
        weekly_reset_at: now + 2 * 86400,
        reset_credits_available: 0
      },
      {
        id: "codex_acc_04",
        email_masked: "da***@example.com",
        plan: "Plus",
        tags: ["低额"],
        quota_status: "available",
        quota_updated_at: now - 300,
        hourly_remaining: 8,
        hourly_reset_at: now + 55 * 60,
        weekly_remaining: 18,
        weekly_reset_at: now + 86400,
        reset_credits_available: 0
      }
    ];

    let currentId = "codex_acc_01";
    let watcherState = {
      running: true,
      dry_run: false,
      started_at: now - 1820,
      last_scan_at: now - 3,
      last_action: "监控正常，未触发限额",
      status_text: "自动守护运行中"
    };

    let demoLogs = [
      { ts: now - 90, level: "INFO", message: "Cockpit Tools 本地缓存同步完成：4 个账号，当前绑定 al***@example.com" },
      { ts: now - 45, level: "INFO", message: "后台守护已启动（只读被动监听 ~/.codex，轮询间隔 5.0s）" },
      { ts: now - 12, level: "WARNING", message: "账号 da***@example.com 5h 额度 (8%) 低于候选阈值 (15%)，已自动跳过" }
    ];

    let demoHistory = [
      {
        timestamp: now - 5400,
        from_account_id: "codex_acc_04",
        to_account_id: "codex_acc_01",
        thread_id: "019a7e2c-91a3-7380-b12e-84c90a1b52d1",
        success: true,
        switch_succeeded: true,
        continue_succeeded: true,
        reason: "usage_limit_exceeded",
        detail: "已切换至 al***@example.com 并通过原生队列续聊"
      }
    ];

    function buildSnapshot() {
      const allowedSet = new Set(demoConfig.allowed_account_ids || []);
      const excludedSet = new Set(demoConfig.excluded_account_ids || []);
      const accounts = demoAccounts.map((acc) => {
        const inPool = demoConfig.pool_mode === "manual"
          ? allowedSet.has(acc.id)
          : !excludedSet.has(acc.id);
        const eligible = (acc.hourly_remaining ?? -1) >= demoConfig.min_candidate_hourly_percent &&
          (acc.weekly_remaining ?? 100) >= demoConfig.min_candidate_weekly_percent;
        return {
          ...acc,
          is_current: acc.id === currentId,
          in_pool: inPool,
          eligible
        };
      });
      const selected = accounts.filter((a) => a.in_pool);
      const combined = selected.reduce((sum, a) => sum + (a.hourly_remaining || 0), 0);
      return {
        app_version: "0.2.1",
        cockpit_connected: true,
        cockpit_error: null,
        cockpit_mode: {
          mode: "single_account",
          api_takeover_active: false,
          api_service_enabled: true,
          api_service_port: 8989,
          codex_model_provider: "openai",
          codex_auth_mode: "chatgpt",
          reason: "Codex 当前使用单账号切换模式（本地 API 服务后台开启于 :8989）",
          api_members: [],
          api_member_count: 0,
          desired_member_count: selected.length,
          in_sync: false
        },
        codex_cli_found: true,
        codex_uri_registered: true,
        desktop_pids: [25636],
        app_server_pids: [27508],
        current_account_id: currentId,
        desktop_running: true,
        last_sync_at: Math.floor(Date.now() / 1000),
        sync_in_progress: false,
        watcher: { ...watcherState },
        pool: {
          mode: demoConfig.pool_mode,
          selected_ids: selected.map((a) => a.id),
          selected_count: selected.length,
          total_count: accounts.length,
          combined_hourly_percent: combined
        },
        modeldial_status: {
          available: true,
          product: "codex",
          fetched_at: Math.floor(Date.now() / 1000),
          source_url: "https://modeldial.com/status",
          official_health: "operational",
          fingerprint_status: "normal",
          fingerprint_rate: 0.164,
          fingerprint_full_strength_rate: 0.836,
          fingerprint_baseline_rate: 0.152,
          fingerprint_trend: "stable",
          fingerprint_hourly_24h: Array.from({ length: 24 }, (_, idx) => {
            const ts = Math.floor(Date.now() / 1000) - (23 - idx) * 3600;
            const full = Number((0.84 + Math.sin(idx * 0.45) * 0.06).toFixed(4));
            return {
              ts,
              rate: Number((1 - full).toFixed(4)),
              full_strength: full,
              baseline_rate: 0.16,
              baseline_full_strength: 0.84,
              status: full < 0.79 ? "watch" : "normal",
              has_enough_samples: true,
              is_live: idx === 23
            };
          }),
          fingerprint_daily_30d: Array.from({ length: 14 }, (_, idx) => {
            const ts = Math.floor(Date.now() / 1000) - (13 - idx) * 86400;
            const d = new Date(ts * 1000);
            const full = Number((0.83 + Math.cos(idx * 0.5) * 0.05).toFixed(4));
            return {
              ts,
              day_utc: `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`,
              rate: Number((1 - full).toFixed(4)),
              full_strength: full,
              baseline_rate: 0.16,
              baseline_full_strength: 0.84,
              status: "normal",
              has_enough_samples: true
            };
          }),
          refreshing: false
        },
        degradation: {
          enabled: true,
          target_model: demoConfig.degradation_target_model || "gpt-6.3-astra",
          busy: false,
          mode: "idle",
          current_account_id: null,
          progress_done: 0,
          progress_total: 0,
          round_done: 0,
          round_total: 0,
          message: "",
          last_summary: null,
          asset_ready: true,
          asset_model_count: 83,
          target_supported: true,
          counts: { healthy: 1, near: 0, uncertain: 0, degraded: 0, unchecked: 3 }
        },
        accounts,
        threads: [
          {
            thread_id: "019a7e2c-91a3-7380-b12e-84c90a1b52d1",
            cwd: "C:\\workspace\\demo-web-app",
            updated_at: Math.floor(Date.now() / 1000) - 24,
            is_running: true,
            last_turn_id: "turn_01",
            last_turn_status: "inProgress",
            last_error_code: null,
            primary_used_percent: 22.0,
            primary_resets_at: now + 3 * 3600 + 34 * 60
          },
          {
            thread_id: "019a6b10-4f88-7911-9a40-1029cf812399",
            cwd: "C:\\workspace\\api-service",
            updated_at: Math.floor(Date.now() / 1000) - 680,
            is_running: false,
            last_turn_id: "turn_14",
            last_turn_status: "completed",
            last_error_code: "usage_limit_exceeded",
            primary_used_percent: 100.0,
            primary_resets_at: now + 55 * 60
          }
        ],
        state_summary: {
          switches_last_hour: 0,
          max_switches_per_hour: demoConfig.max_switches_per_hour,
          last_switch_at: now - 5400,
          consecutive_failures: 0,
          circuit_open_until: null,
          recent_switches: demoHistory
        },
        config: { ...demoConfig }
      };
    }

    return {
      async get_snapshot() { return { ok: true, data: buildSnapshot() }; },
      async sync_now() {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "手动同步本地 Cockpit 缓存完成（0 外部请求）" });
        return { ok: true, data: buildSnapshot() };
      },
      async refresh_account_quota(accountId) {
        const target = demoAccounts.find((a) => a.id === accountId);
        if (target) target.quota_updated_at = Math.floor(Date.now() / 1000);
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: `已按需刷新账号 ${target ? target.email_masked : accountId} 的实时额度` });
        return { ok: true, data: buildSnapshot() };
      },
      async refresh_pool_quotas() {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "已刷新池内所有选中账号的实时额度" });
        return { ok: true, data: buildSnapshot() };
      },
      async set_pool_selection(mode, selectedIds) {
        demoConfig.pool_mode = mode === "manual" ? "manual" : "all";
        demoConfig.allowed_account_ids = Array.isArray(selectedIds) ? [...new Set(selectedIds)] : [];
        return { ok: true, data: buildSnapshot() };
      },
      async start_watcher(dryRun) {
        watcherState.running = true;
        watcherState.dry_run = Boolean(dryRun);
        watcherState.started_at = Math.floor(Date.now() / 1000);
        watcherState.status_text = dryRun ? "演练守护运行中" : "自动守护运行中";
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: dryRun ? "已启动演练模式守护" : "已启动自动切号守护" });
        return { ok: true, data: buildSnapshot() };
      },
      async stop_watcher() {
        watcherState.running = false;
        watcherState.status_text = "自动守护已暂停";
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "已停止自动切号守护" });
        return { ok: true, data: buildSnapshot() };
      },
      async update_config(partial) {
        demoConfig = { ...demoConfig, ...(partial || {}) };
        return { ok: true, data: buildSnapshot() };
      },
      async reset_config_defaults() {
        demoConfig = {
          ...demoConfig,
          poll_interval_sec: 5.0,
          cooldown_before_switch_sec: 15.0,
          cooldown_jitter_sec: 10.0,
          min_switch_interval_sec: 180.0,
          max_switches_per_hour: 3,
          min_candidate_hourly_percent: 15,
          min_candidate_weekly_percent: 10,
          refresh_top_candidates: 2,
          continue_prompt: "继续",
          proactive_switch_only_percent: null,
          launch_desktop_on_switch: true,
          focus_thread_window: false,
          cockpit_sync_interval_sec: 30.0,
          minimize_to_tray: true
        };
        return { ok: true, data: buildSnapshot() };
      },
      async manual_switch(accountId, threadId, sendContinue, dryRun) {
        if (!dryRun) currentId = accountId;
        demoHistory = [
          ...demoHistory,
          {
            timestamp: Math.floor(Date.now() / 1000),
            from_account_id: "codex_acc_01",
            to_account_id: accountId,
            thread_id: threadId || null,
            success: true,
            switch_succeeded: true,
            continue_succeeded: Boolean(sendContinue),
            reason: dryRun ? "manual_dry_run" : "manual_switch",
            detail: dryRun ? "演练模式：未执行实际切号" : "手动切换完成"
          }
        ];
        return { ok: true, data: { snapshot: buildSnapshot(), message: dryRun ? "演练切号完成" : "切换账号成功" } };
      },
      async manual_wake(threadId, message, dryRun) {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: `${dryRun ? "[演练] " : ""}唤醒会话 ${shortUuid(threadId)}，消息：${message || "继续"}` });
        return { ok: true, data: { snapshot: buildSnapshot(), message: dryRun ? "演练唤醒完成" : "已写入原生队列并触发唤醒" } };
      },
      async get_logs(limit, level) {
        const filtered = level && level !== "ALL"
          ? demoLogs.filter((e) => e.level === level)
          : demoLogs;
        return { ok: true, data: { entries: filtered.slice(-(limit || 200)), log_path: "data/autoswitch.log" } };
      },
      async clear_logs() {
        demoLogs = [];
        return { ok: true, data: { cleared: true } };
      },
      async open_logs_folder() {
        return { ok: true, data: { opened: true } };
      },
      async refresh_modeldial_status() {
        return { ok: true, data: buildSnapshot() };
      },
      async probe_account(accountId) {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: `[演示] 已触发账号 ${accountId || currentId} 指纹检测` });
        return { ok: true, data: buildSnapshot() };
      },
      async scan_all_degradation() {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "[演示] 已启动一键全部账号指纹测试" });
        return { ok: true, data: buildSnapshot() };
      },
      async scan_untested_degradation() {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "[演示] 已启动一键测试未测账号" });
        return { ok: true, data: buildSnapshot() };
      },
      async cancel_degradation_scan() {
        return { ok: true, data: buildSnapshot() };
      },
      async clear_degradation_cache() {
        return { ok: true, data: buildSnapshot() };
      },
      async sync_api_pool_now() {
        demoLogs.push({ ts: Math.floor(Date.now() / 1000), level: "INFO", message: "[演示] 已同步勾选且不降智账号到 Cockpit API 号池" });
        return { ok: true, data: buildSnapshot() };
      }
    };
  }

  let demoApi = null;

  function getApi() {
    if (window.pywebview && window.pywebview.api) {
      return window.pywebview.api;
    }
    if (DEMO_MODE) {
      if (!demoApi) demoApi = createDemoBridge();
      return demoApi;
    }
    return null;
  }

  async function callApi(methodName, ...args) {
    const api = getApi();
    if (!api || typeof api[methodName] !== "function") {
      return { ok: false, error: "尚未连接到本地桌面服务" };
    }
    try {
      const res = await api[methodName](...args);
      if (res && typeof res === "object" && "ok" in res) {
        return res;
      }
      return { ok: true, data: res };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  function extractSnapshotFromResponse(data) {
    if (!data || typeof data !== "object") return null;
    if (data.snapshot && typeof data.snapshot === "object" && Array.isArray(data.snapshot.accounts)) {
      return data.snapshot;
    }
    if (Array.isArray(data.accounts) || data.pool || data.watcher) {
      return data;
    }
    return null;
  }

  /* ========================================================================
     Toast System
     ======================================================================== */

  function showToast(message, type = "info", durationMs = 3400) {
    const root = document.getElementById("toast-root");
    if (!root) return;

    const iconMap = {
      success: ICONS.toastSuccess,
      error: ICONS.toastError,
      warning: ICONS.toastWarning,
      info: ICONS.toastInfo
    };

    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.innerHTML = `<span class="toast-icon" aria-hidden="true">${iconMap[type] || ICONS.toastInfo}</span><span class="toast-msg">${escapeHtml(message)}</span>`;
    root.appendChild(el);

    window.setTimeout(() => {
      el.classList.add("toast-leaving");
      window.setTimeout(() => {
        if (el.parentNode) el.parentNode.removeChild(el);
      }, 200);
    }, durationMs);
  }

  /* ========================================================================
     Custom Modal System
     ======================================================================== */

  function openModal({ title, bodyHtml, confirmText = "确认", confirmClass = "btn-primary", cancelText = "取消", onConfirm }) {
    const root = document.getElementById("modal-root");
    const titleEl = document.getElementById("modal-title");
    const bodyEl = document.getElementById("modal-body");
    const footerEl = document.getElementById("modal-footer");
    if (!root || !titleEl || !bodyEl || !footerEl) return;

    titleEl.textContent = title;
    bodyEl.innerHTML = bodyHtml;
    footerEl.innerHTML = `
      <button type="button" class="btn btn-secondary" data-modal-cancel>${escapeHtml(cancelText)}</button>
      <button type="button" class="btn ${escapeHtml(confirmClass)}" data-modal-confirm>${escapeHtml(confirmText)}</button>
    `;

    state.modalOpen = true;
    state.modalOnConfirm = onConfirm;
    root.classList.remove("hidden");

    const cancelBtn = footerEl.querySelector("[data-modal-cancel]");
    const confirmBtn = footerEl.querySelector("[data-modal-confirm]");
    if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
    if (confirmBtn) {
      confirmBtn.addEventListener("click", async () => {
        if (typeof state.modalOnConfirm !== "function") {
          closeModal();
          return;
        }
        confirmBtn.disabled = true;
        try {
          const shouldClose = await state.modalOnConfirm(bodyEl);
          if (shouldClose !== false) closeModal();
        } finally {
          confirmBtn.disabled = false;
        }
      });
    }
  }

  function closeModal() {
    const root = document.getElementById("modal-root");
    if (!root) return;
    root.classList.add("hidden");
    state.modalOpen = false;
    state.modalOnConfirm = null;
  }

  /* ========================================================================
     Theme Management
     ======================================================================== */

  function applyTheme(theme, persistToStorage = true) {
    const normalized = theme === "light" ? "light" : "dark";
    state.theme = normalized;
    document.documentElement.setAttribute("data-theme", normalized);
    if (persistToStorage) {
      try {
        window.localStorage.setItem("codex_autoswitch_theme", normalized);
      } catch (_) {}
    }

    const iconEl = document.getElementById("theme-toggle-icon");
    const labelEl = document.getElementById("theme-toggle-label");
    if (iconEl) iconEl.innerHTML = normalized === "dark" ? ICONS.sun : ICONS.moon;
    if (labelEl) labelEl.textContent = normalized === "dark" ? "切换浅色模式" : "切换深色模式";

    // Sync settings theme buttons if present
    document.querySelectorAll(".theme-opt").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.themeValue === normalized);
    });
    const hiddenInput = document.querySelector('#settings-form input[name="ui_theme"]');
    if (hiddenInput) hiddenInput.value = normalized;
  }

  async function toggleThemeQuick() {
    const next = state.theme === "dark" ? "light" : "dark";
    applyTheme(next, true);
    if (state.bridgeReady) {
      const res = await callApi("update_config", { ui_theme: next });
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap, { skipThemeSync: true });
      }
    }
  }

  /* ========================================================================
     Snapshot Application & Rendering
     ======================================================================== */

  function applySnapshot(snapshot, options = {}) {
    if (!snapshot || typeof snapshot !== "object") return;
    state.snapshot = snapshot;

    if (!options.skipThemeSync && !state.settingsDirty && snapshot.config && snapshot.config.ui_theme) {
      if (snapshot.config.ui_theme !== state.theme) {
        applyTheme(snapshot.config.ui_theme, true);
      }
    }

    renderSidebarStatus(snapshot);
    renderHero(snapshot);
    renderKpis(snapshot);
    renderModelDialStrip(snapshot);
    renderAccountPool(snapshot);
    renderThreads(snapshot);
    renderSwitchHistory(snapshot);

    if (!state.settingsDirty && snapshot.config) {
      populateSettingsForm(snapshot.config);
    }
  }

  function renderSidebarStatus(snap) {
    const verEl = document.getElementById("app-version");
    if (verEl) verEl.textContent = snap.app_version ? `v${snap.app_version}` : "";

    const pool = snap.pool || {};
    const navPool = document.getElementById("nav-badge-pool");
    if (navPool) {
      navPool.textContent = `${pool.selected_count ?? 0}/${pool.total_count ?? 0}`;
    }

    const threads = Array.isArray(snap.threads) ? snap.threads : [];
    const runningCount = threads.filter((t) => t && t.is_running).length;
    const navThreads = document.getElementById("nav-badge-threads");
    if (navThreads) {
      navThreads.textContent = runningCount > 0 ? `${runningCount} 运行` : String(threads.length);
    }

    const cDot = document.getElementById("footer-cockpit-dot");
    const cText = document.getElementById("footer-cockpit-text");
    if (cDot && cText) {
      cDot.className = `status-dot ${snap.cockpit_connected ? "dot-healthy" : "dot-critical"}`;
      cText.textContent = snap.cockpit_connected ? "已连接" : "未连接";
    }

    const dDot = document.getElementById("footer-desktop-dot");
    const dText = document.getElementById("footer-desktop-text");
    const desktopPids = Array.isArray(snap.desktop_pids) ? snap.desktop_pids : [];
    const appServerPids = Array.isArray(snap.app_server_pids) ? snap.app_server_pids : [];
    const isRunning = Boolean(snap.desktop_running || desktopPids.length > 0 || appServerPids.length > 0);
    if (dDot && dText) {
      dDot.className = `status-dot ${isRunning ? "dot-healthy" : "dot-muted"}`;
      if (desktopPids.length > 0) {
        dText.textContent = `PID ${desktopPids[0]}`;
        dText.title = `Desktop PIDs: ${desktopPids.join(", ")}${appServerPids.length ? ` | app-server: ${appServerPids.join(", ")}` : ""}`;
      } else if (isRunning) {
        dText.textContent = "运行中";
        dText.title = "";
      } else {
        dText.textContent = "未启动";
        dText.title = "";
      }
    }

    const mDot = document.getElementById("footer-mode-dot");
    const mText = document.getElementById("footer-mode-text");
    const mRow = document.getElementById("footer-mode-row");
    const cm = snap.cockpit_mode || {};
    const isApiMode = cm.mode === "api_gateway";
    if (mDot && mText) {
      if (isApiMode) {
        mDot.className = "status-dot dot-healthy";
        mText.textContent = cm.api_service_port ? `API 网关 :${cm.api_service_port}` : "API 网关模式";
      } else {
        mDot.className = "status-dot dot-muted";
        mText.textContent = "单账号模式";
      }
      if (mRow) mRow.title = cm.reason || "";
    }
  }

  function formatWatcherAction(action) {
    if (!action) return "";
    if (typeof action === "string") return action;
    if (typeof action === "object") {
      const parts = [];
      if (action.action) parts.push(String(action.action));
      if (action.reason) parts.push(String(action.reason));
      if (action.detail) parts.push(String(action.detail));
      if (parts.length > 0) return parts.join(" · ");
      if (action.status) return String(action.status);
    }
    return "";
  }

  function renderHero(snap) {
    const watcher = snap.watcher || {};
    const running = Boolean(watcher.running);
    const dryRun = Boolean(watcher.dry_run);

    const banner = document.getElementById("hero-banner");
    const dot = document.getElementById("watcher-dot");
    const title = document.getElementById("watcher-title");
    const subtitle = document.getElementById("watcher-subtitle");
    const activePill = document.getElementById("hero-active-pill");
    const dryRunInput = document.getElementById("hero-dryrun-toggle");
    const toggleBtn = document.getElementById("watcher-toggle-btn");
    const btnIcon = document.getElementById("watcher-btn-icon");
    const btnLabel = document.getElementById("watcher-btn-label");

    if (banner) {
      banner.classList.remove("state-running", "state-dryrun");
      if (running) banner.classList.add(dryRun ? "state-dryrun" : "state-running");
    }

    if (dot) {
      if (running && dryRun) {
        dot.className = "pulse-dot dot-warning pulsing";
      } else if (running) {
        dot.className = "pulse-dot dot-healthy pulsing";
      } else {
        dot.className = "pulse-dot dot-muted";
      }
    }

    if (title) {
      if (watcher.status_text) {
        title.textContent = watcher.status_text;
      } else if (running) {
        title.textContent = dryRun ? "演练模式守护中" : "自动守护运行中";
      } else {
        title.textContent = "自动守护已暂停";
      }
    }

    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
    const currentAcc = accounts.find((a) => a && (a.is_current || a.id === snap.current_account_id));
    if (activePill) {
      if (currentAcc) {
        activePill.textContent = `当前：${getAccountDisplay(currentAcc)}`;
        activePill.classList.remove("hidden");
      } else {
        activePill.classList.add("hidden");
      }
    }

    if (subtitle) {
      const parts = [];
      if (running && watcher.last_scan_at) {
        parts.push(`上次巡检 ${formatRelativePast(watcher.last_scan_at)}`);
      }
      const actionText = formatWatcherAction(watcher.last_action);
      if (actionText) {
        parts.push(actionText);
      } else if (!running) {
        parts.push("被动只读监听本地状态 · 零代理直连 OpenAI");
      }
      subtitle.textContent = parts.join(" · ");
    }

    if (dryRunInput) {
      if (running) {
        dryRunInput.checked = dryRun;
      }
      dryRunInput.disabled = running || state.watcherBusy;
    }

    if (toggleBtn && btnIcon && btnLabel) {
      toggleBtn.disabled = state.watcherBusy || !state.bridgeReady;
      if (running) {
        toggleBtn.className = "btn btn-danger btn-cta";
        btnIcon.innerHTML = ICONS.square;
        btnLabel.textContent = "停止守护";
      } else {
        toggleBtn.className = "btn btn-primary btn-cta";
        btnIcon.innerHTML = ICONS.play;
        btnLabel.textContent = "启动自动守护";
      }
    }
  }

  function renderKpis(snap) {
    // Card 1: Pool summary
    const pool = snap.pool || {};
    const mode = pool.mode === "manual" ? "manual" : "all";
    const modeBadge = document.getElementById("kpi-pool-mode-badge");
    if (modeBadge) {
      modeBadge.textContent = mode === "manual" ? "手动勾选" : "全部自动纳入";
      modeBadge.className = `pill ${mode === "manual" ? "pill-accent" : "pill-neutral"}`;
    }
    const selEl = document.getElementById("kpi-pool-selected");
    const totEl = document.getElementById("kpi-pool-total");
    const combEl = document.getElementById("kpi-pool-combined");
    if (selEl) selEl.textContent = String(pool.selected_count ?? 0);
    if (totEl) totEl.textContent = String(pool.total_count ?? 0);
    if (combEl) {
      combEl.textContent = `入池合计可用 5h 额度 ${pool.combined_hourly_percent ?? 0}%`;
    }

    // Card 2: Active account 5h quota + circular SVG ring
    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
    const currentAcc = accounts.find((a) => a && (a.is_current || a.id === snap.current_account_id));
    const emailEl = document.getElementById("kpi-current-email");
    const planEl = document.getElementById("kpi-current-plan");
    const resetEl = document.getElementById("kpi-current-reset");
    const ringBar = document.getElementById("kpi-ring-bar");
    const ringText = document.getElementById("kpi-ring-text");

    if (currentAcc) {
      if (emailEl) emailEl.textContent = getAccountDisplay(currentAcc);
      if (planEl) {
        if (currentAcc.plan) {
          planEl.textContent = String(currentAcc.plan);
          planEl.classList.remove("hidden");
        } else {
          planEl.classList.add("hidden");
        }
      }
      const pct = currentAcc.hourly_remaining;
      const tone = quotaTone(pct);
      const clamped = pct === null || pct === undefined ? 0 : clampPct(pct);
      if (ringBar) {
        const offset = RING_CIRCUMFERENCE * (1 - clamped / 100);
        ringBar.style.strokeDasharray = String(RING_CIRCUMFERENCE.toFixed(2));
        ringBar.style.strokeDashoffset = String(offset.toFixed(2));
        ringBar.setAttribute("class", `ring-bar ring-${tone}`);
      }
      if (ringText) {
        ringText.textContent = pct === null || pct === undefined ? "--%" : `${clamped}%`;
      }
      if (resetEl) {
        const cd = formatCountdown(currentAcc.hourly_reset_at);
        if (cd) {
          resetEl.textContent = `距重置 ${cd} · ${formatClock(currentAcc.hourly_reset_at)}`;
        } else {
          resetEl.textContent = currentAcc.quota_status === "available" ? "重置时间未知" : "暂无实时额度";
        }
      }
    } else {
      if (emailEl) emailEl.textContent = snap.cockpit_connected ? "未检测到当前绑定账号" : "Cockpit 未连接";
      if (planEl) planEl.classList.add("hidden");
      if (resetEl) resetEl.textContent = snap.cockpit_connected ? "请确认 Codex 已登录" : "启动 Cockpit Tools 后自动同步";
      if (ringBar) {
        ringBar.style.strokeDashoffset = String(RING_CIRCUMFERENCE.toFixed(2));
        ringBar.setAttribute("class", "ring-bar ring-muted");
      }
      if (ringText) ringText.textContent = "--%";
    }

    // Card 3: Risk Control & Switch status
    const summary = snap.state_summary || {};
    const config = snap.config || {};
    const switchesHour = summary.switches_last_hour ?? 0;
    const maxHour = summary.max_switches_per_hour ?? config.max_switches_per_hour ?? 3;
    const swEl = document.getElementById("kpi-switches-hour");
    const maxEl = document.getElementById("kpi-switches-max");
    const breakerBadge = document.getElementById("kpi-breaker-badge");
    const riskMeta = document.getElementById("kpi-risk-meta");

    if (swEl) swEl.textContent = String(switchesHour);
    if (maxEl) maxEl.textContent = String(maxHour);

    const circuitMs = toEpochMs(summary.circuit_open_until);
    const circuitActive = Boolean(circuitMs && circuitMs > Date.now());
    if (breakerBadge) {
      if (circuitActive) {
        breakerBadge.textContent = "熔断冷却中";
        breakerBadge.className = "pill pill-critical";
      } else if (switchesHour >= maxHour) {
        breakerBadge.textContent = "已达小时上限";
        breakerBadge.className = "pill pill-warning";
      } else {
        breakerBadge.textContent = "正常";
        breakerBadge.className = "pill pill-healthy";
      }
    }

    if (riskMeta) {
      if (circuitActive) {
        riskMeta.textContent = `连续失败 ${summary.consecutive_failures || 0} 次 · 距解除 ${formatCountdown(circuitMs)}`;
      } else if (summary.last_switch_at) {
        riskMeta.textContent = `上次切号 ${formatRelativePast(summary.last_switch_at)} · 连续失败 ${summary.consecutive_failures || 0}`;
      } else {
        riskMeta.textContent = `暂无切号记录 · 冷却阈值 ${config.min_switch_interval_sec ?? 180}s`;
      }
    }
  }

  function formatPctRatio(ratio) {
    if (ratio === null || ratio === undefined || Number.isNaN(Number(ratio))) return "--";
    return `${(Number(ratio) * 100).toFixed(1)}%`;
  }

  function renderModelDialStrip(snap) {
    const strip = document.getElementById("modeldial-strip");
    if (!strip) return;
    const cfg = snap.config || {};
    if (cfg.modeldial_status_enabled === false) {
      strip.classList.add("hidden");
      return;
    }
    strip.classList.remove("hidden");

    const md = snap.modeldial_status || {};
    const deg = snap.degradation || {};
    const dot = document.getElementById("md-dot");
    const offPill = document.getElementById("md-official-pill");
    const fpPill = document.getElementById("md-fp-pill");
    const metricsEl = document.getElementById("md-metrics");
    const localEl = document.getElementById("md-local-summary");
    const refreshBtn = document.getElementById("btn-refresh-modeldial");

    if (refreshBtn) {
      refreshBtn.disabled = Boolean(md.refreshing) || !state.bridgeReady;
      refreshBtn.classList.toggle("spinning", Boolean(md.refreshing));
    }

    const offMap = {
      operational: ["官方正常", "pill-healthy"],
      degraded_performance: ["官方降级", "pill-warning"],
      partial_outage: ["部分故障", "pill-critical"],
      major_outage: ["重大故障", "pill-critical"],
      unknown: ["官方未知", "pill-neutral"]
    };
    const fpMap = {
      normal: ["群体正常", "pill-healthy"],
      watch: ["群体关注", "pill-warning"],
      elevated: ["群体降智偏高", "pill-critical"],
      insufficient: ["样本积累中", "pill-neutral"],
      unknown: ["群体未知", "pill-neutral"]
    };
    const trendMap = {
      rising: "上升",
      stable: "稳定",
      falling: "回落",
      insufficient: "样本不足"
    };

    const offKey = md.official_health || "unknown";
    const fpKey = md.fingerprint_status || "unknown";
    const [offText, offCls] = offMap[offKey] || offMap.unknown;
    const [fpText, fpCls] = fpMap[fpKey] || fpMap.unknown;

    if (offPill) {
      offPill.textContent = offText;
      offPill.className = `pill ${offCls}`;
    }
    if (fpPill) {
      fpPill.textContent = fpText;
      fpPill.className = `pill ${fpCls}`;
    }
    if (dot) {
      let dotCls = "dot-muted";
      if (offKey === "major_outage" || offKey === "partial_outage" || fpKey === "elevated") {
        dotCls = "dot-critical";
      } else if (offKey === "degraded_performance" || fpKey === "watch") {
        dotCls = "dot-warning";
      } else if (md.available && offKey === "operational") {
        dotCls = "dot-healthy";
      }
      dot.className = `status-dot ${dotCls}`;
    }

    if (metricsEl) {
      if (!md.available) {
        metricsEl.textContent = md.error || "正在拉取全网态势（零额度消耗）…";
      } else {
        const parts = [];
        if (md.fingerprint_full_strength_rate !== null && md.fingerprint_full_strength_rate !== undefined) {
          parts.push(`满血率 ${formatPctRatio(md.fingerprint_full_strength_rate)}`);
        }
        if (md.fingerprint_rate !== null && md.fingerprint_rate !== undefined) {
          const base = md.fingerprint_baseline_rate !== null && md.fingerprint_baseline_rate !== undefined
            ? ` / 基线 ${formatPctRatio(md.fingerprint_baseline_rate)}`
            : "";
          parts.push(`低档 ${formatPctRatio(md.fingerprint_rate)}${base}`);
        }
        if (md.fingerprint_trend && trendMap[md.fingerprint_trend]) {
          parts.push(`趋势${trendMap[md.fingerprint_trend]}`);
        }
        if (md.fetched_at) {
          parts.push(`更新于 ${formatRelativePast(md.fetched_at)}`);
        }
        metricsEl.textContent = parts.join(" · ") || "已连接 ModelDial Live Status";
      }
    }

    if (localEl) {
      const counts = deg.counts || {};
      const modelShort = String(deg.target_model || "gpt-6.3-astra").replace(/^gpt-/i, "");
      const h = counts.healthy || 0;
      const n = counts.near || 0;
      const uc = counts.uncertain || 0;
      const d = counts.degraded || 0;
      const u = counts.unchecked || 0;
      localEl.innerHTML = `本机 ${escapeHtml(modelShort)}：<span style="color:var(--healthy);font-weight:600">满血 ${h}</span>${n ? ` · <span style="color:var(--warning);font-weight:600">相近 ${n}</span>` : ""}${uc ? ` · <span style="color:var(--warning);font-weight:600">待复核 ${uc}</span>` : ""}${d ? ` · <span style="color:var(--critical);font-weight:700">疑似降智 ${d}</span>` : ""} · 待测 ${u}`;
    }

    renderModelDialChart(md);
  }

  function buildMonotonePath(points) {
    if (!points.length) return "";
    if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
    const n = points.length;
    const slopes = [];
    for (let i = 0; i < n - 1; i++) {
      const dx = Math.max(0.001, points[i + 1].x - points[i].x);
      slopes.push((points[i + 1].y - points[i].y) / dx);
    }
    const tangents = new Array(n).fill(0);
    tangents[0] = slopes[0];
    tangents[n - 1] = slopes[n - 2];
    for (let i = 1; i < n - 1; i++) {
      if (slopes[i - 1] * slopes[i] <= 0) {
        tangents[i] = 0;
      } else {
        tangents[i] = (slopes[i - 1] + slopes[i]) / 2;
      }
    }
    let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
    for (let i = 0; i < n - 1; i++) {
      const dx = (points[i + 1].x - points[i].x) / 3;
      const c1x = points[i].x + dx;
      const c1y = points[i].y + tangents[i] * dx;
      const c2x = points[i + 1].x - dx;
      const c2y = points[i + 1].y - tangents[i + 1] * dx;
      d += ` C ${c1x.toFixed(1)} ${c1y.toFixed(1)}, ${c2x.toFixed(1)} ${c2y.toFixed(1)}, ${points[i + 1].x.toFixed(1)} ${points[i + 1].y.toFixed(1)}`;
    }
    return d;
  }

  function renderModelDialChart(md) {
    const canvas = document.getElementById("md-chart-canvas");
    const tooltip = document.getElementById("md-chart-tooltip");
    const caption = document.getElementById("md-chart-caption");
    if (!canvas) return;

    const range = state.mdChartRange === "30d" ? "30d" : "24h";
    document.querySelectorAll("[data-md-range]").forEach((btn) => {
      const active = btn.dataset.mdRange === range;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    const rawSeries = range === "30d"
      ? (Array.isArray(md.fingerprint_daily_30d) ? md.fingerprint_daily_30d : [])
      : (Array.isArray(md.fingerprint_hourly_24h) ? md.fingerprint_hourly_24h : []);

    const validSeries = rawSeries.filter(
      (p) => p && p.full_strength !== null && p.full_strength !== undefined && Number.isFinite(Number(p.full_strength))
    );

    if (validSeries.length < 2) {
      canvas.innerHTML = `<div class="md-chart-empty">${md.available ? "当前周期暂无足够曲线样本" : "正在拉取 ModelDial 全网满血率曲线…"}</div>`;
      if (tooltip) tooltip.classList.add("hidden");
      return;
    }

    const W = 820;
    const H = 118;
    const padL = 36;
    const padR = 12;
    const padT = 10;
    const padB = 22;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const pctValues = [];
    validSeries.forEach((p) => {
      pctValues.push(Number(p.full_strength) * 100);
      if (p.baseline_full_strength !== null && p.baseline_full_strength !== undefined) {
        pctValues.push(Number(p.baseline_full_strength) * 100);
      }
    });
    const minPct = Math.min(...pctValues);
    const yMin = Math.max(0, Math.min(50, Math.floor((minPct - 8) / 10) * 10));
    const yMax = 100;
    const ySpan = Math.max(10, yMax - yMin);

    const xFor = (idx) => padL + (validSeries.length === 1 ? plotW / 2 : (idx / (validSeries.length - 1)) * plotW);
    const yFor = (pct) => {
      const clamped = Math.max(yMin, Math.min(yMax, pct));
      return padT + plotH * (1 - (clamped - yMin) / ySpan);
    };

    const mainPoints = validSeries.map((p, idx) => ({
      idx,
      x: xFor(idx),
      y: yFor(Number(p.full_strength) * 100),
      pct: Number(p.full_strength) * 100,
      basePct: p.baseline_full_strength !== null && p.baseline_full_strength !== undefined
        ? Number(p.baseline_full_strength) * 100
        : null,
      raw: p
    }));

    const basePoints = mainPoints
      .filter((pt) => pt.basePct !== null)
      .map((pt) => ({ x: pt.x, y: yFor(pt.basePct) }));

    const mainPath = buildMonotonePath(mainPoints);
    const basePath = basePoints.length >= 2 ? buildMonotonePath(basePoints) : "";
    const areaPath = `${mainPath} L ${mainPoints[mainPoints.length - 1].x.toFixed(1)} ${(padT + plotH).toFixed(1)} L ${mainPoints[0].x.toFixed(1)} ${(padT + plotH).toFixed(1)} Z`;

    const fpStatus = md.fingerprint_status || "normal";
    const toneClass = fpStatus === "elevated" ? "tone-critical" : (fpStatus === "watch" ? "tone-warning" : "");
    const strokeColor = fpStatus === "elevated" ? "var(--critical)" : (fpStatus === "watch" ? "var(--warning)" : "var(--healthy)");

    // Y gridlines (3 evenly spaced ticks)
    const yTicks = [yMin, Math.round((yMin + yMax) / 2), yMax];
    const gridSvg = yTicks.map((val) => {
      const y = yFor(val);
      return `
        <line class="md-chart-grid" x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" />
        <text class="md-chart-axis-text" x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${val}%</text>
      `;
    }).join("");

    // X time ticks (5 evenly spaced labels)
    const formatTick = (pt) => {
      if (range === "30d") {
        if (pt.raw.day_utc) return String(pt.raw.day_utc).slice(5).replace("-", "/");
        const d = new Date(toEpochMs(pt.raw.ts));
        return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())}`;
      }
      if (pt.raw.is_live) return "实时";
      return formatClock(pt.raw.ts);
    };
    const tickCount = Math.min(6, validSeries.length);
    const tickIndices = new Set();
    for (let i = 0; i < tickCount; i++) {
      tickIndices.add(Math.round((i / Math.max(1, tickCount - 1)) * (validSeries.length - 1)));
    }
    const xTicksSvg = Array.from(tickIndices).map((idx) => {
      const pt = mainPoints[idx];
      const anchor = idx === 0 ? "start" : (idx === validSeries.length - 1 ? "end" : "middle");
      return `<text class="md-chart-axis-text" x="${pt.x.toFixed(1)}" y="${H - 4}" text-anchor="${anchor}">${escapeHtml(formatTick(pt))}</text>`;
    }).join("");

    // Status dots for watch/elevated + glowing live endpoint
    const markersSvg = mainPoints.map((pt, idx) => {
      const st = pt.raw.status;
      if (idx === mainPoints.length - 1) {
        return `
          <circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="5.5" fill="${strokeColor}" opacity="0.22" />
          <circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="3" fill="${strokeColor}" />
        `;
      }
      if (st === "elevated") {
        return `<circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="3.2" fill="var(--critical)" />`;
      }
      if (st === "watch") {
        return `<circle cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="2.8" fill="var(--warning)" />`;
      }
      return "";
    }).join("");

    canvas.innerHTML = `
      <svg class="md-chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="Codex 全网满血率曲线">
        <defs>
          <linearGradient id="md-area-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${strokeColor}" stop-opacity="0.24" />
            <stop offset="100%" stop-color="${strokeColor}" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        ${gridSvg}
        ${xTicksSvg}
        <path d="${areaPath}" fill="url(#md-area-grad)" />
        ${basePath ? `<path class="md-chart-base-line" d="${basePath}" />` : ""}
        <path class="md-chart-main-line ${toneClass}" d="${mainPath}" />
        ${markersSvg}
        <line id="md-hover-line" class="md-chart-crosshair hidden" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" />
        <circle id="md-hover-dot" class="hidden" cx="0" cy="0" r="4" fill="var(--bg-surface)" stroke="${strokeColor}" stroke-width="2.2" />
      </svg>
    `;

    if (caption) {
      const vals = mainPoints.map((p) => p.pct);
      const lo = Math.min(...vals).toFixed(1);
      const hi = Math.max(...vals).toFixed(1);
      caption.textContent = `${range === "30d" ? "近 30 天" : "近 24 小时"}区间：${lo}% ~ ${hi}% · 悬停查看各时刻`;
    }

    const svgEl = canvas.querySelector("svg");
    const hoverLine = canvas.querySelector("#md-hover-line");
    const hoverDot = canvas.querySelector("#md-hover-dot");
    const statusLabelMap = {
      normal: "正常",
      watch: "关注",
      elevated: "偏高异常",
      insufficient: "样本较少",
      unknown: "未知"
    };

    if (svgEl) {
      svgEl.addEventListener("mousemove", (ev) => {
        const rect = svgEl.getBoundingClientRect();
        if (!rect.width) return;
        const relX = ((ev.clientX - rect.left) / rect.width) * W;
        let nearest = mainPoints[0];
        let bestDist = Infinity;
        for (const pt of mainPoints) {
          const dist = Math.abs(pt.x - relX);
          if (dist < bestDist) {
            bestDist = dist;
            nearest = pt;
          }
        }
        if (hoverLine) {
          hoverLine.setAttribute("x1", nearest.x.toFixed(1));
          hoverLine.setAttribute("x2", nearest.x.toFixed(1));
          hoverLine.classList.remove("hidden");
        }
        if (hoverDot) {
          hoverDot.setAttribute("cx", nearest.x.toFixed(1));
          hoverDot.setAttribute("cy", nearest.y.toFixed(1));
          hoverDot.classList.remove("hidden");
        }
        if (tooltip) {
          const timeText = range === "30d"
            ? (nearest.raw.day_utc || formatMonthDayTime(nearest.raw.ts).slice(0, 5))
            : (nearest.raw.is_live ? `实时 (${formatClock(nearest.raw.ts)})` : formatMonthDayTime(nearest.raw.ts));
          const baseTxt = nearest.basePct !== null ? ` · 基线 ${nearest.basePct.toFixed(1)}%` : "";
          const stTxt = statusLabelMap[nearest.raw.status] || "正常";
          tooltip.innerHTML = `<strong>${escapeHtml(timeText)}</strong> · 满血率 <strong>${nearest.pct.toFixed(1)}%</strong>${escapeHtml(baseTxt)} · ${escapeHtml(stTxt)}`;
          tooltip.classList.remove("hidden");
          const pxX = (nearest.x / W) * rect.width;
          const tipW = tooltip.offsetWidth || 220;
          const left = Math.max(12, Math.min(rect.width - tipW - 8, pxX - tipW / 2));
          tooltip.style.left = `${Math.round(left + 16)}px`;
        }
      });

      svgEl.addEventListener("mouseleave", () => {
        if (hoverLine) hoverLine.classList.add("hidden");
        if (hoverDot) hoverDot.classList.add("hidden");
        if (tooltip) tooltip.classList.add("hidden");
      });
    }
  }

  function renderDegradationProgress(snap) {
    const deg = snap.degradation || {};
    const cm = snap.cockpit_mode || {};
    const isApiMode = cm.mode === "api_gateway";
    const busy = Boolean(deg.busy);
    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
    const usableInPool = accounts.filter(
      (a) => a && a.in_pool && (a.hourly_remaining === null || a.hourly_remaining === undefined || Number(a.hourly_remaining) > 0)
    );
    const apiPoolAccounts = accounts.filter((a) => a && a.in_api_pool);
    const apiMemberCount = Number(cm.api_member_count ?? apiPoolAccounts.length ?? 0);
    const untestedCount = isApiMode
      ? apiPoolAccounts.filter((a) => !(a.health && a.health.is_fresh)).length
      : usableInPool.filter((a) => !(a.health && a.health.is_fresh)).length;
    const allCount = isApiMode ? apiMemberCount : usableInPool.length;
    const canProbe = snap.cockpit_connected && snap.codex_cli_found && state.bridgeReady;

    const probeCurBtn = document.getElementById("btn-probe-current");
    const probeCurLabel = document.getElementById("btn-probe-current-label");
    if (probeCurBtn) {
      if (isApiMode) {
        probeCurBtn.disabled = busy || !canProbe || apiMemberCount === 0;
        probeCurBtn.title = "通过 Cockpit 本地 API 网关无干扰抽检当前路由账号（不中断运行中任务），只读日志归因，测出降智自动移出 API 池";
        if (probeCurLabel) probeCurLabel.textContent = "网关抽检";
      } else {
        probeCurBtn.disabled = busy || !canProbe || !snap.current_account_id;
        probeCurBtn.title = "零中断检测当前激活账号是否降智（本地离线 MIT 指纹打分）";
        if (probeCurLabel) probeCurLabel.textContent = "测当前号";
      }
    }

    const untestedBtn = document.getElementById("btn-scan-untested");
    const untestedLabel = document.getElementById("btn-scan-untested-label");
    if (untestedBtn && untestedLabel) {
      untestedBtn.disabled = busy || !canProbe || untestedCount === 0;
      if (isApiMode) {
        untestedBtn.title = "向本地 API 网关发送无痕探针抽检未测池内号（不中断运行中任务），按 SQLite 日志只读归因，测出降智自动移出 API 池";
        untestedLabel.textContent = untestedCount > 0 ? `抽检未测池号 (${untestedCount})` : "抽检未测池号";
      } else {
        untestedBtn.title = "一键测试池内尚未测试的可用账号，测完自动切回原号";
        untestedLabel.textContent = untestedCount > 0 ? `一键测未测 (${untestedCount})` : "一键测未测";
      }
    }

    const scanAllBtn = document.getElementById("btn-scan-all");
    const scanAllLabel = document.getElementById("btn-scan-all-label");
    if (scanAllBtn && scanAllLabel) {
      if (busy) {
        scanAllBtn.className = "btn btn-danger";
        scanAllLabel.textContent = "停止测试";
        scanAllBtn.disabled = !state.bridgeReady;
      } else {
        scanAllBtn.className = "btn btn-secondary";
        if (isApiMode) {
          scanAllBtn.title = "多轮无干扰抽检当前 API 号池（不中断正在进行的任务），只读日志精准归因并自动移出疑似降智账号";
          scanAllLabel.textContent = allCount > 0 ? `API 池抽检 (${allCount})` : "API 池抽检";
        } else {
          scanAllBtn.title = "一键强制重新测试池内全部可用账号是否降智，测完自动切回原号";
          scanAllLabel.textContent = allCount > 0 ? `一键测全部 (${allCount})` : "一键测全部";
        }
        scanAllBtn.disabled = !canProbe || allCount === 0;
      }
    }

    const bar = document.getElementById("degradation-progress-bar");
    const spinner = document.getElementById("deg-bar-spinner");
    const textEl = document.getElementById("deg-bar-text");
    const nextEl = document.getElementById("deg-bar-next");
    const cancelBtn = document.getElementById("btn-cancel-scan");
    if (!bar || !textEl) return;

    const hasSummary = Boolean(deg.last_summary);
    if (!busy && !hasSummary) {
      bar.classList.add("hidden");
      return;
    }

    bar.classList.remove("hidden");
    bar.classList.toggle("is-idle-info", !busy);
    if (spinner) spinner.classList.toggle("hidden", !busy);
    if (cancelBtn) cancelBtn.classList.toggle("hidden", !busy);

    if (busy) {
      textEl.textContent = deg.message || `正在执行指纹测试 (${deg.progress_done || 0}/${deg.progress_total || 1})…`;
      if (nextEl) nextEl.textContent = `目标对照：${deg.target_model || "gpt-6.3-astra"}`;
    } else {
      const prefix = String(deg.last_summary || "").startsWith("API 网关") ? "" : "上次检测：";
      textEl.textContent = `${prefix}${deg.last_summary}`;
      if (nextEl) nextEl.textContent = `对照模型：${deg.target_model || "gpt-6.3-astra"}`;
    }
  }

  function renderAccountPool(snap) {
    renderDegradationProgress(snap);
    const pool = snap.pool || {};
    const config = snap.config || {};
    const accounts = Array.isArray(snap.accounts) ? snap.accounts : [];

    const syncSubtitle = document.getElementById("pool-sync-subtitle");
    const cm = snap.cockpit_mode || {};
    const isApiMode = cm.mode === "api_gateway";
    const modePill = document.getElementById("cockpit-mode-pill");
    if (modePill) {
      if (isApiMode) {
        const syncedCount = cm.api_member_count ?? 0;
        const desiredCount = cm.desired_member_count ?? 0;
        modePill.textContent = `API 网关模式 · 池内 ${syncedCount}/${desiredCount}`;
        modePill.className = `pill ${cm.in_sync ? "pill-healthy" : "pill-warning"}`;
      } else {
        modePill.textContent = "单账号切换模式";
        modePill.className = "pill pill-neutral";
      }
      modePill.title = cm.reason || "";
    }

    const apiSyncBtn = document.getElementById("btn-sync-api-pool");
    const apiSyncLabel = document.getElementById("btn-sync-api-pool-label");
    if (apiSyncBtn && apiSyncLabel) {
      const showApiBtn = Boolean(snap.cockpit_connected && (isApiMode || cm.api_service_enabled));
      apiSyncBtn.classList.toggle("hidden", !showApiBtn);
      apiSyncBtn.disabled = !state.bridgeReady || !snap.cockpit_connected;
      apiSyncLabel.textContent = isApiMode
        ? `同步 API 池 (${cm.api_member_count ?? 0}/${cm.desired_member_count ?? 0})`
        : "同步 API 池";
    }

    if (syncSubtitle) {
      const interval = Math.round(Number(config.cockpit_sync_interval_sec || 30));
      const lastText = snap.last_sync_at ? formatRelativePast(snap.last_sync_at) : "等待中";
      const apiNote = isApiMode
        ? ` · ${cm.last_sync_summary || `API 池已自动维护 (${cm.api_member_count ?? 0} 个不降智号)`}`
        : "";
      syncSubtitle.textContent = `每 ${interval}s 自动同步本地缓存 · 上次同步 ${lastText}${apiNote}`;
    }

    const syncPill = document.getElementById("sync-status-pill");
    if (syncPill) {
      syncPill.classList.toggle("hidden", !(snap.sync_in_progress || state.syncingNow));
    }

    const syncBtn = document.getElementById("btn-sync-now");
    if (syncBtn) {
      syncBtn.disabled = state.syncingNow || !state.bridgeReady;
      syncBtn.classList.toggle("spinning", state.syncingNow || Boolean(snap.sync_in_progress));
    }

    const refreshPoolBtn = document.getElementById("btn-refresh-pool");
    if (refreshPoolBtn) {
      refreshPoolBtn.disabled = state.poolRefreshing || !snap.cockpit_connected || !state.bridgeReady || (pool.selected_count ?? 0) === 0;
      refreshPoolBtn.classList.toggle("spinning", state.poolRefreshing);
    }

    const autoToggle = document.getElementById("toggle-auto-include");
    if (autoToggle) {
      autoToggle.checked = pool.mode !== "manual";
      autoToggle.disabled = !state.bridgeReady;
    }

    const emptyWarn = document.getElementById("pool-empty-warning");
    if (emptyWarn) {
      const showWarn = snap.cockpit_connected && pool.mode === "manual" && (pool.selected_count ?? 0) === 0 && accounts.length > 0;
      emptyWarn.classList.toggle("hidden", !showWarn);
    }

    const container = document.getElementById("accounts-container");
    if (!container) return;

    if (!snap.cockpit_connected) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">${ICONS.plugOff}</div>
          <h3 class="empty-title">Cockpit Tools 未连接</h3>
          <p class="empty-desc">请先启动 Cockpit Tools，连接后将自动同步账号与额度（仅读取本地缓存，不产生额外外部请求）。</p>
          ${snap.cockpit_error ? `<div class="empty-error">${escapeHtml(snap.cockpit_error)}</div>` : ""}
          <button type="button" class="btn btn-secondary btn-sm" data-action="retry-sync">重新检测连接</button>
        </div>
      `;
      return;
    }

    if (accounts.length === 0) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">${ICONS.inbox}</div>
          <h3 class="empty-title">暂无 Codex 账号</h3>
          <p class="empty-desc">已在 Cockpit Tools 中连接，但尚未发现可用的 Codex 账号。请先在 Cockpit Tools 中登录或导入账号。</p>
        </div>
      `;
      return;
    }

    // Sort: current account first, then in_pool, then higher 5h remaining
    const sorted = [...accounts].sort((a, b) => {
      if (Boolean(a.is_current) !== Boolean(b.is_current)) return a.is_current ? -1 : 1;
      if (Boolean(a.in_pool) !== Boolean(b.in_pool)) return a.in_pool ? -1 : 1;
      return (b.hourly_remaining ?? -1) - (a.hourly_remaining ?? -1);
    });

    container.innerHTML = sorted.map((acc) => renderAccountRowHtml(acc)).join("");
  }

  function renderAccountRowHtml(acc) {
    const id = String(acc.id || "");
    const email = getAccountDisplay(acc);
    const inPool = Boolean(acc.in_pool);
    const isCurrent = Boolean(acc.is_current);
    const eligible = Boolean(acc.eligible);
    const isRefreshing = state.pendingAccountRefresh.has(id);

    const hPct = acc.hourly_remaining;
    const hTone = quotaTone(hPct);
    const hWidth = hPct === null || hPct === undefined ? 0 : clampPct(hPct);
    const hCd = formatCountdown(acc.hourly_reset_at);
    const hFoot = hCd ? `${hCd} · ${formatClock(acc.hourly_reset_at)}` : "重置时间未知";

    const wPct = acc.weekly_remaining;
    const wTone = quotaTone(wPct);
    const wWidth = wPct === null || wPct === undefined ? 0 : clampPct(wPct);
    const wFoot = acc.weekly_reset_at ? `重置 ${formatMonthDayTime(acc.weekly_reset_at)}` : "每周窗口";
    const credits = Number(acc.reset_credits_available || 0);

    const badges = [];
    if (acc.plan) {
      badges.push(`<span class="pill pill-neutral">${escapeHtml(acc.plan)}</span>`);
    }
    if (isCurrent) {
      badges.push('<span class="pill pill-accent">当前账号</span>');
    }
    if (acc.in_api_pool) {
      badges.push('<span class="pill pill-accent" title="已加入 Cockpit Tools 本地 API 网关账号池">API 池</span>');
    }
    if (!eligible && !isCurrent) {
      badges.push('<span class="pill pill-neutral" title="5h 或 7d 额度低于设定候选阈值">不满足阈值</span>');
    }
    if (acc.quota_status === "stale") {
      badges.push('<span class="pill pill-warning">缓存较旧</span>');
    } else if (acc.quota_status && acc.quota_status !== "available") {
      badges.push('<span class="pill pill-critical">额度不可用</span>');
    }
    if (credits > 0) {
      badges.push(`<span class="pill pill-healthy tabular">+${credits} 重置额</span>`);
    }

    const deg = (state.snapshot && state.snapshot.degradation) || {};
    const isApiMode = Boolean(state.snapshot && state.snapshot.cockpit_mode && state.snapshot.cockpit_mode.mode === "api_gateway");
    const isProbingThis = Boolean(deg.busy && deg.current_account_id === id);
    const h = acc.health || {};
    const isDegradedFresh = Boolean(h.is_degraded);
    const verdict = h.verdict || "unchecked";

    const anomalyCount = Number(h.format_anomaly_count || 0);
    const anomalyHint = anomalyCount > 0 ? `；检测到 ${anomalyCount} 轮输出格式异常` : "";

    if (isProbingThis) {
      badges.push('<span class="pill pill-accent"><span class="spinner-xs"></span> 指纹检测中…</span>');
    } else if (verdict === "match") {
      const staleNote = h.is_fresh ? "" : " (过期)";
      const modelShort = String(h.target_model || "6.3-astra").replace(/^gpt-/i, "");
      badges.push(
        `<button type="button" class="pill pill-healthy health-pill-btn ${h.is_fresh ? "" : "is-stale"}" data-action="inspect-health" data-account-id="${escapeHtml(id)}" title="点击查看指纹详情（检测于 ${escapeHtml(formatRelativePast(h.checked_at))}${escapeHtml(anomalyHint)}）">满血 ${escapeHtml(modelShort)}${staleNote}</button>`
      );
    } else if (verdict === "near") {
      const rankTxt = h.target_rank ? `#${h.target_rank}` : "Top3";
      badges.push(
        `<button type="button" class="pill pill-warning health-pill-btn ${h.is_fresh ? "" : "is-stale"}" data-action="inspect-health" data-account-id="${escapeHtml(id)}" title="目标模型位列 ${rankTxt}，点击查看详情${escapeHtml(anomalyHint)}">相近 (${rankTxt})${h.is_fresh ? "" : " 过期"}</button>`
      );
    } else if (verdict === "uncertain") {
      badges.push(
        `<button type="button" class="pill pill-warning health-pill-btn ${h.is_fresh ? "" : "is-stale"}" data-action="inspect-health" data-account-id="${escapeHtml(id)}" title="未达高置信度降智阈值（边界排名/分差较窄/样本不足），暂不自动降权或移出 API 池，点击查看详情或复测${escapeHtml(anomalyHint)}">边界待复核${h.is_fresh ? "" : " (过期)"}</button>`
      );
    } else if (verdict === "mismatch") {
      const hit = h.predicted_label || h.predicted_model || "其他模型";
      badges.push(
        `<button type="button" class="pill pill-critical health-pill-btn ${h.is_fresh ? "" : "is-stale"}" data-action="inspect-health" data-account-id="${escapeHtml(id)}" title="3 轮 WASM 精排确认未命中目标模型（排名 > #5 且分差达标），选号将自动降权避让；点击查看指纹详情${escapeHtml(anomalyHint)}">疑似降智 · ${escapeHtml(hit)}${h.is_fresh ? "" : " (过期)"}</button>`
      );
    } else if (verdict === "not_model" || verdict === "insufficient" || verdict === "error") {
      badges.push(
        `<button type="button" class="pill pill-neutral health-pill-btn" data-action="inspect-health" data-account-id="${escapeHtml(id)}" title="${escapeHtml((h.error || "检测未得出结论，点击查看详情") + anomalyHint)}">指纹异常</button>`
      );
    }

    const rowClasses = ["account-row"];
    if (isCurrent) rowClasses.push("is-current");
    if (!inPool) rowClasses.push("not-in-pool");
    if (isDegradedFresh) rowClasses.push("is-degraded");

    return `
      <div class="${rowClasses.join(" ")}" data-account-id="${escapeHtml(id)}">
        <label class="pool-check" title="${inPool ? "已入池：点击移出自动切号池" : "未入池：点击加入自动切号池"}">
          <input type="checkbox" data-action="toggle-pool" data-account-id="${escapeHtml(id)}" ${inPool ? "checked" : ""} />
          <span class="check-box" aria-hidden="true">${ICONS.check}</span>
        </label>

        <div class="account-identity">
          <div class="account-email-row">
            <span class="account-email" title="${escapeHtml(email)} (${escapeHtml(id)})">${escapeHtml(email)}</span>
          </div>
          <div class="account-badges">${badges.join("")}</div>
        </div>

        <div class="quota-col quota-5h">
          <div class="quota-top">
            <span class="quota-name">5h 短期额度</span>
            <span class="quota-pct tone-${hTone} tabular">${hPct === null || hPct === undefined ? "--" : `${hWidth}%`}</span>
          </div>
          <div class="progress-bar">
            <div class="progress-fill fill-${hTone}" style="width: ${hWidth}%"></div>
          </div>
          <div class="quota-foot tabular">
            <span>${escapeHtml(hFoot)}</span>
          </div>
        </div>

        <div class="quota-col quota-7d">
          <div class="quota-top">
            <span class="quota-name">7d 每周额度</span>
            <span class="quota-pct tone-${wTone} tabular">${wPct === null || wPct === undefined ? "--" : `${wWidth}%`}</span>
          </div>
          <div class="progress-bar compact">
            <div class="progress-fill fill-${wTone}" style="width: ${wWidth}%"></div>
          </div>
          <div class="quota-foot tabular">
            <span>${escapeHtml(wFoot)}</span>
          </div>
        </div>

        <div class="account-actions">
          <button
            type="button"
            class="icon-btn ${isProbingThis ? "spinning" : ""}"
            data-action="probe-account"
            data-account-id="${escapeHtml(id)}"
            title="${isApiMode ? "API 模式下无法指定单号直测，请使用上方「网关抽检」或「API 池抽检」无干扰在线抽检" : (isCurrent ? "无痕指纹检测当前账号是否降智（零中断）" : "在 Codex 空闲时静默切测此账号是否降智（测完自动切回原号）")}"
            ${Boolean(deg.busy) ? "disabled" : ""}
          >${ICONS.radar}</button>
          <button
            type="button"
            class="icon-btn ${isRefreshing ? "spinning" : ""}"
            data-action="refresh-account"
            data-account-id="${escapeHtml(id)}"
            title="按需刷新此账号实时额度（15s 单号冷却）"
            ${isRefreshing ? "disabled" : ""}
          >${ICONS.refresh}</button>
          <button
            type="button"
            class="btn ${isCurrent ? "btn-ghost" : "btn-secondary"} btn-sm"
            data-action="switch-account"
            data-account-id="${escapeHtml(id)}"
            ${isCurrent ? "disabled" : ""}
          >${isCurrent ? "当前使用" : "切到此号"}</button>
        </div>
      </div>
    `;
  }

  function renderThreads(snap) {
    const cliPill = document.getElementById("pill-codex-cli");
    if (cliPill) {
      cliPill.textContent = snap.codex_cli_found ? "codex.exe 已就绪" : "未找到 codex.exe";
      cliPill.className = `pill ${snap.codex_cli_found ? "pill-healthy" : "pill-critical"}`;
    }

    const uriPill = document.getElementById("pill-codex-uri");
    if (uriPill) {
      uriPill.textContent = snap.codex_uri_registered ? "codex:// 协议已注册" : "codex:// 未注册";
      uriPill.className = `pill ${snap.codex_uri_registered ? "pill-healthy" : "pill-warning"}`;
    }

    const container = document.getElementById("threads-container");
    if (!container) return;

    const threads = Array.isArray(snap.threads) ? snap.threads : [];
    if (threads.length === 0) {
      container.innerHTML = `
        <div class="card empty-state">
          <div class="empty-icon">${ICONS.inbox}</div>
          <h3 class="empty-title">暂无近期 Codex 用户会话</h3>
          <p class="empty-desc">仅展示 ~/.codex 中的主用户线程（已自动过滤子代理线程）。在 Codex Desktop 发起会话后将自动显示于此。</p>
        </div>
      `;
      return;
    }

    container.innerHTML = threads.map((t) => {
      const tid = String(t.thread_id || "");
      const cwd = String(t.cwd || "");
      const wsName = basenamePath(cwd);
      const threadTitle = t.title ? String(t.title).trim() : "";
      const isLimit = Boolean(
        t.last_turn_status === "limit_exceeded" ||
        (t.last_error_code && String(t.last_error_code).toLowerCase().includes("limit"))
      );
      const isRunning = Boolean(t.is_running || t.last_turn_status === "running");

      let statusHtml = '<span class="pill pill-neutral">空闲</span>';
      if (isLimit) {
        statusHtml = '<span class="pill pill-critical">已触发 5h 限额</span>';
      } else if (isRunning) {
        statusHtml = '<span class="pill pill-accent">运行中</span>';
      } else if (t.last_turn_status === "error") {
        statusHtml = '<span class="pill pill-warning">异常中断</span>';
      } else if (t.last_turn_status === "completed") {
        statusHtml = '<span class="pill pill-healthy">已完成</span>';
      }

      let usageHtml = '<span class="tabular">5h 用量：--</span>';
      if (t.primary_used_percent !== null && t.primary_used_percent !== undefined) {
        const used = clampPct(t.primary_used_percent);
        const remain = Math.max(0, 100 - used);
        const tone = quotaTone(remain);
        usageHtml = `
          <span class="thread-usage-inline tabular">
            <span>5h 已用 ${used}%</span>
            <span class="mini-bar"><span class="progress-fill fill-${tone}" style="display:block;width:${used}%"></span></span>
          </span>
        `;
      }

      return `
        <article class="card thread-card">
          <div class="thread-main">
            <div class="thread-top">
              <span class="thread-workspace">${escapeHtml(wsName)}</span>
              ${statusHtml}
              <button type="button" class="uuid-pill mono" data-action="copy-uuid" data-thread-id="${escapeHtml(tid)}" title="点击复制完整 Thread UUID：${escapeHtml(tid)}">
                ${escapeHtml(shortUuid(tid))}
              </button>
            </div>
            <div class="thread-path" title="${escapeHtml(cwd)}">${threadTitle ? `${escapeHtml(threadTitle)} · ` : ""}${escapeHtml(cwd || "未记录工作目录")}</div>
            <div class="thread-meta tabular">
              ${usageHtml}
              <span>最近活动：${escapeHtml(formatRelativePast(t.updated_at))}</span>
              ${t.last_error_code ? `<span style="color:var(--critical)">错误：${escapeHtml(t.last_error_code)}</span>` : ""}
            </div>
          </div>
          <div class="thread-actions">
            <button type="button" class="btn btn-secondary btn-sm" data-action="wake-thread" data-thread-id="${escapeHtml(tid)}" data-workspace="${escapeHtml(wsName)}">
              原生唤醒「继续」
            </button>
          </div>
        </article>
      `;
    }).join("");
  }

  function renderSwitchHistory(snap) {
    const summary = snap.state_summary || {};
    const list = Array.isArray(summary.recent_switches) ? [...summary.recent_switches].reverse() : [];

    const countBadge = document.getElementById("history-count-badge");
    if (countBadge) countBadge.textContent = String(list.length);

    const tbody = document.getElementById("history-tbody");
    if (!tbody) return;

    if (list.length === 0) {
      tbody.innerHTML = `
        <tr>
          <td colspan="5" style="text-align:center;color:var(--text-muted);padding:36px 16px;">
            暂无切号历史记录
          </td>
        </tr>
      `;
      return;
    }

    tbody.innerHTML = list.map((rec) => {
      const ts = formatMonthDayTime(rec.timestamp);
      const fromLabel = rec.from_email_masked || resolveAccountLabel(rec.from_account_id);
      const toLabel = rec.to_email_masked || resolveAccountLabel(rec.to_account_id);
      const tid = rec.thread_id ? shortUuid(rec.thread_id) : "--";
      const swOk = rec.switch_succeeded !== undefined ? Boolean(rec.switch_succeeded) : Boolean(rec.success);
      const contOk = rec.continue_succeeded !== undefined ? Boolean(rec.continue_succeeded) : Boolean(rec.success);

      let statusPill = '<span class="pill pill-healthy">切号 + 续聊成功</span>';
      if (!swOk) {
        statusPill = '<span class="pill pill-critical">切号失败</span>';
      } else if (!contOk && rec.thread_id) {
        statusPill = '<span class="pill pill-warning">已切号 · 续聊未确认</span>';
      } else if (swOk && !rec.thread_id) {
        statusPill = '<span class="pill pill-healthy">静默切号成功</span>';
      }

      const reasonParts = [rec.reason, rec.detail].filter(Boolean).join(" · ");

      return `
        <tr>
          <td class="tabular" style="white-space:nowrap">${escapeHtml(ts)}</td>
          <td>
            <span>${escapeHtml(fromLabel)}</span>
            <span class="switch-arrow">→</span>
            <strong>${escapeHtml(toLabel)}</strong>
          </td>
          <td class="mono" title="${escapeHtml(rec.thread_id || "")}">${escapeHtml(tid)}</td>
          <td>${statusPill}</td>
          <td style="color:var(--text-secondary)">${escapeHtml(reasonParts || "--")}</td>
        </tr>
      `;
    }).join("");
  }

  function renderLogs() {
    const terminal = document.getElementById("logs-terminal");
    const sub = document.getElementById("logs-path-subtitle");
    if (sub && state.logPath) {
      sub.textContent = `日志文件：${state.logPath} · 自动脱敏，绝不记录明文 Token 或完整邮箱`;
    }
    if (!terminal) return;

    const entries = Array.isArray(state.logs) ? state.logs : [];
    if (entries.length === 0) {
      terminal.innerHTML = '<div class="logs-empty">暂无匹配的运行日志</div>';
      return;
    }

    const wasNearBottom = terminal.scrollHeight - terminal.scrollTop - terminal.clientHeight < 48;
    terminal.innerHTML = entries.map((entry) => {
      const ts = formatClockSeconds(entry.ts);
      const lvl = String(entry.level || "INFO").toUpperCase();
      const msg = entry.message || "";
      return `
        <div class="log-line">
          <span class="log-ts">${escapeHtml(ts)}</span>
          <span class="log-lvl lvl-${escapeHtml(lvl)}">[${escapeHtml(lvl)}]</span>
          <span class="log-msg">${escapeHtml(msg)}</span>
        </div>
      `;
    }).join("");

    const autoScroll = document.getElementById("logs-autoscroll");
    if (autoScroll && autoScroll.checked && wasNearBottom) {
      terminal.scrollTop = terminal.scrollHeight;
    }
  }

  /* ========================================================================
     Settings Form Handling
     ======================================================================== */

  const SETTINGS_NUMBER_FIELDS = [
    "cooldown_before_switch_sec",
    "cooldown_jitter_sec",
    "min_switch_interval_sec",
    "max_switches_per_hour",
    "min_candidate_hourly_percent",
    "min_candidate_weekly_percent",
    "refresh_top_candidates",
    "cockpit_sync_interval_sec",
    "poll_interval_sec",
    "degradation_cache_ttl_min",
    "degradation_scan_delay_sec"
  ];

  const SETTINGS_BOOL_FIELDS = [
    "prefer_reset_credits",
    "launch_desktop_on_switch",
    "minimize_to_tray",
    "focus_thread_window",
    "continue_all_interrupted_threads",
    "degradation_avoid_degraded",
    "degradation_check_after_switch",
    "modeldial_status_enabled",
    "api_pool_auto_sync",
    "api_pool_remove_excluded",
    "api_pool_require_verified"
  ];

  function populateSettingsForm(cfg) {
    const form = document.getElementById("settings-form");
    if (!form || !cfg) return;

    SETTINGS_NUMBER_FIELDS.forEach((name) => {
      const input = form.elements.namedItem(name);
      if (input && cfg[name] !== undefined && cfg[name] !== null) {
        input.value = String(cfg[name]);
      }
    });

    const promptInput = form.elements.namedItem("continue_prompt");
    if (promptInput) promptInput.value = cfg.continue_prompt ?? "继续";

    const degModelInput = form.elements.namedItem("degradation_target_model");
    if (degModelInput) degModelInput.value = cfg.degradation_target_model ?? "gpt-6.3-astra";

    const degEffortInput = form.elements.namedItem("degradation_reasoning_effort");
    if (degEffortInput) degEffortInput.value = cfg.degradation_reasoning_effort ?? "low";

    const degProfileInput = form.elements.namedItem("degradation_probe_profile");
    if (degProfileInput) {
      degProfileInput.value = cfg.degradation_probe_profile === "quick128" ? "quick128" : "review";
    }

    const proactiveInput = form.elements.namedItem("proactive_switch_only_percent");
    if (proactiveInput) {
      proactiveInput.value = cfg.proactive_switch_only_percent === null || cfg.proactive_switch_only_percent === undefined
        ? ""
        : String(cfg.proactive_switch_only_percent);
    }

    SETTINGS_BOOL_FIELDS.forEach((name) => {
      const input = form.elements.namedItem(name);
      if (input) input.checked = Boolean(cfg[name]);
    });

    const themeVal = cfg.ui_theme === "light" ? "light" : "dark";
    const themeInput = form.elements.namedItem("ui_theme");
    if (themeInput) themeInput.value = themeVal;
    document.querySelectorAll(".theme-opt").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.themeValue === themeVal);
    });

    setSettingsDirty(false);
  }

  function setSettingsDirty(dirty) {
    state.settingsDirty = Boolean(dirty);
    const dot = document.getElementById("savebar-dot");
    const text = document.getElementById("savebar-text");
    const saveBtn = document.getElementById("btn-settings-save");
    const discardBtn = document.getElementById("btn-settings-discard");
    const navDot = document.getElementById("nav-dirty-dot");

    if (dot) dot.className = `status-dot ${dirty ? "dot-warning" : "dot-healthy"}`;
    if (text) text.textContent = dirty ? "有未保存的设置更改" : "配置已是最新状态";
    if (saveBtn) saveBtn.disabled = !dirty || !state.bridgeReady;
    if (discardBtn) discardBtn.classList.toggle("hidden", !dirty);
    if (navDot) navDot.classList.toggle("hidden", !dirty);
  }

  function collectSettingsPayload() {
    const form = document.getElementById("settings-form");
    if (!form) return {};
    const payload = {};

    SETTINGS_NUMBER_FIELDS.forEach((name) => {
      const input = form.elements.namedItem(name);
      if (!input) return;
      const raw = String(input.value ?? "").trim();
      if (raw === "") return;
      const num = Number(raw);
      if (Number.isFinite(num)) {
        payload[name] = num;
      }
    });

    const promptInput = form.elements.namedItem("continue_prompt");
    if (promptInput) {
      payload.continue_prompt = promptInput.value.trim() || "继续";
    }

    const degModelInput = form.elements.namedItem("degradation_target_model");
    if (degModelInput) {
      payload.degradation_target_model = degModelInput.value.trim() || "gpt-6.3-astra";
    }

    const degEffortInput = form.elements.namedItem("degradation_reasoning_effort");
    if (degEffortInput) {
      payload.degradation_reasoning_effort = degEffortInput.value || "low";
    }

    const degProfileInput = form.elements.namedItem("degradation_probe_profile");
    if (degProfileInput) {
      payload.degradation_probe_profile = degProfileInput.value === "quick128" ? "quick128" : "review";
    }

    const proactiveInput = form.elements.namedItem("proactive_switch_only_percent");
    if (proactiveInput) {
      const raw = proactiveInput.value.trim();
      if (raw === "") {
        payload.proactive_switch_only_percent = null;
      } else {
        const num = Number(raw);
        payload.proactive_switch_only_percent = Number.isFinite(num) ? Math.max(0, Math.min(100, Math.round(num))) : null;
      }
    }

    SETTINGS_BOOL_FIELDS.forEach((name) => {
      const input = form.elements.namedItem(name);
      if (input) payload[name] = Boolean(input.checked);
    });

    const themeInput = form.elements.namedItem("ui_theme");
    if (themeInput) {
      payload.ui_theme = themeInput.value === "light" ? "light" : "dark";
    }

    return payload;
  }

  /* ========================================================================
     Actions & Backend Interactions
     ======================================================================== */

  async function fetchSnapshot() {
    const res = await callApi("get_snapshot");
    if (res.ok && res.data) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
    }
  }

  async function fetchLogs() {
    const res = await callApi("get_logs", 250, state.logLevel);
    if (res.ok && res.data) {
      if (Array.isArray(res.data)) {
        state.logs = res.data;
      } else {
        state.logs = Array.isArray(res.data.entries) ? res.data.entries : [];
        if (res.data.log_path) state.logPath = res.data.log_path;
      }
      renderLogs();
    }
  }

  async function handleSyncNow() {
    if (state.syncingNow) return;
    state.syncingNow = true;
    if (state.snapshot) renderAccountPool(state.snapshot);
    try {
      const res = await callApi("sync_now");
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap);
        showToast("已完成 Cockpit 本地缓存同步", "success");
      } else {
        showToast(res.error || "同步失败", "error");
      }
    } finally {
      state.syncingNow = false;
      if (state.snapshot) renderAccountPool(state.snapshot);
    }
  }

  async function handleRefreshPoolQuotas() {
    if (state.poolRefreshing) return;
    state.poolRefreshing = true;
    if (state.snapshot) renderAccountPool(state.snapshot);
    try {
      const res = await callApi("refresh_pool_quotas");
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap);
        showToast("已刷新池内账号实时额度", "success");
      } else {
        showToast(res.error || "刷新池内额度失败", "warning");
      }
    } finally {
      state.poolRefreshing = false;
      if (state.snapshot) renderAccountPool(state.snapshot);
    }
  }

  async function handleRefreshAccount(accountId) {
    if (!accountId || state.pendingAccountRefresh.has(accountId)) return;
    state.pendingAccountRefresh.add(accountId);
    if (state.snapshot) renderAccountPool(state.snapshot);
    try {
      const res = await callApi("refresh_account_quota", accountId);
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap);
        showToast(`已刷新 ${resolveAccountLabel(accountId)} 的实时额度`, "success");
      } else {
        showToast(res.error || "单号刷新受限或失败", "warning");
      }
    } finally {
      state.pendingAccountRefresh.delete(accountId);
      if (state.snapshot) renderAccountPool(state.snapshot);
    }
  }

  async function applyPoolSelection(mode, selectedIds, toastMsg) {
    const prevSnapshot = state.snapshot;
    // Optimistic local update for crisp responsiveness
    if (state.snapshot && Array.isArray(state.snapshot.accounts)) {
      const idSet = new Set(selectedIds);
      const updatedAccounts = state.snapshot.accounts.map((acc) => ({
        ...acc,
        in_pool: mode === "all" ? true : idSet.has(acc.id)
      }));
      const selectedCount = updatedAccounts.filter((a) => a.in_pool).length;
      const combined = updatedAccounts
        .filter((a) => a.in_pool)
        .reduce((sum, a) => sum + (a.hourly_remaining || 0), 0);
      applySnapshot({
        ...state.snapshot,
        accounts: updatedAccounts,
        pool: {
          ...(state.snapshot.pool || {}),
          mode,
          selected_ids: selectedIds,
          selected_count: selectedCount,
          total_count: updatedAccounts.length,
          combined_hourly_percent: combined
        }
      });
    }

    const res = await callApi("set_pool_selection", mode, selectedIds);
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      if (toastMsg) showToast(toastMsg, "success", 2200);
    } else {
      if (prevSnapshot) applySnapshot(prevSnapshot);
      showToast(res.error || "更新号池选择失败", "error");
    }
  }

  function handleToggleSingleAccountPool(accountId, checked) {
    if (!state.snapshot || !Array.isArray(state.snapshot.accounts)) return;
    const accounts = state.snapshot.accounts;
    const currentInPool = new Set(accounts.filter((a) => a.in_pool).map((a) => a.id));
    if (checked) {
      currentInPool.add(accountId);
    } else {
      currentInPool.delete(accountId);
    }
    const nextIds = Array.from(currentInPool);
    applyPoolSelection("manual", nextIds, checked ? "已加入自动切号池" : "已移出自动切号池");
  }

  async function handleWatcherToggle() {
    if (state.watcherBusy) return;
    const isRunning = Boolean(state.snapshot && state.snapshot.watcher && state.snapshot.watcher.running);
    const dryRunEl = document.getElementById("hero-dryrun-toggle");
    const dryRun = Boolean(dryRunEl && dryRunEl.checked);

    state.watcherBusy = true;
    if (state.snapshot) renderHero(state.snapshot);
    try {
      const res = isRunning
        ? await callApi("stop_watcher")
        : await callApi("start_watcher", dryRun);
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap);
        showToast(
          isRunning ? "自动守护已停止" : (dryRun ? "已启动演练模式守护" : "自动守护已启动"),
          isRunning ? "info" : "success"
        );
      } else {
        showToast(res.error || (isRunning ? "停止守护失败" : "启动守护失败"), "error");
      }
    } finally {
      state.watcherBusy = false;
      if (state.snapshot) renderHero(state.snapshot);
    }
  }

  function openSwitchAccountModal(accountId) {
    const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts)) ? state.snapshot.accounts : [];
    const target = accounts.find((a) => a && a.id === accountId);
    if (!target) return;

    const threads = (state.snapshot && Array.isArray(state.snapshot.threads)) ? state.snapshot.threads : [];
    const latestThread = threads[0] || null;
    const targetLabel = getAccountDisplay(target);
    const degradedWarnHtml = target.health && target.health.is_degraded
      ? `<div class="inline-alert alert-amber" style="margin:0;color:var(--critical);background:var(--critical-soft);border-color:var(--critical-border)"><span>注意：此账号近期指纹检测疑似降智（命中 ${escapeHtml(target.health.predicted_label || "其他模型")}，未命中 ${escapeHtml(target.health.target_model || "gpt-6.3-astra")}）。</span></div>`
      : "";

    const threadHint = latestThread
      ? `将对最近会话「${escapeHtml(basenamePath(latestThread.cwd))}」(${escapeHtml(shortUuid(latestThread.thread_id))}) 写入原生队列并唤醒`
      : "当前未检测到近期会话，仅切换账号";

    openModal({
      title: "确认切换账号",
      confirmText: "执行切换",
      confirmClass: "btn-primary",
      bodyHtml: `
        ${degradedWarnHtml}
        <div class="modal-summary">
          <div>目标账号：<strong>${escapeHtml(targetLabel)}</strong> ${target.plan ? `<span class="pill pill-neutral">${escapeHtml(target.plan)}</span>` : ""}</div>
          <div class="tabular" style="font-size:12px;color:var(--text-secondary)">
            5h 剩余：${target.hourly_remaining ?? "--"}% · 7d 剩余：${target.weekly_remaining ?? "--"}%
          </div>
        </div>
        <label class="modal-check">
          <input type="checkbox" id="modal-switch-continue" ${latestThread ? "" : "disabled"} />
          <span>
            <span class="modal-check-title">同时唤醒最新会话并发送续聊</span>
            <span class="modal-check-desc">${threadHint}</span>
          </span>
        </label>
        <label class="modal-check">
          <input type="checkbox" id="modal-switch-dryrun" />
          <span>
            <span class="modal-check-title">演练模式 (Dry-Run)</span>
            <span class="modal-check-desc">仅验证切号流程，不实际切换 Cockpit 绑定账号</span>
          </span>
        </label>
      `,
      onConfirm: async (bodyEl) => {
        const sendContinue = Boolean(bodyEl.querySelector("#modal-switch-continue")?.checked);
        const dryRun = Boolean(bodyEl.querySelector("#modal-switch-dryrun")?.checked);
        const threadId = sendContinue && latestThread ? latestThread.thread_id : null;
        const res = await callApi("manual_switch", accountId, threadId, sendContinue, dryRun);
        if (res.ok) {
          const snap = extractSnapshotFromResponse(res.data);
          if (snap) applySnapshot(snap);
          else await fetchSnapshot();
          const resultObj = res.data && res.data.result;
          const continueObj = resultObj && resultObj.continue_result;
          const failed = Boolean(
            resultObj && (
              resultObj.success === false ||
              (continueObj && continueObj.success === false)
            )
          );
          if (failed) {
            const detail =
              (continueObj && continueObj.detail) ||
              resultObj.detail ||
              resultObj.error ||
              resultObj.reason ||
              "切号已完成，但原生续跑未确认成功，请查看运行日志";
            showToast(String(detail), "warning", 4500);
          } else {
            showToast(dryRun ? `演练切号完成：${targetLabel}` : `已切换至 ${targetLabel}`, "success");
          }
          return true;
        }
        showToast(res.error || "切换账号失败", "error");
        return false;
      }
    });
  }

  function openWakeThreadModal(threadId, workspaceName) {
    const defaultPrompt = (state.snapshot && state.snapshot.config && state.snapshot.config.continue_prompt) || "继续";
    openModal({
      title: "原生唤醒会话",
      confirmText: "立即唤醒",
      confirmClass: "btn-primary",
      bodyHtml: `
        <div class="modal-summary">
          <div>工作区：<strong>${escapeHtml(workspaceName || "Codex 会话")}</strong></div>
          <div class="mono" style="font-size:11.5px;color:var(--text-secondary)">Thread: ${escapeHtml(threadId)}</div>
        </div>
        <label class="field">
          <span class="field-label">续聊消息内容</span>
          <input type="text" id="modal-wake-message" class="input" value="${escapeHtml(defaultPrompt)}" placeholder="继续" />
          <span class="field-hint">通过官方 codex queue + codex://threads/wake 原生唤醒，不模拟点击</span>
        </label>
        <label class="modal-check">
          <input type="checkbox" id="modal-wake-dryrun" />
          <span>
            <span class="modal-check-title">演练模式 (Dry-Run)</span>
            <span class="modal-check-desc">仅模拟入队与唤醒流程，不向队列写入真实消息</span>
          </span>
        </label>
      `,
      onConfirm: async (bodyEl) => {
        const msg = bodyEl.querySelector("#modal-wake-message")?.value?.trim() || defaultPrompt;
        const dryRun = Boolean(bodyEl.querySelector("#modal-wake-dryrun")?.checked);
        const res = await callApi("manual_wake", threadId, msg, dryRun);
        if (res.ok) {
          const snap = extractSnapshotFromResponse(res.data);
          if (snap) applySnapshot(snap);
          else await fetchSnapshot();
          const resultObj = res.data && res.data.result;
          if (resultObj && resultObj.success === false) {
            const detail = resultObj.detail || resultObj.error || "唤醒未确认完成，请查看运行日志";
            showToast(String(detail), "warning", 4500);
          } else {
            showToast(dryRun ? "演练唤醒完成" : `已向 ${shortUuid(threadId)} 发起原生唤醒`, "success");
          }
          return true;
        }
        showToast(res.error || "原生唤醒失败", "error");
        return false;
      }
    });
  }

  async function handleRefreshModelDial() {
    const res = await callApi("refresh_modeldial_status", true);
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      showToast("已更新 ModelDial 全网 Codex 实况", "success", 2200);
    } else {
      showToast(res.error || "刷新 ModelDial 状态失败", "warning");
    }
  }

  async function handleProbeAccount(accountId) {
    const isApiMode = Boolean(state.snapshot && state.snapshot.cockpit_mode && state.snapshot.cockpit_mode.mode === "api_gateway");
    const res = await callApi("probe_account", accountId || null, true);
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      const msg = (!accountId && isApiMode)
        ? "已启动 API 网关无干扰抽检（不中断正在进行的任务，测出降智自动移出池）"
        : `已启动 ${accountId ? resolveAccountLabel(accountId) : "当前账号"} 本地指纹检测`;
      showToast(msg, "info", 3000);
    } else {
      showToast(res.error || "无法启动降智检测", "warning", 4500);
    }
  }

  async function handleCancelDegradationScan() {
    const isApiProbe = Boolean(
      state.snapshot &&
      state.snapshot.degradation &&
      String(state.snapshot.degradation.mode || "").startsWith("api_gateway")
    );
    const res = await callApi("cancel_degradation_scan");
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      showToast(isApiProbe ? "正在停止 API 网关抽检…" : "正在停止测试并恢复原绑定账号…", "info", 2800);
    } else {
      showToast(res.error || "停止测试失败", "error");
    }
  }

  async function handleScanUntested() {
    const isApiMode = Boolean(state.snapshot && state.snapshot.cockpit_mode && state.snapshot.cockpit_mode.mode === "api_gateway");
    const res = await callApi("scan_untested_degradation");
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      showToast(
        isApiMode
          ? "已启动 API 池未测账号无干扰抽检（只读日志归因，测出降智自动移出池）"
          : "已开始一键测试所有未测账号（测完自动切回原号）",
        "success",
        3400
      );
    } else {
      showToast(res.error || "无法启动未测账号测试", "warning", 4500);
    }
  }

  async function handleScanAll() {
    const busy = Boolean(state.snapshot && state.snapshot.degradation && state.snapshot.degradation.busy);
    if (busy) {
      await handleCancelDegradationScan();
      return;
    }
    const isApiMode = Boolean(state.snapshot && state.snapshot.cockpit_mode && state.snapshot.cockpit_mode.mode === "api_gateway");
    const res = await callApi("scan_all_degradation");
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      showToast(
        isApiMode
          ? "已启动 API 号池无干扰抽检（不中断正在进行的任务，发现降智立即移出池）"
          : "已开始一键测试全部可用账号（测完自动切回原号）",
        "success",
        3400
      );
    } else {
      showToast(res.error || "无法启动全部账号测试", "warning", 4500);
    }
  }

  function openHealthDetailModal(accountId) {
    const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts)) ? state.snapshot.accounts : [];
    const acc = accounts.find((a) => a && a.id === accountId);
    if (!acc) return;
    const h = acc.health || {};
    const label = getAccountDisplay(acc);
    const verdictLabels = {
      match: ["满血命中", "pill-healthy"],
      near: ["相近 (Top 3)", "pill-warning"],
      uncertain: ["边界待复核（暂不踢池）", "pill-warning"],
      mismatch: ["疑似降智（3 轮精排确认）", "pill-critical"],
      not_model: ["序列不像模型直出", "pill-warning"],
      insufficient: ["有效数字不足", "pill-neutral"],
      error: ["检测失败", "pill-critical"],
      unchecked: ["尚未检测", "pill-neutral"]
    };
    const [vText, vCls] = verdictLabels[h.verdict || "unchecked"] || verdictLabels.unchecked;
    const targetCanon = String(h.target_model || "gpt-6.3-astra").toLowerCase();
    const topCands = Array.isArray(h.top_candidates) ? h.top_candidates : [];
    const candsHtml = topCands.length
      ? `<div class="health-detail-list">${topCands.map((c, idx) => {
          const isTarget = String(c.model || "").toLowerCase() === targetCanon;
          const probTxt = c.probability !== null && c.probability !== undefined ? ` · P=${(c.probability * 100).toFixed(1)}%` : "";
          return `
            <div class="health-cand-row ${isTarget ? "is-target" : ""}">
              <span class="mono"><strong>#${idx + 1}</strong> ${escapeHtml(c.label || c.model)}</span>
              <span class="tabular" style="color:var(--text-secondary)">score ${c.score ?? "--"}${probTxt}</span>
            </div>
          `;
        }).join("")}</div>`
      : `<div style="font-size:12px;color:var(--text-muted)">暂无候选排名详情</div>`;

    const isApiMode = Boolean(state.snapshot && state.snapshot.cockpit_mode && state.snapshot.cockpit_mode.mode === "api_gateway");
    const gwLine = h.via_api_gateway
      ? `<div class="tabular" style="font-size:11.5px;color:var(--accent)">检测途径：API 网关无干扰抽检 · 只读日志归因${h.gateway_upstream_model ? ` · 上游模型 <span class="mono">${escapeHtml(h.gateway_upstream_model)}</span>` : ""}</div>`
      : "";

    let engineLabel = "--";
    if (h.wasm_rerank_applied) {
      engineLabel = "Node WASM 3 轮精排";
    } else if (h.decision === "partial") {
      engineLabel = "2 轮粗排（未触发 WASM 精排）";
    } else if (h.engine_mode) {
      engineLabel = String(h.engine_mode);
    }
    const profileLabel = h.probe_profile === "quick128" ? "快速 128" : "标准 218/233/247";
    const top1ProbNum = h.top1_probability !== null && h.top1_probability !== undefined && Number.isFinite(Number(h.top1_probability))
      ? Number(h.top1_probability)
      : null;
    const engineMetaParts = [`打分引擎：${engineLabel}`, `探针档位：${profileLabel}`];
    if (top1ProbNum !== null) {
      engineMetaParts.push(`Top1 闭集概率 ${(top1ProbNum * 100).toFixed(1)}%`);
    }
    const engineMetaHtml = (h.verdict && h.verdict !== "unchecked")
      ? `<div class="tabular" style="font-size:11.5px;color:var(--text-secondary)">${escapeHtml(engineMetaParts.join(" · "))}</div>`
      : "";

    const scoreMetaParts = [];
    if (h.margin !== null && h.margin !== undefined) {
      scoreMetaParts.push(`Top1-Top2 分差：${h.margin}`);
    }
    if (h.supplemental_top1) {
      const supNote = `（同回复参考${h.supplemental_target_supported === false ? " · 未收录当前目标模型" : ""}）`;
      scoreMetaParts.push(`ModelTrace 辅检：${h.supplemental_top1}${supNote}`);
    }
    const scoreMetaHtml = scoreMetaParts.length
      ? `<div class="tabular" style="font-size:11.5px;color:var(--text-muted)">${escapeHtml(scoreMetaParts.join(" · "))}</div>`
      : "";

    const uncertainReasonMap = {
      partial_rounds: "未满 3 轮精排",
      borderline_rank: "目标排名处于 #4~#5 边界",
      low_separation: "Top1/Top2 分差与概率分离度不足"
    };
    const uncertainReasonText = h.verdict === "uncertain" && h.uncertain_reason
      ? (uncertainReasonMap[h.uncertain_reason] || String(h.uncertain_reason))
      : "";
    const uncertainReasonHtml = uncertainReasonText
      ? `<div style="font-size:11.5px;color:var(--warning);font-weight:500">待复核原因：${escapeHtml(uncertainReasonText)}（暂不自动降权或移出 API 池）</div>`
      : "";

    const anomalyLabelMap = {
      non_ascii: "非 ASCII 乱码",
      alpha_token: "字母/单词混入",
      out_of_range: "整数越界",
      shortfall: "长度不足"
    };
    const avgReasoning = h.avg_reasoning_tokens !== null && h.avg_reasoning_tokens !== undefined && Number.isFinite(Number(h.avg_reasoning_tokens))
      ? Number(h.avg_reasoning_tokens)
      : null;
    const avgElapsed = h.avg_elapsed_sec !== null && h.avg_elapsed_sec !== undefined && Number.isFinite(Number(h.avg_elapsed_sec))
      ? Number(h.avg_elapsed_sec)
      : null;
    const anomalyCount = Number(h.format_anomaly_count || 0);
    const anomalyDetails = Array.isArray(h.format_anomaly_details)
      ? h.format_anomaly_details.map((code) => anomalyLabelMap[code] || String(code))
      : [];
    const telemetryWarn = Boolean((avgReasoning !== null && avgReasoning >= 60) || anomalyCount > 0);
    const perTurnReasoning = Array.isArray(h.per_turn_reasoning_tokens) && h.per_turn_reasoning_tokens.length
      ? `各轮推理：[${h.per_turn_reasoning_tokens.join(", ")}] tok`
      : "";
    const perTurnElapsed = Array.isArray(h.per_turn_elapsed_sec) && h.per_turn_elapsed_sec.length
      ? `各轮耗时：[${h.per_turn_elapsed_sec.join(", ")}]s`
      : "";
    const perTurnMeta = [perTurnReasoning, perTurnElapsed].filter(Boolean).join(" · ");
    const telemetryBoxStyle = telemetryWarn
      ? "padding:10px 12px;border-radius:10px;background:var(--warning-soft);border:1px solid var(--warning-border);display:flex;flex-direction:column;gap:4px;"
      : "padding:10px 12px;border-radius:10px;background:var(--bg-subtle);border:1px solid var(--border-subtle);display:flex;flex-direction:column;gap:4px;";
    const telemetryHtml = (h.verdict && h.verdict !== "unchecked")
      ? `
        <div style="${telemetryBoxStyle}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <span style="font-size:12px;font-weight:600;color:${telemetryWarn ? "var(--warning)" : "var(--text-primary)"}">非指纹辅助遥测</span>
            ${telemetryWarn ? '<span class="pill pill-warning">辅助指标偏高</span>' : ""}
          </div>
          <div class="tabular" style="font-size:12px;color:${telemetryWarn ? "var(--text-primary)" : "var(--text-secondary)"}">
            单轮平均推理 ${avgReasoning !== null ? escapeHtml(avgReasoning) : "--"} tok · 单轮平均耗时 ${avgElapsed !== null ? escapeHtml(avgElapsed) : "--"}s · 格式异常 ${anomalyCount} 次${anomalyDetails.length ? `（${escapeHtml(anomalyDetails.join(" / "))}）` : ""}
          </div>
          ${perTurnMeta ? `<div class="tabular" style="font-size:11px;color:var(--text-muted)">${escapeHtml(perTurnMeta)}</div>` : ""}
          ${telemetryWarn ? '<div style="font-size:11.5px;color:var(--warning);font-weight:500">辅助遥测偏高，疑似存在静默路由或输出异常</div>' : ""}
        </div>
      `
      : "";

    openModal({
      title: `指纹检测详情 · ${label}`,
      confirmText: isApiMode ? "发起网关抽检" : "立即重新检测",
      confirmClass: "btn-primary",
      cancelText: "关闭",
      bodyHtml: `
        <div class="modal-summary">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <span>结论：<span class="pill ${vCls}">${escapeHtml(vText)}</span></span>
            <span class="tabular" style="font-size:11.5px;color:var(--text-muted)">${h.checked_at ? `检测于 ${escapeHtml(formatMonthDayTime(h.checked_at))}` : "未检测"}</span>
          </div>
          <div class="tabular" style="font-size:12px;color:var(--text-secondary)">
            目标模型：<strong class="mono">${escapeHtml(h.target_model || "gpt-6.3-astra")}</strong>${h.target_rank ? ` (排名 #${h.target_rank})` : ""} · 探针 ${h.probes_used || 0}/${h.probes_sent || 0} 轮 · 输出 ${h.output_tokens || 0} tok · ${h.elapsed_sec ?? "--"}s
          </div>
          ${engineMetaHtml}
          ${gwLine}
          ${scoreMetaHtml}
          ${uncertainReasonHtml}
          ${h.error ? `<div style="font-size:12px;color:var(--critical)">说明：${escapeHtml(h.error)}</div>` : ""}
        </div>
        ${telemetryHtml}
        <div>
          <div style="font-size:12px;font-weight:600;margin-bottom:6px;color:var(--text-primary)">参考库 Top-3 行为指纹匹配</div>
          ${candsHtml}
        </div>
        <div style="font-size:11.5px;color:var(--text-muted);line-height:1.5">
          说明：基于 MIT 开源随机数字行为指纹核在本地离线计算，反映输出统计分布相似性（非官方降级声明）。
        </div>
      `,
      onConfirm: async () => {
        await handleProbeAccount(isApiMode ? null : accountId);
        return true;
      }
    });
  }

  async function handleSyncApiPoolNow() {
    const res = await callApi("sync_api_pool_now");
    if (res.ok) {
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      const summary = snap && snap.cockpit_mode && snap.cockpit_mode.last_sync_summary;
      showToast(summary || "已同步勾选且不降智账号到 Cockpit API 号池", "success", 3200);
    } else {
      showToast(res.error || "同步 Cockpit API 号池失败", "warning", 4200);
    }
  }

  async function handleSaveSettings() {
    const payload = collectSettingsPayload();
    const saveBtn = document.getElementById("btn-settings-save");
    if (saveBtn) saveBtn.disabled = true;

    const res = await callApi("update_config", payload);
    if (res.ok) {
      setSettingsDirty(false);
      if (payload.ui_theme) applyTheme(payload.ui_theme, true);
      const snap = extractSnapshotFromResponse(res.data);
      if (snap) applySnapshot(snap);
      showToast("配置已保存并热更新", "success");
    } else {
      if (saveBtn) saveBtn.disabled = false;
      showToast(res.error || "保存配置失败", "error");
    }
  }

  function handleResetDefaults() {
    openModal({
      title: "恢复默认设置",
      confirmText: "恢复默认",
      confirmClass: "btn-danger",
      bodyHtml: `
        <p style="margin:0;line-height:1.6">
          确定将所有风控冷却、同步间隔与窗口行为重置为推荐默认值吗？保存后会立即写入 <code class="mono">config.json</code>。
        </p>
      `,
      onConfirm: async () => {
        const res = await callApi("reset_config_defaults");
        if (res.ok) {
          setSettingsDirty(false);
          const snap = extractSnapshotFromResponse(res.data);
          if (snap) applySnapshot(snap);
          else await fetchSnapshot();
          showToast("已恢复默认设置", "success");
          return true;
        }
        showToast(res.error || "恢复默认设置失败", "error");
        return false;
      }
    });
  }

  /* ========================================================================
     Navigation & Event Binding
     ======================================================================== */

  function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      const active = btn.dataset.view === viewName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".view").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `view-${viewName}`);
    });
    if (viewName === "logs" && state.activeLogTab === "live" && state.bridgeReady) {
      fetchLogs();
    }
  }

  function switchLogTab(tabName) {
    state.activeLogTab = tabName;
    document.querySelectorAll("[data-log-tab]").forEach((btn) => {
      const active = btn.dataset.logTab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    const livePane = document.getElementById("logs-pane-live");
    const histPane = document.getElementById("logs-pane-history");
    if (livePane) livePane.classList.toggle("hidden", tabName !== "live");
    if (histPane) histPane.classList.toggle("hidden", tabName !== "history");
    if (tabName === "live" && state.bridgeReady) {
      fetchLogs();
    }
  }

  function bindEvents() {
    // Sidebar navigation
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    // Quick theme toggle
    const themeBtn = document.getElementById("theme-toggle-btn");
    if (themeBtn) themeBtn.addEventListener("click", toggleThemeQuick);

    // Watcher CTA
    const watcherBtn = document.getElementById("watcher-toggle-btn");
    if (watcherBtn) watcherBtn.addEventListener("click", handleWatcherToggle);

    // Sync & Refresh & Degradation buttons
    document.getElementById("btn-open-totp-helper")?.addEventListener("click", async () => {
      const res = await callApi("open_totp_helper");
      if (!res.ok) {
        showToast(res.error || "无法打开 2FA 置顶录入助手", "warning", 3500);
      }
    });
    document.getElementById("btn-sync-now")?.addEventListener("click", handleSyncNow);
    document.getElementById("btn-refresh-pool")?.addEventListener("click", handleRefreshPoolQuotas);
    document.getElementById("btn-refresh-threads")?.addEventListener("click", handleSyncNow);
    document.getElementById("btn-refresh-modeldial")?.addEventListener("click", handleRefreshModelDial);
    document.querySelectorAll("[data-md-range]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.mdChartRange = btn.dataset.mdRange === "30d" ? "30d" : "24h";
        if (state.snapshot && state.snapshot.modeldial_status) {
          renderModelDialChart(state.snapshot.modeldial_status);
        }
      });
    });
    document.getElementById("btn-probe-current")?.addEventListener("click", () => handleProbeAccount(null));
    document.getElementById("btn-scan-untested")?.addEventListener("click", handleScanUntested);
    document.getElementById("btn-scan-all")?.addEventListener("click", handleScanAll);
    document.getElementById("btn-sync-api-pool")?.addEventListener("click", handleSyncApiPoolNow);
    document.getElementById("btn-cancel-scan")?.addEventListener("click", handleCancelDegradationScan);
    document.getElementById("btn-clear-health-cache")?.addEventListener("click", async () => {
      const res = await callApi("clear_degradation_cache", null);
      if (res.ok) {
        const snap = extractSnapshotFromResponse(res.data);
        if (snap) applySnapshot(snap);
        showToast("已清空全部账号的指纹检测缓存", "info", 2400);
      } else {
        showToast(res.error || "清空缓存失败", "error");
      }
    });

    // Pool batch controls
    document.getElementById("btn-pool-all")?.addEventListener("click", () => {
      const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts)) ? state.snapshot.accounts : [];
      applyPoolSelection("manual", accounts.map((a) => a.id), `已全选 ${accounts.length} 个账号`);
    });

    document.getElementById("btn-pool-usable")?.addEventListener("click", () => {
      const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts)) ? state.snapshot.accounts : [];
      const cfg = (state.snapshot && state.snapshot.config) || {};
      const min5h = Number(cfg.min_candidate_hourly_percent ?? 15);
      const min7d = Number(cfg.min_candidate_weekly_percent ?? 10);
      const usableIds = accounts
        .filter((a) => {
          if (a.eligible) return true;
          const h = a.hourly_remaining;
          const w = a.weekly_remaining;
          return h !== null && h !== undefined && h >= min5h && (w === null || w === undefined || w >= min7d);
        })
        .map((a) => a.id);
      applyPoolSelection("manual", usableIds, `已选中 ${usableIds.length} 个满足阈值的账号`);
    });

    document.getElementById("btn-pool-clear")?.addEventListener("click", () => {
      applyPoolSelection("manual", [], "已清空自动切号池（自动切号暂停）");
    });

    document.getElementById("toggle-auto-include")?.addEventListener("change", (ev) => {
      const autoInclude = Boolean(ev.target.checked);
      if (autoInclude) {
        applyPoolSelection("all", [], "已开启自动纳入全部新账号");
      } else {
        const accounts = (state.snapshot && Array.isArray(state.snapshot.accounts)) ? state.snapshot.accounts : [];
        const currentIds = accounts.filter((a) => a.in_pool).map((a) => a.id);
        applyPoolSelection("manual", currentIds, "已切换为手动勾选号池模式");
      }
    });

    // Delegated account row events
    const accountsContainer = document.getElementById("accounts-container");
    if (accountsContainer) {
      accountsContainer.addEventListener("change", (ev) => {
        const input = ev.target.closest('input[data-action="toggle-pool"]');
        if (!input) return;
        handleToggleSingleAccountPool(input.dataset.accountId, Boolean(input.checked));
      });

      accountsContainer.addEventListener("click", (ev) => {
        const btn = ev.target.closest("[data-action]");
        if (!btn) return;
        const action = btn.dataset.action;
        if (action === "refresh-account") {
          handleRefreshAccount(btn.dataset.accountId);
        } else if (action === "probe-account") {
          handleProbeAccount(btn.dataset.accountId);
        } else if (action === "inspect-health") {
          openHealthDetailModal(btn.dataset.accountId);
        } else if (action === "switch-account") {
          openSwitchAccountModal(btn.dataset.accountId);
        } else if (action === "retry-sync") {
          handleSyncNow();
        }
      });
    }

    // Delegated thread events
    const threadsContainer = document.getElementById("threads-container");
    if (threadsContainer) {
      threadsContainer.addEventListener("click", async (ev) => {
        const btn = ev.target.closest("[data-action]");
        if (!btn) return;
        const action = btn.dataset.action;
        const tid = btn.dataset.threadId;
        if (action === "wake-thread" && tid) {
          openWakeThreadModal(tid, btn.dataset.workspace);
        } else if (action === "copy-uuid" && tid) {
          try {
            await navigator.clipboard.writeText(tid);
            showToast(`已复制 Thread UUID: ${shortUuid(tid)}`, "info", 2000);
          } catch (_) {
            showToast(tid, "info", 3500);
          }
        }
      });
    }

    // Logs view tabs & filters
    document.querySelectorAll("[data-log-tab]").forEach((btn) => {
      btn.addEventListener("click", () => switchLogTab(btn.dataset.logTab));
    });

    document.querySelectorAll(".filter-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.logLevel = btn.dataset.level || "ALL";
        document.querySelectorAll(".filter-pill").forEach((b) => {
          b.classList.toggle("active", b === btn);
        });
        fetchLogs();
      });
    });

    document.getElementById("btn-logs-refresh")?.addEventListener("click", fetchLogs);
    document.getElementById("btn-logs-clear")?.addEventListener("click", async () => {
      const res = await callApi("clear_logs");
      if (res.ok) {
        state.logs = [];
        renderLogs();
        showToast("已清空内存日志显示", "info", 2000);
      } else {
        showToast(res.error || "清空日志失败", "error");
      }
    });
    document.getElementById("btn-logs-open-dir")?.addEventListener("click", async () => {
      const res = await callApi("open_logs_folder");
      if (!res.ok) showToast(res.error || "打开日志目录失败", "error");
    });

    // Settings form events
    const settingsForm = document.getElementById("settings-form");
    if (settingsForm) {
      settingsForm.addEventListener("input", () => setSettingsDirty(true));
      settingsForm.addEventListener("change", () => setSettingsDirty(true));
      settingsForm.addEventListener("submit", (ev) => {
        ev.preventDefault();
        if (state.settingsDirty) handleSaveSettings();
      });
    }

    document.querySelectorAll(".theme-opt").forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = btn.dataset.themeValue === "light" ? "light" : "dark";
        applyTheme(val, false);
        const hiddenInput = document.querySelector('#settings-form input[name="ui_theme"]');
        if (hiddenInput) hiddenInput.value = val;
        setSettingsDirty(true);
      });
    });

    document.getElementById("btn-settings-save")?.addEventListener("click", handleSaveSettings);
    document.getElementById("btn-settings-reset")?.addEventListener("click", handleResetDefaults);
    document.getElementById("btn-settings-discard")?.addEventListener("click", () => {
      if (state.snapshot && state.snapshot.config) {
        populateSettingsForm(state.snapshot.config);
        applyTheme(state.snapshot.config.ui_theme || "dark", false);
        showToast("已放弃未保存的更改", "info", 2000);
      }
    });

    // Modal close events
    document.getElementById("modal-close-btn")?.addEventListener("click", closeModal);
    document.getElementById("modal-root")?.addEventListener("click", (ev) => {
      if (ev.target.id === "modal-root") closeModal();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && state.modalOpen) closeModal();
    });
  }

  /* ========================================================================
     Bridge Lifecycle & Push Channel
     ======================================================================== */

  function setBridgeBanner(visible, text, isDemo = false) {
    const banner = document.getElementById("bridge-banner");
    const textEl = document.getElementById("bridge-banner-text");
    if (!banner || !textEl) return;
    banner.classList.toggle("hidden", !visible);
    banner.classList.toggle("banner-demo", Boolean(isDemo));
    const spinner = banner.querySelector(".spinner-xs");
    if (spinner) spinner.classList.toggle("hidden", Boolean(isDemo));
    textEl.textContent = text;
  }

  function startBackgroundLoops() {
    if (state.pollTimer) window.clearInterval(state.pollTimer);
    if (state.logTimer) window.clearInterval(state.logTimer);
    if (state.tickTimer) window.clearInterval(state.tickTimer);

    // Lightweight 5s fallback poll in addition to push updates
    state.pollTimer = window.setInterval(() => {
      if (state.bridgeReady) fetchSnapshot();
    }, 5000);

    // Refresh live logs every 3s while logs tab is visible
    state.logTimer = window.setInterval(() => {
      if (state.bridgeReady && state.activeView === "logs" && state.activeLogTab === "live") {
        fetchLogs();
      }
    }, 3000);

    // 15s local relative-time refresh (countdowns & "上次同步")
    state.tickTimer = window.setInterval(() => {
      if (state.snapshot) {
        renderHero(state.snapshot);
        renderKpis(state.snapshot);
        const sub = document.getElementById("pool-sync-subtitle");
        if (sub && state.snapshot.last_sync_at) {
          const interval = Math.round(Number((state.snapshot.config && state.snapshot.config.cockpit_sync_interval_sec) || 30));
          const cm = state.snapshot.cockpit_mode || {};
          const isApiMode = cm.mode === "api_gateway";
          const apiNote = isApiMode
            ? ` · ${cm.last_sync_summary || `API 池已自动维护 (${cm.api_member_count ?? 0} 个不降智号)`}`
            : "";
          sub.textContent = `每 ${interval}s 自动同步本地缓存 · 上次同步 ${formatRelativePast(state.snapshot.last_sync_at)}${apiNote}`;
        }
      }
    }, 15000);
  }

  async function onBridgeConnected() {
    if (state.bridgeReady) return;
    state.bridgeReady = true;
    const isDemo = !(window.pywebview && window.pywebview.api) && DEMO_MODE;
    state.demoActive = isDemo;

    if (isDemo) {
      setBridgeBanner(true, "当前为浏览器独立预览模式（?demo=1），显示模拟数据，不会执行真实切号。", true);
    } else {
      setBridgeBanner(false, "");
    }

    await fetchSnapshot();
    await fetchLogs();
    startBackgroundLoops();
  }

  // Expose live push hook for Python backend (window.evaluate_js)
  window.__onBackendSnapshot = function (snapshot) {
    if (!state.bridgeReady && window.pywebview && window.pywebview.api) {
      state.bridgeReady = true;
      setBridgeBanner(false, "");
      startBackgroundLoops();
    }
    applySnapshot(snapshot);
  };

  function init() {
    try {
      const saved = window.localStorage.getItem("codex_autoswitch_theme");
      if (saved === "light" || saved === "dark") {
        applyTheme(saved, false);
      } else {
        applyTheme("dark", false);
      }
    } catch (_) {
      applyTheme("dark", false);
    }

    bindEvents();

    if (window.pywebview && window.pywebview.api) {
      onBridgeConnected();
    } else if (DEMO_MODE) {
      onBridgeConnected();
    } else {
      setBridgeBanner(true, "正在连接 Codex 自动切号助手本地服务…", false);
      window.addEventListener("pywebviewready", () => {
        onBridgeConnected();
      });
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
