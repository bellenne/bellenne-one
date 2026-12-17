define(["jquery"], function ($) {
  "use strict";
  const cropLabels = {
    auto: "Авто",
    center: "По центру",
    left: "Убрать слева",
    right: "Убрать справа",
    top: "Убрать сверху",
    bottom: "Убрать снизу",
  };
  const blank = () => ({
    query: "",
    width: "",
    height: "",
    fit_all: false,
    crop_position: "auto",
    mirror: false,
    panel_markup: false,
    panel_width: null,
  });
  const leadId = () => String(APP.data.current_card?.id || "");
  const api = (method, id, payload) =>
    new Promise((resolve, reject) => {
      const options = {
        url: "/api/v4/leads/" + id,
        type: method,
        dataType: "json",
        headers: { "X-Requested-With": "XMLHttpRequest" },
      };
      if (payload)
        Object.assign(options, {
          contentType: "application/json",
          data: JSON.stringify(payload),
        });
      $.ajax(options)
        .done(resolve)
        .fail(() =>
          reject(
            new Error(
              "Ошибка amoCRM. Проверьте соединение и повторите сохранение.",
            ),
          ),
        );
    });

  function layout(row) {
    if (typeof row.query !== "string" || !row.query.trim())
      throw new Error("Укажите артикул или название.");
    const positive = (n) => Number.isFinite(n) && n > 0;
    if (!positive(row.width) || !positive(row.height))
      throw new Error("Укажите ширину и высоту больше нуля.");
    if (
      ["fit_all", "mirror", "panel_markup"].some(
        (k) => typeof row[k] !== "boolean",
      ) ||
      (!row.fit_all && !Object.hasOwn(cropLabels, row.crop_position)) ||
      (row.fit_all && row.crop_position !== null)
    )
      throw new Error("Проверьте режим обрезки.");
    if (row.panel_markup && !positive(row.panel_width))
      throw new Error("Укажите ширину полотна.");
    return {
      query: row.query.trim(),
      width: row.width,
      height: row.height,
      fit_all: row.fit_all,
      crop_position: row.crop_position,
      mirror: row.mirror,
      panel_markup: row.panel_markup,
      panel_width: row.panel_markup ? row.panel_width : null,
    };
  }

  return function DesignerWidget() {
    const self = this;
    let root,
      id,
      pipeline,
      field,
      original,
      stored,
      pending,
      body,
      notice,
      rows,
      hidden;
    function value(lead) {
      return (
        (lead.custom_fields_values || []).find((f) => f.field_id === field)
          ?.values?.[0]?.value ?? ""
      );
    }
    function readRows() {
      return Array.from(body.querySelectorAll("fieldset"), (section) => {
        const get = (k) => section.querySelector('[name="' + k + '"]');
        const fit = get("mode").value === "fit",
          panels = get("panels").checked;
        return {
          query: get("query").value,
          width: get("width").value || "",
          height: get("height").value || "",
          fit_all: fit,
          crop_position: fit ? null : get("crop").value,
          mirror: get("mirror").checked,
          panel_markup: panels,
          panel_width: panels ? get("panel").value : null,
        };
      });
    }
    function draw() {
      notice.textContent = "";
      body.replaceChildren();
      rows.forEach((row, index) => {
        const section = document.createElement("fieldset");
        section.innerHTML =
          "<legend>Макет " +
          (index + 1) +
          "</legend>" +
          '<label>Артикул или название<input name="query" required></label>' +
          '<div><label>Ширина, см<input type="number" step="any" min="0" name="width" required></label>' +
          '<label>Высота, см<input type="number" step="any" min="0" name="height" required></label></div>' +
          '<label>Масштаб<select name="mode"><option value="crop">Сохранить пропорции</option>' +
          '<option value="fit">Вместить с искажением</option></select></label>' +
          '<label>Обрезка<select name="crop"></select></label>' +
          '<label><input type="checkbox" name="mirror"> Зеркало по горизонтали</label>' +
          '<label><input type="checkbox" name="panels"> Разметка полотен</label>' +
          '<label>Ширина полотна, см<input type="number" name="panel" min="0" step="any"></label>' +
          '<div><button type="button" data-copy>Дублировать</button><button type="button" data-remove>Удалить</button></div>';
        const get = (k) => section.querySelector('[name="' + k + '"]');
        for (const key of ["query", "width", "height"])
          get(key).value = row[key];
        for (const [k, v] of Object.entries(cropLabels))
          get("crop").add(new Option(v, k));
        get("mode").value = row.fit_all ? "fit" : "crop";
        get("crop").value = row.crop_position || "auto";
        get("mirror").checked = row.mirror;
        get("panels").checked = row.panel_markup;
        get("panel").value = row.panel_width ?? 100;
        function toggle() {
          get("crop").parentElement.hidden = get("mode").value === "fit";
          get("panel").parentElement.hidden = !get("panels").checked;
        }
        get("mode").onchange = get("panels").onchange = toggle;
        toggle();
        section.querySelector("[data-copy]").onclick = () => {
          rows = readRows();
          rows.splice(index + 1, 0, { ...rows[index] });
          draw();
        };
        section.querySelector("[data-remove]").onclick = () => {
          rows = readRows();
          rows.splice(index, 1);
          draw();
        };
        body.append(section);
      });
    }
    async function save() {
      const container = root;
      notice.textContent = "Сохранение…";
      try {
        container.inert = true;
        const layouts = readRows().map((r) =>
          layout({
            ...r,
            width: Number(r.width),
            height: Number(r.height),
            panel_width: r.panel_markup ? Number(r.panel_width) : null,
          }),
        );
        if (!layouts.length) throw new Error("Добавьте макет.");
        const same = (spec) =>
          spec && JSON.stringify(spec.layouts) === JSON.stringify(layouts);
        if (!same(pending))
          pending = same(stored)
            ? stored
            : { version: 1, request_id: crypto.randomUUID(), layouts };
        const raw = JSON.stringify(pending);
        const lead = await api("GET", id);
        if (
          root !== container ||
          leadId() !== id ||
          lead.pipeline_id !== pipeline
        )
          throw new Error("Откройте сделку заново.");
        if (value(lead) !== raw) {
          if (value(lead) !== original)
            throw new Error("ТЗ уже изменено. Откройте сделку заново.");
          await api("PATCH", id, {
            custom_fields_values: [
              { field_id: field, values: [{ value: raw }] },
            ],
          });
        }
        if (root !== container) return;
        original = raw;
        stored = pending;
        notice.textContent =
          "ТЗ сохранено. Переведите сделку во входной статус.";
      } catch (error) {
        if (root === container) notice.textContent = error.message;
      } finally {
        container.inert = false;
      }
    }
    async function start() {
      const container = (root = document.getElementById("bellenne-designer"));
      if (!container) return;
      try {
        id = leadId();
        if (!/^[1-9]\d*$/.test(id))
          throw new Error("Сначала сохраните сделку.");
        const lead = await api("GET", id);
        if (root !== container || leadId() !== id) return;
        pipeline = lead.pipeline_id;
        const mapping = JSON.parse(self.get_settings().field_map);
        field = Number(mapping[pipeline]);
        if (!Number.isSafeInteger(field) || field < 1)
          throw new Error("Для этой воронки не настроено поле ТЗ.");
        original = value(lead);
        stored = original.trim() ? JSON.parse(original) : null;
        pending = null;
        if (stored) {
          if (
            stored.version !== 1 ||
            !/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(
              stored.request_id,
            ) ||
            !Array.isArray(stored.layouts) ||
            !stored.layouts.length
          )
            throw new Error("Проверьте сохранённое ТЗ.");
          stored.layouts = stored.layouts.map((row) =>
            layout({
              ...blank(),
              ...row,
              crop_position: row.fit_all ? null : (row.crop_position ?? "auto"),
            }),
          );
        }
        rows = stored ? stored.layouts : [blank()];
        hidden = document
          .querySelector('[name="CFV[' + field + ']"]')
          ?.closest(".linked-form__field");
        if (hidden) hidden.classList.add("bd-hidden");
        container.innerHTML =
          '<section></section><button type="button" data-add>+ Добавить макет</button>' +
          '<button type="button" data-save>Сохранить ТЗ</button><p role="status"></p>';
        body = container.querySelector("section");
        notice = container.querySelector("p");
        container.querySelector("[data-add]").onclick = () => {
          rows = readRows();
          rows.push(blank());
          draw();
        };
        container.querySelector("[data-save]").onclick = save;
        container.oninput = () => {
          notice.textContent = "Есть несохранённые изменения";
        };
        draw();
      } catch (error) {
        if (root === container)
          container.textContent =
            error instanceof SyntaxError
              ? "Проверьте карту полей и JSON задания."
              : error.message;
      }
    }
    this.callbacks = {
      render() {
        if (!/^lcard(-|$)/.test(self.system().area)) return true;
        if (!document.getElementById("bd-css")) {
          const css = document.createElement("link");
          css.id = "bd-css";
          css.rel = "stylesheet";
          css.href =
            (self.params?.path ||
              "/widgets/" + self.get_settings().widget_code) +
            "/style.css?v=1.0.0";
          document.head.append(css);
        }
        self.render_template({
          caption: { class_name: "bd-caption", html: "Автодизайн" },
          body: '<div id="bellenne-designer">Загрузка ТЗ…</div>',
          render: "",
        });
        return true;
      },
      init() {
        if (/^lcard(-|$)/.test(self.system().area)) setTimeout(start, 0);
        return true;
      },
      destroy() {
        hidden?.classList.remove("bd-hidden");
        root?.remove();
        root = null;
        return true;
      },
      settings: () => true,
      onSave: () => true,
      bind_actions: () => true,
      leads: { selected: () => true },
    };
    return this;
  };
});
