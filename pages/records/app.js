"use strict";
(async (T) => {
  const {
    S,
    $,
    h,
    div,
    span,
    fill,
    icon,
    btn,
    ib,
    tag,
    fmt,
    date,
    ms,
    bytes,
    stringify,
    stateNames,
    flagNames,
    profiles,
    modes,
    status,
    owner,
    select,
    field,
    empty,
    info,
    notify,
    fail,
    safe,
    download,
    modal,
    confirmAction,
    get,
    post,
    pref,
  } = T;
  const views = {
    records: ["调用记录", "list-filter"],
    overview: ["总览", "layout-dashboard"],
    plugins: ["插件分析", "blocks"],
    models: ["模型分析", "cpu"],
    tools: ["工具分析", "wrench"],
    issues: ["异常中心", "triangle-alert"],
    settings: ["存储与配置", "settings-2"],
  };
  let bridgeTheme = "",
    manualTheme = pref("theme") || "auto",
    revision = 0,
    refreshing = false,
    filterOpen = false,
    visibleQuery = null;
  const media = matchMedia("(prefers-color-scheme: dark)");
  const setTheme = (theme) => {
    if (theme) bridgeTheme = typeof theme === "string" ? theme : theme.dark ? "dark" : "light";
    if (!["auto", "light", "dark"].includes(manualTheme)) manualTheme = "auto";
    document.documentElement.dataset.theme =
      manualTheme === "auto" ? bridgeTheme || (media.matches ? "dark" : "light") : manualTheme;
    document.documentElement.style.colorScheme = document.documentElement.dataset.theme;
  };
  const toggleTheme = () => {
    manualTheme = { auto: "light", light: "dark", dark: "auto" }[manualTheme] || "auto";
    pref("theme", manualTheme);
    setTheme();
    chrome();
    notify("主题已切换为" + { auto: "跟随系统", dark: "深色", light: "浅色" }[manualTheme]);
  };
  const clean = (filters) =>
    Object.fromEntries(Object.entries(filters).filter(([, v]) => v !== undefined && v !== null && v !== ""));
  function chrome() {
    const [title] = views[S.view];
    document.title = title + " · LLM Trace";
    const compact = S.compact ?? pref("compact") === "1";
    $("shell").classList.toggle("compact", compact);
    const pulseLogo = span("logo", icon("activity", 23));
    fill(
      $("brand"),
      pulseLogo,
      div("branding", h("b", {}, "LLM Trace"), span("brand-version", "AstrBot  /  v2.3")),
    );
    const navEntries = Object.entries(views);
    const link = ([key, [label, ic]]) =>
      btn(span("nav-text", label), () => navigate(key), ic, "nav-btn" + (key === S.view ? " current" : ""), {
        title: label,
        "aria-label": label,
        "aria-current": key === S.view ? "page" : null,
        "data-view": key,
      });
    fill(
      $("nav"),
      [
        ["追踪", [0, 1]],
        ["分析", [3, 2, 4, 5]],
        ["管理", [6]],
      ].map(([caption, items]) =>
        div(
          "nav-group",
          span("nav-caption", caption),
          items.map((i) => link(navEntries[i])),
        ),
      ),
    );
    const c = S.cfg;
    const known = typeof c.enabled === "boolean";
    const enabled = c.enabled === true;
    const size = c.storage?.storage_bytes;
    const room = Number(c.max_disk_mb) > 0 ? c.max_disk_mb * 1048576 : 0;
    fill(
      $("sidebarInfo"),
      btn(
        [
          div("between", span("inline", icon("hard-drive", 15), "存储占用"), icon("chevron-right", 14)),
          h("strong", {}, bytes(size)),
          room && size != null
            ? h("progress", { max: room, value: Math.min(room, size), "aria-label": "容量目标使用占比" })
            : null,
          span(
            "muted small",
            known
              ? (profiles[c.capture_profile] || "完整") + "采集 · " + (modes[c.attribution_mode] || "追踪")
              : "配置未读取",
          ),
        ],
        () => navigate("settings"),
        "",
        "side-note",
      ),
      btn(
        span("nav-text", "收起侧栏"),
        () => {
          S.compact = !compact;
          pref("compact", compact ? "0" : "1");
          chrome();
        },
        "panel-left",
        "collapse ghost",
        { title: compact ? "展开侧栏" : "收起侧栏", "aria-label": compact ? "展开侧栏" : "收起侧栏" },
      ),
    );
    const primaryNav = ["records", "overview", "models"];
    const navLabel = primaryNav.includes(S.view) ? "更多" : views[S.view][0];
    fill(
      $("mobileNav"),
      div(
        "mobile-jumps",
        primaryNav.map((key) =>
          btn(
            { records: "记录", overview: "总览", models: "模型" }[key],
            () => navigate(key),
            views[key][1],
            S.view === key ? "accent" : "ghost",
            { "aria-current": S.view === key ? "page" : null, "aria-label": views[key][0] },
          ),
        ),
      ),
      h(
        "label",
        { class: "mobile-more " + (navLabel !== "更多" ? "current" : "") },
        icon("menu", 15),
        span("", navLabel),
        icon("chevron-down", 13),
        select("切换页面", Object.fromEntries(navEntries.map(([k, [name]]) => [k, name])), S.view, (e) => {
          const target = e.target.value;
          e.target.value = S.view;
          navigate(target);
        }),
      ),
    );
    const titleInfo = S.view === "records" ? span("total", fmt(S.total)) : null;
    const liveCount = S.live?.pending?.length || 0;
    const subtitle = {
      records: "查看输入、回复与插件改动",
      overview: "模型请求与对话追踪",
      plugins: "区分请求发起方与内容修改来源",
      models: S.conversationView ? "对话追踪记录 · 按对话统计" : "原生请求 · 每次上游尝试计一次",
      tools: "查看工具清单、实际调用与耗时",
      issues: "对话异常、模型报错与管理员通知",
      settings: "采集、隐私、计价与保留策略",
    }[S.view];
    const pause = safe(async (e) => {
      const button = e.currentTarget;
      if (S.view === "settings" && $("settingsForm")?.dataset.dirty === "1")
        throw Error("请先保存或放弃设置中的更改");
      button.disabled = true;
      try {
        const data = await post("config/runtime", { enabled: !enabled });
        Object.assign(S.cfg, data);
        if (S.view === "settings") T.settingsPage();
        chrome();
        notify(data.enabled ? "已恢复记录" : "已暂停记录，宿主的原生统计仍会继续");
      } finally {
        button.disabled = false;
      }
    });
    fill(
      $("header"),
      div(
        "page-heading",
        div("row title-row", span("mobile-brand", icon("activity", 19)), h("h1", {}, title), titleInfo),
        span("header-context", subtitle),
      ),
      div(
        "header-actions",
        liveCount > 0 &&
          btn(
            [span("pulse"), fmt(liveCount) + " 运行中"],
            () => navigate("overview"),
            "",
            "live-link slim ghost",
          ),
        btn(
          [span("dot"), !known ? "未连接" : enabled ? "记录中" : "已暂停"],
          known ? pause : () => navigate("settings"),
          "",
          "record-switch " + (enabled ? "on" : "off"),
          {
            title: !known ? "重新读取设置" : enabled ? "暂停采集新记录" : "恢复记录",
            "aria-pressed": known ? String(enabled) : null,
            "aria-label": !known
              ? "采集状态未知，重新读取设置"
              : enabled
                ? "记录中，点击暂停采集"
                : "已暂停，点击恢复采集",
          },
        ),
        div(
          "action-group",
          btn(
            span("auto-label", S.auto ? "15 秒" : "自动刷新"),
            () => {
              S.auto = !S.auto;
              chrome();
              notify(S.auto ? "每 15 秒刷新，查看详情或编辑配置时暂停" : "已关闭自动刷新");
            },
            S.auto ? "pause" : "play",
            S.auto ? "auto-refresh accent" : "auto-refresh ghost",
            {
              "aria-pressed": String(S.auto),
              title: S.auto ? "停止自动刷新" : "每 15 秒刷新",
              "aria-label": S.auto ? "停止自动刷新" : "每 15 秒刷新",
            },
          ),
          ib("刷新", () => refresh(), "refresh-cw", "ghost", { id: "refreshNow" }),
          ib(
            "主题 · " + { auto: "跟随系统", light: "浅色", dark: "深色" }[manualTheme],
            toggleTheme,
            { auto: "monitor", light: "sun", dark: "moon" }[manualTheme],
            "ghost",
          ),
        ),
      ),
    );
    $("shell").dataset.page = S.view;
    $("shell").dataset.modelMode = S.conversationView ? "conversation" : "native";
    const alerts = [];
    if (S.live?.writer?.failures) alerts.push("发现写入失败，请检查存储与配置");
    if (S.live?.index_error) alerts.push("历史分析索引构建异常");
    if (!known) alerts.push("未读取到采集配置，请在存储与配置中重试");
    if (c.enabled === false) alerts.push("已暂停新记录采集，模型请求统计和已启用的通知独立运行");
    if (c.capture_profile && c.capture_profile !== "full")
      alerts.push("当前为" + profiles[c.capture_profile] + "模式，部分详情可能被裁剪");
    if (c.capture_input === false || c.capture_output === false) alerts.push("部分采集项已关闭");
    if (c.debug_active && c.debug_until > Date.now() / 1000)
      alerts.push("限时调试至 " + date(c.debug_until, true));
    fill($("banner"), alerts.length ? info(alerts.join(" · "), "warn") : null);
  }
  const refreshLive = safe(async () => {
    const ticket = revision,
      data = await get("live");
    if (ticket !== revision || S.view !== "overview") return;
    const old = S.live?.pending?.length;
    S.live = data;
    T.paintLive();
    if (old !== data.pending?.length) chrome();
  });
  const updateSettings = async (data) => {
    S.cfg = await post("settings", data);
    S.live = S.cfg.live;
    chrome();
    if (S.view === "settings") T.settingsPage();
  };
  function reportBusy(busy) {
    refreshing = busy;
    $("content").setAttribute("aria-busy", String(busy));
    $("shell").classList.toggle("is-loading", busy);
  }
  function loadingPanel() {
    return h(
      "div",
      { class: "loading-panel", role: "status", "aria-label": "正在载入" },
      div("skeleton toolbar-skeleton"),
      div(
        "cards",
        [1, 2, 3, 4].map(() => div("skeleton tile-skeleton")),
      ),
      div("skeleton canvas-skeleton"),
    );
  }
  function jumpTop() {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
    $("content").focus({ preventScroll: true });
  }
  function navigate(view, keep = false) {
    if (!Object.hasOwn(views, view)) return;
    if (S.view === "settings" && $("settingsForm")?.dataset.dirty === "1") {
      confirmAction(
        "设置尚未保存",
        "离开当前页面将放弃尚未保存的修改。",
        "放弃并离开",
        () => {
          delete $("settingsForm").dataset.dirty;
          navigate(view, keep);
        },
        false,
      );
      return;
    }
    if (view !== "models" || S.view !== "models") S.conversationView = false;
    S.view = view;
    $("notices").querySelectorAll(".notice:not(.bad)").forEach((el) => el.remove());
    window.scrollTo(0, 0);
    markVisible(null);
    fill($("content"), loadingPanel());
    chrome();
    refresh(false, keep);
  }
  function gotoRecords(filters = {}) {
    S.filters = { sort: "ts_desc", ...clean(filters) };
    S.page = 1;
    S.selected.clear();
    filterOpen = false;
    navigate("records");
  }
  function markVisible(query) {
    visibleQuery = query;
    fill($("refreshState"));
  }
  function failPage(error, query, retry) {
    const details = h(
      "details",
      { class: "load-details" },
      h("summary", {}, "技术详情"),
      h("p", {}, error?.message || String(error)),
    );
    const again = btn("重试", retry, "refresh-cw", "slim primary");
    if (query && query === visibleQuery) {
      fill(
        $("refreshState"),
        div(
          "stale-panel",
          div(
            "between wrap",
            span("inline", icon("triangle-alert"), "刷新失败，仍显示上次成功读取的结果。"),
            again,
          ),
          details,
        ),
      );
      return;
    }
    markVisible(null);
    fill(
      $("content"),
      div(
        "panel load-failure",
        empty(
          "暂时无法读取" + views[S.view][0],
          div(
            "stack",
            h("p", {}, "请检查 AstrBot 连接后重试，当前查询条件已保留。"),
            div(
              "row wrap",
              again,
              S.view !== "records" && btn("返回调用记录", () => navigate("records"), "arrow-left", "slim"),
            ),
            details,
          ),
          "circle-alert",
        ),
      ),
    );
    chrome();
  }
  async function refresh(quiet = false, keep = false) {
    if (quiet && refreshing) return;
    if (S.view === "records") return loadList(S.page, quiet);
    if (S.view === "settings" && $("settingsForm")?.dataset.dirty === "1") {
      if (quiet) return;
      return confirmAction(
        "重新读取设置",
        "未保存的更改会被放弃。",
        "刷新",
        () => {
          delete $("settingsForm").dataset.dirty;
          refresh();
        },
        false,
      );
    }
    const ticket = ++revision;
    const isNative = S.view === "models" && !S.conversationView;
    const isAlert = S.view === "issues" && !!S.issueTab && S.issueTab !== "trace";
    const query = isNative
      ? T.requests.requestParams(keep || (quiet && S.native?.page > 1))
      : isAlert ? { tab: S.issueTab, window: S.alertWindow || "7d" } : { window: S.window, model: S.model };
    const signature = JSON.stringify([S.view, isNative, clean(query)]);
    reportBusy(true);
    try {
      if (isAlert) {
        const [current, preview] = await Promise.all([
          get("alerts", query.tab === "live" ? { overview: "1" } : {}),
          query.tab === "preview" ? get("alerts/preview", { window: query.window }) : null,
        ]);
        if (ticket !== revision) return;
        T.alerts.render(current, preview);
      } else if (S.view === "settings") {
        const config = await get("settings");
        if (ticket !== revision) return;
        S.cfg = config;
        S.live = config.live;
        T.settingsPage();
      } else {
        if (isNative) {
          const data = await get("requests", query);
          if (ticket !== revision) return;
          if (data.available && data.page > 1 && !data.items.length) return refresh(false, false);
          S.native = data;
          S.requestQuery = query;
          T.requests.render();
          markVisible(signature);
          chrome();
          return;
        }
        const params = query;
        const [data, native] = await Promise.all([
          get("analysis", params),
          ["overview", "plugins"].includes(S.view)
            ? get("requests", { ...params, page_size: 1 }).catch(() => null)
            : Promise.resolve(null),
        ]);
        if (ticket === revision && native !== null) S.native = native;
        else if (ticket === revision && ["overview", "plugins"].includes(S.view)) S.native = null;
        if (ticket !== revision) return;
        S.data = data;
        S.live = data.live;
        if (!S.model || !S.modelNames) S.modelNames = data.models.map((x) => x.name);
        T.analysisPage();
      }
      markVisible(signature);
      chrome();
    } catch (e) {
      if (ticket === revision) failPage(e, signature, () => refresh(false, true));
    } finally {
      if (ticket === revision) reportBusy(false);
    }
  }
  function setFilters(filters) {
    S.filters = clean(filters);
    S.selected.clear();
    S.page = 1;
    loadList(1);
  }
  function localInput(ts) {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  }
  const filterLabels = {
    keyword: "关键词",
    model: "模型",
    plugin: "插件",
    umo: "会话",
    umo_exact: "指定会话",
    event_id: "事件 / 记录",
    has_output: "有输出",
    has_tools: "工具调用",
    has_changes: "有修改",
    pinned: "收藏",
    truncated: "截断",
    issues: "异常提示",
    status: "状态",
    tool: "调用工具",
    flag: "提示类型",
    exposed: "暴露工具",
    start_ts: "从",
    end_ts: "至",
    min_duration: "最低耗时",
    day: "日期",
  };
  const sortLabels = {
    ts_desc: "最新优先",
    ts_asc: "最早优先",
    duration_desc: "耗时最高",
    tokens_desc: "Token 最多",
    size_desc: "输入最长",
  };
  function filtersPanel() {
    const f = S.filters;
    const form = h("form", {
      class: "filters",
      id: "filters",
      onsubmit: (e) => {
        e.preventDefault();
        const values = Object.fromEntries(new FormData(form));
        for (const k of Object.keys(values)) values[k] = values[k].trim();
        for (const key of ["start_ts", "end_ts"]) {
          if (values[key] === localInput(f[key]) && f[key] != null) values[key] = f[key];
          else if (values[key])
            values[key] = new Date(values[key]).getTime() / 1000 + (key === "end_ts" ? 0.999999 : 0);
        }
        if (values.start_ts && values.end_ts && values.start_ts > values.end_ts) {
          notify("结束时间须晚于开始时间", "bad");
          return;
        }
        setFilters({
          ...values,
          ...Object.fromEntries(["umo_exact", "exposed", "day"].filter((k) => f[k]).map((k) => [k, f[k]])),
        });
      },
    });
    const input = (name, ph = "", type = "text", attrs = {}) =>
      h("input", {
        name,
        type,
        placeholder: ph,
        "aria-label": filterLabels[name],
        value: type === "datetime-local" ? localInput(f[name]) : (f[name] ?? ""),
        ...attrs,
      });
    const fieldSelect = (name, options) =>
      field(
        filterLabels[name],
        select(filterLabels[name], { "": "全部", ...options }, String(f[name] ?? ""), null, { name }),
      );
    const more = div(
      "more-filters",
      field("会话或发送者", input("umo", "模糊匹配")),
      field("插件全名", input("plugin", "精确匹配")),
      field("模型", input("model", "精确匹配")),
      field("工具调用", input("tool", "完整工具名")),
      field("事件或记录 ID", input("event_id")),
      field("最低耗时（ms）", input("min_duration", "", "number", { min: 0 })),
      field("开始时间", input("start_ts", "", "datetime-local", { step: 1 })),
      field("结束时间", input("end_ts", "", "datetime-local", { step: 1 })),
      fieldSelect("status", stateNames),
      fieldSelect("flag", flagNames),
      ...["has_output", "has_tools", "has_changes", "pinned", "truncated", "issues"].map((name) =>
        fieldSelect(name, { true: "是", false: "否" }),
      ),
    );
    more.hidden = !filterOpen;
    const active = Object.entries(f).filter(([k]) => k !== "sort");
    more.id = "advancedFilters";
    const apply = h("button", { type: "submit", class: "primary slim" }, icon("check", 15), "应用筛选");
    more.append(
      div(
        "advanced-actions",
        btn("清空条件", () => setFilters({ sort: f.sort || "ts_desc" }), "rotate-ccw", "ghost slim"),
        apply,
      ),
    );
    const showFilters = btn(
      "筛选" + (active.length ? " · " + active.length : ""),
      () => {
        filterOpen = !filterOpen;
        more.hidden = !filterOpen;
        showFilters.setAttribute("aria-expanded", String(filterOpen));
        showFilters.classList.toggle("accent", filterOpen);
      },
      "sliders-horizontal",
      filterOpen ? "accent" : "",
      { "aria-expanded": String(filterOpen), "aria-controls": "advancedFilters" },
    );
    const chips = div(
      "row wrap chips",
      active.map(([key, value]) => {
        const label = key.endsWith("_ts")
          ? date(value, true)
          : key === "status"
            ? stateNames[value] || value
            : key === "flag"
              ? flagNames[value] || value
              : String(value) === "true"
                ? "是"
                : String(value) === "false"
                  ? "否"
                  : String(value);
        return btn(
          [filterLabels[key] || key, " · ", label, icon("x", 13)],
          () => {
            const next = { ...f };
            delete next[key];
            setFilters(next);
          },
          "",
          "chip",
          { title: "移除这一项" },
        );
      }),
      active.length ? btn("全部重置", () => setFilters({ sort: "ts_desc" }), "", "ghost slim") : null,
    );
    const search = input("keyword", "搜索输入、回复摘要、插件、会话或 ID", "search", {
      id: "query",
      title: "检索索引摘要，详情内可搜索完整记录",
    });
    form.append(
      div(
        "filter-line",
        div("search", icon("search", 17), search, h("kbd", { class: "search-key", title: "快捷键" }, "/")),
        h("button", { type: "submit", class: "primary" }, "查询"),
        showFilters,
        select("排序", sortLabels, f.sort || "ts_desc", () => form.requestSubmit(), { name: "sort" }),
        btn("导出", exportModal, "download", "", { disabled: !S.total && !S.selected.size }),
      ),
      more,
      chips,
    );
    return form;
  }
  function selectRow(id, enabled) {
    if (enabled) S.selected.add(id);
    else S.selected.delete(id);
    selectBar();
  }
  function selectBar() {
    const bar = $("selectBar");
    if (!bar) return;
    const n = S.rows.filter((r) => S.selected.has(r.id)).length;
    const all = h("input", {
      type: "checkbox",
      "aria-label": "选择当前页",
      checked: n === S.rows.length && n > 0,
      disabled: !S.rows.length,
      onchange: (e) => {
        for (const r of S.rows) e.target.checked ? S.selected.add(r.id) : S.selected.delete(r.id);
        document.querySelectorAll(".row-check").forEach((el) => (el.checked = e.target.checked));
        selectBar();
      },
    });
    all.indeterminate = n > 0 && n < S.rows.length;
    const quick = (key, label, ic) => {
      const on = String(S.filters[key]) === "true";
      return btn(
        label,
        () => {
          const filters = { ...S.filters };
          if (on) delete filters[key];
          else filters[key] = true;
          setFilters(filters);
        },
        ic,
        "quick slim" + (on ? " accent" : ""),
        { "aria-pressed": String(on) },
      );
    };
    const selection = S.selected.size;
    const view = (k, ic, label) =>
      ib(
        label,
        () => {
          S.density = k;
          pref("density", k);
          $("list").dataset.density = k;
          selectBar();
        },
        ic,
        k === S.density ? "selected" : "ghost",
        { "aria-pressed": String(k === S.density) },
      );
    fill(
      bar,
      div(
        "row batch-count",
        h("label", { class: "check" }, all, "本页"),
        span("muted small", "共 " + fmt(S.total) + " 条"),
        selection
          ? [
              tag("已选 " + fmt(selection), "info"),
              btn(
                "取消选择",
                () => {
                  S.selected.clear();
                  redrawList();
                },
                "",
                "ghost slim",
              ),
              btn("删除所选", () => removeSelection(), "trash-2", "slim danger-text"),
            ]
          : null,
      ),
      div(
        "record-quick",
        div(
          "quick-filters",
          quick("pinned", "收藏", "star"),
          quick("issues", "有提示", "triangle-alert"),
          quick("has_tools", "有工具", "wrench"),
          quick("truncated", "已截断", "file-text"),
        ),
        h(
          "div",
          { class: "layout-choice", role: "group", "aria-label": "记录排列" },
          view("compare", "columns-2", "输入回复对照"),
          view("rows", "rows-3", "输入回复分行"),
        ),
      ),
    );
  }
  function renderRow(r) {
    const c = r.counts || {},
      p = r.provider || {},
      s = r.session || {};
    const open = (key = "summary", name = "") => T.detail(r.id, key, name);
    const name = s.sender_name || s.umo || "未标记会话";
    const pin = ib(
      r.pinned ? "取消收藏" : "收藏记录",
      safe(async () => {
        const result = await post("records/mark", { id: r.id, pinned: !r.pinned, note: r.note || "" });
        Object.assign(r, result);
        if (S.filters.pinned != null) await loadList(S.page);
        else redrawList();
        notify(result.pinned ? "已收藏，策略清理将跳过此条" : "已取消收藏");
      }),
      "star",
      r.pinned ? "pinned" : "ghost",
      { "aria-pressed": String(!!r.pinned) },
    );
    const check = h("input", {
      type: "checkbox",
      class: "row-check",
      checked: S.selected.has(r.id),
      "aria-label": "选择 " + r.id,
      onchange: (e) => selectRow(r.id, e.target.checked),
    });
    const previews = btn(
      [
        div(
          "preview-line",
          span("in-label", icon("arrow-up", 14), "输入"),
          span("preview", r.prompt_preview || "未采集文本或输入为空"),
        ),
        div(
          "preview-line",
          span("out-label", icon("arrow-down", 14), "回复"),
          span("preview", r.output_preview || "未捕获文本回复"),
        ),
      ],
      () => open(),
      "",
      "previews",
      { title: "查看完整输入、输出及调用详情" },
    );
    const flags = (r.flags || []).filter((f) => f !== r.status && f !== "truncated");
    const tags = [...new Set(r.plugins || [])];
    const names = tags.map((n) => owner(n, () => open("changes", n)));
    const owned = div(
      "ownership",
      btn(
        ["插件归属", span("counter", tags.length)],
        () => open("changes"),
        "blocks",
        "ownership-label ghost slim",
      ),
      div("owners", names.length ? names : span("small muted", "未识别到修改来源")),
    );
    const head = div(
      "record-top",
      check,
      h("time", { class: "time", title: date(r.ts) }, date(r.ts, true)),
      status(r.status),
      r.truncated && tag("有截断", "warn"),
      btn([span("model-name", p.model || p.id || "未识别模型")], () => open("usage"), "cpu", "model-pill", {
        title: "查看用量 · " + (p.id || "未提供服务商"),
      }),
      s.umo
        ? btn(
            span("session-name", name),
            () => setFilters({ ...S.filters, umo_exact: s.umo, umo: undefined }),
            "messages-square",
            "session-link",
            { title: "筛选此会话 · " + s.umo },
          )
        : span("session-name", name),
      div(
        "record-tools",
        r.note && ib("有备注", () => open(), "message-square-text", "accent"),
        pin,
        btn("详情", () => open(), "chevron-right", "slim detail-link", { "aria-label": "查看详情 " + r.id }),
      ),
    );
    const line = div(
      "record-numbers",
      span("metric", icon("clock-3", 14), ms(r.duration_ms)),
      btn(fmt(r.usage?.total_tokens) + " Token", () => open("usage"), "binary", "slim ghost"),
      btn(fmt(c.messages) + " 历史", () => open("history"), "messages-square", "slim ghost"),
      btn(fmt(c.tools) + " 工具", () => open("turns"), "wrench", "slim ghost"),
      btn(fmt(c.changes) + " 改动", () => open("changes"), "git-compare-arrows", "slim ghost"),
      r.delivered && tag("有发送通知", "ok"),
      flags.map((f) => tag(flagNames[f] || f, "warn")),
      span("small muted push row-bytes", bytes(r.raw_bytes)),
    );
    return h(
      "article",
      { class: "record", "data-status": r.status, id: "row-" + r.id },
      head,
      previews,
      line,
      owned,
    );
  }
  function pager() {
    const total = Math.max(1, Math.ceil(S.total / S.per));
    function to(n) {
      if (Number.isInteger(n) && n >= 1 && n <= total && n !== S.page)
        loadList(n).then((ok) => {
          if (ok) window.scrollTo(0, 0);
        });
    }
    const jump = h("input", {
      type: "number",
      class: "page-input",
      value: S.page,
      min: 1,
      max: total,
      "aria-label": "跳至页码",
      onchange: (e) => to(Number(e.target.value)),
    });
    return div(
      "pager",
      select(
        "每页条数",
        { 10: "10 条 / 页", 20: "20 条 / 页", 50: "50 条 / 页", 100: "100 条 / 页" },
        String(S.per),
        (e) => {
          S.per = Number(e.target.value);
          pref("per", S.per);
          loadList(1);
        },
      ),
      div(
        "row",
        ib("首页", () => to(1), "chevrons-left", "", { disabled: S.page <= 1 }),
        ib("上一页", () => to(S.page - 1), "chevron-left", "", { disabled: S.page <= 1 }),
        jump,
        span("muted", " / " + total),
        ib("下一页", () => to(S.page + 1), "chevron-right", "", { disabled: S.page >= total }),
        ib("末页", () => to(total), "chevrons-right", "", { disabled: S.page >= total }),
      ),
    );
  }
  function redrawList() {
    if (!$("list") || S.view !== "records") return;
    $("list").dataset.density = S.density;
    fill(
      $("list"),
      S.rows.length
        ? S.rows.map(renderRow)
        : empty(
            "没有匹配的调用记录",
            Object.keys(S.filters).some((k) => k !== "sort")
              ? btn("清除筛选", () => setFilters({ sort: "ts_desc" }), "filter")
              : span("muted", "收到新的模型调用后，记录将在这里显示。"),
          ),
    );
    selectBar();
  }
  async function loadList(page = S.page, quiet = false) {
    const ticket = ++revision;
    const query = { ...S.filters, page, page_size: S.per };
    const signature = JSON.stringify(["records", query]);
    reportBusy(true);
    try {
      const [data, live] = await Promise.all([get("records", query), get("live").catch(() => S.live)]);
      if (ticket !== revision) return false;
      if (!data.items.length && data.total && page > 1) return await loadList(Math.ceil(data.total / S.per));
      S.visibleFilters = { ...S.filters };
      S.rows = data.items;
      S.total = data.total;
      S.page = page;
      S.live = live;
      if (quiet && $("list")) {
        redrawList();
        const pg = document.querySelector(".pager");
        if (pg) pg.replaceWith(pager());
      } else {
        fill(
          $("content"),
          filtersPanel(),
          h("div", { id: "selectBar", class: "select-bar" }),
          h("div", { id: "list" }),
          pager(),
        );
        redrawList();
      }
      markVisible(signature);
      chrome();
      return true;
    } catch (e) {
      if (ticket === revision) failPage(e, signature, () => loadList(page));
      return false;
    } finally {
      if (ticket === revision) reportBusy(false);
    }
  }
  function removeSelection() {
    const ids = [...S.selected];
    if (!ids.length) return;
    if (ids.length > 1000) {
      notify("一次最多删除 1,000 条，请减少选择。", "bad");
      return;
    }
    confirmAction(
      "删除选中的 " + ids.length + " 条记录",
      "包含跨页选择和选中的收藏记录。删除后无法恢复。",
      "确认删除",
      async () => {
        const result = await post("records/delete", { ids });
        S.selected.clear();
        await loadList(S.page);
        setTimeout(() => notify("已删除 " + result.deleted + " 条记录"), 0);
      },
    );
  }
  function exportModal() {
    const filters = { ...S.visibleFilters },
      selected = [...S.selected],
      displayed = S.rows.map((r) => r.id);
    const choices = {
      filtered: "当前筛选结果 · " + fmt(S.total) + " 条",
      page: "当前页 · " + S.rows.length + " 条",
    };
    if (S.selected.size) choices.selected = "勾选记录 · " + S.selected.size + " 条";
    const scope = select("导出范围", choices, S.selected.size ? "selected" : "filtered");
    const format = select("文件格式", { json: "JSON 文档", jsonl: "JSONL 逐行记录" }, "json");
    const redacted = h("input", { type: "checkbox" });
    const progress = div("muted small");
    let stopped = false;
    const start = btn(
      "导出文件",
      safe(async () => {
        start.disabled = true;
        const mask = redacted.checked,
          jsonl = format.value === "jsonl";
        const kind = scope.value;
        try {
          fill(progress, "正在固定导出范围…");
          const ids =
            kind === "selected"
              ? selected
              : kind === "page"
                ? displayed
                : (await get("records/selection", filters)).ids;
          if (!ids?.length) throw Error("没有可导出的记录");
          const chunks = [];
          const name = "llm-trace-" + Date.now() + (mask ? "-masked" : "") + "." + (jsonl ? "jsonl" : "json");
          if (!jsonl)
            chunks.push('{"exported_at":' + Date.now() / 1000 + ',"count":' + ids.length + ',"items":[');
          let offset = 0;
          for (let i = 0; i < ids.length; i += 12) {
            if (stopped) return;
            const batch = ids.slice(i, i + 12);
            const out = await post("records/batch", { ids: batch, redacted: mask });
            if (!out.items || out.items.length !== batch.length)
              throw Error("部分记录已被移除，请刷新后重新导出。");
            if (stopped) return;
            const text = out.items.map((item) => JSON.stringify(item)).join(jsonl ? "\n" : ",");
            chunks.push(new Blob([(!jsonl && offset ? "," : "") + text + (jsonl ? "\n" : "")]));
            offset += out.items.length;
            fill(progress, "已读取 " + offset + " / " + ids.length + " 条");
          }
          if (!jsonl) chunks.push("]}");
          download(name, chunks, jsonl);
          dlg.close();
          notify("已生成 " + offset + " 条记录的导出文件");
        } finally {
          start.disabled = false;
        }
      }),
      "download",
      "primary",
    );
    const dlg = modal(
      "导出调用记录",
      div(
        "stack",
        field("导出范围", scope),
        field("文件格式", format),
        h("label", { class: "check" }, redacted, "脱敏导出"),
        info(
          "完整导出包含已采集的记录和备注。脱敏导出会遮盖身份字段、常见凭据、调用参数，移除备注和附加原始对象。分享前请复核正文。",
        ),
        progress,
      ),
      [btn("取消", () => dlg.close()), start],
    );
    dlg.addEventListener(
      "close",
      () => {
        stopped = true;
      },
      { once: true },
    );
  }
  Object.assign(T, { navigate, gotoRecords, loadList, refresh, refreshLive, updateSettings });
  S.redrawList = redrawList;
  const up = ib("返回顶部", jumpTop, "arrow-up", "to-top", { hidden: true });
  document.body.append(up);
  window.addEventListener(
    "scroll",
    () => {
      up.hidden = window.scrollY < Math.max(420, window.innerHeight * 0.7);
    },
    { passive: true },
  );
  S.density = pref("density") === "rows" ? "rows" : "compare";
  const per = Number(pref("per"));
  if ([10, 20, 50, 100].includes(per)) S.per = per;
  setTheme();
  media.addEventListener?.("change", () => setTheme());
  document.addEventListener("keydown", (e) => {
    if (
      e.key === "/" &&
      !e.target.matches("input,textarea,select") &&
      !$("detail").open &&
      !$("prompt").open &&
      $("query")
    ) {
      e.preventDefault();
      $("query").focus();
    }
  });
  try {
    await T.connect(setTheme);
    S.cfg = await get("settings");
    S.live = S.cfg.live;
  } catch (e) {
    fail(e);
  }
  chrome();
  await refresh();
  setInterval(() => {
    if (document.hidden || $("detail").open || $("prompt").open || refreshing) return;
    if (S.view === "overview") refreshLive();
  }, 5000);
  setInterval(() => {
    if (
      !S.auto ||
      document.hidden ||
      $("detail").open ||
      $("prompt").open ||
      S.view === "settings" ||
      (S.view === "issues" && S.issueTab === "preview") ||
      document.activeElement?.matches("input,textarea,select") ||
      (S.view === "records" && S.selected.size)
    )
      return;
    refresh(true);
  }, 15000);
})(Trace);
