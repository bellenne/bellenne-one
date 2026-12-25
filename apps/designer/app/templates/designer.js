(() => {
  const root = document.querySelector("#designer"),
    $ = (selector) => root.querySelector(selector);
  const view = $("#view"),
    modal = $("dialog"),
    detail = $("#detail");
  const labels = {
    waiting_spec: "Ожидает заполнения ТЗ",
    queued: "В очереди",
    processing: "Обработка",
    publishing: "Сохранение",
    retry_wait: "Ожидает повтора",
    recovery: "Сверка файлов",
    finalizing: "Доставка",
    finished: "Завершено",
    cancelled: "Отменено",
    success: "Успех",
    partial: "Частично",
    manual: "Дизайнер",
    empty: "Менеджер",
    error: "Ошибка",
    test: "Тест",
    production: "Производство",
    source: "Исходник",
    crop: "Кадр",
    result: "Результат",
    fragments: "Фрагменты",
    markup: "Разметка",
    preview_zip: "Клиентский ZIP",
    unknown: "Требуется сверка",
    done: "Доставлено",
    pending: "Ожидает",
    running: "Отправка",
    start_status: "Перевод в работу",
    upload_zip: "Загрузка ZIP",
    publish_zip: "Публикация",
    note_link: "Примечание со ссылкой",
    note_remaining: "Оставшееся ТЗ",
    note_spec: "Примечание для менеджера",
    clear_field: "Очистка поля",
    move_status: "Смена статуса",
  };
  const states = [
    "waiting_spec",
    "queued",
    "processing",
    "publishing",
    "retry_wait",
    "recovery",
    "finalizing",
    "finished",
    "cancelled",
  ];
  const escape = (value) =>
    String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  const label = (k) => escape(labels[k] || k || "—");
  const stamp = (t) => (t ? new Date(t * 1000).toLocaleString("ru-RU") : "—");
  const checked = (b) => (b ? "checked" : "");
  const parsed = (value) => {
    try {
      return JSON.parse(value);
    } catch {
      return value;
    }
  };
  const json = (value) =>
    `<pre>${escape(JSON.stringify(value, null, 2))}</pre>`;
  const option = (id, text, selected) =>
    `<option value="${escape(id)}" ${id === selected ? "selected" : ""}>${escape(text)}</option>`;
  const field = (key, text, value = "", type = "text", extra = "") =>
    `<label>${escape(text)}<input name="${key}" type="${type}" value="${escape(value)}" ${extra}></label>`;
  let settings,
    connections,
    tab = location.hash === "#settings" ? "settings" : "queue",
    rows = [],
    filter = { state: "", mode: "", q: "" },
    version = 0,
    jobId;
  function feedback(text = "", bad = false, form) {
    const el =
      form?.querySelector('[role="status"]') ||
      (modal.open ? $("#dialog-feedback") : $("#feedback"));
    el.hidden = !text;
    el.textContent = text;
    el.className = bad ? "bad" : "good";
  }
  async function request(path, method = "GET", data) {
    const response = await fetch("/designer/admin/" + path, {
      method,
      headers: {
        "X-CSRF-Token": root.dataset.token,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(data),
    });
    if (!response.ok) {
      const detail = (await response.json().catch(() => ({}))).detail;
      throw new Error(
        Array.isArray(detail)
          ? detail
              .map((e) => e.loc.slice(1).join(".") + " · " + e.msg)
              .join("\n")
          : detail || "Ошибка " + response.status,
      );
    }
    return response.json();
  }
  function renderQueue(m) {
    const counts = [
      ["queued", "В очереди"],
      ["waiting_spec", labels.waiting_spec],
      ["processing", "В обработке"],
      ["finalizing", "На доставке"],
      ["recovery", "Требуют сверки"],
    ];
    view.innerHTML = `<div class="grid">${counts.map(([k, title]) => `<button class="stat" data-state="${k}">${title}<strong>${m.counts[k] || 0}</strong></button>`).join("")}</div>
 <article><form class="row" id="filter">
 <input name="q" placeholder="ID сделки или задания" aria-label="Поиск" value="${escape(filter.q)}">
 <select name="state" aria-label="Состояние"><option value="">Все состояния</option>${states.map((s) => option(s, labels[s], filter.state)).join("")}</select>
 <select name="mode" aria-label="Режим"><option value="">Оба режима</option>${["production", "test"].map((s) => option(s, labels[s], filter.mode)).join("")}</select>
 <button>Применить</button></form>
 <table><thead><tr>${["Заказ", "ID", "Создан", "Режим", "Состояние", "Результат", "Приоритет"].map((k) => "<th>" + k + "</th>").join("")}</tr></thead>
 <tbody>${rows
   .map(
     (
       j,
     ) => `<tr><td><button class="link" data-job="${j.id}">${escape(j.order_number) || "Открыть"}</button></td><td>${j.id}</td>
 <td>${stamp(j.created_at)}</td><td>${label(j.mode)}</td><td>${label(j.state)}</td>
 <td class="${j.outcome === "success" ? "good" : j.outcome === "error" ? "bad" : "warn"}">${label(j.outcome)}</td><td>${j.priority}</td></tr>`,
   )
   .join("")}</tbody></table>
 ${rows.length ? "" : "<p>Заданий по этим условиям пока нет.</p>"}
 ${rows.length && rows.length % 100 === 0 ? '<button id="more">Показать ещё</button>' : ""}</article>`;
  }
  async function showJob(id) {
    const j = await request("jobs/" + id);
    jobId = j.id;
    const action = (code, title) =>
      `<button data-action="${code}">${title}</button>`;
    const pub = j.publication[0];
    const note = j.delivery.find((o) => o.operation === "note_spec");
    detail.innerHTML = `<p id="dialog-feedback" role="status" hidden></p>
 <div class="row"><h2>${escape(j.order_number)} · №${j.id}</h2>${label(j.mode)} · ${label(j.state)} · ${label(j.outcome)}</div>
 <p>${escape(j.report).replaceAll("\n", "<br>")}</p>
 ${j.state === "waiting_spec" && note ? `<p>${label(note.operation)} · ${label(note.state)}</p>` : ""}
 ${j.stage && j.stage !== j.state ? `<p>Этап ${label(j.stage)}</p>` : ""}
 <div class="row">${j.state === "queued" ? field("priority", "Приоритет", j.priority, "number") + action("priority", "Сохранить") + action("cancel", "Отменить") : ""}
 ${j.state === "waiting_spec" ? action("cancel", "Отменить ожидание") : ""}
 ${j.state === "retry_wait" ? action("retry", "Повторить обработку") : ""}
 ${j.delivery.some((o) => o.state === "unknown") ? action("retry-delivery", "Повторить доставку") : ""}
 ${j.state === "recovery" && pub ? `<button data-action="approve-recovery" data-pub="${escape(pub.id)}">Подтвердить остановку писателя</button>` : ""}</div>`;
    for (const i of j.items) {
      const item = parsed(i.layout),
        result = parsed(i.result) || {},
        report =
          parsed(
            j.diagnostics.find((d) => d.position === i.position)?.report,
          ) || result;
      const metrics = report.metrics || result.metrics || {};
      const candidates = report.candidates || [];
      detail.insertAdjacentHTML(
        "beforeend",
        `<article><h3>${i.position}. ${escape(item.query)} · ${item.width} × ${item.height} см</h3>
 ${result.number ? "Макет " + result.number : escape(result.reason || report.reason || "")}
 ${metrics.width ? `<p>${metrics.source_width} × ${metrics.source_height} → ${metrics.width} × ${metrics.height} px · масштаб ${metrics.scale_x.toFixed(3)} / ${metrics.scale_y.toFixed(3)}</p>` : ""}
 ${metrics.elapsed_seconds != null ? metrics.elapsed_seconds + " с" : ""}
 ${candidates
   .map(
     (
       c,
       index,
     ) => `<p>${index === 0 && !report.reason ? "Выбран · " : ""}${escape(c.path)} · ${c.width} × ${c.height}
 ${report.method === "fuzzy" && j.stage === "search_checked" ? action("alias/" + i.position + "/" + index, "Подтвердить псевдоним") : ""}</p>`,
   )
   .join("")}
 <div class="grid">${j.artifacts
   .filter((a) => a.position === i.position)
   .map(
     (a) =>
       `<figure><img alt="${label(a.role)}" data-preview="${a.id}"><figcaption>${label(a.role)}</figcaption></figure>`,
   )
   .join("")}</div></article>`,
      );
    }
    for (const a of j.artifacts.filter((a) => a.role === "preview_zip"))
      detail.insertAdjacentHTML(
        "beforeend",
        `<a href="/designer/admin/artifacts/${a.id}" download>Клиентский ZIP</a>`,
      );
    for (const [title, content] of [
      ["Задание", parsed(j.raw_spec)],
      ["Доставка", j.delivery],
      ["Журнал", j.events],
      ["Настройки задания", parsed(j.config)],
    ]) {
      detail.insertAdjacentHTML(
        "beforeend",
        `<details><summary>${title}</summary>${json(content)}</details>`,
      );
    }
    if (!modal.open) modal.showModal();
    for (const img of detail.querySelectorAll("img")) {
      img.src = "/designer/admin/artifacts/" + img.dataset.preview;
    }
  }
  function workers(list) {
    const limit = settings.config.offline_seconds || 300;
    view.innerHTML =
      `<article><h2>Подключить воркер</h2><form class="row" id="register">
 ${field("id", "Имя воркера", "", "text", 'required pattern="[a-zA-Z0-9_.\\-]{1,80}"')}
 <select name="mode" aria-label="Режим"><option value="test">Тест</option><option value="production">Производство</option></select>
 <button>Создать токен</button></form></article>` +
      list
        .map(
          (
            w,
          ) => `<article class="row"><h2>${escape(w.id)} · ${label(w.mode)}</h2>
 <span class="${Date.now() / 1000 - w.last_seen < limit ? "good" : "warn"}">${w.paused ? "На паузе" : Date.now() / 1000 - w.last_seen < limit ? "В сети" : "Вне сети"}</span>
 <span>${stamp(w.last_seen)} · ${escape(w.version) || "—"}</span>
 <button data-index="${w.id}">Обновить индекс</button>
 <button data-worker="${w.id}" data-paused="${w.paused}">${w.paused ? "Возобновить" : "Остановить после задания"}</button></article>`,
        )
        .join("");
  }
  function pipelines(catalog, routes) {
    const account = connections.account;
    const canSync =
      account &&
      connections.amo_url &&
      connections.connected.amo &&
      !connections.needs_key;
    const groups = new Map();
    for (const status of [...catalog.statuses].sort(
      (a, b) => a.pipeline_sort - b.pipeline_sort || a.sort - b.sort,
    )) {
      if (!groups.has(status.pipeline_id)) groups.set(status.pipeline_id, []);
      groups.get(status.pipeline_id).push(status);
    }
    const fields = (catalog.fields || []).map((field) => ({
      ...field,
      name: field.code ? field.name + " · " + field.code : field.name,
    }));
    const specFields = fields.filter((field) => field.type !== "checkbox");
    const triggers = fields.filter((field) => field.type === "checkbox");
    const defaultFields = specFields.filter(
      (field) => field.code === "BELLENNE_DESIGNER_DATA",
    );
    const defaultField =
      defaultFields.length === 1 && defaultFields[0].type === "textarea"
        ? defaultFields[0].id
        : undefined;
    view.innerHTML = `<article><div class="row"><h2>Воронки amoCRM</h2>${
      canSync
        ? '<button id="sync">Синхронизировать</button>'
        : '<span>Для синхронизации подключите amoCRM.</span><button id="open-connections">Открыть настройки</button>'
    }</div>
 <p>Синхронизация · ${stamp(catalog.synced_at)}</p></article>`;
    const keys = {
      input_status: "Вход",
      in_progress: "В работе",
      success: "Успех",
      designer: "Дизайнер",
      error: "Ошибка",
    };
    for (const [id, statuses] of groups) {
      const route =
        routes.find(
          (r) => r.pipeline_id === id && String(r.account_id) === account,
        ) || { spec_field: defaultField };
      const select = (
        key,
        text,
        list,
        empty = key === "in_progress" ? "Без перевода" : "",
      ) => `<label>${text}<select ${empty ? "" : "required"} name="${key}"><option value="">${empty || "Выберите…"}</option>
 ${list.map((s) => option(s.id, s.name, route[key])).join("")}</select></label>`;
      view.insertAdjacentHTML(
        "beforeend",
        `<article><form data-route="${id}"><div class="row"><h2>${escape(statuses[0].pipeline_name)}</h2>
 <label><input type="checkbox" name="enabled" ${checked(route.enabled)}> Включена</label></div>
 <div class="row">${statuses.map((s) => `<small><span class="dot" style="background:${/^#[a-f0-9]{6}$/i.test(s.color) ? s.color : "var(--bp-text-muted)"}"></span>${escape(s.name)}</small>`).join("")}</div>
 <div class="grid">${Object.entries(keys)
   .map(([k, t]) => select(k, t, statuses))
   .join("")}
 ${select("spec_field", "Служебное поле ТЗ", specFields)}
 ${select("trigger_field", "Флажок запуска · снять при завершении", triggers, "Не снимать")}</div>
 <button class="primary">Сохранить маршрут</button></form></article>`,
      );
    }
  }

  const secretLabels = {
    amo: "Токен amoCRM",
    webhook_secret: "Секрет входящего вебхука amoCRM",
    disk: "Готовый OAuth-токен Яндекс Диска",
    work: "Вебхук Mattermost · дизайнер",
    technical: "Вебхук Mattermost · инциденты",
  };
  const webhookBase = location.origin + "/designer/webhooks/amocrm/";

  function connectionFields() {
    function secretField(key) {
      const saved =
        key === "webhook_secret"
          ? connections.webhook
          : connections.connected[key];
      const attrs =
        key === "webhook_secret"
          ? 'maxlength="160" pattern="[A-Za-z0-9_\\-]{1,160}" title="Латинские буквы, цифры, дефис и знак подчёркивания"'
          : "";
      return `<div>${field(
        key,
        secretLabels[key],
        "",
        "password",
        `autocomplete="new-password" ${attrs} placeholder="${saved ? "Задано · введите для замены" : "Не задано"}"`,
      )}
        ${saved ? `<label><input type="checkbox" name="remove_${key}" data-remove="${key}" aria-label="Удалить при сохранении · ${secretLabels[key]}"> Удалить при сохранении</label>` : ""}</div>`;
    }
    return `<h2>Подключения</h2>
      <p>Настройки общие для всех пользователей One. Оставьте поля секретов пустыми, чтобы сохранить прежние значения.</p>
      ${
        connections.needs_key
          ? `<p class="warn">Для восстановления подключений один раз введите прежний ключ шифрования One. Если ключ утерян, замените или удалите все сохранённые токены и вебхуки Mattermost.</p>
        ${field("recovery_key", "Прежний ключ шифрования", "", "password", 'autocomplete="new-password"')}`
          : ""
      }
      <div class="grid">
        ${field("account", "ID аккаунта amoCRM", connections.account, "text", 'inputmode="numeric" maxlength="19" pattern="[1-9][0-9]*"')}
        ${field("amo_url", "Адрес аккаунта amoCRM", connections.amo_url, "url", 'placeholder="https://company.amocrm.ru"')}
        ${secretField("amo")}
      </div>
      ${connections.account ? "<p>Если меняете аккаунт или домен, замените или удалите токен и секрет вебхука amoCRM. Чтобы отключить amoCRM, очистите ID и адрес аккаунта.</p>" : ""}
      <div class="grid">
        ${secretField("webhook_secret")}
        <div class="row">
          <button type="button" id="generate-webhook">Создать секрет</button>
          <button type="button" id="copy-webhook" disabled>Скопировать адрес вебхука</button>
        </div>
      </div>
      <p>${escape(webhookBase)}…</p>
      <p>Скопируйте адрес до сохранения и укажите его в amoCRM. После сохранения секрет нельзя посмотреть.</p>
      <div class="grid">${["disk", "work", "technical"].map(secretField).join("")}</div>
      <button type="button" id="check-disk">Проверить Яндекс Диск</button>
      <div class="row"><button type="submit">Сохранить подключения</button><span role="status" hidden></span></div>`;
  }

  function config() {
    const c = settings.config;
    const params = {
      stall_seconds: ["Без прогресса, с", 3600],
      polling_seconds: ["Опрос, с", 5],
      heartbeat_seconds: ["Heartbeat, с", 15],
      lease_seconds: ["Аренда, с", 90],
      offline_seconds: ["Порог офлайн, с", 300],
      reminder_minutes: ["Повтор инцидента, мин", 60],
      max_height_increase_cm: ["Рост высоты, см", 150],
    };
    view.innerHTML = `<article><form id="connections" method="post" autocomplete="off">${connectionFields()}</form></article>
 <article><form id="disk-oauth" method="post" autocomplete="off">
 <h2>Яндекс Диск</h2>
 <p>Разрешите приложению чтение и запись на Диске. Укажите Redirect URI <code>${escape(location.origin)}/designer/oauth/yandex</code></p>
 <div class="grid">
 ${field("client_id", "Client ID", "", "text", "required")}
 ${field("client_secret", "Client Secret", "", "password", 'required autocomplete="new-password"')}
 </div>
 <div class="row"><button type="submit">Подключить через Яндекс</button><span role="status" hidden></span></div>
 </form></article>
 <article><form id="limits"><h2>Лимиты файлов</h2>
 <div class="grid">
 ${field("artifact_limit", "Загрузка одного файла, байт", connections.artifact_limit, "number", 'min="1" max="134217727" step="1" required')}
 ${field("unpacked_limit", "Суммарный размер файлов в ZIP после распаковки, байт", connections.unpacked_limit, "number", 'min="1" step="1" required')}
 </div>
 <p>Шлюз принимает до 128 МиБ на запрос, включая служебные данные.</p>
 <div class="row"><button type="submit">Сохранить лимиты</button><span role="status" hidden></span></div>
 </form></article>
 <form id="config"><article><h2>Сетевые папки</h2>
 ${["test", "production"].map((m) => `<div class="grid">${["source_root", "output_root"].map((k) => field(m + "." + k, label(m) + " · " + (k === "source_root" ? "Исходники" : "Готовые заказы"), c[m]?.[k], "text", "required")).join("")}</div>`).join("")}
 <label><input type="checkbox" name="diagnostics" ${checked(c.diagnostics)}> Передавать в One миниатюры, кандидатов и диагностику</label></article>
 <article><h2>Обработка и связь</h2><div class="grid">
 ${Object.entries(params)
   .map(([k, [title, fallback]]) =>
     field(
       k,
       title,
       c[k] ?? fallback,
       "number",
       'min="0.01" step="any" required',
     ),
   )
   .join("")}
 ${field("retry_seconds", "Интервалы повторов, с", (c.retry_seconds || [60, 300, 900, 1800]).join(", "))}
 ${field("disk_root", "Корень Яндекс Диска", c.disk_root || "amoCRM/Сделки", "text", "required")}</div>
 <h2>Еженедельная индексация</h2><div class="grid">
 <label>День<select name="index_weekday">${option(5, "Суббота", c.index_weekday)}${option(6, "Воскресенье", c.index_weekday ?? 6)}</select></label>
 <label>Начало<select name="index_hour">${[0, 1, 2, 3, 4, 5, 22, 23].map((h) => option(h, h + ":00", c.index_hour ?? 3)).join("")}</select></label>
 ${field("timezone", "Часовой пояс", c.timezone || "Europe/Moscow", "text", "required")}</div>
 <div class="row"><label>Канал обновлений<select name="update_channel">${option("stable", "Стабильный", c.update_channel)}${option("preview", "Предварительный", c.update_channel)}</select></label>
 <label><input type="checkbox" name="check_updates" ${checked(c.check_updates)}> Проверять обновления после подключения установщика</label></div>
 <div class="row"><button class="primary">Сохранить настройки</button><span role="status" hidden></span></div>
 </article></form>`;
  }
  function trial() {
    view.innerHTML = `<article><h2>Тестовое задание</h2><form id="trial"><div class="grid">
 ${field("order_number", "Номер заказа", "TEST-" + Date.now(), "text", "required")}
 <label><input type="checkbox" name="search_only" checked> Только поиск и подбор псевдонимов</label></div>
 <label>Макеты в формате JSON<textarea name="layouts" rows="10" required>[{"query":"","width":350,"height":270,"crop_position":"auto"}]</textarea></label>
 <button class="primary">Запустить тест</button></form></article>`;
  }
  function events(m) {
    view.innerHTML = `<article><h2>Активные инциденты</h2>${
      m.incidents
        .map(
          (
            i,
          ) => `<p>${stamp(i.opened_at)} · ${escape(i.subject)} · ${escape(i.title)}
 ${i.report ? "<br>" + escape(i.report).replaceAll("\n", "<br>") : ""}
 ${i.job_id ? `<button data-job="${i.job_id}">Открыть задание</button>` : ""}</p>`,
        )
        .join("") || "<p>Открытых инцидентов нет</p>"
    }</article>
 <article><h2>Доставка Mattermost</h2>${
   m.messages
     .map(
       (
         i,
       ) => `<p>${escape(i.body)} · ${label(i.state)} · попыток ${i.attempts}</p>
 ${i.state === "unknown" ? `<button data-message="${i.id}/confirm">Сообщение найдено</button>` : ""}
 ${["unknown", "pending"].includes(i.state) ? `<button data-message="${i.id}/retry">Повторить отправку</button>` : ""}`,
     )
     .join("") || "<p>Ожидающих сообщений нет</p>"
 }</article>`;
  }
  async function load(next = tab, more = false) {
    const current = ++version;
    tab = next;
    const [s, c] = await Promise.all([
      request("settings"),
      request("connections"),
    ]);
    if (current !== version) return;
    settings = s;
    connections = c;
    $("#pause").textContent = s.paused
      ? "Возобновить выдачу"
      : "Приостановить выдачу";
    root
      .querySelectorAll("[data-tab]")
      .forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    if (tab === "queue") {
      const params = new URLSearchParams(filter);
      if (more) params.set("before", rows.at(-1).id);
      const [list, m] = await Promise.all([
        request("jobs?" + params),
        request("monitor"),
      ]);
      if (current !== version) return;
      rows = more ? rows.concat(list) : list;
      renderQueue(m);
    } else if (tab === "workers" || tab === "events") {
      const data = await request(tab === "workers" ? "workers" : "monitor");
      if (current === version) (tab === "workers" ? workers : events)(data);
    } else if (tab === "pipelines") {
      const catalog = c.account
        ? await request("catalog/" + c.account).catch((e) => {
            if (e.message.includes("not synchronized")) return { statuses: [] };
            throw e;
          })
        : { statuses: [] };
      const routes = await request("routes");
      if (current === version) pipelines(catalog, routes);
    } else if (tab === "settings") config();
    else trial();
  }
  async function action(button) {
    const d = button.dataset;
    if (d.close !== undefined) {
      modal.close();
      return load();
    }
    const next = button.id === "open-connections" ? "settings" : d.tab;
    if (next) {
      if (next === "settings" && tab === next) return;
      if (next === "settings" || location.hash === "#settings") {
        history.replaceState(
          null,
          "",
          next === "settings"
            ? "#settings"
            : location.pathname + location.search,
        );
      }
      await load(next);
      if (button.id === "open-connections")
        $("#connections [name=account]")?.focus();
      return;
    }
    if (button.id === "refresh-job") return showJob(jobId);
    if (d.job) return showJob(d.job);
    if (d.state) {
      filter = { state: d.state, mode: "", q: "" };
      return load();
    }
    if (button.id === "more") return load(tab, true);
    if (button.id === "refresh") {
      await load();
      return;
    }
    if (button.id === "pause")
      await request("pause", "PUT", { paused: !settings.paused });
    if (button.id === "sync")
      await request("catalog/" + connections.account + "/sync", "POST");
    if (d.index)
      await request("workers/" + d.index + "/commands", "POST", {
        command: "index",
      });
    if (d.worker)
      await request("workers/" + d.worker + "/pause", "PUT", {
        paused: !Number(d.paused),
      });
    if (d.message) {
      if (!confirm("Состояние сообщения в Mattermost проверено?")) return;
      await request("messages/" + d.message, "POST");
    }
    if (d.action) {
      if (d.action === "cancel" && !confirm("Отменить задание?")) return;
      if (
        d.pub &&
        !confirm(
          "Предыдущий писатель точно остановлен? После подтверждения воркер сможет продолжить публикацию.",
        )
      )
        return;
      let payload;
      if (d.action === "priority")
        payload = { priority: Number(detail.querySelector("input").value) };
      if (d.pub)
        payload = { publication_id: d.pub, previous_writer_stopped: true };
      await request("jobs/" + jobId + "/" + d.action, "POST", payload);
      await showJob(jobId);
      feedback("Сохранено");
      return;
    }
    await load();
    feedback("Готово");
  }
  function updateWebhookButtons(form) {
    const secret = form.elements.webhook_secret;
    $("#generate-webhook").disabled = secret.disabled;
    $("#copy-webhook").disabled =
      secret.disabled || !secret.value || !secret.validity.valid;
  }
  async function webhookAction(button) {
    const form = button.form;
    const secret = form.elements.webhook_secret;
    if (button.id === "generate-webhook") {
      secret.value = Array.from(
        crypto.getRandomValues(new Uint8Array(32)),
        (b) => b.toString(16).padStart(2, "0"),
      ).join("");
      updateWebhookButtons(form);
      feedback(
        "Секрет создан. Скопируйте адрес и сохраните подключения.",
        false,
        form,
      );
      return;
    }
    if (!secret.value || !secret.reportValidity()) return;
    const address = webhookBase + secret.value;
    try {
      await navigator.clipboard.writeText(address);
    } catch {
      // The Clipboard API may be unavailable on an internal HTTP address.
      const copy = (event) => {
        event.clipboardData.setData("text/plain", address);
        event.preventDefault();
      };
      document.addEventListener("copy", copy);
      try {
        if (!document.execCommand("copy"))
          throw new Error(
            "Разрешите копирование в браузере или откройте One по HTTPS.",
          );
      } finally {
        document.removeEventListener("copy", copy);
      }
    }
    feedback("Адрес вебхука скопирован. Сохраните подключения.", false, form);
  }
  async function saveConnections(form, values) {
    const changes = {};
    for (const key of ["account", "amo_url"]) {
      const text = values[key].trim();
      if (text !== connections[key]) changes[key] = text;
    }
    const disconnect =
      connections.account && !values.account.trim() && !values.amo_url.trim();
    if (
      disconnect &&
      !confirm("Отключить amoCRM и удалить токен и секрет вебхука?")
    )
      return;
    for (const key of Object.keys(secretLabels)) {
      if (disconnect && (key === "amo" || key === "webhook_secret")) continue;
      if (values["remove_" + key]) changes[key] = null;
      else if (values[key]?.trim()) changes[key] = values[key].trim();
    }
    if (values.recovery_key?.trim())
      changes.recovery_key = values.recovery_key.trim();
    if (!Object.keys(changes).length)
      return feedback("Нет изменений", false, form);
    if (changes.disk) await request("disk/check", "POST", { token: changes.disk });
    const saved = await request("connections", "PUT", changes);
    if (!form.isConnected) return;
    connections = saved;
    form.innerHTML = connectionFields();
    feedback("Сохранено", false, form);
  }
  async function submit(form) {
    const values = Object.fromEntries(new FormData(form));
    const active = (name) => values[name] === "on";
    if (form.getAttribute("id") === "filter") {
      filter = values;
      return load();
    }
    if (form.getAttribute("id") === "register") {
      const worker = await request("workers", "POST", values);
      await load();
      feedback("Одноразовый показ токена · " + worker.token);
      return;
    }
    if (form.getAttribute("id") === "trial") {
      const spec = {
        version: 1,
        request_id: crypto.randomUUID(),
        layouts: JSON.parse(values.layouts),
      };
      const result = await request("test-jobs", "POST", {
        order_number: values.order_number,
        search_only: active("search_only"),
        spec,
      });
      await showJob(result.job_id);
      return;
    }
    if (form.id === "disk-oauth") {
      const result = await request("disk/authorize", "POST", {
        client_id: values.client_id.trim(),
        client_secret: values.client_secret.trim(),
      });
      form.reset();
      location.assign(result.url);
      return;
    }
    if (form.id === "connections") return saveConnections(form, values);
    if (form.id === "limits") {
      const limits = {};
      for (const key of ["artifact_limit", "unpacked_limit"]) {
        const n = Number(values[key]);
        if (!Number.isSafeInteger(n))
          throw new Error("Укажите целое число байт.");
        if (n !== Number(form.elements[key].defaultValue)) limits[key] = n;
      }
      if (!Object.keys(limits).length)
        return feedback("Нет изменений", false, form);
      const saved = await request("connections", "PUT", limits);
      for (const key of Object.keys(limits))
        form.elements[key].defaultValue = saved[key];
      return feedback("Сохранено", false, form);
    }
    if (form.getAttribute("id") === "config") {
      const data = {};
      for (const m of ["test", "production"])
        data[m] = {
          source_root: values[m + ".source_root"],
          output_root: values[m + ".output_root"],
        };
      for (const [k, v] of Object.entries(values))
        if (!k.includes("."))
          data[k] = ["timezone", "disk_root", "update_channel"].includes(k)
            ? v
            : Number(v);
      data.retry_seconds = values.retry_seconds
        .split(",")
        .filter((v) => v.trim())
        .map(Number);
      data.diagnostics = active("diagnostics");
      data.check_updates = active("check_updates");
      await request("settings", "PUT", data);
      return feedback("Сохранено", false, form);
    }
    if (form.dataset.route) {
      const route = { enabled: active("enabled") };
      for (const [k, v] of Object.entries(values))
        if (k !== "enabled" && v) route[k] = Number(v);
      await request(
        "routes/" + connections.account + "/" + form.dataset.route,
        "PUT",
        route,
      );
    }
    await load();
    feedback("Сохранено");
  }
  async function run(button, fn) {
    const form = button?.form;
    if (button) button.disabled = true;
    try {
      feedback("", false, form);
      await fn();
    } catch (e) {
      feedback(e.message, true, form);
    } finally {
      if (button) button.disabled = false;
    }
  }
  root.addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (button?.id === "check-disk") {
      run(button, async () => {
        const form = button.form;
        const token = form.elements.disk.value.trim();
        await request("disk/check", "POST", token ? { token } : {});
        feedback(token ? "Токен работает. Сохраните подключения." : "Яндекс Диск доступен.", false, form);
      });
    } else if (button?.form?.id === "connections" && button.type === "button") {
      run(button, () => webhookAction(button));
    } else if (button && !button.form) run(button, () => action(button));
  });
  root.addEventListener("input", (e) => {
    const input = e.target,
      form = input.form;
    if (!form?.querySelector('[role="status"]')) return;
    feedback("", false, form);
    if (form.id !== "connections") return;
    if (input.dataset.remove)
      form.elements[input.dataset.remove].disabled = input.checked;
    updateWebhookButtons(form);
  });
  root.addEventListener("submit", (e) => {
    e.preventDefault();
    run(e.submitter, () => submit(e.target));
  });
  run(null, async () => {
    await load();
    const outcome = new URLSearchParams(location.search).get("disk");
    if (tab !== "settings" || !outcome) return;
    history.replaceState(null, "", location.pathname + "#settings");
    const messages = {
      connected: "Яндекс Диск подключён. Токен проверен и сохранён.",
      cancelled: "Вход отменён или срок подтверждения истёк. Повторите подключение.",
      failed: "Проверьте Client ID, Client Secret и права приложения на Яндекс Диск.",
      changed: "Подключение изменилось во время входа. Проверьте текущий аккаунт.",
    };
    feedback(messages[outcome] || "Повторите подключение.", outcome !== "connected", $("#disk-oauth"));
    $("#disk-oauth").scrollIntoView({ block: "center" });
  });
})();
