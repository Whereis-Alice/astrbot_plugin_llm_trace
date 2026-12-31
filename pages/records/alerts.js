"use strict";
// 试算始终在本地状态中切换。只有通知设置弹窗的保存按钮才能写入服务器配置。
((T) => {
  const {
    S,
    $,
    h,
    div,
    span,
    fill,
    icon,
    tag,
    fmt,
    btn,
    date,
    pct,
    panel,
    field,
    select,
    info,
    empty,
    safe,
    modal,
    post,
    notify,
    confirmAction,
    arrowGroup,
  } = T;
  const tabs = {
    trace: "对话异常",
    live: "模型报错",
    preview: "历史试算",
    history: "通知历史",
  };
  const levels = { sensitive: "敏感", balanced: "均衡", quiet: "安静" };
  const kinds = { error: "报错", recovery: "恢复", test: "测试" };
  const times = { "24h": "24 小时", "3d": "3 天", "7d": "7 天" };
  const mobile = () => window.matchMedia("(max-width:980px)").matches;
  const isMuted = (d) => d.muted_until > d.now;
  const currentKey = () => S.issueTab || "trace";
  const picks = { live: "", preview: "" };
  let preset,
    recover,
    order = "recent",
    scope = "all",
    search = "",
    historyFilter = "all";
  function open(tab, focus = false) {
    S.issueTab = tab;
    if (S.view !== "issues") return T.navigate("issues");
    window.scrollTo(0, 0);
    T.refresh().then(() => {
      if (focus) document.querySelector('[data-issues="' + tab + '"]')?.focus({ preventScroll: true });
    });
  }
  function choices(legend, entries, value, set, attr, cls = "") {
    const bar = h(
      "div",
      { class: "segmented " + cls, role: "group", "aria-label": legend },
      Object.entries(entries).map(([k, label]) =>
        btn(label, () => set(k), "", k === value ? "active" : "", {
          [attr]: k,
          "aria-pressed": String(k === value),
        }),
      ),
    );
    return arrowGroup(bar, "button");
  }
  function nav() {
    return choices("异常中心页面", tabs, currentKey(), (key) => open(key, true), "data-issues", "alert-tabs");
  }
  function toggle(text, checked, change, name) {
    const input = h("input", {
      type: "checkbox",
      role: "switch",
      name,
      checked,
      onchange: change,
      "aria-label": text,
    });
    return h("label", { class: "switch-label" }, span("", text), input);
  }
  function rule(d, key) {
    return div(
      "alert-rule",
      "同一服务商、同一模型近 5 分钟内至少报错 ",
      h("b", {}, fmt(d.thresholds[key])),
      " 次，且错误率达到 ",
      h("b", {}, "50%"),
      " 时提醒。",
    );
  }
  function change(d, settings) {
    return post("alerts", { ...settings, revision: d.revision }).then((next) => {
      if (S.view === "issues" && currentKey() !== "trace") {
        if (settings.action === "configure") {
          preset = next.config.alerts_preset;
          recover = next.config.alerts_recovery;
        }
        T.refresh();
      }
      return next;
    });
  }
  function configure(d, key, wantRecovery) {
    const c = d.config,
      initial = c.alerts_bot || "";
    const enabled = toggle("启用管理员私信", c.alerts_enabled, update, "alerts_enabled");
    const recovery = toggle("恢复时再提醒一次", wantRecovery, update, "alerts_recovery");
    const choices = Object.create(null);
    choices[""] = "选择机器人";
    for (const [id, kind] of Object.entries(c.platforms)) choices[id] = id + "  ·  " + kind;
    if (initial && !Object.hasOwn(choices, initial)) choices[initial] = initial + "（未连接）";
    const bot = select("发送机器人", choices, initial, update, { name: "alerts_bot" });
    const user = h("input", {
      type: "text",
      name: "alerts_admin",
      autocomplete: "off",
      maxlength: 128,
      oninput: update,
      "aria-label": "管理员账号",
    });
    const intensity = select("提醒灵敏度", levels, key, update, { name: "alerts_preset" });
    const note = div("muted small"),
      explain = div("stack tight");
    const drop = btn(
      "移除已保存的接收人",
      () => {
        bot.value = "";
        user.value = "";
        enabled.querySelector("input").checked = false;
        cleared = true;
        drop.hidden = true;
        update();
      },
      "trash-2",
      "ghost slim",
    );
    let cleared = false;
    drop.hidden = !c.admin_hint;
    function update(ev) {
      if (ev) $("prompt").querySelector(".notice.bad")?.remove();
      const keeping = !!c.admin_hint && bot.value === initial && !cleared;
      user.placeholder = keeping
        ? "已保存 " + c.admin_hint + "，留空沿用"
        : {
            aiocqhttp: "管理员的个人 QQ 号",
            telegram: "个人用户 ID（正整数）",
            dingtalk: "管理员的员工 ID",
            lark: "管理员的 open_id（ou_ 开头）",
            line: "管理员的用户 ID（U 开头）",
            slack: "管理员的成员 ID（U 或 W 开头）",
          }[c.platforms[bot.value]] || "管理员在该平台的个人账号";
      fill(
        note,
        !Object.keys(c.platforms).length
          ? "没有可用的私信机器人。请确认平台已连接且支持按个人账号发送。"
          : "只接受 AstrBot 管理员列表中的个人账号。请核对账号所属平台，群聊地址不可用。",
      );
      fill(
        explain,
        rule(d, intensity.value),
        span(
          "small muted",
          "持续报错合并为一次，30 分钟内不重复提醒。连续成功至少 3 次，且最近 5 分钟无新错误，才确认恢复。",
        ),
      );
    }
    const save = btn(
      "保存通知设置",
      safe(async () => {
        const on = enabled.querySelector("input").checked,
          account = user.value.trim();
        const keep = c.admin_hint && !cleared && bot.value === initial && !account;
        if (on && (!bot.value || (!account && !keep)))
          throw Error("请选择机器人并填写接收私信的管理员账号。");
        const payload = {
          action: "configure",
          alerts_enabled: on,
          alerts_preset: intensity.value,
          alerts_bot: bot.value,
          alerts_recovery: recovery.querySelector("input").checked,
        };
        if (!keep) payload.alerts_admin = account;
        save.disabled = true;
        try {
          await change(d, payload);
          if (save.isConnected) dlg.close();
          notify(on ? "通知设置已保存" : "设置已保存，管理员私信已关闭");
        } finally {
          save.disabled = false;
        }
      }),
      "save",
      "primary",
    );
    const dlg = modal(
      "模型报错通知",
      div(
        "stack",
        enabled,
        field("发送机器人", bot),
        div("stack tight", field("管理员账号", user), note, drop),
        field("提醒灵敏度", intensity),
        explain,
        recovery,
        info(
          "启用或更换接收人后从新请求开始。私信只含时间、服务商、模型、统计和主要发起方，不含聊天内容。暂停记录不影响通知。",
        ),
      ),
      [btn("取消", () => dlg.close()), save],
    );
    update();
  }
  function mute(d) {
    const minutes = select("静默时长", { 30: "30 分钟", 60: "1 小时", 240: "4 小时", 1440: "24 小时" }, "60");
    const ok = btn(
      "开始静默",
      safe(async () => {
        ok.disabled = true;
        try {
          await change(d, { action: "mute", minutes: +minutes.value });
          if (ok.isConnected) dlg.close();
          notify("已暂停私信，事件仍会记录");
        } finally {
          ok.disabled = false;
        }
      }),
      "pause",
      "primary",
    );
    const dlg = modal(
      "临时静默",
      div(
        "stack",
        field("静默时长", minutes),
        info("静默期间继续累计报错。到期后只通知新事件，不补发静默期间的消息。"),
      ),
      [btn("取消", () => dlg.close()), ok],
    );
  }
  function test(d) {
    confirmAction(
      "发送测试私信",
      "将通过 " +
        d.config.alerts_bot +
        " 给已保存的管理员 " +
        d.config.admin_hint +
        " 发送一条固定测试消息，不调用模型。",
      "确认发送",
      async () => {
        const next = await change(d, { action: "test", confirm: true });
        if (next.test_result !== "accepted") throw Error(next.results[next.test_result] || "发送失败");
        setTimeout(() => notify("测试通知已交给平台，请在私聊中核对"), 0);
      },
      false,
    );
  }
  function settingsBar(d) {
    const c = d.config,
      on = c.alerts_enabled,
      muted = isMuted(d);
    const now = on
      ? muted
        ? "静默中"
        : d.issue
          ? "检查异常"
          : d.last_check
            ? "监测中"
            : "等待检查"
      : "已关闭";
    return panel(
      ["管理员私信", tag(now, !on ? "" : muted || d.issue ? "warn" : "ok")],
      div(
        "stack tight",
        rule(d, c.alerts_preset),
        div(
          "row wrap small muted",
          span("inline", icon("sliders-horizontal", 14), levels[c.alerts_preset] || "未设置"),
          on && span("", c.alerts_bot + " · " + c.admin_hint),
          span("", c.alerts_recovery ? "含恢复提醒" : "仅提醒报错"),
          on && d.last_check && span("", "最近检查 " + date(d.last_check, true)),
          muted && span("", "静默至 " + date(d.muted_until, true)),
        ),
        d.issue && info(d.issue, "warn"),
        on &&
          div(
            "row wrap",
            muted
              ? btn(
                  "解除静默",
                  safe(async () => {
                    await change(d, { action: "mute", minutes: 0 });
                    notify("已解除静默");
                  }),
                  "play",
                  "slim",
                )
              : btn("临时静默", () => mute(d), "pause", "slim"),
            !muted && btn("测试私信", () => test(d), "send", "slim"),
            btn("查看通知历史", () => open("history"), "history", "slim ghost"),
          ),
      ),
      div(
        "row wrap",
        btn("试算通知次数", () => open("preview"), "chart-no-axes-combined", "slim"),
        btn("通知设置", () => configure(d, c.alerts_preset, c.alerts_recovery), "settings-2", "primary"),
      ),
      "alerts-settings",
    );
  }
  function recentErrors(d) {
    const r = d.recent;
    if (!r?.available) return info(r?.reason || "最近 24 小时的请求统计暂不可用。", "warn");
    function inspect(row) {
      T.requests.move(
        {
          window: "24h",
          anchor: r.anchor,
          through_id: r.through_id,
          status: "error",
          provider: row?.provider,
          model: row?.model,
        },
        "rows",
      );
    }
    const valid = r.completed + r.errors;
    const metric = (title, value, cls = "") =>
      div("alert-stat", span("small muted", title), h("b", { class: cls }, value));
    const groups = r.groups.map((row) => {
      const content = [
        span("alert-line", h("b", {}, row.model), span("small muted", row.provider)),
        span(
          "alert-line",
          h("b", {}, fmt(row.errors) + " 次报错"),
          span("small muted", "有效请求 " + fmt(row.valid) + " 次"),
        ),
        tag(pct(row.errors, row.valid), row.errors * 2 >= row.valid ? "warn" : ""),
        row.can_filter && icon("chevron-right", 15),
      ];
      return row.can_filter
        ? btn(content, () => inspect(row), "", "alert-recent-row", { title: "查看这个模型的逐次报错请求" })
        : div("alert-recent-row", content);
    });
    return panel(
      "最近 24 小时",
      [
        div(
          "alert-stats",
          metric("全部请求", fmt(r.total)),
          metric("报错请求", fmt(r.errors), r.errors ? "alert-error-count" : ""),
          metric("错误率", pct(r.errors, valid)),
          metric("报错模型（按服务商区分）", fmt(r.affected)),
        ),
        groups.length
          ? div("alert-recent-list", groups)
          : div("muted small", r.total ? "这段时间没有报错请求。" : "这段时间还没有原生请求记录。"),
        div(
          "muted small",
          (r.affected > r.groups.length ? "列出报错次数最多的 5 组。" : "") +
            "错误率只计算完成和报错的请求。" +
            fmt(r.aborted) +
            " 次中断不参与。",
        ),
      ],
      r.errors ? btn("查看全部报错", () => inspect(), "arrow-up-right", "slim") : null,
      "alert-recent",
    );
  }
  function previewControls(d, p) {
    if (!levels[preset])
      preset = Object.hasOwn(levels, d.config.alerts_preset) ? d.config.alerts_preset : "balanced";
    recover ??= d.config.alerts_recovery;
    const windowPicker = choices(
      "试算时段",
      times,
      S.alertWindow || "7d",
      (key) => {
        S.alertWindow = key;
        picks.preview = "";
        T.refresh();
      },
      "data-window",
    );
    const header = div(
      "between wrap",
      windowPicker,
      span(
        "small muted",
        p?.available ? date(p.since, true) + " 至 " + date(p.until, true) + " · 只读试算" : "只读试算",
      ),
    );
    if (!p?.available) return [header, info(p?.reason || "无法读取原生统计。", "warn")];
    const levelsPick = choices(
      "试算灵敏度",
      { sensitive: "敏感", balanced: "均衡 · 推荐", quiet: "安静" },
      preset,
      (k) => {
        preset = k;
        picks.preview = "";
        render(d, p);
        document.querySelector('[data-level="' + k + '"]')?.focus({ preventScroll: true });
      },
      "data-level",
      "time-picker",
    );
    const a = p.presets[preset],
      r = recover ? a.recoveries : 0;
    const form = div(
      "alert-controls",
      div("between wrap", h("h2", { class: "row" }, icon("sliders-horizontal"), "提醒灵敏度"), levelsPick),
      rule(d, preset),
      toggle(
        "恢复时再提醒一次",
        recover,
        (e) => {
          recover = e.target.checked;
          render(d, p);
          document.querySelector('[name="simulate_recovery"]')?.focus({ preventScroll: true });
        },
        "simulate_recovery",
      ),
    );
    const output = h(
      "div",
      { class: "alert-outcome", "aria-live": "polite", "aria-atomic": "true" },
      div("muted row", icon("bell-ring"), "按这段历史估算"),
      div("alert-amount", h("b", {}, fmt(a.reports + r)), " 条私信"),
      div(
        "small muted",
        fmt(a.reports) + " 条报错 · " + fmt(r) + " 条恢复 · " + fmt(p.errors) + " 次请求报错",
      ),
      btn("用这组规则设置通知", () => configure(d, preset, recover), "settings-2", "slim"),
    );
    const note = div(
      "row muted small alert-safety",
      icon("shield-check"),
      span(
        "",
        "只读试算，不会发送消息或改动设置。共 " +
          fmt(p.total) +
          " 次请求，" +
          fmt(p.aborted) +
          " 次中断不参与。",
      ),
    );
    return [header, div("panel alert-simulator", form, output), note, explorer(d, a.events, true, a.reports)];
  }
  function jump(e, caller) {
    const q = {
      window: "custom",
      start_ts: e.first_start,
      end_ts: e.last_start,
      model: e.model,
      provider: e.provider,
      status: "error",
      through_id: e.through_id,
    };
    if (caller === "未标注发起方") q.scope = "unassigned";
    else if (caller) q.caller = caller;
    T.requests.move(q, "rows");
  }
  function eventState(e, d) {
    if (e.end) return ["已恢复", "ok"];
    if (e.closed === "reset") return ["已停止", ""];
    if (e.closed || d.now - e.latest >= 300) return ["待确认", "warn"];
    return ["持续报错", "bad"];
  }
  function eventInspector(d, e, simulated, back) {
    const hidden = [e.provider, e.model].some((v) => v.startsWith("已隐藏"));
    const send = d.history.filter((v) => v.ref === e.ref);
    const count = Object.entries(e.callers).sort((a, b) => b[1] - a[1]);
    const canRecover = simulated ? recover : d.config.alerts_recovery;
    const pane = div("stack tight");
    const title = div(
      "between wrap",
      h("h2", { class: "row" }, icon("messages-square"), simulated ? "管理员私信预览" : "事件详情"),
      tag(...eventState(e, d)),
    );
    const mark = (text, time, ic = "clock-3") =>
      div("between wrap small", span("inline muted", icon(ic, 14), text), span("", date(time, true)));
    const time = Math.max(0, Math.round(e.trigger - e.first));
    const callers = div(
      "alert-by",
      div(
        "between",
        h("b", {}, "累计报错的发起方"),
        h("b", { class: "accent-count" }, "共 " + fmt(e.count) + " 次"),
      ),
      count.map(([name, n]) =>
        div(
          "between item",
          !hidden && !name.startsWith("已隐藏")
            ? btn([span("", name), icon("arrow-up-right", 13)], () => jump(e, name), "", "link", {
                title: "查看这一发起方的同期报错",
              })
            : span("", name),
          h("b", {}, fmt(n) + " 次"),
        ),
      ),
    );
    const first = div(
      "alert-letter",
      div(
        "between wrap",
        span("row", icon("triangle-alert"), "模型请求集中报错"),
        span("muted small", date(e.trigger, true)),
      ),
      h("strong", {}, e.model),
      span("muted small", "服务商 " + e.provider),
      h(
        "p",
        {},
        "近 5 分钟共 " +
          fmt(e.total) +
          " 次有效请求，" +
          fmt(e.errors) +
          " 次报错，错误率 " +
          pct(e.errors, e.total) +
          "。",
      ),
      h("p", {}, "主要发起方　" + e.top + "（" + fmt(e.top_count) + " 次报错）"),
    );
    const recovery =
      e.end &&
      canRecover &&
      simulated &&
      div(
        "alert-letter recovered",
        div(
          "between wrap",
          span("row", icon("circle-check"), "模型请求已恢复"),
          span("muted small", date(e.end, true)),
        ),
        h(
          "p",
          {},
          e.provider +
            " · " +
            e.model +
            " 已连续成功至少 3 次，近 5 分钟没有新错误。累计报错 " +
            fmt(e.count) +
            " 次。",
        ),
      );
    fill(
      pane,
      title,
      first,
      recovery,
      div(
        "alert-timeline",
        mark("首次报错", e.first),
        mark("触发提醒条件" + (time ? "（约 " + fmt(time) + " 秒后）" : ""), e.trigger, "bell-ring"),
        mark("最后报错", e.latest),
        e.end && mark("确认恢复", e.end, "circle-check"),
        !e.end && !e.closed && span("muted small", "等待后续成功请求确认恢复，长时间无请求不会判为恢复。"),
        !simulated &&
          send.map((row) => mark(kinds[row.kind] + " · " + d.results[row.result], row.ts, "send")),
      ),
      callers,
      span(
        "muted small",
        "发起方只说明谁调用了模型。请求报错后可能重试成功，无法仅凭次数判断用户是否收到回复。",
      ),
      !hidden && btn("查看同期报错请求", () => jump(e), "arrow-up-right", "slim"),
      hidden && span("muted small", "标识已隐藏，无法按名称查询。"),
      mobile() && btn("返回事件列表", back, "arrow-left", "ghost slim"),
    );
    return pane;
  }
  function explorer(d, events, simulated, total) {
    if (!events.length)
      return panel(
        simulated ? "试算事件" : "模型报错事件",
        empty(
          simulated ? "这段时间没有达到提醒条件的请求" : "等待新请求达到提醒条件",
          !simulated && btn("用历史请求试算", () => open("preview"), "history", "slim"),
          "bell-ring",
        ),
      );
    const key = simulated ? "preview" : "live";
    const side = h("section", { class: "panel alert-inspector", tabindex: -1 });
    const list = div("alert-list");
    const badge = tag("");
    function pick(e, focus = false) {
      picks[key] = e.ref;
      for (const b of list.children) b.setAttribute("aria-pressed", String(b.dataset.ref === e.ref));
      fill(
        side,
        eventInspector(d, e, simulated, () => {
          const row = list.querySelector('[aria-pressed="true"]');
          row?.focus();
          row?.scrollIntoView({ block: "center" });
        }),
      );
      if (mobile() && focus) {
        side.focus({ preventScroll: true });
        side.scrollIntoView({ block: "start" });
      }
    }
    const input = h("input", {
      type: "search",
      placeholder: "模型、服务商或插件",
      value: search,
      "aria-label": "筛选报错事件",
      oninput: () => {
        search = input.value;
        paint();
      },
    });
    const sort = select("事件排序", { recent: "最近触发", largest: "报错最多" }, order, (e) => {
      order = e.target.value;
      picks[key] = "";
      paint();
    });
    const status = select("事件状态", { all: "全部状态", open: "未恢复", end: "已恢复" }, scope, (e) => {
      scope = e.target.value;
      paint();
    });
    function paint() {
      const items = events.filter((e) => {
        if ((scope === "open" && (e.end || e.closed)) || (scope === "end" && !e.end)) return false;
        return [e.provider, e.model, ...Object.keys(e.callers)]
          .join(" ")
          .toLowerCase()
          .includes(search.trim().toLowerCase());
      });
      if (order === "largest") items.sort((a, b) => b.count - a.count);
      fill(badge, fmt(items.length));
      if (!items.length) {
        fill(
          list,
          empty(
            "没有符合条件的事件",
            btn(
              "全部重置",
              () => {
                search = input.value = "";
                scope = status.value = "all";
                paint();
              },
              "",
              "slim",
            ),
          ),
        );
        fill(side, empty("请选择事件查看详情"));
        return;
      }
      fill(
        list,
        items.map((e) =>
          btn(
            [
              span("alert-line", h("b", {}, e.model), span("small muted", e.provider)),
              span("alert-line", span("small", date(e.trigger, true)), span("small muted", e.top)),
              span("alert-amount-small", h("b", {}, fmt(e.count) + " 次"), tag(...eventState(e, d))),
              icon("chevron-right", 15),
            ],
            () => pick(e, true),
            "",
            "alert-event",
            { "data-ref": e.ref },
          ),
        ),
      );
      pick(items.find((e) => e.ref === picks[key]) || items[0]);
    }
    paint();
    return div(
      "alert-pair",
      panel(
        [simulated ? "试算事件" : "模型报错事件", badge],
        [
          div("alert-search", input, status),
          list,
          span(
            "muted small",
            (total > events.length ? "列表只展示最近 " + events.length + " 件。" : "") +
              "每行显示触发时间、主要发起方和事件累计报错次数。",
          ),
        ],
        sort,
        "alert-events",
      ),
      side,
    );
  }
  function delivery(d) {
    const list = div("alert-deliveries");
    const filter = select(
      "通知结果",
      { all: "全部结果", accepted: "已交给平台", problem: "待核对", skip: "未发送" },
      historyFilter,
      (e) => {
        historyFilter = e.target.value;
        paint();
      },
    );
    function paint() {
      const status = (row) =>
        row.result === "accepted"
          ? "accepted"
          : ["pending", "failed", "timeout", "inactive"].includes(row.result)
            ? "problem"
            : "skip";
      const rows = d.history.filter((row) => historyFilter === "all" || historyFilter === status(row));
      fill(
        list,
        rows.length
          ? rows.map((row) => {
              const e = d.events.find((item) => item.ref === row.ref);
              const content = [
                span(
                  "alert-line",
                  h("b", {}, kinds[row.kind] + "通知"),
                  span("small muted", date(row.ts, true)),
                ),
                span("alert-line", row.model || "通道测试", span("small muted", row.provider || "固定文本")),
                span("small muted", row.bot + " · " + row.to),
                tag(
                  d.results[row.result] || "待核对",
                  status(row) === "accepted" ? "ok" : status(row) === "problem" ? "warn" : "",
                ),
              ];
              return e
                ? btn(
                    [...content, icon("chevron-right", 14)],
                    () => {
                      picks.live = row.ref;
                      scope = "all";
                      search = "";
                      open("live");
                    },
                    "",
                    "alert-delivery",
                    { title: "查看关联事件" },
                  )
                : div("alert-delivery", content);
            })
          : empty("还没有对应的通知记录", null, "history"),
      );
    }
    paint();
    return panel(
      "通知历史",
      [
        div("muted small", "最多保存最近 200 条。平台接收后仍可能出现消息未送达的情况，超时不自动重发。"),
        list,
      ],
      filter,
    );
  }
  function render(d, p) {
    const tab = currentKey();
    const focus = $("content").contains(document.activeElement) ? document.activeElement : null;
    const pos = document.querySelector(".alert-list")?.scrollTop || 0;
    const section =
      tab === "history"
        ? delivery(d)
        : tab === "preview"
          ? previewControls(d, p)
          : [
              settingsBar(d),
              !d.config.alerts_enabled &&
                !d.events.length &&
                div(
                  "row muted small alert-safety",
                  icon("shield-check"),
                  "尚未开启私信，仍可查看报错和试算通知次数。",
                ),
              recentErrors(d),
              (d.config.alerts_enabled || d.events.length > 0) &&
                explorer(d, d.events, false, d.events.length),
            ];
    const notes = h(
      "details",
      { class: "fold alert-notes" },
      h("summary", {}, icon("chevron-right"), "计数、恢复和隐私规则"),
      div(
        "stack tight",
        h(
          "p",
          {},
          "只读取 AstrBot 已保存的原生请求，不读聊天内容。包含其他插件发起的调用和未标明发起方的调用。使用独立客户端绕过 AstrBot 的请求无法统计。",
        ),
        h(
          "p",
          {},
          "每次重试单独计数。错误率为错误次数除以完成与错误次数之和，主动中断不参与。一个事件不等于一次用户对话失败。",
        ),
        h(
          "p",
          {},
          "每 " +
            d.interval +
            " 秒检查新请求。持续报错只提醒一次，同一线路 30 分钟内不重复通知。一分钟最多尝试 6 条自动私信。超过 24 小时没有再报错时，后续报错可单独成件。",
        ),
        h(
          "p",
          {},
          "只有连续成功至少 3 次、且 5 分钟没有新错误才确认恢复。恢复私信只发给此前已成功提交报错通知的同一管理员。",
        ),
        h(
          "p",
          {},
          "历史试算按请求开始时间选取范围、按完成时间判断触发。估算假设私信通道正常且未静默。实际提醒还会受到启用时刻、限频、写入延迟和收件人设置影响。",
        ),
        h(
          "p",
          {},
          "后台只保存近期窗口、未结事件、最近 200 件事件和 200 条投递结果。暂停对话采集、清理聊天正文或排除会话不改变原生统计。通知不包含聊天、会话标识、工具参数或异常原文。",
        ),
      ),
    );
    fill($("content"), nav(), section, notes);
    const visible = document.querySelector(".alert-list");
    if (visible) {
      visible.scrollTop = pos;
      const active = visible.querySelector('[aria-pressed="true"]');
      if (active) {
        const rect = active.getBoundingClientRect(),
          box = visible.getBoundingClientRect();
        if (rect.top < box.top || rect.bottom > box.bottom) visible.scrollTop += rect.top - box.top;
      }
      if (focus?.classList.contains("alert-event")) active?.focus({ preventScroll: true });
    }
  }
  Object.assign(T, { alerts: { nav, open, render } });
})(Trace);
