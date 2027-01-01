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
    price,
    stringify,
    flagNames,
    profiles,
    modes,
    status,
    colors,
    owner,
    select,
    empty,
    panel,
    info,
    kv,
    notify,
    fail,
    safe,
    copy,
    download,
    modal,
    get,
    post,
  } = T;
  let record,
    section,
    activeOwner,
    drawer,
    content,
    menu,
    actions,
    findBox,
    findCount,
    searchPanel,
    returnFocus;
  let loading = 0,
    searchTimer,
    search = null,
    fullscreen = false,
    large = T.pref("readLarge") === "1";
  // 只在当前页面的内存中暂存尚未提交的备注，切章节、切记录不会丢失。
  const drafts = new Map();
  const codeLen = (text) => {
    let n = 0;
    for (const ch of text) n++;
    return n;
  };
  const bodyText = (v, cls = "") => h("pre", { class: "text " + cls }, v);
  const nonempty = (v) => v !== null && v !== undefined && v !== "";
  const own = (name) =>
    owner(name, () => {
      activeOwner = name || "unknown";
      showSection("changes");
    });
  const labels = {
    system: "系统提示",
    prompt: "本轮输入",
    messages: "历史消息",
    extra: "额外注入",
    tools: "工具定义",
  };
  function annotated(text, ranges) {
    if (!ranges?.length) return bodyText(text);
    const pre = bodyText("", "annotated");
    const chars = Array.from(text);
    let last = 0;
    for (const r of [...ranges].sort((a, b) => a.start - b.start)) {
      if (!Number.isInteger(r.start) || r.start < last || !(r.end > r.start) || r.end > chars.length)
        continue;
      const ownerName = r.plugin || "unknown";
      const mark = h(
        "mark",
        {
          class: "attribution",
          title: ownerName,
          role: "button",
          tabindex: 0,
          "aria-label": "查看 " + ownerName + " 的改动",
          onkeydown: (e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              e.currentTarget.click();
            }
          },
          onclick: () => {
            activeOwner = ownerName;
            showSection("changes");
          },
        },
        chars.slice(r.start, r.end).join(""),
      );
      mark.style.setProperty("--owner", colors(ownerName));
      pre.append(chars.slice(last, r.start).join(""), mark);
      last = r.end;
    }
    pre.append(chars.slice(last).join(""));
    return pre;
  }
  // 仅用文本节点处理 Markdown 的标题、引用、列表、强调、行内代码和代码块。
  function markdown(text) {
    const result = div("markdown");
    let code = null;
    for (const line of text.split(/\r?\n/)) {
      if (line.startsWith("```")) {
        if (code) {
          result.append(bodyText(code.join("\n"), "code"));
          code = null;
        } else code = [];
      } else if (code) code.push(line);
      else {
        const head = line.match(/^(#{1,6})\s+(.*)/);
        const quote = line.startsWith("> ");
        const li = /^[-*] /.test(line);
        const el = h(head ? "h" + Math.min(6, head[1].length + 2) : quote ? "blockquote" : "p", {
          class: li ? "md-item" : "",
        });
        const str = head ? head[2] : quote || li ? line.slice(2) : line;
        let pos = 0;
        for (const m of str.matchAll(/`([^`\n]+)`|\*\*([^*\n]+)\*\*/g)) {
          el.append(str.slice(pos, m.index), h(m[1] ? "code" : "strong", {}, m[1] || m[2]));
          pos = m.index + m[0].length;
        }
        el.append(str.slice(pos) || (!str ? "\u00a0" : ""));
        result.append(el);
      }
    }
    if (code) result.append(bodyText(code.join("\n"), "code"));
    return result;
  }
  function lazy(summary, render, open = false, cls = "") {
    const d = h("details", { class: "fold " + cls }, h("summary", {}, icon("chevron-right", 15), summary));
    let loaded = false;
    d.materialize = () => {
      if (!loaded) {
        loaded = true;
        d.append(render());
      }
    };
    d.addEventListener("toggle", () => {
      if (d.open) d.materialize();
    });
    if (open) {
      d.open = true;
      d.materialize();
    }
    return d;
  }
  function block(title, val, options = {}) {
    const text = stringify(val);
    const { ranges, md = true, fold = false, emptyNote = "未采集或内容为空" } = options;
    const tools = div("inline");
    const body = div("body-copy");
    let preview = false;
    const paint = () =>
      fill(body, !text ? div("muted padded", emptyNote) : preview ? markdown(text) : annotated(text, ranges));
    if (text) {
      if (md && typeof val === "string") {
        const toggle = btn(
          "Markdown",
          () => {
            preview = !preview;
            toggle.textContent = preview ? "原文" : "Markdown";
            paint();
          },
          "",
          "ghost slim",
          { title: "纯文本安全预览，不加载图片或外链" },
        );
        tools.append(toggle);
      }
      tools.append(ib("复制" + title, () => copy(text), "copy", "ghost"));
    }
    const head = div("subhead", span("title", title), span("muted small", fmt(codeLen(text)) + " 字"), tools);
    const render = () => {
      paint();
      return body;
    };
    if ((fold || text.length > 5000) && text)
      return lazy(
        div(
          "fold-row",
          span("title", title),
          span("muted small", fmt(codeLen(text)) + " 字 · 展开全文"),
          !fold && typeof val === "string" && span("fold-preview", text.slice(0, 210).replace(/\s+/g, " ")),
        ),
        () => div("", div("fold-tools", tools), render()),
      );
    return div("block", head, render());
  }
  function comparison(before, after, orig = "修改前", dest = "修改后") {
    return div(
      "compare",
      block(orig, before ?? "", { emptyNote: "（空）" }),
      block(dest, after ?? "", { emptyNote: "（空）" }),
    );
  }
  function showSummary() {
    const r = record,
      a = r.analysis || {},
      u = a.usage || {},
      s = r.session || {},
      ag = r.agent || {},
      out = r.output || {};
    const originals = a.original_bytes,
      mode = r.meta?.capture_profile;
    const linked = div("owners", allOwners().map(own));
    const pendingNote = span("small warn-text", drafts.has(r.id) ? "尚未保存" : "");
    const note = h("textarea", {
      "aria-label": "记录备注",
      maxlength: 8000,
      rows: 2,
      placeholder: "写下排查结论或复现条件",
      value: drafts.get(r.id) ?? r.mark?.note ?? "",
      oninput: () => {
        if (note.value === (r.mark?.note || "")) drafts.delete(r.id);
        else drafts.set(r.id, note.value);
        pendingNote.textContent = drafts.has(r.id) ? "尚未保存" : "";
      },
    });
    const box = div(
      "stack",
      r.note && info(r.note, "warn"),
      ag.error && block("Agent 错误", ag.error),
      r.truncated &&
        info(
          (r.truncation?.reason || "旧记录已截断") +
            " · " +
            (r.truncation?.fields?.join("、") || "旧版本未保存裁剪字段") +
            "。未保存的部分无法恢复。",
          "warn",
        ),
      div(
        "inline wrap",
        status(a.status || r.status),
        tag((profiles[mode] || "旧版记录") + (mode ? "采集" : "")),
        tag(modes[r.meta?.attribution_mode] || "未标记"),
        (a.flags || []).map((f) => tag(flagNames[f] || f, "warn")),
      ),
      kv([
        ["模型", r.provider?.model],
        ["服务商", r.provider?.id],
        ["记录时间", date(r.ts)],
        ["耗时", ms(r.duration_ms)],
        ["首 Token", ms(ag.first_token_ms)],
        ["Agent 步数", fmt(ag.steps)],
        ["输入 Token", fmt(u.prompt_tokens)],
        ["输出 Token", fmt(u.completion_tokens)],
        ["缓存命中 Token", fmt(u.cached_tokens)],
        ["合计 Token", fmt(u.total_tokens)],
        usagePrice(u, a.currency),
        ["统计来源", u.source === "agent" ? "Agent 累计" : u.source === "response" ? "末轮响应" : "未上报"],
      ]),
      block("本轮输入", r.input?.prompt, {
        ranges: r.input?.prompt_annotations,
        emptyNote: "无独立 Prompt，可查看历史消息与 Agent 上下文",
      }),
      block("原始回复", out.text, { emptyNote: "未捕获文本，查看工具与时间线了解详情" }),
      allOwners().length
        ? div("stack tight", h("h3", {}, "插件归属 · " + allOwners().length), linked)
        : info("未记录可确定的修改来源"),
      h("h3", {}, "会话与记录"),
      kv([
        ["平台", s.platform],
        ["发送者", s.sender_name],
        ["发送者 ID", s.sender_id],
        ["群号", s.group_id],
        ["会话 UMO", s.umo],
        ["对话 ID", s.conversation_id],
        ["事件 ID", r.event_id],
        ["记录 ID", r.id],
        ["Trace ID", r.trace_id],
        ["处理前大小", originals ? bytes(originals) : "未记录"],
        ["保留大小", bytes(a.raw_bytes)],
        ["发送通知", r.stages?.sent?.length ? fmt(r.stages.sent.length) + " 条" : "未观测到"],
      ]),
      div(
        "row wrap",
        btn("筛选该会话", () => jump({ umo_exact: s.umo }), "filter", "", { disabled: !s.umo }),
        btn("复制记录 ID", () => copy(r.id), "copy"),
        btn("复制会话 UMO", () => copy(s.umo), "copy", "", { disabled: !s.umo }),
      ),
      div(
        "stack tight",
        div("row", h("h3", {}, "备注"), pendingNote),
        note,
        div(
          "row",
          btn(
            "保存备注",
            safe(async () => {
              const submitted = note.value;
              await saveMark(!!r.mark?.pinned, submitted);
              if (drafts.get(r.id) === submitted) drafts.delete(r.id);
              if (r !== record) return;
              if (note.value === submitted) note.value = r.mark.note;
              pendingNote.textContent = drafts.has(r.id) ? "尚未保存" : "";
              notify("备注已保存");
            }),
            "save",
            "primary",
          ),
        ),
      ),
    );
    return box;
  }
  function inputBlock(type) {
    const inp = record.input;
    if (!inp) return empty("本次没有采集输入");
    const sp = inp.system_prompt || {};
    const prompt = type === "prompt";
    const title = prompt ? "本轮输入 · Prompt" : "系统提示 · System";
    const ranges = prompt ? inp.prompt_annotations : sp.annotations || inp.system_prompt_annotations;
    const text = prompt ? inp.prompt : typeof sp === "string" ? sp : sp.text;
    const before = prompt ? inp.prompt_before : sp.before;
    const sources = [...new Set((ranges || []).map((x) => x.plugin || "unknown"))];
    return div(
      "stack",
      prompt
        ? div("row wrap", tag("图片 " + fmt(inp.image_count || 0)), tag("音频 " + fmt(inp.audio_count || 0)))
        : null,
      sources.length ? div("owners", sources.map(own)) : null,
      block(title, text, { ranges }),
      before != null
        ? lazy("基线与终态对比", () => comparison(before, text, "其他插件处理前", "请求就绪"))
        : null,
      ranges?.length
        ? lazy("全部归属片段 · " + ranges.length, () =>
            div(
              "stack",
              ranges.map((r) =>
                div(
                  "stack tight",
                  div("row wrap", own(r.plugin), span("muted", "字符 " + r.start + " 至 " + r.end)),
                  block("归属片段", r.fragment),
                ),
              ),
            ),
          )
        : null,
    );
  }
  function messages(items, what) {
    if (!items?.length) return empty("本次没有" + what);
    return div(
      "stack",
      items.map((m, i) => {
        const ann = m.annotation || {};
        return lazy(
          div(
            "fold-row",
            span("num", i + 1),
            tag(m.role || "未知", "info"),
            m.name,
            ann.plugin && span("muted", ann.plugin),
            m.tool_call && tag("工具请求"),
            span("muted small", fmt(codeLen(m.content || "")) + " 字"),
          ),
          () =>
            div(
              "stack tight",
              ann.plugin && own(ann.plugin),
              m.tool_call_id && span("mono", "调用 ID " + m.tool_call_id),
              ann.before != null ? comparison(ann.before, m.content) : block("消息正文", m.content),
              m.tool_calls?.length
                ? block("工具调用与参数", m.tool_calls)
                : m.tool_call_names?.length
                  ? block("工具名称", m.tool_call_names)
                  : null,
              m.reasoning_content && block("模型返回的思考", m.reasoning_content),
            ),
          items.length < 8 || i === items.length - 1,
        );
      }),
    );
  }
  function extras() {
    const items = record.input?.extra_parts || [];
    if (!items.length) return empty("本次没有额外内容块");
    return div(
      "stack",
      items.map((p, i) =>
        div(
          "stack tight",
          div(
            "row wrap",
            span("num", i + 1),
            p.source && p.source !== "core" ? own(p.source) : tag("框架"),
            p.temp && tag("临时内容"),
          ),
          block("额外内容", p.text),
          p.reasoning_content && block("附加思考字段", p.reasoning_content),
        ),
      ),
    );
  }
  function allOwners() {
    return [
      ...new Set(
        [
          ...(record.analysis?.plugins_all || []),
          ...(record.attribution_plugins || []),
          ...Object.keys(record.analysis?.plugins || {}),
          ...(record.input?.plugin_changes || []).map((c) => c.plugin || "unknown"),
          ...(record.output_changes || []).map((c) => c.plugin || "unknown"),
        ].filter(Boolean),
      ),
    ];
  }
  function changes() {
    const a = record.analysis || {};
    const names = allOwners();
    const list = [...(record.input?.plugin_changes || []), ...(record.output_changes || [])].sort(
      (x, y) => (x.elapsed_ms || 0) - (y.elapsed_ms || 0),
    );
    const relevant = list.filter((c) => !activeOwner || (c.plugin || "unknown") === activeOwner);
    const metric = activeOwner && a.plugins?.[activeOwner];
    const repeats = (a.duplicates || []).map((x) => x.map((n) => n + 1).join("、")).join(" / ");
    return div(
      "stack",
      div(
        "owners",
        btn(
          "全部 " + names.length,
          () => {
            activeOwner = "";
            showSection("changes");
          },
          "",
          activeOwner ? "slim" : "primary slim",
        ),
        names.map((n) =>
          owner(
            n,
            () => {
              activeOwner = n;
              showSection("changes");
            },
            activeOwner === n ? "chosen" : "",
          ),
        ),
      ),
      activeOwner &&
        div(
          "row wrap",
          activeOwner !== "unknown" && btn("筛选该插件的记录", () => jump({ plugin: activeOwner }), "filter"),
          btn("复制插件名", () => copy(activeOwner), "copy"),
        ),
      metric &&
        kv([
          ["输入改动", fmt(metric[0])],
          ["正增字符", fmt(metric[1])],
          ["估计新增 Token", fmt(metric[2])],
          ["重复片段", fmt(metric[3])],
        ]),
      repeats && !activeOwner && info("以下输入改动包含重复片段，按原始序号分组 " + repeats, "warn"),
      !relevant.length &&
        empty(
          "没有可展示的修改片段",
          names.length ? "旧记录可能仅保留归属标注，请检查输入原文。" : "未采集到插件修改。",
        ),
      relevant.map((c) => {
        const type = c.op || (c.stage === "response" ? "修改模型回复" : "修改装饰结果");
        const after = c.after ?? c.fragment;
        return div(
          "change",
          div(
            "row wrap",
            own(c.plugin),
            h("strong", {}, type),
            c.index != null && tag("第 " + (c.index + 1) + " 条"),
            c.elapsed_ms != null && span("muted", ms(c.elapsed_ms)),
          ),
          c.before != null ? comparison(c.before, after) : block("新增片段", after),
          (c.previous_calls || c.tool_calls) &&
            comparison(c.previous_calls, c.tool_calls, "修改前的工具请求", "修改后的工具请求"),
          (c.previous_reasoning || c.reasoning_content) &&
            comparison(c.previous_reasoning, c.reasoning_content, "修改前的思考字段", "修改后的思考字段"),
        );
      }),
    );
  }
  function tools() {
    const items = record.input?.available_tools || [],
      turns = record.tool_turns || [],
      used = new Set(turns.map((t) => t.tool));
    const list = div("stack tight");
    const query = h("input", {
      type: "search",
      placeholder: "搜索工具名称、参数、来源或描述",
      "aria-label": "搜索工具清单",
      oninput: render,
    });
    const toggle = h("input", { type: "checkbox", onchange: render });
    const count = span("muted small");
    function render() {
      const q = query.value.trim().toLowerCase();
      const found = items.filter(
        (t) => (!toggle.checked || used.has(t.name)) && (!q || stringify(t).toLowerCase().includes(q)),
      );
      count.textContent = found.length + " / " + items.length;
      fill(
        list,
        found.length
          ? found.map((t) =>
              lazy(
                div(
                  "fold-row",
                  span("mono tool-name", t.name),
                  used.has(t.name) && tag("已调用", "ok"),
                  t.owner && span("muted", t.owner),
                ),
                () =>
                  div(
                    "stack tight",
                    block("完整描述", t.description),
                    block("参数定义", t.parameters ?? t.input_schema, {
                      emptyNote: "该记录没有保存参数定义",
                    }),
                  ),
              ),
            )
          : empty("没有符合条件的工具"),
      );
    }
    render();
    return div(
      "stack",
      div("row wrap", query, h("label", { class: "check" }, toggle, "只看本次调用"), count),
      list,
    );
  }
  function turns() {
    const items = record.tool_turns || [];
    return items.length
      ? div(
          "stack",
          items.map((t, i) =>
            lazy(
              div(
                "fold-row",
                span("num", i + 1),
                span("mono tool-name", t.tool),
                t.is_error
                  ? tag("报错", "bad")
                  : t.pending || t.unfinished
                    ? tag("未结束", "warn")
                    : tag(t.direct ? "无返回对象" : "已返回", "ok"),
                span("muted", ms(t.duration_ms)),
              ),
              () =>
                div(
                  "stack tight",
                  kv([
                    ["调用 ID", t.id],
                    ["开始时间", date(t.ts)],
                    ["开始偏移", ms(t.start_ms)],
                    ["返回偏移", ms(t.elapsed_ms)],
                  ]),
                  block("调用参数", t.args),
                  t.final_args && block("执行后参数", t.final_args),
                  block("工具返回", t.result, {
                    emptyNote: t.direct ? "框架未返回工具对象" : "未保存文本结果",
                  }),
                  t.content && block("结构化内容", t.content),
                  btn("查看同工具记录", () => jump({ tool: t.tool }), "filter"),
                ),
              true,
            ),
          ),
        )
      : empty("本次没有捕获到工具调用");
  }
  function usagePrice(u, currency) {
    if (u.pricing_mode === "per_call")
      return ["按次单价", price(u.unit_price, currency) + " / 次 · 总额见模型分析"];
    return ["预估费用", price(u.cost, currency)];
  }
  function usage() {
    const a = record.analysis || {},
      u = a.usage || {},
      ag = record.agent || {},
      last = record.output?.usage || {};
    const limit = a.context_limit || 0,
      used = a.current_context_tokens;
    const parts = Object.entries(a.context || {}),
      sum = parts.reduce((n, [, v]) => n + v.tokens, 0);
    return div(
      "stack",
      h("h3", {}, "Agent 与末轮用量"),
      kv([
        ["用量来源", u.source === "agent" ? "Agent 累计" : u.source === "response" ? "末轮响应" : "未上报"],
        ["合计 Token", fmt(u.total_tokens)],
        ["缓存命中", fmt(u.cached_tokens)],
        ["首 Token", ms(ag.first_token_ms)],
        ["Agent 步数", fmt(ag.steps)],
        usagePrice(u, a.currency),
      ]),
      u.pricing_mode === "per_call" &&
        info("一条对话可能包含多次模型请求。请在「模型分析 → 逐次明细」查看每次请求的费用。"),
      ag.usage && block("Agent 累计用量", ag.usage),
      block("末轮响应上报", Object.keys(last).length ? last : ""),
      h("h3", {}, "上下文窗口"),
      kv([
        ["上下文上限", fmt(limit || null)],
        ["框架当前上下文 / 末轮输入", fmt(used)],
        ["估计剩余", fmt(limit && used != null ? Math.max(0, limit - used) : null)],
      ]),
      limit > 0 &&
        used != null &&
        h("progress", { max: limit, value: Math.min(limit, used), "aria-label": "上下文占用" }),
      h("h3", {}, "初始请求组成"),
      parts.map(([key, p]) =>
        div(
          "component-row",
          span("", labels[key] || key),
          h("progress", { max: sum || 1, value: p.tokens, "aria-label": labels[key] || key }),
          span("muted", fmt(p.chars) + " 字 · 约 " + fmt(p.tokens) + " Token"),
        ),
      ),
      info(
        "组成按文字和工具定义粗估，不含后续轮次和媒体开销。累计用量可能包含多轮重复输入，不代表当前窗口占用。",
      ),
    );
  }
  function output() {
    const out = record.output;
    if (!out) return empty("没有捕获原始响应", record.note || record.agent?.error || "请查看工具与时间线");
    return div(
      "stack",
      kv([
        ["响应角色", out.role],
        ["响应 ID", out.id],
        [
          "捕获阶段",
          out.captured_before_decorate === false
            ? "Agent 结束补记"
            : out.captured_before_decorate
              ? "响应处理前"
              : "未知",
        ],
      ]),
      record.responses?.length
        ? block("此前轮次的原始响应与处理结果", record.responses, { fold: true })
        : null,
      block("原始回复正文", out.text),
      out.result_chain && block("原始消息组件", out.result_chain.components, { fold: true }),
      nonempty(out.reasoning) && block("服务商返回的思考字段", out.reasoning),
      out.tool_calls?.length ? block("响应中的工具请求", out.tool_calls) : null,
      out.usage && block("末轮用量", out.usage),
      out.raw_completion != null
        ? block("服务商原始对象", out.raw_completion)
        : info("本条未保存附加的服务商原始对象。可在存储与配置中开启，也可指定会话限时调试。"),
    );
  }
  function stages() {
    const st = record.stages || {},
      out = record.output || {};
    const sent = st.sent || [];
    return div(
      "stack",
      info("框架发送通知只能说明进入了发送路径。平台送达、流式片段或框架未暴露的处理过程可能无法观测。"),
      st.after_response
        ? comparison(out.text, st.after_response.text, "响应钩子前", "响应钩子后")
        : block("响应处理后", "", { emptyNote: "未捕获响应钩子结束阶段" }),
      st.after_response?.reasoning && block("处理后的思考字段", st.after_response.reasoning),
      st.before_decorate || st.decorated
        ? div(
            "stack tight",
            h("h3", {}, "装饰前后"),
            comparison(st.before_decorate?.text, st.decorated?.text, "装饰前", "装饰后"),
            block("装饰前组件", st.before_decorate?.components, { fold: true }),
            block("装饰后组件", st.decorated?.components, { fold: true }),
          )
        : info("未观测到装饰钩子。"),
      sent.length
        ? sent.map((s, i) =>
            div(
              "stack tight",
              div(
                "row wrap",
                span("num", i + 1),
                tag(s.source === "after_sent" ? "发送后结果快照" : "发送通知", "info"),
                s.streaming && tag("流式"),
                s.truncated && tag("框架已缩略", "warn"),
                span("muted", ms(s.elapsed_ms)),
              ),
              block("发送阶段文本", s.text),
              block("消息组件", s.components || s.component_types, { fold: true }),
            ),
          )
        : empty("没有观测到发送通知"),
      st.after_sent && block("发送后链快照", st.after_sent),
    );
  }
  function timeline() {
    const items = record.timeline || [];
    if (!items.length) return empty("该记录没有阶段时间线", "历史记录中已保留的字段可在原文中查看");
    return div(
      "stack",
      record.agent?.handler_errors?.length ? block("异常处理器", record.agent.handler_errors) : null,
      div(
        "timeline",
        items.map((t) =>
          div(
            "event",
            span("mono muted", ms(t.elapsed_ms)),
            span("point " + (t.error || t.status === "error" ? "bad" : "")),
            div(
              "stack tight",
              div(
                "row wrap",
                h("strong", {}, t.label),
                t.plugin && owner(t.plugin),
                t.duration_ms != null && tag(ms(t.duration_ms)),
                t.status && tag(T.stateNames[t.status] || t.status, t.status === "error" ? "bad" : ""),
              ),
              (t.hook || t.handler || t.call_id) &&
                span("small muted", [t.hook, t.handler, t.call_id].filter(Boolean).join(" · ")),
            ),
          ),
        ),
      ),
    );
  }
  function tree(key, value, depth = 0) {
    if (!value || typeof value !== "object") {
      return div(
        "leaf",
        span("key", key),
        span("scalar " + typeof value, JSON.stringify(value)),
        ib("复制字段", () => copy(stringify(value)), "copy", "ghost"),
      );
    }
    const keys = Object.keys(value);
    return lazy(
      [
        span("key", key),
        span("muted", Array.isArray(value) ? "数组 · " + keys.length : "对象 · " + keys.length),
      ],
      () =>
        div(
          "branches",
          keys.map((k) => tree(k, value[k], depth + 1)),
        ),
      depth < 1,
      "branch",
    );
  }
  function jsonView() {
    const box = div("stack tight");
    const nav = select("JSON 显示", { tree: "树形浏览", raw: "完整原文" }, "tree", paint);
    function paint() {
      fill(box, nav.value === "tree" ? tree("record", record) : bodyText(stringify(record), "raw"));
    }
    paint();
    return div(
      "stack",
      div(
        "row wrap",
        nav,
        btn("复制完整 JSON", () => copy(stringify(record)), "copy"),
        btn("导出 JSON", () => single(false), "download"),
      ),
      box,
    );
  }
  function tabs() {
    const r = record,
      i = r.input || {};
    return [
      ["summary", "调用概览", "layout-dashboard", showSummary],
      ["timeline", "时间线", "workflow", timeline, r.timeline?.length],
      ["changes", "插件归属", "blocks", changes, allOwners().length],
      ["system", "系统提示", "scroll-text", () => inputBlock("system")],
      ["prompt", "本轮输入", "message-square-text", () => inputBlock("prompt")],
      ["history", "历史消息", "history", () => messages(i.messages, "历史消息"), i.messages?.length],
      ["extras", "额外注入", "layers", extras, i.extra_parts?.length],
      [
        "agent",
        "Agent 上下文",
        "bot",
        () =>
          div(
            "stack",
            h("h3", {}, "运行开始 · " + (r.agent_messages?.length || 0) + " 条"),
            messages(r.agent_messages, "Agent 起始上下文"),
            r.agent_final_messages?.length
              ? lazy("运行结束 · " + r.agent_final_messages.length + " 条", () =>
                  messages(r.agent_final_messages, "Agent 最终上下文"),
                )
              : info("该记录未采集结束时的上下文。"),
          ),
        r.agent_messages?.length,
      ],
      ["tools", "工具定义", "wrench", tools, i.available_tools?.length],
      ["turns", "工具调用", "list-ordered", turns, r.tool_turns?.length],
      ["output", "原始响应", "text-quote", output],
      ["stages", "处理与发送", "send", stages, r.stages?.sent?.length],
      ["usage", "用量分析", "gauge", usage],
      ["json", "完整 JSON", "file-json-2", jsonView],
    ];
  }
  function expand(open) {
    const materialize = (node) => {
      if (node.matches("details")) {
        node.open = open;
        if (open) node.materialize?.();
      }
      for (const child of node.children) materialize(child);
    };
    materialize(content);
  }
  function drawMenu() {
    const focused = menu.contains(document.activeElement);
    const headers = { summary: "追踪", system: "请求内容", tools: "执行过程", output: "回复与用量" };
    fill(
      menu,
      tabs().flatMap(([key, title, ic, , count]) => [
        headers[key] && span("section-caption", headers[key]),
        btn(
          [span("", title), count != null ? span("counter", fmt(count)) : null],
          () => {
            activeOwner = "";
            showSection(key);
          },
          ic,
          "section-link" + (section === key ? " selected" : ""),
          { "aria-current": section === key ? "page" : null, "data-tab": key },
        ),
      ]),
    );
    if (!menu.dataset.keys) {
      T.arrowGroup(menu, ".section-link");
      menu.dataset.keys = "1";
    }
    for (const btn of menu.querySelectorAll(".section-link"))
      btn.tabIndex = btn.classList.contains("selected") ? 0 : -1;
    const el = menu.querySelector(".selected");
    if ($("sectionJump")) $("sectionJump").value = section;
    if (!el) return;
    if (focused) el.focus({ preventScroll: true });
    if (menu.scrollWidth > menu.clientWidth)
      menu.scrollLeft = el.offsetLeft - (menu.clientWidth - el.clientWidth) / 2;
    if (menu.scrollHeight > menu.clientHeight) {
      const a = el.getBoundingClientRect(),
        b = menu.getBoundingClientRect();
      if (a.top < b.top || a.bottom > b.bottom) el.scrollIntoView({ block: "nearest" });
    }
  }
  function toggleReader() {
    large = !large;
    T.pref("readLarge", large ? "1" : "0");
    content.classList.toggle("large", large);
    searchPanel.classList.toggle("large", large);
    const toggle = $("textScale");
    if (toggle) {
      toggle.setAttribute("aria-pressed", String(large));
      toggle.title = large ? "恢复默认字号" : "大字阅读";
      toggle.classList.toggle("accent", large);
    }
  }
  function showSection(key) {
    clearTimeout(searchTimer);
    const [selected, title, , render] = tabs().find((t) => t[0] === key) || tabs()[0];
    section = selected;
    searchPanel.hidden = true;
    if (findBox?.value) {
      findBox.value = "";
      findCount.textContent = "";
      search = null;
    }
    content.hidden = false;
    drawMenu();
    const node = render();
    const allowExpand = node.querySelector?.("details") || node.matches?.("details");
    const controls = div(
      "inline",
      btn("Aa", toggleReader, "", large ? "accent slim read-size" : "ghost slim read-size", {
        id: "textScale",
        "aria-pressed": String(large),
        "aria-label": "大字阅读",
        title: large ? "恢复默认字号" : "大字阅读",
      }),
      allowExpand && btn("展开全部", () => expand(true), "chevrons-up-down", "slim ghost"),
      allowExpand && btn("收起", () => expand(false), "chevrons-down-up", "slim ghost"),
      ib(
        "回到本章开头",
        () => {
          content.scrollTop = 0;
        },
        "arrow-up",
        "ghost section-tip",
        { id: "sectionTop", hidden: true },
      ),
    );
    fill(content, div("section-tools", h("h2", {}, title), controls), node);
    content.scrollTop = 0;
  }
  function searchFor(q) {
    const list = [];
    let total = 0;
    if (q) {
      const regex = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "giu");
      const scan = (item, path) => {
        if (item && typeof item === "object") {
          for (const [key, value] of Object.entries(item)) {
            const dest = path + (Array.isArray(item) ? "[" + key + "]" : (path ? "." : "") + key);
            if (!Array.isArray(item)) add(key, dest + " · 字段名");
            scan(value, dest);
          }
        } else if (item != null) add(String(item), path);
      };
      const add = (text, path) => {
        regex.lastIndex = 0;
        let m;
        const starts = [];
        while ((m = regex.exec(text))) starts.push(m.index);
        if (starts.length) {
          list.push({ path, text, starts, base: total });
          total += starts.length;
        }
      };
      scan(record, "");
    }
    search = { q, list, total, index: 0 };
    return search;
  }
  function find(delta = 0) {
    clearTimeout(searchTimer);
    const q = findBox.value;
    if (!q) {
      findCount.textContent = "";
      showSection(section);
      return;
    }
    const obj = search?.q === q ? search : searchFor(q);
    const n = obj.total;
    content.hidden = true;
    searchPanel.hidden = false;
    if (!n) {
      findCount.textContent = "0 / 0";
      fill(searchPanel, empty("当前记录未找到匹配项", btn("回到正文", clearFind, "arrow-left")));
      return;
    }
    obj.index = (obj.index + delta + n) % n;
    const entry = obj.list.find((x) => obj.index < x.base + x.starts.length);
    const { text, path, starts, base } = entry;
    findCount.textContent = obj.index + 1 + " / " + n;
    const start = starts[obj.index - base];
    const mark = h("mark", { class: "hit" }, text.slice(start, start + q.length));
    const pre = bodyText("");
    pre.append(text.slice(0, start), mark, text.slice(start + q.length));
    const key = path.split(/[.[]/)[0];
    const map = {
      agent_messages: "agent",
      agent_final_messages: "agent",
      responses: "output",
      tool_turns: "turns",
      output: "output",
      timeline: "timeline",
      output_changes: "changes",
      stages: "stages",
    };
    const inputKey = {
      system_prompt: "system",
      messages: "history",
      prompt: "prompt",
      plugin_changes: "changes",
      extra_parts: "extras",
      available_tools: "tools",
    };
    const dest = map[key] || (key === "input" && inputKey[path.split(/[.[]/)[1]]) || "json";
    fill(
      searchPanel,
      div(
        "section-tools sticky",
        span("mono", path),
        div(
          "inline wrap",
          btn("复制字段", () => copy(text), "copy", "slim"),
          btn(
            "打开所在章节",
            () => {
              clearFind(dest);
            },
            "arrow-up-right",
            "slim",
          ),
          ib("退出搜索", () => clearFind(), "x"),
        ),
      ),
      pre,
    );
    requestAnimationFrame(() => {
      if (mark.isConnected) mark.scrollIntoView({ block: "center" });
    });
  }
  function clearFind(key) {
    findBox.value = "";
    findCount.textContent = "";
    search = null;
    showSection(typeof key === "string" ? key : section);
  }
  function findBar() {
    findBox = h("input", {
      type: "search",
      placeholder: "在整条记录中搜索",
      "aria-label": "记录内全文搜索",
      oninput: () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => find(), 160);
      },
      onkeydown: (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          find(search?.q === findBox.value ? (e.shiftKey ? -1 : 1) : 0);
        }
        if (e.key === "Escape" && findBox.value) {
          e.preventDefault();
          e.stopPropagation();
          clearFind();
        }
      },
    });
    findCount = span("small muted");
    return div(
      "find",
      icon("search"),
      findBox,
      findCount,
      ib("上一处", () => find(-1), "arrow-up", "ghost"),
      ib("下一处", () => find(1), "arrow-down", "ghost"),
    );
  }
  async function saveMark(pinned, note) {
    const r = record;
    const result = await post("records/mark", { id: r.id, pinned, note });
    r.mark = { pinned: result.pinned, note: result.note };
    const row = S.rows.find((row) => row.id === r.id);
    if (row) Object.assign(row, r.mark);
    if (r === record) {
      drawActions();
      search = null;
      S.redrawList?.();
    }
  }
  const single = safe(async (redacted = false) => {
    const r = record;
    const value = redacted
      ? await get("records/" + encodeURIComponent(r.id), { redacted: true, envelope: true })
      : r;
    download("llm-trace-" + r.id + (redacted ? "-masked" : "") + ".json", stringify(value));
  });
  function jump(filters) {
    $("detail").close();
    T.gotoRecords(filters);
  }
  function drawActions() {
    const r = record,
      pinned = !!r.mark?.pinned;
    const i = S.view === "records" ? S.rows.findIndex((x) => x.id === r.id) : -1;
    fill(
      actions,
      i >= 0 && span("detail-index", fmt((S.page - 1) * S.per + i + 1) + " / " + fmt(S.total)),
      ib("上一条 · Alt + ←", () => step(-1), "chevron-left", "", {
        disabled: i < 0 || (i === 0 && S.page === 1),
      }),
      ib("下一条 · Alt + →", () => step(1), "chevron-right", "", {
        disabled: i < 0 || (S.page - 1) * S.per + i + 1 >= S.total,
      }),
      ib(
        pinned ? "取消收藏" : "收藏此记录",
        safe(async () => {
          await saveMark(!pinned, r.mark?.note || "");
          notify(pinned ? "已取消收藏" : "已收藏，策略清理会跳过此记录");
        }),
        "star",
        pinned ? "pinned" : "",
        { "aria-pressed": String(pinned) },
      ),
      ib("复制完整 JSON", () => copy(stringify(r)), "copy"),
      ib(
        "导出本条",
        () => {
          const dlg = modal(
            "导出这一条记录",
            T.info(
              "脱敏导出会遮盖身份字段、常见凭据和调用参数，移除备注与附加原始响应对象。分享前请复核正文。",
            ),
            [
              btn(
                "脱敏 JSON",
                () => {
                  dlg.close();
                  single(true);
                },
                "shield-check",
              ),
              btn(
                "完整 JSON",
                () => {
                  dlg.close();
                  single(false);
                },
                "download",
                "primary",
              ),
            ],
          );
        },
        "download",
      ),
      ib(
        fullscreen ? "退出全屏" : "全屏查看",
        () => {
          fullscreen = !fullscreen;
          drawer.classList.toggle("max", fullscreen);
          drawActions();
        },
        fullscreen ? "minimize-2" : "maximize-2",
      ),
      ib("关闭详情", () => drawer.close(), "x", "close-detail"),
    );
  }
  async function step(delta) {
    if (S.view !== "records") return;
    const index = S.rows.findIndex((r) => record?.id === r.id);
    if (index < 0) return;
    const pos = (S.page - 1) * S.per + index + delta;
    if (pos < 0 || pos >= S.total) return;
    const next = Math.floor(pos / S.per) + 1;
    if (next !== S.page) {
      if (!(await T.loadList(next))) return;
    }
    const row = S.rows[pos % S.per];
    if (row && drawer.open) await open(row.id, section);
  }
  async function open(id, key = "summary", plugin = "") {
    const seq = ++loading;
    drawer = $("detail");
    if (!drawer.open) {
      returnFocus = document.activeElement;
      drawer.showModal();
    }
    drawer.classList.toggle("max", fullscreen);
    clearTimeout(searchTimer);
    record = null;
    fill(
      drawer,
      div(
        "panel-head",
        h("h2", {}, "正在读取记录…"),
        ib("关闭详情", () => drawer.close(), "x"),
      ),
    );
    drawer.onclose = () => {
      if (drawer.open) return;
      loading++;
      clearTimeout(searchTimer);
      search = null;
      record = null;
      fill(drawer);
      if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
      else if (!returnFocus?.isConnected) $("content").focus({ preventScroll: true });
    };
    try {
      const r = await get("records/" + encodeURIComponent(id), { envelope: true });
      if (seq !== loading || !drawer.open) return;
      record = r;
      search = null;
      activeOwner = plugin;
      menu = h("nav", { class: "sections", "aria-label": "记录章节" });
      const picker = select(
        "跳转到章节",
        Object.fromEntries(tabs().map(([k, label, , , n]) => [k, label + (n == null ? "" : " (" + n + ")")])),
        key,
        (e) => {
          activeOwner = "";
          showSection(e.target.value);
        },
        { id: "sectionJump" },
      );
      const sections = div(
        "sections-shell",
        h("label", { class: "section-jump", title: "全部章节" }, icon("list-ordered"), picker),
        menu,
      );
      content = div("detail-body" + (large ? " large" : ""));
      content.setAttribute("tabindex", "0");
      content.setAttribute("aria-label", "章节内容");
      content.addEventListener(
        "scroll",
        () => {
          if ($("sectionTop")) $("sectionTop").hidden = content.scrollTop < 220;
        },
        { passive: true },
      );
      searchPanel = div("detail-body results" + (large ? " large" : ""));
      actions = div("actions");
      drawActions();
      fill(
        drawer,
        div(
          "detail-head",
          div(
            "title-block",
            h("h2", {}, "调用详情"),
            span("muted", date(r.ts, true)),
            span("model-name", r.provider?.model),
          ),
          actions,
        ),
        div("search-bar", findBar(), span("muted small tip-keys", "Enter 下一处 · Alt + ← → 切换记录")),
        div("detail-layout", sections, content, searchPanel),
      );
      showSection(key);
      drawer.querySelector(".close-detail")?.focus({ preventScroll: true });
    } catch (e) {
      if (seq === loading)
        fill(
          drawer,
          div(
            "stack padded",
            info(e.message, "warn"),
            div(
              "row",
              btn("重试", () => open(id, key, plugin), "refresh-cw"),
              btn("关闭", () => drawer.close()),
            ),
          ),
        );
    }
  }
  T.detail = open;
  document.addEventListener("keydown", (e) => {
    if (!drawer?.open || $("prompt").open || !record) return;
    if (
      ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") ||
      (e.key === "/" && !e.target.matches("input,textarea,select"))
    ) {
      e.preventDefault();
      findBox.focus();
      findBox.select();
    } else if (e.altKey && ["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      step(e.key === "ArrowLeft" ? -1 : 1);
    }
  });
})(Trace);
