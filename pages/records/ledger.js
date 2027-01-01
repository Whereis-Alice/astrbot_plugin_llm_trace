"use strict";
// 上游调用的统计完全基于原生请求主键。对话记录另列，避免把多轮、重试或插件请求压成一次。
((T) => {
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
    pct,
    price,
    owner,
    select,
    field,
    empty,
    panel,
    info,
    kv,
    notify,
    safe,
    modal,
    download,
    get,
  } = T;
  const windows = {
    today: "今天",
    "24h": "24 小时",
    "3d": "3 天",
    "7d": "7 天",
    "30d": "30 天",
    all: "全部",
    custom: "自定义",
  };
  const labels = { model: "模型", scope: "范围", provider: "服务商", caller: "发起插件", status: "状态" };
  const names = {
    completed: "已完成",
    error: "错误",
    aborted: "已中断",
    other: "其他",
    plugin: "插件发起",
    unassigned: "未标注发起方",
  };
  const tabs = {
    models: "按模型",
    callers: "按发起插件",
    providers: "按服务商",
    pairs: "插件 × 模型",
    rows: "逐次明细",
  };
  const num = (k) => (r) => fmt(r[k]);
  const dur = (k) => (r) => ms(r[k]);
  const amount = (r) => (r.priced ? price(r.cost, S.native.currency) : "未计价");
  function priceMode(r) {
    if (r.pricing_mode === "per_call")
      return r.billable ? (r.unit_price === 0 ? "按次 · 免费" : "按次") : "按次 · 未收费";
    if (r.pricing_mode === "tokens") return r.cost == null ? "Token · 缺用量" : "按 Token";
    return r.pricing_mode === "invalid" ? "价格待修正" : "未设价格";
  }
  const link = (text, fn) => btn(text, fn, "", "link");
  const q = { window: "7d", page: 1, page_size: 30 };
  // 这里仅存逐次统计的分组。对话用量由另一套数据和页面渲染，不写入分组状态。
  let active = "models";
  const group = (key) => (Object.hasOwn(tabs, key) ? key : "models");
  function switchToTraces() {
    S.conversationView = true;
    T.refresh();
  }
  const counts = [
    ["请求次数", num("calls"), "calls"],
    ["完成", num("completed"), "completed"],
    ["错误", num("error"), "error"],
    ["中断", num("aborted"), "aborted"],
    ["完成率", (r) => pct(r.completed, r.calls)],
  ];
  const more = [
    ["已报用量", num("known"), "known"],
    ["输入", num("input"), "input"],
    ["缓存命中", num("cache"), "cache"],
    ["输出", num("output"), "output"],
    ["Token 合计", num("tokens"), "tokens"],
    ["已计价请求", num("priced"), "priced"],
    ["按次匹配", num("per_call_matched"), "per_call_matched"],
    ["按次计费数", num("per_call_billed"), "per_call_billed"],
    [
      "按次小计",
      (r) => (r.per_call_matched ? price(r.per_call_cost, S.native.currency) : "—"),
      "per_call_cost",
    ],
    ["Token 计价数", num("token_priced"), "token_priced"],
    ["Token 小计", (r) => (r.token_priced ? price(r.token_cost, S.native.currency) : "—"), "token_cost"],
    ["估算费用", amount, "cost"],
    ["平均耗时", dur("avg_ms"), "avg_ms"],
    ["首 Token 中位数", dur("first_ms"), "first_ms"],
    ["P50", dur("p50"), "p50"],
    ["P95", dur("p95"), "p95"],
    ["P99", dur("p99"), "p99"],
    ["最长耗时", dur("max_ms"), "max_ms"],
    ["最近一次", (r) => date(r.last_ts, true), "last_ts"],
  ];
  let drillFrom = null;
  const pin = (d = S.native) => ({ anchor: d.anchor, through_id: d.through_id });
  function move(updates = {}, tab = active, keep = false) {
    const nativeView = S.view === "models" && !S.conversationView;
    if (tab === "rows" && active !== "rows" && nativeView && keep && S.native?.available) {
      drillFrom = { tab: active, values: { ...q, ...pin() }, top: window.scrollY };
    } else if (tab !== "rows" || !nativeView || !keep) drillFrom = null;
    if (keep && S.native?.available) Object.assign(q, pin());
    else {
      delete q.anchor;
      delete q.through_id;
    }
    if (S.view !== "models") {
      for (const k of Object.keys(labels)) delete q[k];
      q.window = S.window;
      delete q.start_ts;
      delete q.end_ts;
      if (S.model) q.model = S.model;
    }
    Object.assign(q, { page: 1 }, updates);
    active = group(tab);
    S.conversationView = false;
    if (S.view !== "models") T.navigate("models", true);
    else {
      if (tab === "rows" && nativeView && updates.page === undefined) window.scrollTo(0, 0);
      T.refresh(false, true);
    }
  }
  function filter(key, value, tab = "rows") {
    const params = { [key]: value };
    if (key === "caller") {
      params.scope = value === S.native.anonymous_label ? "unassigned" : "plugin";
      if (params.scope === "unassigned") params.caller = undefined;
    }
    move(params, tab, true);
  }
  function nativeCards(d) {
    const t = d.totals;
    const card = (label, value, caption, iconName, fn, kind, part) => {
      const tile = T.kpi(label, value, caption, iconName, fn, "stat-" + kind);
      if (part != null && t.calls) {
        const scale = div("stat-line");
        scale.style.setProperty("--ratio", Math.min(100, (100 * part) / t.calls) + "%");
        tile.append(scale);
      }
      return tile;
    };
    const issues = div(
      "kpi stat-problems",
      div("row", icon("triangle-alert"), span("", "错误与中断")),
      div(
        "split-stat" + (Math.max(t.error, t.aborted) >= 1000 ? " big-numbers" : ""),
        ...[
          ["error", "错误"],
          ["aborted", "中断"],
        ].map(([key, label]) =>
          btn(
            [h("strong", {}, fmt(t[key])), span("small", label)],
            () => filter("status", key),
            "",
            "stat-link " + key,
            { title: "查看" + label + "请求", "aria-label": label + " " + fmt(t[key]) + " 次，查看明细" },
          ),
        ),
      ),
      span("small muted", "包含重试前的失败尝试"),
    );
    return div(
      "cards native-cards",
      card(
        "模型请求次数",
        fmt(t.calls),
        fmt(d.models.length) + " 个模型 · " + fmt(d.providers.length) + " 个服务商",
        "activity",
        () => move({}, "rows", true),
        "total",
      ),
      card(
        "已完成",
        fmt(t.completed),
        "完成率 " + pct(t.completed, t.calls),
        "circle-check",
        () => filter("status", "completed"),
        "ok",
        t.completed,
      ),
      issues,
      card(
        "插件发起",
        fmt(t.plugin_calls),
        fmt(d.callers.filter((r) => r.name !== d.anonymous_label).length) +
          " 个插件 · 未标注 " +
          fmt(t.calls - t.plugin_calls) +
          " 次",
        "blocks",
        () => move({ scope: "plugin" }, "callers", true),
        "plugin",
        t.plugin_calls,
      ),
    );
  }
  function costSummary(d) {
    const t = d.totals;
    return div(
      "stack tight",
      (d.pricing_warnings || []).map((warning) => info(warning, "warn")),
      div(
        "price-strip",
        div(
          "price-total",
          span("muted", "预估费用"),
          h("strong", {}, t.priced ? price(t.cost, d.currency) : "未计价"),
        ),
        div(
          "price-split",
          t.per_call_matched > 0 &&
            span("", "按次 " + fmt(t.per_call_billed) + " 次 · " + price(t.per_call_cost, d.currency)),
          t.token_priced > 0 &&
            span("", "Token " + fmt(t.token_priced) + " 次 · " + price(t.token_cost, d.currency)),
          t.per_call_matched > t.per_call_billed &&
            span("", "未收费 " + fmt(t.per_call_matched - t.per_call_billed) + " 次"),
          t.calls > t.priced && span("", "未计价 " + fmt(t.calls - t.priced) + " 次"),
        ),
        btn("设置价格", () => T.openPricing(), "settings-2", "ghost slim"),
      ),
    );
  }
  function banner(d) {
    return !d?.available
      ? info(d?.reason || "原生请求统计暂不可用。", "warn")
      : div(
          "stack tight",
          div(
            "between wrap",
            h("h2", {}, "模型请求"),
            btn("查看逐次明细", () => move({}, "rows", true), "arrow-up-right", "slim"),
          ),
          nativeCards(d),
          costSummary(d),
          d.flushed === false && info("原生写入队列尚未排空，刷新后核对最新请求。", "warn"),
        );
  }
  function callers(d, summary = false) {
    if (!d?.available) return info(d?.reason || "未提供逐请求统计。", "warn");
    return T.grid(
      summary ? "发起模型请求的插件" : "调用发起方",
      d.callers,
      [
        [
          "发起方原始标识",
          (r) =>
            r.name === d.anonymous_label
              ? link(r.name, () => filter("caller", r.name))
              : owner(r.name, () => filter("caller", r.name)),
          "name",
        ],
        ...counts,
        ...more,
      ],
      { sort: "calls", layout: "native" },
    );
  }
  function filters(d) {
    const picker = div(
      "segmented time-picker",
      Object.entries(windows).map(([k, n]) =>
        btn(
          n,
          () => {
            if (k === "custom") customDates(d);
            else move({ window: k, start_ts: undefined, end_ts: undefined }, active);
          },
          "",
          q.window === k ? "active" : "",
          { "aria-pressed": String(q.window === k) },
        ),
      ),
    );
    const group = select(
      "调用来源",
      { "": "全部来源", plugin: "插件发起", unassigned: "未标注发起方" },
      q.scope || "",
      (e) => move({ scope: e.target.value, caller: undefined }, active, true),
    );
    const state = select(
      "请求结束状态",
      { "": "全部状态", completed: "完成", error: "错误", aborted: "中断" },
      q.status || "",
      (e) => move({ status: e.target.value }, active, true),
    );
    const activeFilters = Object.keys(labels).filter((k) => q[k]);
    const chips = activeFilters.length
      ? div(
          "row wrap",
          activeFilters.map((k) =>
            btn(
              [labels[k] + " · " + (names[q[k]] || q[k]), icon("x", 13)],
              () =>
                move(
                  k === "caller" || k === "scope"
                    ? { caller: undefined, scope: undefined }
                    : { [k]: undefined },
                  active,
                  true,
                ),
              "",
              "chip",
            ),
          ),
          btn(
            "重置条件",
            () =>
              move(
                {
                  scope: undefined,
                  caller: undefined,
                  model: undefined,
                  provider: undefined,
                  status: undefined,
                },
                active,
              ),
            "",
            "ghost slim",
          ),
        )
      : null;
    T.arrowGroup(picker, "button");
    return div(
      "stack tight request-filters",
      div("between wrap", picker, div("row wrap source-state", group, state)),
      chips,
    );
  }
  function customDates(d) {
    function local(ts) {
      const time = new Date(ts * 1000);
      return new Date(time - time.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
    }
    const from = h("input", {
      type: "datetime-local",
      step: 1,
      value: local(d?.since || Date.now() / 1000 - 86400 * 7),
    });
    const to = h("input", { type: "datetime-local", step: 1, value: local(d?.end || Date.now() / 1000) });
    const dlg = modal("自定义请求统计范围", div("stack", field("开始时间", from), field("结束时间", to)), [
      btn("取消", () => dlg.close()),
      btn(
        "应用",
        () => {
          const a = new Date(from.value).getTime() / 1000,
            b = new Date(to.value).getTime() / 1000 + 0.999999;
          if (!(a > 0 && b >= a)) {
            notify("请填写有效起止时间", "bad");
            return;
          }
          dlg.close();
          move({ window: "custom", start_ts: a, end_ts: b });
        },
        "",
        "primary",
      ),
    ]);
  }
  function requestInfo(r) {
    const title = "模型请求 #" + r.id;
    const view = div(
      "stack",
      kv([
        ["请求 ID", String(r.id)],
        ["开始时间", date(r.ts)],
        ["模型", r.model],
        ["服务商", r.provider_id],
        ["发起插件", r.plugin_id || S.native.anonymous_label],
        ["状态", names[r.status] || r.status],
        ["耗时", ms(r.duration_ms)],
        ["首 Token", ms(r.first_ms)],
        ["非缓存输入", fmt(r.token_input_other)],
        ["缓存输入", fmt(r.token_input_cached)],
        ["输出", fmt(r.token_output)],
        ["计价方式", priceMode(r)],
        ...(r.pricing_mode === "per_call"
          ? [
              ["每次单价", price(r.unit_price, r.currency)],
              ["收费范围", r.charge === "all" ? "每次尝试" : "仅成功完成"],
            ]
          : []),
        ["估算费用", price(r.cost, r.currency)],
        ["会话 UMO", r.umo],
        ["对话 ID", r.conversation_id],
      ]),
      info(
        "原生请求统计不含请求或回复正文。点击关联会话查看同一会话的追踪记录，部分独立插件请求没有对应对话。",
      ),
    );
    const actions = [btn("复制请求数据", () => T.copy(T.stringify(r)), "copy")];
    if (r.model && r.model !== "（未提供模型）")
      actions.push(
        btn(
          "设置按次价",
          () => {
            $("prompt").close();
            T.openPricing(r);
          },
          "settings-2",
        ),
      );
    if (r.umo && r.umo !== "[已脱敏]")
      actions.push(
        btn(
          "查看关联会话",
          () => {
            $("prompt").close();
            T.gotoRecords({ umo_exact: r.umo });
          },
          "message-square-text",
          "primary",
        ),
      );
    modal(title, view, actions);
  }
  async function exportPage(d, masked, snapshot) {
    const chunks = [];
    let total = 0,
      interrupted = false;
    const line = span("muted", "准备导出…");
    const dlg = modal("导出逐次请求统计", line, [btn("停止", () => dlg.close())]);
    dlg.addEventListener(
      "close",
      () => {
        interrupted = true;
      },
      { once: true },
    );
    const ids = new Set();
    try {
      for (let page = 1; total < d.total; page++) {
        if (interrupted) return;
        const data = await get("requests", { ...snapshot, page });
        if (interrupted) return;
        if (!data.available || data.total !== d.total || !data.items.length)
          throw Error("原生统计已变化，请刷新后重新导出。");
        if (data.pricing_revision !== d.pricing_revision) throw Error("价格设置已变化，请刷新后重新导出。");
        const lines = data.items.map((item) => {
          if (ids.has(item.id)) throw Error("快照发生变化，请刷新后重新导出。");
          ids.add(item.id);
          if (masked) {
            delete item.umo;
            delete item.conversation_id;
          }
          return JSON.stringify(item);
        });
        chunks.push(new Blob([lines.join("\n") + "\n"]));
        total += lines.length;
        line.textContent = "已获取 " + fmt(total) + " / " + fmt(d.total) + " 条";
      }
      if (!interrupted && total === d.total) {
        download("llm-requests-" + Date.now() + ".jsonl", chunks, true);
        dlg.close();
        notify("已导出 " + fmt(total) + " 条原生请求统计");
      }
    } finally {
      if (!interrupted && dlg.open) dlg.close();
    }
  }
  function pageOfRows(d) {
    // 始终导出按钮所属的快照。下一次筛选未返回时，当前页面的导出范围也不变。
    const snapshot = { ...S.requestQuery, ...pin(d), rows_only: true, page_size: 200 };
    const pages = Math.max(1, Math.ceil(d.total / d.page_size));
    const jump = h("input", {
      class: "page-input",
      type: "number",
      min: 1,
      max: pages,
      step: 1,
      value: d.page,
      required: true,
      inputmode: "numeric",
      enterkeyhint: "go",
      "aria-label": "跳至请求页",
      title: "输入页码后按回车跳转",
      onchange: () => {
        if (jump.reportValidity() && Number(jump.value) !== d.page) page(Number(jump.value));
      },
      onkeydown: (e) => {
        if (e.key === "Enter" && jump.reportValidity()) jump.blur();
      },
    });
    const goBack = () => {
      if (!drillFrom) return;
      const { tab, values, top } = drillFrom;
      drillFrom = null;
      for (const key of Object.keys(q)) delete q[key];
      Object.assign(q, values);
      active = group(tab);
      T.refresh(false, true).then(() => {
        if (S.view === "models" && active === tab) window.scrollTo(0, top);
      });
    };
    const page = (n) => move({ page: n }, "rows", true);
    const opts = h("input", { type: "checkbox", checked: true });
    const dl = btn(
      "导出逐次明细",
      safe(() => exportPage(d, opts.checked, snapshot)),
      "download",
      "",
      { disabled: !d.total },
    );
    const gps = div(
      "pager",
      div("row wrap", h("label", { class: "check" }, opts, "导出时隐藏会话标识"), dl),
      div(
        "row",
        select("每页请求数", { 30: "30 条", 50: "50 条", 100: "100 条", 200: "200 条" }, d.page_size, (e) =>
          move({ page_size: Number(e.target.value) }, "rows", true),
        ),
        ib("请求首页", () => page(1), "chevrons-left", "", { disabled: d.page <= 1 }),
        ib("请求上一页", () => page(d.page - 1), "chevron-left", "", { disabled: d.page <= 1 }),
        span("mono page-position", d.page + " / " + pages),
        jump,
        ib("请求下一页", () => page(d.page + 1), "chevron-right", "", { disabled: d.page >= pages }),
        ib("请求末页", () => page(pages), "chevrons-right", "", { disabled: d.page >= pages }),
      ),
    );
    return div(
      "stack",
      drillFrom &&
        btn(
          "返回" +
            ({ models: "模型统计", providers: "服务商统计", callers: "插件统计", pairs: "插件与模型" }[
              drillFrom.tab
            ] || "之前的分组"),
          goBack,
          "arrow-left",
          "back-drill slim ghost",
        ),
      gps,
      T.grid(
        "逐次请求 · " + fmt(d.total) + " 次",
        d.items,
        [
          ["请求 ID", (r) => link("#" + r.id, () => requestInfo(r)), "id"],
          ["时间", (r) => date(r.ts, true), "ts"],
          [
            "结束状态",
            (r) =>
              tag(
                names[r.status] || r.status,
                r.status === "completed" ? "ok" : r.status === "error" ? "bad" : "warn",
              ),
            "status",
          ],
          ["模型", (r) => link(r.model, () => filter("model", r.model)), "model"],
          [
            "发起方",
            (r) =>
              r.plugin_id ? owner(r.plugin_id, () => filter("caller", r.plugin_id)) : d.anonymous_label,
            "plugin_id",
          ],
          ["服务商", (r) => link(r.provider_id, () => filter("provider", r.provider_id)), "provider_id"],
          ["耗时", dur("duration_ms"), "duration_ms"],
          ["首 Token", dur("first_ms"), "first_ms"],
          ["非缓存输入", num("token_input_other"), "token_input_other"],
          ["缓存输入", num("token_input_cached"), "token_input_cached"],
          ["输出", num("token_output"), "token_output"],
          ["计价方式", priceMode, "pricing_mode"],
          ["每次单价", (r) => (r.unit_price == null ? "—" : price(r.unit_price, d.currency)), "unit_price"],
          ["估算费用", (r) => price(r.cost, d.currency), "cost"],
        ],
        { search: false, layout: "request" },
      ),
    );
  }

  function tokenPanel(d) {
    const t = d.totals;
    const pieces = [
      ["非缓存输入", Math.max(0, t.input - t.cache), "var(--data-a)"],
      ["缓存输入", t.cache, "var(--data-b)"],
      ["输出", t.output, "var(--data-c)"],
    ];
    const ring = div(
      "token-ring",
      div("ring-center", span("small muted", "缓存命中"), h("strong", {}, pct(t.cache, t.cache_input))),
    );
    let from = 0;
    const gradient = pieces
      .map(([, v, c]) => {
        const start = from;
        from += t.tokens ? (100 * v) / t.tokens : 0;
        return c + " " + start + "% " + from + "%";
      })
      .join(", ");
    if (t.tokens) ring.style.background = "conic-gradient(" + gradient + ")";
    const cost = t.priced ? price(t.cost, d.currency) : "未计价";
    const usage = div(
      "token-composition",
      ring,
      div(
        "token-values",
        div("between total-line", span("muted", "Token 合计"), h("strong", {}, fmt(t.tokens))),
        pieces.map(([label, v, c]) =>
          div(
            "between token-item",
            span("inline", h("i", { style: { background: c } }), label),
            h("b", {}, fmt(v)),
          ),
        ),
      ),
    );
    return panel(
      "Token 构成",
      div(
        "usage-panel",
        usage,
        div(
          "usage-foot",
          span("small muted", "用量覆盖 " + fmt(t.known) + " / " + fmt(t.calls)),
          span("small muted", "预估费用 ", h("b", {}, cost)),
        ),
      ),
      btn(
        "详情",
        () =>
          modal(
            "用量与估价明细",
            div(
              "stack",
              kv([
                ["输入 Token（含缓存）", fmt(t.input)],
                ["缓存输入", fmt(t.cache)],
                ["缓存命中率", pct(t.cache, t.cache_input)],
                ["输出 Token", fmt(t.output)],
                ["合计 Token", fmt(t.tokens)],
                ["有用量的请求", fmt(t.known) + " / " + fmt(t.calls)],
                ["未上报用量", fmt(t.calls - t.known)],
                ["计价覆盖", fmt(t.priced) + " / " + fmt(t.calls)],
                ["按次匹配", fmt(t.per_call_matched) + " 次"],
                ["其中计费", fmt(t.per_call_billed) + " 次"],
                ["按次小计", t.per_call_matched ? price(t.per_call_cost, d.currency) : "—"],
                ["按 Token 计价", fmt(t.token_priced) + " 次"],
                ["Token 小计", t.token_priced ? price(t.token_cost, d.currency) : "—"],
                ["预估费用", cost],
              ]),
              info(
                "按次匹配后只按该规则估价，无需 Token 用量。仅成功收费时，失败与中断按 0 计入。其余请求按 Token 表估价，缺价格或缺用量的请求只计次。缓存输入已包含在输入总量中。",
              ),
            ),
          ),
        "arrow-up-right",
        "ghost slim",
        { "aria-label": "用量与估价明细" },
      ),
      "token-panel",
    );
  }
  function chart(d) {
    const points = d.series;
    const keys = [
      ["completed", "完成", "var(--data-a)"],
      ["error", "错误", "var(--error-line)"],
      ["aborted", "中断", "var(--warning-line)"],
      ["other", "其他", "var(--muted)"],
    ].filter(([k]) => k !== "other" || d.totals.other);
    const bars = div("trend-bars"),
      scale = div("trend-scale"),
      axis = div("trend-axis"),
      caption = div("trend-caption");
    const labels = h(
      "div",
      { class: "trend-key" },
      keys.map(([key, title, color]) => span("inline", h("i", { style: { background: color } }), title)),
    );
    const peak = points.reduce((n, p) => Math.max(n, p.calls), 1);
    const order = Math.pow(10, Math.max(0, Math.floor(Math.log10(peak)) - 1));
    const top = Math.ceil(peak / (order * 2)) * order * 2;
    const describe = (p) =>
      p.name +
      " · 共 " +
      fmt(p.calls) +
      " 次" +
      keys.map(([k, label]) => "，" + label + " " + fmt(p[k])).join("");
    const highlight = (p, button) => {
      bars.querySelector(".inspected")?.classList.remove("inspected");
      button.classList.add("inspected");
      fill(
        caption,
        span("small muted", p.name),
        h("b", {}, fmt(p.calls) + " 次"),
        keys.map(([k, title, color]) =>
          span("inline", h("i", { style: { background: color } }), title + " " + fmt(p[k])),
        ),
      );
    };
    if (!points.length)
      return panel(
        "请求趋势",
        empty("当前筛选范围内没有请求", null, "chart-no-axes-combined"),
        labels,
        "trend-panel",
      );
    for (const v of [top, top / 2, 0]) scale.append(span("", fmt(v)));
    const maxBars = window.matchMedia("(max-width:740px)").matches ? 32 : 65;
    const windows = [];
    const step = Math.ceil(points.length / maxBars);
    // 长时间窗按连续区间合并，保留每个分组的完整起止边界，明细和图表保持同一快照。
    for (let i = 0; i < points.length; i += step) {
      const pack = points.slice(i, i + step);
      if (pack.length === 1) windows.push(pack[0]);
      else {
        const val = {
          name: pack[0].name + " 至 " + pack.at(-1).name,
          start_ts: pack[0].start_ts,
          end_ts: pack.at(-1).end_ts,
        };
        for (const key of ["calls", ...keys.map(([k]) => k)])
          val[key] = pack.reduce((n, p) => n + (p[key] || 0), 0);
        windows.push(val);
      }
    }
    const maxValue = windows.reduce((m, x) => Math.max(m, x.calls), 0);
    const ceiling = step === 1 ? top : Math.ceil(maxValue / (order * 2)) * order * 2;
    if (step !== 1) fill(scale, ...[ceiling, ceiling / 2, 0].map((n) => span("", fmt(n))));
    windows.forEach((p, i) => {
      const bar = h("button", {
        type: "button",
        class: "trend-slot",
        title: describe(p),
        "aria-label": describe(p) + "，查看明细",
        tabindex: i === windows.length - 1 ? 0 : -1,
        onfocus: () => highlight(p, bar),
        onmouseenter: () => highlight(p, bar),
        onclick: () => move({ window: "custom", start_ts: p.start_ts, end_ts: p.end_ts }, "rows", true),
      });
      const stack = div("trend-stack");
      stack.style.height = (100 * p.calls) / ceiling + "%";
      for (const [key, , c] of keys)
        if (p[key]) stack.append(h("span", { style: { flex: String(p[key]), background: c } }));
      bar.append(stack);
      bars.append(bar);
      if (i === windows.length - 1) highlight(p, bar);
    });
    const labelAt = (i) => windows[i].name.split(" 至 ")[i === windows.length - 1 ? 1 : 0] || windows[i].name;
    let ticks = [0, Math.floor((windows.length - 1) / 2), windows.length - 1];
    for (const i of new Set(ticks)) {
      const stamp = labelAt(i);
      axis.append(span("", stamp.length === 10 && stamp[4] === "-" ? stamp.slice(5) : stamp));
    }
    T.arrowGroup(bars, ".trend-slot");
    axis.classList.toggle("one", windows.length === 1);
    const plot = div(
      "trend-plot",
      scale,
      div("trend-drawing", div("y-line"), div("y-line"), div("y-line"), bars),
      axis,
    );
    return panel(
      "请求趋势",
      div("trend-content", plot, caption),
      div(
        "row wrap",
        labels,
        h(
          "span",
          { class: "muted small range-hint", title: "仅绘制有请求的时段，点选柱形可查看明细" },
          (step > 1 ? "每 " + step + " 个" : "有请求的") + "时段",
        ),
      ),
      "trend-panel",
    );
  }
  function visualOverview(d) {
    const section = div("native-visuals", chart(d), tokenPanel(d));
    section.id = "nativeVisuals";
    const compact = h("div", {
      class: "mobile-metrics segmented",
      role: "group",
      "aria-label": "切换模型概览",
    });
    function selectView(key) {
      S.mobileMetric = key;
      section.dataset.mode = key;
      for (const button of compact.children) {
        const isActive = button.dataset.visual === key;
        button.setAttribute("aria-pressed", String(isActive));
        button.classList.toggle("active", isActive);
      }
    }
    for (const [key, label, ic] of [
      ["table", "分组数据", "rows-3"],
      ["trend", "请求趋势", "chart-no-axes-combined"],
      ["usage", "Token 构成", "gauge"],
    ]) {
      compact.append(
        btn(label, () => selectView(key), ic, "", { "data-visual": key, "aria-controls": "nativeVisuals" }),
      );
    }
    selectView(S.mobileMetric || "table");
    T.arrowGroup(compact, "button");
    return [compact, section];
  }
  function render() {
    const d = S.native;
    active = group(active);
    const modes = Object.entries(tabs).map(([key, label]) =>
      btn(
        label,
        () => {
          active = key;
          drillFrom = null;
          S.mobileMetric = "table";
          if (S.conversationView) {
            S.conversationView = false;
            T.refresh(false, true);
            return;
          }
          render();
          document.querySelector('[data-ledger-tab="' + key + '"]')?.focus({ preventScroll: true });
        },
        "",
        key === active ? "active" : "",
        { "aria-pressed": String(key === active), "data-ledger-tab": key },
      ),
    );
    const subnav = div(
      "ledger-switch",
      h("div", { class: "segmented ledger-tabs", role: "group", "aria-label": "请求分组" }, modes),
      btn("对话用量", switchToTraces, "messages-square", "slim ghost traces-link", {
        title: "查看插件采集的对话记录用量",
      }),
    );
    T.arrowGroup(subnav.querySelector(".ledger-tabs"), "button");
    if (!d?.available) {
      fill(
        $("content"),
        subnav,
        panel("原生请求统计", info(d?.reason || "无法访问宿主逐请求统计。", "warn")),
        btn("重试", () => T.refresh(), "refresh-cw"),
      );
      return;
    }
    const c = d.coverage,
      t = d.totals;
    const show = {
      models: () =>
        T.grid(
          "模型请求与用量",
          d.models,
          [
            ["模型", (r) => link(r.name, () => filter("model", r.name)), "name"],
            ...counts,
            ["插件发起", num("plugin_calls"), "plugin_calls"],
            ...more,
          ],
          { layout: "native", sort: "calls" },
        ),
      providers: () =>
        T.grid(
          "服务商请求",
          d.providers,
          [["服务商", (r) => link(r.name, () => filter("provider", r.name)), "name"], ...counts, ...more],
          { layout: "native", sort: "calls" },
        ),
      callers: () => callers(d),
      pairs: () =>
        T.grid(
          "发起方与模型",
          d.combinations.map((r) => ({ ...r, name: r.caller + " " + r.model })),
          [
            ["插件", (r) => link(r.caller, () => filter("caller", r.caller)), "caller"],
            ["模型", (r) => link(r.model, () => filter("model", r.model)), "model"],
            [
              "请求次数",
              (r) =>
                link(fmt(r.calls), () =>
                  move(
                    {
                      model: r.model,
                      caller: r.caller === d.anonymous_label ? undefined : r.caller,
                      scope: r.caller === d.anonymous_label ? "unassigned" : "plugin",
                    },
                    "rows",
                    true,
                  ),
                ),
              "calls",
            ],
            ["按次计费数", num("per_call_billed"), "per_call_billed"],
            ["Token 计价数", num("token_priced"), "token_priced"],
            ["估算费用", amount, "cost"],
          ],
        ),
      rows: () => pageOfRows(d),
    };
    const scope = div(
      "between wrap scope-line",
      span(
        "inline muted small",
        icon("calendar-days", 14),
        (d.since ? date(d.since) : "全部历史") + " 至 " + date(d.end),
      ),
      div(
        "row wrap",
        d.checked && span("inline checked", icon("shield-check", 14), "分组对账通过"),
        span("muted small", "快照 #" + d.through_id),
      ),
    );
    const notes = h(
      "details",
      { class: "fold" },
      h("summary", {}, icon("chevron-right"), "统计口径与历史覆盖 · 原生请求始于 " + date(c.first)),
      div(
        "stack",
        kv([
          ["原生首条时间", date(c.first)],
          ["最近一条", date(c.latest)],
          ["账本内请求", fmt(c.count)],
          ["早期会话轮次（不计入）", fmt(c.legacy_turns)],
        ]),
        info(
          "每个原生请求 ID 计一次，包括多轮、重试、服务商回退、后台任务与插件发起的聊天请求。流式分片不另计。未知发起方仍在合计中。上游请求次数不等于服务商计费次数。",
        ),
        info(
          "读取 AstrBot 的原生逐次统计。暂停插件正文采集或清理本插件记录不会删除宿主统计。未结束、宿主未落账、独立 HTTP 客户端及原生适配器以外的调用无法从这里还原。",
        ),
      ),
    );
    fill(
      $("content"),
      filters(d),
      scope,
      d.flushed === false && info("宿主写入仍在进行，结果仅含已落账部分。", "warn"),
      nativeCards(d),
      costSummary(d),
      active !== "rows" ? visualOverview(d) : null,
      subnav,
      (show[active] || show.models)(),
      notes,
    );
  }
  const requestParams = (keep = false) => {
    if (!keep) {
      drillFrom = null;
      q.page = 1;
      delete q.anchor;
      delete q.through_id;
    }
    return { ...q };
  };
  const back = () => {
    S.conversationView = false;
    T.refresh(false, true);
  };
  Object.assign(T, { requests: { render, filter, move, banner, callers, requestParams, back } });
})(Trace);
