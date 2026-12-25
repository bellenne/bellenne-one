define(["jquery"], function ($) {
  "use strict";
  const defaultFieldCode = "BELLENNE_DESIGNER_DATA";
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
  const api = (method, path, payload) =>
    new Promise((resolve, reject) => {
      const options = {
        url: "/api/v4/leads/" + path,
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
        .done((data, _, xhr) => resolve(xhr.status === 204 ? null : data))
        .fail((xhr) => {
          const error = new Error(
            "Ошибка amoCRM. Проверьте соединение и права доступа.",
          );
          error.status = xhr.status;
          reject(error);
        });
    });

  function storageSettings(settings) {
    const code = String(settings.storage_field_code || "")
      .trim()
      .toUpperCase();
    // Older installations can still supply the saved per-pipeline IDs.
    if (!code && settings.field_map?.trim()) {
      const mapping = JSON.parse(settings.field_map);
      if (!mapping || typeof mapping !== "object" || Array.isArray(mapping))
        throw new Error("Проверьте прежние настройки полей ТЗ.");
      if (Object.keys(mapping).length) return { mapping };
    }
    if (code && !/^[A-Z][A-Z0-9_]{2,63}$/.test(code))
      throw new Error(
        "Проверьте код служебного поля. Допустимы латинские буквы, цифры и подчёркивания.",
      );
    if (code === "BELLENNE_PROOF_DATA")
      throw new Error("Это поле цветопроб. Укажите код поля Автодизайна.");
    return { code: code || defaultFieldCode };
  }

  async function findField(code) {
    let found;
    for (let page = 1; page <= 100; page++) {
      const data = await api("GET", "custom_fields?limit=250&page=" + page);
      if (data === null) return found;
      const fields = data?._embedded?.custom_fields;
      if (!Array.isArray(fields))
        throw new Error("Не удалось прочитать список полей amoCRM.");
      for (const field of fields) {
        if (field.code !== code) continue;
        if (
          found ||
          field.type !== "textarea" ||
          !Number.isSafeInteger(field.id) ||
          field.id < 1
        )
          throw new Error(
            "Для " + code + " требуется одно многострочное поле сделки.",
          );
        found = field.id;
      }
      if (!data._links?.next) return found;
    }
    throw new Error("Не удалось загрузить все поля сделки.");
  }

  async function ensureField(code) {
    const existing = await findField(code);
    if (existing) return existing;
    try {
      await api("POST", "custom_fields", [
        {
          name: "BellenneDesigner: ТЗ на макеты",
          code,
          type: "textarea",
          is_api_only: true,
        },
      ]);
    } catch (error) {
      // Another installer may have created it, or the response may have been lost.
      const recovered = await findField(code);
      if (recovered) return recovered;
      if (error.status === 403)
        throw new Error(
          "Для создания поля ТЗ откройте сделку под администратором amoCRM.",
        );
      throw error;
    }
    const created = await findField(code);
    if (!created)
      throw new Error("amoCRM не подтвердила создание поля " + code + ".");
    return created;
  }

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

  function readSpec(raw) {
    if (typeof raw === "string" && !raw.trim()) return null;
    let drafts;
    try {
      const stored = JSON.parse(raw);
      if (!Array.isArray(stored?.layouts) || !stored.layouts.length)
        return { invalid: true };
      drafts = stored.layouts.map((row) => ({
        ...blank(),
        ...row,
        crop_position: row?.crop_position ?? (row?.fit_all ? null : "auto"),
      }));
      const layouts = drafts.map(layout);
      const invalid =
        stored.version !== 1 ||
        typeof stored.request_id !== "string" ||
        !/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(
          stored.request_id,
        ) ||
        Object.keys(stored).some((key) => !["version", "request_id", "layouts"].includes(key)) ||
        drafts.some((row, i) =>
          Object.keys(row).some((key) => !Object.hasOwn(layouts[i], key)) ||
          (!row.panel_markup && row.panel_width !== null),
        );
      return { layouts, invalid };
    } catch {
      // Keep readable rows editable. Only an explicit save can replace the CRM field.
      return { layouts: drafts, invalid: true };
    }
  }

  return function DesignerWidget() {
    const self = this;
    let fieldLookup;
    function storageField(settings, pipelineId) {
      if (settings.mapping) {
        const legacyId = Number(settings.mapping[pipelineId]);
        if (!Number.isSafeInteger(legacyId) || legacyId < 1)
          throw new Error("Для этой воронки не настроено поле ТЗ.");
        return legacyId;
      }
      const code = settings.code;
      if (fieldLookup?.code !== code) {
        const promise = ensureField(code).catch((error) => {
          if (fieldLookup?.promise === promise) fieldLookup = null;
          throw error;
        });
        fieldLookup = { code, promise };
      }
      return fieldLookup.promise;
    }
    let root,
      id,
      pipeline,
      field,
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
        get("mode").value = row.fit_all === true ? "fit" : "crop";
        get("crop").value = row.crop_position || "auto";
        get("mirror").checked = row.mirror === true;
        get("panels").checked = row.panel_markup === true;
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
      if (container.inert) return;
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
        const lead = await api("GET", id);
        if (
          root !== container ||
          leadId() !== id ||
          String(lead.id) !== id ||
          lead.pipeline_id !== pipeline
        )
          throw new Error("Откройте сделку заново.");
        const current = value(lead);
        const content = JSON.stringify(layouts);
        // Reuse a revision only while it is still on the deal or a write is unconfirmed.
        const saved = readSpec(current);
        if (saved?.invalid || JSON.stringify(saved?.layouts) !== content) {
          if (!pending || pending.base !== current || pending.content !== content) {
            pending = {
              base: current,
              content,
              raw: JSON.stringify({
                version: 1,
                request_id: crypto.randomUUID(),
                layouts,
              }),
            };
          }
          await api("PATCH", id, {
            custom_fields_values: [
              { field_id: field, values: [{ value: pending.raw }] },
            ],
          });
        }
        if (root !== container) return;
        pending = null;
        notice.textContent =
          "ТЗ сохранено. Если Автодизайн уже ждёт ТЗ, оставьте сделку на текущем этапе. Для первого запуска переведите её во входной статус.";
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
        const cardId = leadId();
        if (!/^[1-9]\d*$/.test(cardId))
          throw new Error("Сначала сохраните сделку.");
        const settings = storageSettings(self.get_settings());
        const lead = await api("GET", cardId);
        if (root !== container || leadId() !== cardId) return;
        const fieldId = await storageField(settings, lead.pipeline_id);
        if (root !== container || leadId() !== cardId) return;
        id = cardId;
        pipeline = lead.pipeline_id;
        field = fieldId;
        const stored = readSpec(value(lead));
        pending = null;
        rows = stored?.layouts ?? [blank()];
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
        if (stored?.invalid)
          notice.textContent = stored.layouts
            ? "В сохранённом ТЗ есть ошибки. Проверьте макеты и нажмите «Сохранить ТЗ»."
            : "Не удалось прочитать ТЗ. Заполните его заново и нажмите «Сохранить ТЗ».";
      } catch (error) {
        if (root === container)
          container.textContent =
            error instanceof SyntaxError
              ? "Проверьте настройки виджета и сохранённое ТЗ."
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
      onSave() {
        try {
          const settings = storageSettings(self.get_settings());
          if (settings.code) storageField(settings).catch(() => {});
        } catch {
          // Card initialization reports configuration errors and retries failed lookups.
        }
        return true;
      },
      bind_actions: () => true,
      leads: { selected: () => true },
    };
    return this;
  };
});
