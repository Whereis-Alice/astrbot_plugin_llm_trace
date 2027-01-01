"use strict";
// 每条规则由一组无 name 的控件编辑。只有整个数组改变时才写回，保留其他已保存设置。
((T) => {
  const { h, div, span, fill, field, btn, ib, select, info, get, fmt, price, S } = T;
  const key = (model, provider) => JSON.stringify([model, provider]);
  const options = (names) => [...new Set(names.filter(Boolean))].map((value) => h("option", { value }));

  function priceEditor(c, form, changed) {
    const rows = [];
    const models = h("datalist", { id: "knownModels" });
    const list = div("rate-list");
    const blank = div("rate-blank", "还没有按次规则。按 Token 付费的模型只需填写下方价格表。");
    const empty = span("help", "从历史请求中选择模型，或输入完整名称。服务商留空时匹配所有同名模型。");
    const add = btn("添加模型", () => insert({}, true), "plus", "slim");
    const root = div(
      "stack tight rate-editor",
      div("between wrap", h("h3", {}, "单模型按次计价"), add),
      empty,
      models,
      blank,
      list,
      info(
        "先匹配指定服务商，再匹配同名通用规则。按次计价不再叠加 Token 费用。保存后历史费用会按新价格重算。",
      ),
    );
    let history = null,
      loading = false,
      sequence = 0;
    const currency = () => form.elements.namedItem("currency")?.value || c.currency || "CNY";
    const read = () =>
      rows.map(({ model, provider, rate, charge }) => ({
        __template_key: "per_call",
        model: model.value.trim(),
        provider: provider.value.trim(),
        price: rate.value === "" ? null : Number(rate.value),
        charge: charge.value,
      }));
    function insert(rule, focus) {
      const id = "providerList" + ++sequence;
      const model = h("input", {
        type: "text",
        value: rule.model ?? "",
        list: "knownModels",
        autocomplete: "off",
        placeholder: "选择或输入模型名",
        maxlength: 2048,
        spellcheck: "false",
      });
      const provider = h("input", {
        type: "text",
        value: rule.provider ?? "",
        list: id,
        autocomplete: "off",
        placeholder: "所有服务商",
        maxlength: 2048,
        spellcheck: "false",
      });
      const providers = h("datalist", { id });
      const rate = h("input", {
        type: "number",
        value: rule.price ?? "",
        step: "any",
        min: 0,
        max: 1000000000,
        placeholder: "例如 0.02",
        inputmode: "decimal",
      });
      const charge = select(
        "收费范围",
        {
          completed: "仅成功完成",
          all: "每次尝试（含失败、中断）",
        },
        rule.charge ?? "completed",
      );
      const preview = h("span", {
        class: "rate-preview",
        id: "ratePreview" + sequence,
        "aria-live": "polite",
      });
      for (const el of [model, provider, rate, charge]) el.setAttribute("aria-describedby", preview.id);
      const unit = span("muted", currency());
      const row = { model, provider, providers, rate, unit, charge, preview };
      const remove = ib(
        "移除按次规则",
        () => {
          const i = rows.indexOf(row);
          rows.splice(i, 1);
          row.node.remove();
          changed();
          (rows[i]?.model || rows.at(-1)?.model || add).focus();
        },
        "trash-2",
        "ghost danger-text",
      );
      row.node = div(
        "rate-row",
        div(
          "rate-fields",
          field("模型名", model),
          field("限定服务商（可选）", provider),
          field("每次单价", div("rate-amount", rate, unit)),
          field("收费范围", charge),
        ),
        providers,
        div("between rate-foot", preview, remove),
      );
      rows.push(row);
      list.append(row.node);
      if (focus) {
        changed();
        (model.value ? rate : model).focus();
      }
    }
    for (const r of Array.isArray(c.per_call_prices) ? c.per_call_prices : []) insert(r || {}, false);
    const initial = JSON.stringify(read());
    function refresh() {
      blank.hidden = !!rows.length;
      list.hidden = !rows.length;
      const data = read();
      const index = new Map();
      for (const r of data) {
        const k = key(r.model, r.provider);
        index.set(k, (index.get(k) || 0) + 1);
      }
      let firstError;
      rows.forEach((row, i) => {
        const r = data[i];
        row.unit.textContent = currency();
        const matches = history?.filter((it) => it.model === r.model) || [];
        if (history && row.shownModel !== r.model) {
          row.shownModel = r.model;
          fill(row.providers, options((r.model ? matches : history).map((it) => it.provider)));
        }
        const error =
          !r.model || r.model === "*"
            ? [row.model, "请填写完整模型名，不支持 *"]
            : r.provider === "*"
              ? [row.provider, "不限定服务商时请留空"]
              : index.get(key(r.model, r.provider)) > 1
                ? [row.model, "同一模型和服务商只能设置一次"]
                : r.price == null
                  ? [row.rate, "请填写每次单价，免费可填 0"]
                  : r.price < 0 || r.price > 1e9 || Number(r.price.toFixed(9)) !== r.price
                    ? [row.rate, "单价须在 0 至 10 亿之间，最多 9 位小数"]
                    : !r.charge
                      ? [row.charge, "请选择收费范围"]
                      : null;
        for (const el of [row.model, row.provider, row.rate, row.charge])
          el.setAttribute("aria-invalid", String(error?.[0] === el));
        row.preview.classList.toggle("rate-error", !!error);
        if (error) {
          firstError ||= error;
          row.preview.textContent = error[1];
          return;
        }
        const selected = matches.filter((it) =>
          r.provider ? it.provider === r.provider : !it.provider || !index.has(key(it.model, it.provider)),
        );
        const calls = selected.reduce((n, it) => n + it.calls, 0);
        const billed = r.charge === "all" ? calls : selected.reduce((n, it) => n + it.completed, 0);
        row.preview.textContent = !history
          ? price(r.price, currency()) + " / 次"
          : !matches.length
            ? "历史请求中未找到此模型，请核对大小写。"
            : r.provider && !selected.length
              ? "没有匹配此服务商的历史请求，请核对 ID。"
              : "近 7 天试算 · " +
                fmt(calls) +
                " 次请求，按 " +
                fmt(billed) +
                " 次计价，约 " +
                price(billed * r.price, currency());
      });
      return firstError;
    }
    async function load() {
      if (history || loading) return;
      loading = true;
      try {
        const result = await get("pricing/options");
        if (!result?.available) throw Error();
        history = result.items;
        fill(models, options(history.map((r) => r.model)));
        refresh();
      } catch {
        empty.textContent = "暂时无法获取历史模型和近 7 天试算，可手动填写完整模型名与服务商 ID。";
      } finally {
        loading = false;
      }
    }
    return {
      root,
      load,
      read,
      refresh,
      dirty: () => JSON.stringify(read()) !== initial,
      validate() {
        const error = refresh();
        if (!error) return true;
        error[0].focus();
        error[0].scrollIntoView({ block: "center" });
        return false;
      },
      focusRequest(request) {
        const row = rows.find(
          (r) =>
            r.model.value.trim() === request.model && r.provider.value.trim() === (request.provider_id || ""),
        );
        if (row) row.rate.focus();
        else insert({ model: request.model, provider: request.provider_id }, true);
      },
    };
  }
  function openPricing(request = null) {
    S.pricingTarget = request ? { model: request.model, provider_id: request.provider_id } : {};
    T.navigate("settings");
  }
  Object.assign(T, { priceEditor, openPricing });
})(Trace);
