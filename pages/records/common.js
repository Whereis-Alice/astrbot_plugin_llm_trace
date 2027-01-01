"use strict";
// 保持纯静态，所有数据通过 AstrBot 的插件桥接传递。
const Trace = (() => {
  const $ = (id) => document.getElementById(id);
  function children(el, items) {
    for (const c of items.flat(Infinity)) {
      if (c != null && c !== false && c !== true) el.append(c instanceof Node ? c : String(c));
    }
    return el;
  }
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    let value;
    for (const [key, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (key.startsWith("on") && typeof v === "function") el.addEventListener(key.slice(2), v);
      else if (key === "class") el.className = v;
      else if (key === "style") Object.assign(el.style, v);
      else if (key === "value") value = v;
      else if (key === "checked") el.checked = !!v;
      else el.setAttribute(key, v === true ? "" : String(v));
    }
    children(el, kids);
    if (value !== undefined) el.value = value;
    return el;
  }
  const div = (cls, ...kids) => h("div", { class: cls }, ...kids);
  const span = (cls, ...kids) => h("span", { class: cls }, ...kids);
  function fill(el, ...kids) {
    el.replaceChildren();
    return children(el, kids);
  }
  function icon(name, size = 16) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    for (const [k, v] of Object.entries({
      width: size,
      height: size,
      viewBox: "0 0 24 24",
      stroke: "currentColor",
      fill: "none",
      "stroke-width": "1.85",
      "stroke-linejoin": "round",
      "stroke-linecap": "round",
      "aria-hidden": "true",
    }))
      svg.setAttribute(k, v);
    // Only the bundled, static Lucide path definitions are used here.
    svg.innerHTML = TRACE_ICONS[name] || TRACE_ICONS.activity;
    return svg;
  }
  const btn = (text, fn, ic = "", cls = "", attrs = {}) =>
    h("button", { type: "button", class: cls, onclick: fn, ...attrs }, ic && icon(ic), text);
  const ib = (text, fn, ic, cls = "", attrs = {}) =>
    btn("", fn, ic, "icon-btn " + cls, { "aria-label": text, title: text, ...attrs });
  const tag = (v, cls = "") => span("tag " + cls, v);
  const fmt = (v) =>
    v == null || !Number.isFinite(Number(v))
      ? "—"
      : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  const date = (ts, short = false) => {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    if (!Number.isFinite(d.getTime())) return "—";
    const pair = (n) => String(n).padStart(2, "0");
    return (
      (short ? "" : d.getFullYear() + "-") +
      pair(d.getMonth() + 1) +
      "-" +
      pair(d.getDate()) +
      " " +
      [d.getHours(), d.getMinutes(), d.getSeconds()].map(pair).join(":")
    );
  };
  const ms = (v) =>
    v == null
      ? "—"
      : v < 1000
        ? fmt(v) + " ms"
        : v < 60000
          ? (v / 1000).toFixed(2) + " s"
          : Math.floor(v / 60000) + " 分 " + fmt(Math.floor(v / 1000) % 60) + " 秒";
  const bytes = (v) =>
    v == null
      ? "—"
      : v < 1024
        ? fmt(v) + " B"
        : v < 1048576
          ? fmt(v / 1024) + " KiB"
          : v < 1073741824
            ? fmt(v / 1048576) + " MiB"
            : fmt(v / 1073741824) + " GiB";
  const pct = (a, b) => (b ? fmt((100 * a) / b) + "%" : "—");
  const price = (cost, currency) =>
    cost == null
      ? "未计价"
      : (currency || S.cfg.currency || "CNY") +
        " " +
        Number(cost).toLocaleString("zh-CN", { maximumFractionDigits: 9 });
  const stringify = (obj) => (typeof obj === "string" ? obj : (JSON.stringify(obj, null, 2) ?? ""));
  const stateNames = {
    completed: "已完成",
    responded: "已捕获回复",
    empty: "空回复",
    cancelled: "已取消",
    error: "模型错误",
    max_steps: "步数上限",
    timeout: "等待超时",
    orphaned: "事件中断",
    unloaded: "卸载中断",
    input_only: "仅记录输入",
    output_only: "仅记录输出",
    unknown: "无输出",
    tool_only: "工具直接返回",
    stopped: "被中止",
  };
  const flagNames = {
    ...stateNames,
    slow: "耗时 ≥ 2 分钟",
    truncated: "记录有截断",
    plugin_error: "插件报错",
    tool_error: "工具报错",
    tool_loop: "连续同参调用",
    long_tool: "工具返回过长",
    duplicate: "重复注入",
  };
  const profiles = { full: "完整", standard: "标准", debug: "限时调试", lean: "精简" };
  const modes = { trace: "逐插件追踪", diff: "首尾比较", off: "关闭归属" };
  function status(s) {
    const level = ["completed", "tool_only"].includes(s)
      ? "ok"
      : ["responded", "input_only", "output_only"].includes(s)
        ? "info"
        : ["error", "timeout", "max_steps"].includes(s)
          ? "bad"
          : "warn";
    return tag(
      [
        icon(level === "ok" ? "circle-check" : level === "info" ? "circle-dot" : "circle-alert", 13),
        stateNames[s] || s || "未知",
      ],
      level,
    );
  }
  function colors(name) {
    let hash = 0;
    for (const ch of name) hash = (hash * 31 + ch.codePointAt(0)) >>> 0;
    return ["#2382d6", "#0a998b", "#8d64df", "#ce6193", "#b48319", "#518e4e", "#477dd9", "#b66944"][hash % 8];
  }
  function owner(name, fn, cls = "") {
    name = String(name || "unknown");
    const content = [span("dot"), span("owner-name", name)];
    const el = fn
      ? btn(content, fn, "", "owner " + cls, { title: "查看 " + name + " 的归属与操作" })
      : span("owner " + cls, content);
    el.style.setProperty("--owner", colors(name));
    el.dataset.owner = name;
    return el;
  }
  const select = (label, options, value, onchange, attrs = {}) =>
    h(
      "select",
      { "aria-label": label, title: label, value, onchange, ...attrs },
      Object.entries(options).map(([key, title]) => h("option", { value: key }, title)),
    );
  const field = (label, input, note = "") =>
    h("label", { class: "field" }, span("field-label", label), input, note && span("help", note));
  const empty = (message, extra, ic = "package-open") =>
    div("empty", icon(ic, 27), h("strong", {}, message), extra);
  const panel = (title, content, action = null, cls = "") =>
    h("section", { class: "panel " + cls }, title && div("panel-head", h("h2", {}, title), action), content);
  const info = (message, kind = "") =>
    div("info-box " + kind, icon(kind === "warn" ? "triangle-alert" : "info"), span("", message));
  const kv = (items, cls = "") =>
    h(
      "dl",
      { class: "kv " + cls },
      items.map(([key, val]) =>
        div("kv-field", h("dt", {}, key), h("dd", {}, val == null || val === "" ? "—" : val)),
      ),
    );
  function notify(message, kind = "") {
    const n = div(
      "notice " + kind,
      icon(kind === "bad" ? "circle-alert" : "circle-check"),
      span("", String(message)),
      ib("关闭提示", () => n.remove(), "x", "ghost"),
    );
    const host = $("prompt").open ? $("prompt") : $("detail").open ? $("detail") : $("notices");
    if (host === $("prompt")) {
      // 弹窗内的校验信息独占一行，长表单和窄屏也不能遮住操作按钮。
      n.setAttribute("role", kind === "bad" ? "alert" : "status");
      host.querySelector(".notice")?.remove();
      host.insertBefore(n, host.querySelector(".modal-actions"));
      if (kind === "bad") return;
    } else {
      // 连续操作只保留最新的成功提示。避免手机上被整列浮层遮住详情。
      host.querySelector(":scope > .notice:not(.bad)")?.remove();
      if (kind === "bad" || host === $("detail")) host.querySelector(":scope > .notice.bad")?.remove();
      host.append(n);
    }
    setTimeout(() => n.remove(), kind === "bad" ? 7000 : 3100);
  }
  const fail = (e) => notify(e?.message || String(e), "bad");
  function safe(fn) {
    return async (...args) => {
      try {
        return await fn(...args);
      } catch (e) {
        fail(e);
      }
    };
  }
  async function copy(text) {
    if (text == null) return;
    try {
      await navigator.clipboard.writeText(String(text));
    } catch {
      const tmp = h("textarea", { class: "clipboard", value: String(text), readonly: true });
      const active = document.activeElement;
      ($("prompt").open ? $("prompt") : $("detail").open ? $("detail") : document.body).append(tmp);
      let ok = false;
      try {
        tmp.select();
        ok = document.execCommand("copy");
      } catch {
        ok = false;
      } finally {
        tmp.remove();
        active?.focus({ preventScroll: true });
      }
      if (!ok) {
        notify("浏览器未授予复制权限，请手动选择文字复制", "bad");
        return;
      }
    }
    notify("已复制");
  }
  function download(name, content, jsonl = false) {
    const blob = new Blob(Array.isArray(content) ? content : [content], {
      type: (jsonl ? "application/x-ndjson" : "application/json") + ";charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const link = h("a", { href: url, download: name });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  function modal(title, body, actions = []) {
    const dlg = $("prompt");
    dlg.onclose = () => {
      if (!dlg.open) dlg.replaceChildren();
    };
    fill(
      dlg,
      div(
        "panel-head",
        h("h2", { id: "promptTitle" }, title),
        ib("关闭", () => dlg.close(), "x", "ghost"),
      ),
      div("modal-body", body),
      actions.length && actions.length > 0 ? div("modal-actions", actions) : null,
    );
    if (!dlg.open) dlg.showModal();
    return dlg;
  }
  function confirmAction(title, text, confirmText, fn, danger = true) {
    const msg = div("stack", text);
    const apply = btn(
      confirmText,
      async () => {
        apply.disabled = true;
        try {
          await fn();
          if (apply.isConnected) dlg.close();
        } catch (e) {
          fail(e);
        } finally {
          apply.disabled = false;
        }
      },
      "",
      danger ? "danger" : "primary",
    );
    const dlg = modal(title, msg, [btn("取消", () => dlg.close()), apply]);
  }
  // 多选项按钮组用方向键浏览，Enter / 空格才执行，有网络请求时也不会连发。
  function arrowGroup(container, selector) {
    const items = () =>
      Array.from(container.querySelectorAll(selector)).filter((el) => !el.disabled && !el.hidden);
    const enter = (el) => items().forEach((node) => (node.tabIndex = node === el ? 0 : -1));
    const list = items();
    if (!list.length) return container;
    enter(
      list.find(
        (el) =>
          el.getAttribute("aria-pressed") === "true" ||
          el.getAttribute("aria-current") ||
          el.getAttribute("tabindex") === "0",
      ) || list[0],
    );
    container.addEventListener("focusin", (e) => {
      if (e.target.matches(selector)) enter(e.target);
    });
    container.addEventListener("keydown", (e) => {
      if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
      const controls = items(),
        index = controls.indexOf(e.target);
      if (index < 0) return;
      const n = controls.length;
      const step = {
        ArrowLeft: (index + n - 1) % n,
        ArrowRight: (index + 1) % n,
        ArrowUp: (index + n - 1) % n,
        ArrowDown: (index + 1) % n,
        Home: 0,
        End: n - 1,
      }[e.key];
      if (typeof step !== "number") return;
      e.preventDefault();
      controls[step].focus({ preventScroll: true });
      controls[step].scrollIntoView({ block: "nearest", inline: "nearest" });
    });
    return container;
  }
  let sdk;
  async function connect(onTheme) {
    for (let i = 0; i < 50; i++) {
      sdk = window.AstrBotPluginView || window.AstrBotPluginPage;
      if (sdk?.apiGet) break;
      if (window.self === window.top && location.protocol !== "file:") break;
      await new Promise((r) => setTimeout(r, 50));
    }
    if (sdk?.ready) {
      const c = await sdk.ready();
      const apply = (c) => {
        const theme = typeof c?.isDark === "boolean" ? (c.isDark ? "dark" : "light") : c?.theme;
        if (theme) onTheme(theme);
      };
      apply(c);
      sdk.onContext?.(apply);
    }
  }
  async function request(path, data = {}, method = "GET") {
    const p =
      method === "GET"
        ? Object.fromEntries(
            Object.entries(data).filter(([, v]) => v !== null && v !== undefined && v !== ""),
          )
        : data;
    let result;
    if (sdk?.apiGet) result = await (method === "GET" ? sdk.apiGet(path, p) : sdk.apiPost(path, p));
    else {
      const url =
        "/api/v1/plugins/extensions/astrbot_plugin_llm_trace/" +
        path +
        (method === "GET" ? "?" + new URLSearchParams(p) : "");
      const res = await fetch(url, {
        credentials: "same-origin",
        method,
        ...(method === "POST"
          ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(p) }
          : {}),
      });
      const json = await res.json().catch(() => null);
      if (!res.ok || json === null)
        throw Error(json?.message || "请求失败，请从 AstrBot 插件页打开（HTTP " + res.status + "）");
      result = json;
    }
    if (result?.status === "error" && !result?.id) throw Error(result.message || "请求失败");
    return result && typeof result === "object" && "data" in result && !result.id ? result.data : result;
  }
  const get = (path, data) => request(path, data);
  const post = (path, data) => request(path, data, "POST");
  function pref(key, value) {
    try {
      const k = "llm_trace_2_" + key;
      if (value !== undefined) localStorage.setItem(k, value);
      return localStorage.getItem(k);
    } catch {
      return null;
    }
  }
  const S = {
    view: "records",
    page: 1,
    per: 20,
    filters: { sort: "ts_desc" },
    rows: [],
    total: 0,
    selected: new Set(),
    window: "7d",
    model: "",
    cfg: {},
    live: {},
    data: null,
    auto: false,
    loaded: false,
  };
  return {
    S,
    arrowGroup,
    $,
    h,
    div,
    span,
    fill,
    children,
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
    stringify,
    stateNames,
    flagNames,
    profiles,
    modes,
    status,
    colors,
    owner,
    select,
    field,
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
    confirmAction,
    connect,
    get,
    post,
    pref,
  };
})();
