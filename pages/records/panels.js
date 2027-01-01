"use strict";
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
    bytes,
    pct,
    price,
    flagNames,
    stateNames,
    profiles,
    modes,
    owner,
    select,
    field,
    empty,
    panel,
    info,
    kv,
    notify,
    safe,
    confirmAction,
    get,
    post,
  } = T;
  const windows = { "24h": "24 小时", "3d": "3 天", "7d": "7 天", "30d": "30 天", all: "全部" };
  const num = (k) => (r) => fmt(r[k]);
  const duration = (k) => (r) => ms(r[k]);
  const cost = (r) =>
    r.priced ? price(r.cost, S.data.currency) : r.per_call_records ? "见逐次统计" : "未计价";
  const go = (params = {}) =>
    T.gotoRecords({
      start_ts: S.data.since || undefined,
      end_ts: S.data.now,
      model: S.model || undefined,
      ...params,
    });
  const link = (text, fn) => btn(text, fn, "", "link");
  const sum = (rows, key) => rows.reduce((n, r) => n + (r[key] || 0), 0);
  function kpi(label, value, description, ic, action, cls = "") {
    return h(
      action ? "button" : "div",
      { class: "kpi " + cls, onclick: action, type: action ? "button" : null },
      div("row", icon(ic), span("", label), action && icon("arrow-up-right", 14)),
      h("strong", {}, value),
      span("small muted", description),
    );
  }
  // 只保存当前页面的显示偏好。筛选词不会写入本地存储或发送给第三方。
  const gridPrefs = new Map();
  const cardTables = matchMedia("(max-width:980px)");
  function syncTables() {
    document.querySelectorAll(".table-scroll").forEach((el) => {
      for (const button of el.querySelectorAll("thead button")) button.tabIndex = cardTables.matches ? -1 : 0;
      el.dispatchEvent(new Event("scroll"));
    });
  }
  cardTables.addEventListener?.("change", syncTables);
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(syncTables).observe($("content"));
  else window.addEventListener("resize", syncTables);
  const gridStyle = {
    native: {
      概况: [0, 1, 2, 3, 4, 5, "plugin_calls", "tokens", "p95"],
      用量: [0, 1, "known", "input", "cache", "output", "tokens", "cost", "priced"],
      费用: [
        0,
        1,
        "per_call_matched",
        "per_call_billed",
        "per_call_cost",
        "token_priced",
        "token_cost",
        "cost",
      ],
      延迟: [0, 1, "avg_ms", "first_ms", "p50", "p95", "p99", "max_ms", "last_ts"],
    },
    conversation: {
      概况: [0, 1, 2, 3, 6, 7, 8, 12],
      用量: [0, 1, 3, 4, 5, 6, 7, 8],
      延迟: [0, 1, 9, 10, 11, 12, 13, 14],
    },
    attribution: { 概况: [0, 1, 2, 3, 4, 5, 10], 变化: [0, 1, 4, 6, 7, 8, 9] },
    invocation: { 概况: [0, 1, 2, 4, 5, 6, 7], 重复与占用: [0, 1, 3, 4, 8, 9, 10] },
    request: {
      概况: [0, 1, 2, 3, 4, 6, 7],
      用量: [0, 1, 3, 8, 9, 10, "cost"],
      费用: [0, 1, 2, 3, 5, "pricing_mode", "unit_price", "cost"],
      来源: [0, 1, 3, 4, 5],
    },
  };
  function grid(title, rows, columns, options = {}) {
    const id = S.view + "/" + title.replace(/ · [\d,]+ 次$/, "");
    const panels = gridStyle[options.layout];
    const styles = panels ? { ...panels, 全部指标: null } : null;
    const state = gridPrefs.get(id) || { key: options.sort || "", desc: true, mode: "概况", search: "" };
    gridPrefs.set(id, state);
    let { key, desc, mode } = state;
    const table = h("table", { "aria-label": title }),
      body = h("tbody"),
      head = h("thead");
    table.append(head, body);
    const input = h("input", {
      type: "search",
      "aria-label": "搜索" + title,
      placeholder: "名称筛选",
      value: state.search,
      oninput: () => {
        state.search = input.value;
        state.page = 1;
        render();
        scroller.scrollTop = 0;
      },
    });
    const count = span("muted small result-count");
    const paging = div("grid-pagination");
    const paginate = (list) => {
      // 原生逐次明细使用服务端分页，其余长表在完成全量筛选和排序后本地翻页。
      if (options.layout === "request" || rows.length <= 40) {
        fill(paging);
        return list;
      }
      const limit = state.limit ?? 20;
      const pages = limit ? Math.max(1, Math.ceil(list.length / limit)) : 1;
      const page = (state.page = Math.min(state.page || 1, pages));
      const start = (page - 1) * limit;
      const showPage = (n) => {
        state.page = Math.max(1, Math.min(pages, n));
        render();
        scroller.scrollTop = 0;
        scroller.closest(".data-panel")?.scrollIntoView({ block: "start" });
        scroller.focus({ preventScroll: true });
      };
      fill(
        paging,
        span(
          "small muted",
          list.length
            ? "显示 " +
                fmt(start + 1) +
                " – " +
                fmt(limit ? Math.min(page * limit, list.length) : list.length) +
                "，共 " +
                fmt(list.length) +
                " 项"
            : "无匹配项",
        ),
        select(title + "每页数量", { 20: "20 项", 50: "50 项", 100: "100 项", 0: "全部" }, limit, (e) => {
          state.limit = Number(e.target.value);
          state.page = 1;
          render();
          scroller.scrollTop = 0;
          scroller.closest(".data-panel")?.scrollIntoView({ block: "start" });
        }),
        pages > 1 &&
          div(
            "grid-pager-actions",
            ib(title + "首页", () => showPage(1), "chevrons-left", "", { disabled: page === 1 }),
            ib(title + "上一页", () => showPage(page - 1), "chevron-left", "", { disabled: page === 1 }),
            span("mono", page + " / " + pages),
            ib(title + "下一页", () => showPage(page + 1), "chevron-right", "", { disabled: page === pages }),
            ib(title + "末页", () => showPage(pages), "chevrons-right", "", { disabled: page === pages }),
          ),
      );
      return limit ? list.slice(start, start + limit) : list;
    };
    const sortSelect = select(
      "排序字段 · " + title,
      { "": "默认顺序", ...Object.fromEntries(columns.filter((c) => c[2]).map(([text, , k]) => [k, text])) },
      key,
      (e) => sort(e.target.value, true),
    );
    const direction = ib("切换排序方向", () => sort(key), "arrow-down", "slim");
    const controls = div("small-sort", sortSelect, direction);
    const buttons = styles
      ? Object.keys(styles).map((label) =>
          btn(
            label,
            () => {
              mode = state.mode = label;
              render();
              scroller.scrollTop = 0;
              scroller.scrollLeft = 0;
            },
            "",
            "slim",
            { "data-measures": label },
          ),
        )
      : null;
    const scroller = h(
      "div",
      { class: "table-scroll", role: "region", "aria-label": title + "数据", tabindex: 0 },
      table,
    );
    const shift = (factor) => scroller.scrollBy({ left: factor * Math.max(120, scroller.clientWidth - 310) });
    const left = ib("查看左侧指标", () => shift(-1), "chevron-left", "slim");
    const right = ib("查看右侧指标", () => shift(1), "chevron-right", "slim");
    const hint = div("scroll-help", span("muted small", "横向滚动查看其它指标"), left, right);
    hint.hidden = true;
    function syncScroll() {
      const range = scroller.scrollWidth - scroller.clientWidth;
      hint.hidden = cardTables.matches || range < 2;
      left.disabled = scroller.scrollLeft < 1;
      right.disabled = scroller.scrollLeft >= range - 1;
    }
    scroller.addEventListener("scroll", syncScroll, { passive: true });
    function sort(k, force = false) {
      desc = state.desc = !force && k === key ? !desc : true;
      key = state.key = k;
      state.page = 1;
      render();
      scroller.scrollTop = 0;
    }
    function render() {
      const q = input.value.trim().toLowerCase();
      const list = rows.filter(
        (r) =>
          !q ||
          [r.name, r.sender, r.owner, r.provider_id, r.plugin_id, r.model].some((v) =>
            String(v || "")
              .toLowerCase()
              .includes(q),
          ),
      );
      if (key)
        list.sort((a, b) => {
          if (a[key] == null && b[key] == null) return 0;
          if (a[key] == null) return 1;
          if (b[key] == null) return -1;
          return (
            (typeof a[key] === "number"
              ? a[key] - b[key]
              : String(a[key]).localeCompare(String(b[key]), "zh-CN", { numeric: true })) * (desc ? -1 : 1)
          );
        });
      const set = styles?.[mode];
      const shown = columns.filter((c, i) => !set || set.includes(i) || (c[2] && set.includes(c[2])));
      scroller.dataset.display = set ? "summary" : "all";
      for (const button of buttons || []) {
        const selected = button.dataset.measures === mode;
        button.classList.toggle("active", selected);
        button.setAttribute("aria-pressed", String(selected));
      }
      count.textContent = (q ? fmt(list.length) + " / " : "") + fmt(rows.length) + " 项";
      sortSelect.value = key;
      direction.disabled = !key;
      direction.setAttribute("aria-label", desc ? "改为升序" : "改为降序");
      direction.title = desc ? "改为升序" : "改为降序";
      fill(direction, icon(desc ? "arrow-down" : "arrow-up"));
      const focus = head.contains(document.activeElement) ? document.activeElement?.dataset.col : null;
      fill(
        head,
        h(
          "tr",
          {},
          shown.map(([label, , k]) =>
            h(
              "th",
              {
                scope: "col",
                "aria-sort": k && k === key ? (desc ? "descending" : "ascending") : null,
              },
              k
                ? btn(label, () => sort(k), "", "sort", {
                    "aria-label": "按" + label + "排序",
                    "data-col": k,
                  })
                : label,
            ),
          ),
        ),
      );
      const maximum = list.reduce((n, r) => Math.max(n, r.calls || 0), 0);
      const visible = paginate(list);
      fill(
        body,
        visible.length
          ? visible.map((r) =>
              h(
                "tr",
                {},
                shown.map(([label, renderCell, k], i) => {
                  const value = renderCell(r);
                  const main = i === 0;
                  const long =
                    main ||
                    ["plugin_id", "owner", "caller", "model", "provider_id", "sender"].includes(k) ||
                    label === "最近发送者";
                  const meter =
                    k === "calls" &&
                    maximum > 0 &&
                    (options.layout === "native" || options.layout === "attribution");
                  const cell = h(
                    "td",
                    {
                      class:
                        (long ? "cell-label " : "") +
                        (main ? "row-name " : "") +
                        (meter ? "cell-volume" : ""),
                      "data-label": label,
                    },
                    span("cell-value", value),
                  );
                  if (meter) cell.style.setProperty("--fraction", (100 * r.calls) / maximum + "%");
                  return cell;
                }),
              ),
            )
          : h(
              "tr",
              {},
              h(
                "td",
                { class: "no-matches", colspan: shown.length },
                empty(
                  q ? "没有匹配的名称" : "当前范围暂无数据",
                  q
                    ? btn(
                        "清除搜索",
                        () => {
                          input.value = "";
                          state.search = "";
                          render();
                          input.focus();
                        },
                        "rotate-ccw",
                        "slim",
                      )
                    : null,
                ),
              ),
            ),
      );
      if (focus) head.querySelector('[data-col="' + focus + '"]')?.focus({ preventScroll: true });
      const sortHidden = key && !shown.some((c) => c[2] === key);
      controls.classList.toggle("extra-sort", !!sortHidden);
      sortSelect.title = sortHidden ? "当前排序字段不在本组" : "排序字段";
      for (const button of head.querySelectorAll("button")) button.tabIndex = cardTables.matches ? -1 : 0;
      requestAnimationFrame(syncScroll);
    }
    render();
    const tools = div(
      "row wrap grid-tools",
      buttons &&
        h("div", { class: "segmented measures", role: "group", "aria-label": title + "指标" }, buttons),
      options.search === false ? null : div("grid-search", icon("search", 14), input),
      controls,
    );
    return panel(
      span("row grid-name", title, count),
      [hint, scroller, paging],
      tools,
      "data-panel" + (options.layout ? " grid-" + options.layout : ""),
    );
  }
  function livePanel() {
    const area = div("stack tight");
    const d = panel("进行中的请求", area, btn("刷新", T.refreshLive, "refresh-cw", "slim ghost"));
    area.id = "liveRequests";
    paintLive(area);
    return d;
  }
  function paintLive(el = $("liveRequests")) {
    if (!el) return;
    const items = S.live?.pending || [];
    fill(
      el,
      items.length
        ? items.map((p) =>
            div(
              "live-row",
              tag(p.stage, "info"),
              span("mono", p.model),
              p.tool && span("", p.tool),
              span("muted", p.session),
              span("push", ms(p.elapsed_ms)),
            ),
          )
        : div("quiet", icon("circle-check"), "当前没有等待响应的请求"),
    );
  }
  function trend() {
    const serie = S.data.series;
    if (!serie.length) return panel("对话记录趋势", empty("时间范围内没有记录"));
    const chart = div("chart"),
      legend = div("muted small");
    const pick = select(
      "趋势指标",
      { calls: "对话记录数", tokens: "Token", issues: "异常与提示", p95: "P95 耗时", cost: "估算费用" },
      "calls",
      render,
    );
    function render() {
      const key = pick.value;
      const maximum = Math.max(0.000000001, ...serie.map((r) => r[key] || 0));
      const describe = (r) =>
        r.name +
        " · " +
        (key === "p95" ? ms(r[key]) : key === "cost" ? cost(r) : fmt(r[key])) +
        " · " +
        fmt(r.calls) +
        " 条记录";
      fill(
        chart,
        serie.map((r) => {
          const bar = h(
            "button",
            {
              class: "bar",
              type: "button",
              "aria-label": describe(r),
              title: describe(r),
              onfocus: () => fill(legend, describe(r)),
              onmouseenter: () => fill(legend, describe(r)),
              onclick: () => go({ start_ts: r.start_ts, end_ts: r.end_ts }),
            },
            span("fill-bar"),
          );
          bar.firstChild.style.height = (r[key] ? Math.max(3, (100 * r[key]) / maximum) : 0) + "%";
          return bar;
        }),
      );
      fill(legend, describe(serie.at(-1)));
    }
    render();
    return panel(
      "对话记录趋势",
      div(
        "stack tight",
        legend,
        chart,
        div("between muted small", serie[0].name, serie.at(-1).name),
        "",
        span("help", "仅展示有记录的时段，点柱形查看对应调用。"),
      ),
      pick,
    );
  }
  function rank(title, rows, action, metric, goView) {
    const max = Math.max(1, ...rows.map(metric));
    return panel(
      title,
      rows.length
        ? div(
            "ranking",
            rows
              .slice(0, 6)
              .map((r) =>
                btn(
                  [
                    div("between", span("rank-name", r.name), span("mono", fmt(metric(r)))),
                    h("progress", { max, value: metric(r), "aria-label": r.name }),
                  ],
                  () => action(r),
                  "",
                  "rank-row",
                ),
              ),
          )
        : empty("暂无数据"),
      btn("查看明细", () => T.navigate(goView), "chevron-right", "slim ghost"),
    );
  }
  function overview(d) {
    const t = d.totals;
    return [
      T.requests.banner(S.native),
      h("h2", {}, "对话与追踪"),
      div(
        "cards",
        kpi("对话记录数", fmt(t.calls), "已捕获输出 " + fmt(t.with_output) + " 条", "activity", () => go()),
        kpi("Token 合计", fmt(t.tokens), fmt(t.usage_known || 0) + " 条有用量数据", "binary", () =>
          go({ sort: "tokens_desc" }),
        ),
        kpi("P95 耗时", ms(t.p95), "P50 " + ms(t.p50) + " · P99 " + ms(t.p99), "timer", () =>
          go({ sort: "duration_desc" }),
        ),
        kpi(
          "异常与提示",
          fmt(t.issues),
          "含慢调用、截断、重复注入",
          "triangle-alert",
          () => go({ issues: true }),
          t.issues ? "warn" : "",
        ),
      ),
      div("dual", trend(), livePanel()),
      div(
        "dual",
        rank(
          "模型对话记录排行",
          d.models,
          (r) => go({ model: r.name }),
          (r) => r.calls,
          "models",
        ),
        rank(
          "插件估算新增 Token",
          d.plugins,
          (r) => go({ plugin: r.name }),
          (r) => r.estimate,
          "plugins",
        ),
      ),
      grid("会话用量", d.sessions, [
        ["会话", (r) => link(r.name, () => go({ umo_exact: r.name })), "name"],
        ["最近发送者", (r) => r.sender || "—", "sender"],
        ["记录", num("calls"), "calls"],
        ["输入", num("input"), "input"],
        ["输出", num("output"), "output"],
        ["Token 合计", num("tokens"), "tokens"],
        ["Token 估价", cost, "cost"],
        ["提示", num("issues"), "issues"],
        ["P95", duration("p95"), "p95"],
      ]),
    ];
  }
  function plugins(d) {
    const rows = d.plugins;
    return [
      T.requests.callers(S.native, true),
      h("h2", {}, "对话内的插件改动"),
      div(
        "cards",
        kpi("有归属的来源", fmt(rows.filter((r) => r.name !== "unknown").length), "按来源名称去重", "blocks"),
        kpi("修改记录", fmt(d.totals.changed || 0), "存在输入或输出更改", "git-compare-arrows", () =>
          go({ has_changes: true }),
        ),
        kpi("正增字符", fmt(sum(rows, "chars")), "各次改动只累加正增量", "text-quote"),
        kpi("重复注入", fmt(sum(rows, "duplicates")), "同一记录内的重复片段", "repeat", () =>
          go({ flag: "duplicate" }),
        ),
      ),
      grid(
        "插件归属与注入量",
        rows,
        [
          [
            "来源",
            (r) => (r.name === "unknown" ? tag("未识别来源") : owner(r.name, () => go({ plugin: r.name }))),
            "name",
          ],
          ["参与记录", num("calls"), "calls"],
          ["输入修改", num("changes"), "changes"],
          ["正增字符", num("chars"), "chars"],
          ["约增 Token", num("estimate"), "estimate"],
          ["重复片段", num("duplicates"), "duplicates"],
          ["前半段", num("earlier"), "earlier"],
          ["后半段", num("later"), "later"],
          ["变化", (r) => span(r.later > r.earlier ? "warn-text" : "", fmt(r.later - r.earlier))],
          ["分摊费用", cost, "cost"],
          ["最近出现", (r) => date(r.last_ts, true), "last_ts"],
        ],
        { sort: "estimate", layout: "attribution" },
      ),
      info(
        "点插件名可查看相关记录。在同一条记录内，长度至少 20 字的相同新增片段计为重复。前后半段按所选时间的中点划分，比较估算新增 Token。仅按 Token 计价的输入费用参与分摊。",
      ),
    ];
  }
  function models(d) {
    const t = d.totals;
    return [
      div(
        "between wrap",
        info("这里按对话分析用量，仅估算 Token 费用。按次费用和合计请查看逐次统计。"),
        btn("返回逐次统计", T.requests.back, "arrow-left", "primary"),
      ),
      div(
        "cards",
        kpi("输入 Token", fmt(t.input), "含缓存命中", "arrow-up", () => go({ sort: "tokens_desc" })),
        kpi(
          "输出 Token",
          fmt(t.output),
          fmt(t.agent_usage || 0) + " 条使用 Agent 累计统计",
          "arrow-down",
          () => go({ has_output: true }),
        ),
        kpi("缓存命中率", pct(t.cache, t.cache_inputs), fmt(t.cached_known) + " 条上报缓存", "zap"),
        kpi(
          "Token 估价",
          cost(t),
          fmt(t.priced) + " / " + fmt(t.calls) + " 条已计价",
          "chart-no-axes-combined",
          () => T.openPricing(),
        ),
      ),
      grid(
        "对话用量与延迟",
        d.models,
        [
          ["模型", (r) => link(r.name, () => go({ model: r.name })), "name"],
          ["记录", num("calls"), "calls"],
          ["有输出", num("with_output"), "with_output"],
          ["输入", num("input"), "input"],
          ["缓存", num("cache"), "cache"],
          ["命中率", (r) => pct(r.cache, r.cache_inputs)],
          ["输出", num("output"), "output"],
          ["合计", num("tokens"), "tokens"],
          ["Token 估价", cost, "cost"],
          ["平均耗时", duration("avg_ms"), "avg_ms"],
          ["首 Token 中位数", duration("first_ms"), "first_ms"],
          ["P50", duration("p50"), "p50"],
          ["P95", duration("p95"), "p95"],
          ["P99", duration("p99"), "p99"],
          ["最大", duration("max_ms"), "max_ms"],
        ],
        { layout: "conversation" },
      ),
      trend(),
      info(
        "优先使用 Agent 累计用量，缺失时使用末轮响应。缓存比例仅统计上报缓存数据的输入。未上报的时延不参与分位计算，旧记录可能缺少多轮用量。",
      ),
    ];
  }
  function tools(d) {
    const unused = d.tools.filter((r) => r.exposed && !r.calls);
    const columns = [
      ["工具", (r) => link(r.name, () => go(r.calls ? { tool: r.name } : { exposed: r.name })), "name"],
      ["来源", (r) => r.owner || "未提供", "owner"],
      ["暴露次数", (r) => (r.exposed ? link(fmt(r.exposed), () => go({ exposed: r.name })) : "—"), "exposed"],
      ["约占 Token", num("estimate"), "estimate"],
    ];
    return [
      div(
        "cards",
        kpi(
          "调用总数",
          fmt(sum(d.tools, "calls")),
          fmt(d.totals.tool_records || 0) + " 条记录使用了工具",
          "wrench",
          () => go({ has_tools: true }),
        ),
        kpi("工具报错", fmt(sum(d.tools, "errors")), "按返回标记统计", "triangle-alert", () =>
          go({ flag: "tool_error" }),
        ),
        kpi("同参重复", fmt(sum(d.tools, "repeats")), "点击查看连续同参 ≥ 3 次的调用", "repeat", () =>
          go({ flag: "tool_loop" }),
        ),
        kpi("暴露但未用", fmt(unused.length), "窗口内的不同工具数", "eye"),
      ),
      grid(
        "工具执行分析",
        d.tools.filter((r) => r.calls),
        [
          ...columns,
          ["调用", num("calls"), "calls"],
          ["报错", num("errors"), "errors"],
          ["平均耗时", duration("avg_ms"), "avg_ms"],
          ["P95", duration("p95"), "p95"],
          ["同参重复", num("repeats"), "repeats"],
          ["连续最多", num("streak"), "streak"],
          ["最长结果（字）", num("max_result"), "max_result"],
        ],
        { layout: "invocation", sort: "calls" },
      ),
      grid("暴露但未调用的工具", unused, columns, { sort: "estimate" }),
      info(
        "暴露次数根据每条记录的工具定义清单统计。累计 Token 为工具描述及结构的估算值，未计入后续重复发送。没有真实起止时间的旧调用不计入平均耗时。",
      ),
    ];
  }
  function issues(d) {
    const list = (obj, names, key) =>
      div(
        "flag-list",
        Object.entries(obj)
          .sort((a, b) => b[1] - a[1])
          .map(([k, v]) =>
            btn([span("", names[k] || k), tag(fmt(v))], () => go({ [key]: k }), "", "flag-button", {
              style: {
                backgroundImage:
                  "linear-gradient(90deg, color-mix(in srgb, var(--data-a) 12%, transparent) " +
                  (100 * v) / Math.max(1, d.totals.calls) +
                  "%, transparent 0)",
              },
            }),
          ),
      );
    return [
      div(
        "cards",
        kpi("需要关注", fmt(d.totals.issues), "按记录去重", "bell-ring", () => go({ issues: true })),
        kpi("等待超时", fmt(d.statuses.timeout || 0), "超时未关联回复", "clock-3", () =>
          go({ status: "timeout" }),
        ),
        kpi("有截断", fmt(d.totals.truncated || 0), "包含旧版本历史记录", "file-text", () =>
          go({ truncated: true }),
        ),
        kpi("慢调用", fmt(d.flags.slow || 0), "耗时至少两分钟", "timer", () =>
          go({ flag: "slow", sort: "duration_desc" }),
        ),
      ),
      div(
        "dual",
        panel(
          "异常与提示",
          Object.keys(d.flags).length ? list(d.flags, flagNames, "flag") : empty("当前范围没有提示"),
        ),
        panel("所有结束状态", d.totals.calls ? list(d.statuses, stateNames, "status") : empty("暂无数据")),
      ),
      info(
        "同一条记录可能有多个提示。工具返回超过 12,000 字、连续 3 次同参调用、重复注入和截断均为排查线索。状态只反映框架观测到的阶段。",
      ),
      panel(
        "最近需要关注的记录",
        div("stack tight", h("div", { id: "issueList" }, "正在查询…")),
        btn("查看全部", () => go({ issues: true }), "arrow-up-right", "slim"),
      ),
    ];
  }
  function analysisPage() {
    const d = S.data;
    const modelsList = Object.fromEntries([["", "全部模型"], ...(S.modelNames || []).map((m) => [m, m])]);
    const windowPicker = div(
      "segmented time-picker short",
      Object.entries(windows).map(([key, name]) =>
        btn(
          name,
          () => {
            S.window = key;
            T.refresh();
          },
          "",
          S.window === key ? "active" : "",
          { "aria-pressed": String(S.window === key) },
        ),
      ),
    );
    T.arrowGroup(windowPicker, "button");
    const head = div(
      "between wrap analysis-bar",
      windowPicker,
      div(
        "row wrap",
        span("muted small", date(d.now, true) + " 更新"),
        select("筛选模型", modelsList, S.model, (e) => {
          S.model = e.target.value;
          T.refresh();
        }),
      ),
    );
    const render = { overview, plugins, models, tools, issues }[S.view];
    fill(
      $("content"),
      S.view === "issues" && T.alerts.nav(),
      head,
      d.pending_index > 0 &&
        info("正在补充旧记录的分析索引，剩余 " + fmt(d.pending_index) + " 条。记录详情始终可以打开。"),
      render(d),
    );
    if (S.view === "issues") {
      const area = $("issueList");
      get("records", {
        page: 1,
        page_size: 8,
        issues: true,
        start_ts: d.since || undefined,
        end_ts: d.now,
        model: S.model,
      })
        .then((result) => {
          if (!area.isConnected) return;
          fill(
            area,
            result.items.length
              ? result.items.map((r) =>
                  btn(
                    [
                      span("mono", date(r.ts, true)),
                      span("", r.provider?.model || "未知模型"),
                      r.flags.map((f) => tag(flagNames[f] || f, "warn")),
                      span("push", ms(r.duration_ms)),
                    ],
                    () => T.detail(r.id),
                    "",
                    "issue-row",
                  ),
                )
              : empty("暂无需要关注的记录"),
          );
        })
        .catch((e) => fill(area, info(e.message, "warn")));
    }
  }
  const labels = {
    enabled: "开启记录",
    capture_input: "采集输入",
    capture_output: "采集输出",
    capture_reasoning: "保存服务商返回的思考字段",
    store_raw_completion: "附加服务商原始响应对象",
    mask_secrets: "自动遮盖常见凭据",
    exclude_private: "排除私聊",
    compress: "压缩记录正文",
    auto_cleanup_enabled: "启用定时清理",
    auto_cleanup_vacuum: "清理后回收空间",
  };
  const expanded = new Set(["采集"]);
  function settingsPage() {
    const c = S.cfg,
      m = c.storage || {},
      sched = c.schedule || {},
      q = S.live?.writer || {};
    function toggle(name) {
      const el = h("input", { type: "checkbox", role: "switch", name, checked: !!c[name] });
      return h("label", { class: "switch-label" }, span("", labels[name]), el);
    }
    function input(key, label, type = "text", hint = "", attrs = {}) {
      const el = h(type === "textarea" ? "textarea" : "input", {
        type: type === "textarea" ? null : type,
        name: key,
        value: c[key] ?? "",
        min: type === "number" ? 0 : null,
        ...attrs,
      });
      return field(label, el, hint);
    }
    function choice(k, title, opts) {
      return field(title, select(title, opts, c[k], null, { name: k }));
    }
    const initial = new Map();
    const f = h("form", {
      id: "settingsForm",
      class: "stack",
      onsubmit: safe(async (e) => {
        e.preventDefault();
        const updates = {};
        for (const el of f.elements) {
          if (!el.name) continue;
          let val = el.type === "checkbox" ? el.checked : el.value;
          if (typeof c[el.name] === "number" && val !== "") val = Number(val);
          if (val !== initial.get(el.name)) updates[el.name] = val;
        }
        if (editor.dirty()) {
          reveal(billing);
          if (!editor.validate()) return;
          updates.per_call_prices = editor.read();
        }
        if (["price_table", "currency", "per_call_prices"].some((k) => k in updates))
          updates.pricing_revision = c.pricing_revision;
        if (!Object.keys(updates).length) {
          notify("设置没有变化");
          return;
        }
        const save = async () => {
          saveBtn.disabled = true;
          f.inert = true;
          changeCount.textContent = "正在保存…";
          try {
            await T.updateSettings(updates);
            notify("设置已保存");
          } finally {
            f.inert = false;
            trackChanges();
          }
        };
        if (
          (updates.capture_profile && updates.capture_profile !== "full") ||
          updates.capture_input === false ||
          updates.capture_output === false
        ) {
          confirmAction(
            "确认调整采集范围",
            "调整后部分新记录可能只有摘要或缺少输入输出。历史记录保持原状。",
            "确认调整",
            save,
            false,
          );
        } else await save();
      }),
    });
    const editor = T.priceEditor(c, f, trackChanges);
    const saveBtn = h("button", { type: "submit", class: "primary" }, icon("save"), "保存设置");
    const changeCount = h("span", { class: "save-note small muted", role: "status" }, "设置已同步");
    const revert = btn("放弃更改", () => settingsPage(), "rotate-ccw", "ghost");
    function trackChanges() {
      const pending = Array.from(f.elements).filter((el) => {
        if (!el.name) return false;
        if (el.type === "checkbox") return el.checked !== initial.get(el.name);
        if (el.type === "number" && el.value !== "") return Number(el.value) !== initial.get(el.name);
        return el.value !== String(initial.get(el.name) ?? "");
      });
      editor.refresh();
      for (const [node] of disclosures) {
        const dirty = pending.some((el) => node.contains(el)) || (node === billing && editor.dirty());
        node.classList.toggle("section-pending", dirty);
      }
      const n = pending.length + Number(editor.dirty());
      f.dataset.dirty = n ? "1" : "0";
      changeCount.textContent = n ? n + " 项待保存" : "设置已同步";
      saveBtn.disabled = !n;
      revert.disabled = !n;
      const size = f.elements.namedItem("max_record_size_kb");
      if (size) size.disabled = f.elements.namedItem("capture_profile").value !== "standard";
    }
    f.addEventListener("input", trackChanges);
    f.addEventListener("change", trackChanges);
    f.addEventListener("invalid", (e) => reveal(e.target.closest(".panel")), true);
    const capture = panel(
      "采集范围",
      div(
        "stack",
        div(
          "fields",
          choice("capture_profile", "默认模式", {
            full: "完整 · 保留所有已采集文字",
            standard: "标准 · 按单条上限裁剪",
            lean: "精简 · 只保留摘要",
          }),
          choice("attribution_mode", "插件归属", modes),
          input("max_record_size_kb", "标准模式上限（KiB）", "number", "仅标准模式使用，0 为不限。"),
          input("flush_timeout_sec", "等待响应超时（秒）", "number", "允许 5 至 86,400 秒。", {
            min: 5,
            max: 86400,
          }),
        ),
        div(
          "toggles",
          [
            "enabled",
            "capture_input",
            "capture_output",
            "capture_reasoning",
            "store_raw_completion",
            "compress",
          ].map(toggle),
        ),
        info(
          "完整模式不按单条大小截断。已关闭的采集项、隐私规则和二进制占位符仍会生效。附加对象仅针对服务商实际返回的内容。",
        ),
      ),
    );
    const privacy = panel(
      "隐私与排除",
      div(
        "stack",
        div("toggles", toggle("mask_secrets"), toggle("exclude_private")),
        div(
          "fields",
          input("exclude_sessions", "跳过会话 UMO", "textarea", "完整会话标识，逗号或换行分隔。", {
            rows: 3,
          }),
          input("exclude_groups", "跳过群号", "textarea", "多个群号用逗号或换行分隔。", { rows: 3 }),
          input(
            "hidden_tools",
            "隐藏指定工具的调用参数",
            "textarea",
            "工具名用逗号或换行分隔。* 表示隐藏全部参数。",
            { rows: 3 },
          ),
        ),
        info(
          "关闭思考字段或隐藏工具参数时，额外的服务商原始对象会一并停存。凭据遮盖只针对常见格式，历史记录不变。",
        ),
      ),
    );
    const plan = panel(
      "自动清理",
      div(
        "stack",
        div("toggles", toggle("auto_cleanup_enabled"), toggle("auto_cleanup_vacuum")),
        div(
          "fields",
          input("retention_days", "普通记录保留天数", "number", "0 为不按时间清理。"),
          input("error_retention_days", "异常记录保留天数", "number", "0 为沿用普通策略。"),
          input("max_records", "记录条数上限", "number", "0 为不限，超出时优先清理最旧的非收藏记录。"),
          input("max_disk_mb", "容量目标（MiB）", "number", "0 为不限，按数据库有效页估算，不含备份。"),
          input("auto_cleanup_interval_days", "清理间隔（天）", "number", "", { min: 1, max: 365 }),
          input("auto_cleanup_time", "执行时间（服务器时区）", "time", "", { required: true }),
        ),
        kv([
          ["最近清理", date(sched.last_run_ts)],
          ["下次预计", date(sched.next_run_ts)],
          [
            "上次清理条数",
            sched.last_result ? fmt(sched.last_result.expired + sched.last_result.trimmed) : "—",
          ],
        ]),
        info("策略清理跳过所有收藏。数量与容量限制仍适用于非收藏的异常记录，清理后可压缩数据库。"),
      ),
    );
    const billing = panel(
      "模型计价与上下文",
      div(
        "stack",
        (c.pricing_warnings || []).map((message) => info(message, "warn")),
        div(
          "fields",
          choice("currency", "价格单位（不换汇）", {
            CNY: "人民币（CNY）",
            USD: "美元（USD）",
            EUR: "欧元（EUR）",
            JPY: "日元（JPY）",
            HKD: "港币（HKD）",
            TWD: "新台币（TWD）",
          }),
          input("context_window", "默认上下文窗口", "number", "0 为沿用框架可用数据。"),
        ),
        editor.root,
        input(
          "price_table",
          "每百万 Token 价格表（JSON）",
          "textarea",
          "按完整模型名填写，* 表示默认规则。input、output 必填，cached 是缓存输入单价，limit 是上下文窗口。",
          { rows: 6, class: "mono", spellcheck: "false" },
        ),
        div(
          "row wrap",
          span("help", "格式示例"),
          h("code", {}, '{"example":{"input":2,"output":6,"cached":0.5,"limit":128000}}'),
        ),
      ),
    );
    f.append(capture, privacy, billing, plan, div("save-bar", changeCount, revert, saveBtn));
    for (const el of f.elements) {
      if (!el.name) continue;
      initial.set(
        el.name,
        el.type === "checkbox" ? el.checked : typeof c[el.name] === "number" ? Number(el.value) : el.value,
      );
    }
    const target = h("input", {
      type: "text",
      placeholder: "粘贴单个会话的完整 UMO",
      value: c.debug_session || "",
    });
    const mins = h("input", { type: "number", value: "30", min: 1, max: 1440, required: true });
    const guardUnsaved = () => {
      if (f.dataset.dirty === "1") throw Error("请先保存或放弃上方设置，再操作限时调试");
    };
    const debug = panel(
      "指定会话限时调试",
      div(
        "stack",
        c.debug_active &&
          info("正在调试 " + c.debug_session + "，将于 " + date(c.debug_until) + " 到期。", "warn"),
        div("fields", field("会话 UMO", target), field("时长（分钟）", mins, "最多 24 小时。")),
        info(
          "完整记录这个会话并尝试附加服务商原始对象。到期自动回到默认模式，隐私、排除和采集开关继续生效。",
        ),
        div(
          "row wrap",
          btn(
            "开始调试",
            safe(async () => {
              guardUnsaved();
              if (!target.value.trim() || !mins.reportValidity()) {
                target.focus();
                throw Error("请填写会话和时长");
              }
              await T.updateSettings({
                debug_session: target.value.trim(),
                debug_minutes: Number(mins.value),
              });
              notify("已开始限时调试");
            }),
            "play",
            "primary",
          ),
          c.debug_active &&
            btn(
              "立即停止",
              safe(async () => {
                guardUnsaved();
                await T.updateSettings({ debug_minutes: 0 });
                notify("已结束调试");
              }),
              "pause",
            ),
        ),
      ),
    );
    const maintenance = (action, label, text) =>
      confirmAction(
        label,
        text,
        "确认" + label,
        async () => {
          const result = await post("records/maintenance", { action });
          await T.refresh();
          setTimeout(
            () =>
              notify(
                action === "cleanup"
                  ? "已清理 " + (result.expired + result.trimmed) + " 条"
                  : "数据库压缩完成",
              ),
            0,
          );
        },
        action === "cleanup",
      );
    const clear = () => {
      const phrase = h("input", {
        type: "text",
        placeholder: "输入 清空全部记录",
        "aria-label": "输入 清空全部记录",
      });
      const dlg = T.modal(
        "清空全部记录",
        div("stack", info("此操作将永久删除所有记录，包括收藏和备注。建议先导出备份。", "warn"), phrase),
        [
          btn("取消", () => dlg.close()),
          btn(
            "永久清空",
            safe(async () => {
              if (phrase.value !== "清空全部记录") throw Error("确认文字不匹配");
              const res = await post("records/delete", { clear_all: true });
              dlg.close();
              S.selected.clear();
              await T.refresh();
              notify("已删除 " + res.deleted + " 条");
            }),
            "trash-2",
            "danger",
          ),
        ],
      );
    };
    const health = panel(
      "存储与写入状态",
      div(
        "stack",
        kv([
          ["记录总数", fmt(m.records)],
          ["已收藏", fmt(m.pinned)],
          ["数据库和日志", bytes(m.storage_bytes)],
          ["空闲页", bytes(m.free_bytes)],
          ["逻辑正文", bytes(m.raw_bytes)],
          ["物理载荷", bytes(m.stored_bytes)],
          ["共享片段", fmt(m.part_count)],
          ["避免重复存储（原文）", bytes(m.avoided_bytes)],
          ["队列", fmt(q.queued) + " / " + fmt(q.capacity)],
          ["本次运行批次", fmt(q.batches)],
          ["写入次数", fmt(q.writes)],
          ["最近耗时", ms(q.last_flush_ms)],
          ["重试", fmt(q.retries)],
          ["失败", fmt(q.failures)],
          ["已补充历史索引", fmt(S.live?.indexed)],
          [
            "搜索索引",
            {
              ready: "就绪",
              verified: "校验通过",
              rebuilt: "已重建并校验",
              pending: "正在校验",
              unavailable: "普通检索",
              degraded: "降级为普通检索",
            }[S.live?.search_state] || "未知",
          ],
        ]),
        q.last_error && info("最近的写入错误 " + q.last_error.type + " · " + date(q.last_error.ts), "warn"),
        S.live?.index_error && info("历史索引异常 " + S.live.index_error, "warn"),
        div(
          "row wrap",
          btn(
            "立即按策略清理",
            () => maintenance("cleanup", "清理", "将按已保存的策略清理非收藏记录，此操作无法撤销。"),
            "archive",
          ),
          btn(
            "压缩数据库",
            () => maintenance("vacuum", "压缩", "将执行 VACUUM 回收空闲页，期间会暂缓写入。"),
            "database",
          ),
          btn("清空全部记录", clear, "trash-2", "danger-text"),
        ),
      ),
    );
    const sections = [
      [
        capture,
        "采集",
        "activity",
        c.enabled ? profiles[c.capture_profile] + " · " + modes[c.attribution_mode] : "已暂停",
      ],
      [privacy, "隐私", "shield-check", c.mask_secrets ? "凭据遮盖已开启" : "凭据遮盖已关闭"],
      [
        billing,
        "计价",
        "gauge",
        c.pricing_warnings?.length
          ? "需检查价格"
          : c.currency + " · " + fmt(c.per_call_prices?.length || 0) + " 条按次规则",
      ],
      [
        plan,
        "清理",
        "archive",
        c.auto_cleanup_enabled
          ? "每 " + c.auto_cleanup_interval_days + " 天 · " + c.auto_cleanup_time
          : "未启用定时清理",
      ],
      [debug, "调试", "square-terminal", c.debug_active ? "调试中" : "未开启"],
      [health, "存储", "database", bytes(m.storage_bytes) + " · " + fmt(m.records) + " 条记录"],
    ];
    if (c.debug_active) expanded.add("调试");
    if (c.pricing_warnings?.length) expanded.add("计价");
    const disclosures = new Map();
    function reveal(node) {
      disclosures.get(node)?.(true);
    }
    const nav = h(
      "nav",
      { class: "settings-nav", "aria-label": "配置章节" },
      sections.map(([node, label, ic, summary]) => {
        const heading = node.querySelector("h2");
        const title = heading.textContent;
        const body = node.lastElementChild;
        body.id = "setting-" + ic;
        const toggle = btn(
          [span("section-name", title), span("section-status", summary), icon("chevron-down", 16)],
          () => setOpen(body.hidden),
          ic,
          "section-toggle ghost",
          { "aria-controls": body.id, "aria-label": title },
        );
        function setOpen(open) {
          if (open) expanded.add(label);
          else expanded.delete(label);
          body.hidden = !open;
          toggle.setAttribute("aria-expanded", String(open));
          if (open && node === billing) editor.load();
        }
        disclosures.set(node, setOpen);
        node.classList.add("settings-section");
        fill(heading, toggle);
        setOpen(expanded.has(label));
        return btn(
          label,
          () => {
            setOpen(true);
            node.scrollIntoView({ block: "start" });
            toggle.focus({ preventScroll: true });
          },
          ic,
          "slim",
        );
      }),
    );
    const alerts = div(
      "between wrap panel alert-shortcut",
      div(
        "stack tight",
        h("h2", {}, "模型报错通知"),
        span("muted small", "在异常中心试算提醒次数、设置 QQ 群通知或管理员私聊，也可以临时静默。"),
      ),
      btn("管理报错通知", () => T.alerts.open("live"), "bell-ring"),
    );
    fill($("content"), nav, f, debug, alerts, health);
    trackChanges();
    if (S.pricingTarget) {
      const request = S.pricingTarget;
      S.pricingTarget = null;
      reveal(billing);
      billing.scrollIntoView({ block: "start" });
      if (request.model) editor.focusRequest(request);
      else billing.querySelector(".section-toggle").focus({ preventScroll: true });
    }
  }
  Object.assign(T, { analysisPage, settingsPage, paintLive, grid, kpi });
})(Trace);
