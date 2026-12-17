(() => {
  const root = document.querySelector("#designer"),
    $ = (selector) => root.querySelector(selector);
  const view = $("#view"),
    modal = $("dialog"),
    detail = $("#detail");
  const labels = {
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
    upload_zip: "Загрузка ZIP",
    publish_zip: "Публикация",
    note_link: "Примечание со ссылкой",
    note_remaining: "Оставшееся ТЗ",
    clear_field: "Очистка поля",
    move_status: "Смена статуса",
  };
  const states = [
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
    tab = "queue",
    rows = [],
    filter = { state: "", mode: "", q: "" },
    version = 0,
    jobId;
  function feedback(text = "", bad = false) {
    const el = modal.open ? $("#dialog-feedback") : $("#feedback");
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
      ["processing", "В обработке"],
      ["finalizing", "На доставке"],
      ["recovery", "Требуют сверки"],
    ];
    view.innerHTML = `<div class="grid">${counts.map(([k, title]) => `<button class="stat" data-state="${k}">${title}<strong>${m.counts[k] || 0}</strong></button>`).join("")}</div>
 <article><form class="row" id="filter">
 <input name="q" placeholder="Номер заказа или ID" aria-label="Поиск" value="${escape(filter.q)}">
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
    detail.innerHTML = `<p id="dialog-feedback" role="status" hidden></p>
 <div class="row"><h2>${escape(j.order_number)} · №${j.id}</h2>${label(j.mode)} · ${label(j.state)} · ${label(j.outcome)}</div>
 <p>Воркер ${escape(j.worker_id) || "—"} · этап ${escape(j.stage) || "—"} · папка ${pub?.folder || "—"}</p>
 <div class="row">${j.state === "queued" ? field("priority", "Приоритет", j.priority, "number") + action("priority", "Сохранить") + action("cancel", "Отменить") : ""}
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
    const groups = new Map();
    for (const status of [...catalog.statuses].sort(
      (a, b) => a.pipeline_sort - b.pipeline_sort || a.sort - b.sort,
    )) {
      if (!groups.has(status.pipeline_id)) groups.set(status.pipeline_id, []);
      groups.get(status.pipeline_id).push(status);
    }
    const mapping = {};
    view.innerHTML = `<article><div class="row"><h2>Воронки amoCRM</h2>${account ? '<button id="sync">Синхронизировать</button>' : "Укажите аккаунт amoCRM в окружении One"}</div>
 <p>Синхронизация · ${stamp(catalog.synced_at)}</p><label>Карта полей для виджета<input id="mapping" readonly></label></article>`;
    const keys = {
      input_status: "Вход",
      success: "Успех",
      designer: "Дизайнер",
      manager: "Менеджер",
      error: "Ошибка",
    };
    for (const [id, statuses] of groups) {
      const route =
        routes.find(
          (r) => r.pipeline_id === id && String(r.account_id) === account,
        ) || {};
      if (route.enabled) mapping[id] = route.spec_field;
      const select = (
        key,
        text,
        list,
      ) => `<label>${text}<select required name="${key}"><option value="">Выберите…</option>
 ${list.map((s) => option(s.id, s.name, route[key])).join("")}</select></label>`;
      view.insertAdjacentHTML(
        "beforeend",
        `<article><form data-route="${id}"><div class="row"><h2>${escape(statuses[0].pipeline_name)}</h2>
 <label><input type="checkbox" name="enabled" ${checked(route.enabled)}> Включена</label></div>
 <div class="row">${statuses.map((s) => `<small><span class="dot" style="background:${/^#[a-f0-9]{6}$/i.test(s.color) ? s.color : "var(--bp-text-muted)"}"></span>${escape(s.name)}</small>`).join("")}</div>
 <div class="grid">${Object.entries(keys)
   .map(([k, t]) => select(k, t, statuses))
   .join("")}
 ${select("spec_field", "Служебное поле ТЗ", catalog.fields)}${select("order_field", "Номер заказа", catalog.fields)}</div>
 <button class="primary">Сохранить маршрут</button></form></article>`,
      );
    }
    $("#mapping").value = JSON.stringify(mapping);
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
      max_height_increase_cm: ["Рост высоты, см", 110],
      max_height_increase_percent: ["Рост высоты, %", 30],
    };
    view.innerHTML = `<form id="config"><article><h2>Сетевые папки</h2>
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
 <button class="primary">Сохранить настройки</button></article></form>
 <article><h2>Интеграции</h2><p>Аккаунт amoCRM · ${escape(connections.account) || "не задан"} · Входящий webhook ${connections.webhook ? "задан" : "не задан"}</p>
 <form id="connections" autocomplete="off"><div class="grid">
 ${Object.entries({
   amo: "Токен amoCRM",
   disk: "Токен Диска",
   work: "Mattermost · дизайнер",
   technical: "Mattermost · инциденты",
 })
   .map(([k, t]) =>
     field(
       k,
       t,
       "",
       "password",
       `autocomplete="new-password" placeholder="${connections.connected[k] ? "Задано · введите для замены" : "Не задано"}"`,
     ),
   )
   .join("")}</div>
 <button>Сохранить подключения</button></form></article>`;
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
          ) => `<p>${stamp(i.opened_at)} · ${escape(i.subject)} · ${escape(i.code)}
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
 ${i.state !== "running" ? `<button data-message="${i.id}/retry">Повторить отправку</button>` : ""}`,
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
    if (d.tab) return load(d.tab);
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
    if (form.getAttribute("id") === "connections")
      await request(
        "connections",
        "PUT",
        Object.fromEntries(Object.entries(values).filter(([, v]) => v.trim())),
      );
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
    }
    if (form.dataset.route) {
      const route = { enabled: active("enabled") };
      for (const [k, v] of Object.entries(values))
        if (k !== "enabled") route[k] = Number(v);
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
    if (button) button.disabled = true;
    try {
      feedback();
      await fn();
    } catch (e) {
      feedback(e.message, true);
    } finally {
      if (button) button.disabled = false;
    }
  }
  root.addEventListener("click", (e) => {
    const button = e.target.closest("button");
    if (button && !button.form) run(button, () => action(button));
  });
  root.addEventListener("submit", (e) => {
    e.preventDefault();
    run(e.submitter, () => submit(e.target));
  });
  run(null, load);
})();
