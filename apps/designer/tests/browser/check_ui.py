"""Run from the One root with Playwright, Chrome and a local jQuery file. No HTTP listener."""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from apps.designer.app.intake import route_lead
from apps.designer.app.main import create_app

ROOT = Path("apps/designer/widget")
ADMIN = {"X-Bellenne-User-Id": "10", "X-Bellenne-Csrf-Token": "test"}
ORIGIN = "https://one.invalid"


def check_widget(browser, jquery):
    page = browser.new_page(viewport={"width": 330, "height": 920})
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    lead = {"id": 123, "pipeline_id": 7, "status_id": 10}
    patches = []
    fail_patch = False
    fields = [{"id": 61, "code": "OTHER_TZ", "type": "textarea"}]
    creates = []
    creation_status = 200
    fields_url = ORIGIN + "/api/v4/leads/custom_fields"
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["settings"]) == {"storage_field_code"}
    assert manifest["settings"]["storage_field_code"]["required"] is False

    def intercept(route):
        req = route.request
        if req.url == ORIGIN + "/":
            route.fulfill(content_type="text/html", body="<main></main>")
        elif req.url.endswith("style.css?v=1.0.0"):
            route.fulfill(path=ROOT / "style.css")
        elif req.url == fields_url + "?limit=250&page=1":
            route.fulfill(
                json={
                    "_embedded": {
                        "custom_fields": [{"id": 55, "code": "BELLENNE_PROOF_DATA", "type": "textarea"}]
                    },
                    "_links": {"next": {"href": fields_url + "?limit=250&page=2"}},
                }
            )
        elif req.url == fields_url + "?limit=250&page=2":
            route.fulfill(json={"_embedded": {"custom_fields": fields}})
        elif req.url == fields_url and req.method == "POST":
            (item,) = req.post_data_json
            creates.append(item)
            if creation_status == 403:
                route.fulfill(status=403, json={})
                return
            fields.append(item | {"id": 59 + len(creates)})
            route.fulfill(status=creation_status, json={"_embedded": {"custom_fields": [fields[-1]]}})
        elif req.url == ORIGIN + "/api/v4/leads/123":
            if req.method == "PATCH":
                payload = req.post_data_json
                patches.append(payload)
                if fail_patch:
                    route.fulfill(status=503, json={})
                    return
                lead.update(payload)
            route.fulfill(json=lead)
        else:
            errors.append(req.url)
            route.abort()

    page.route("**/*", intercept)
    page.goto(ORIGIN)
    page.add_script_tag(path=jquery)
    page.evaluate("""() => {
      window.APP={data:{current_card:{id:123}}};
      window.define=(deps,factory)=>{
        const Constructor=factory(window.jQuery);
        window.widget=new Constructor();
        widget.system=()=>({area:'lcard'});
        window.settings={widget_code:'sample'};
        widget.get_settings=()=>window.settings;
        widget.render_template=({body})=>document.querySelector('main').innerHTML=body;
      };
      window.openCard=()=>{widget.callbacks.render();widget.callbacks.init()};
    }""")
    page.add_script_tag(path=ROOT / "script.js")
    page.evaluate("widget.callbacks.onSave();widget.callbacks.onSave();openCard()")
    page.click("[data-save]")
    assert creates == [
        {
            "name": "BellenneDesigner: ТЗ на макеты",
            "code": "BELLENNE_DESIGNER_DATA",
            "type": "textarea",
            "is_api_only": True,
        }
    ]
    page.get_by_text("Укажите артикул", exact=False).wait_for()
    assert not patches
    page.fill("[name=query]", "Пример")
    page.fill("[name=width]", "350")
    page.fill("[name=height]", "270")
    page.check("[name=panels]")
    page.click("[data-copy]")
    assert page.locator("fieldset").count() == 2
    page.locator("[name=mode]").last.select_option("fit")

    def save():
        page.click("[data-save]")
        page.get_by_text("ТЗ сохранено", exact=False).wait_for()
        assert set(patches[-1]) == {"custom_fields_values"}
        return json.loads(patches[-1]["custom_fields_values"][0]["values"][0]["value"])

    first = save()
    assert "оставьте сделку на текущем этапе" in page.locator("[role=status]").inner_text()
    assert patches[0]["custom_fields_values"][0]["field_id"] == 60
    assert first["layouts"][1]["crop_position"] is None
    assert first["layouts"][0]["panel_width"] == 100
    page.evaluate("widget.callbacks.destroy();openCard()")
    page.locator("fieldset").last.wait_for()
    assert page.locator("fieldset").count() == 2
    assert save() == first and len(patches) == 1
    page.locator("[data-remove]").last.click()
    changed = save()
    assert first["request_id"] != changed["request_id"]
    revisions = {changed["request_id"]}
    for index in range(10):
        page.fill("[name=query]", f"Новый {index}")
        updated = save()
        assert updated["layouts"][0]["query"] == f"Новый {index}"
        revisions.add(updated["request_id"])
    assert len(revisions) == 11 and len(patches) == 12

    # One clears an accepted revision. Resubmitting identical rows starts a fresh request.
    lead["custom_fields_values"] = []
    repeated = save()
    assert repeated["request_id"] not in revisions
    assert repeated["layouts"] == updated["layouts"]
    assert save() == repeated and len(patches) == 13
    lead["custom_fields_values"] = patches[0]["custom_fields_values"]
    page.fill("[name=query]", "Замена")
    assert save()["layouts"][0]["query"] == "Замена"
    assert len(patches) == 14 and lead["status_id"] == 10

    fail_patch = True
    page.fill("[name=query]", "После сбоя")
    page.click("[data-save]")
    page.get_by_text("Ошибка amoCRM.", exact=False).wait_for()
    fail_patch = False
    save()
    assert patches[-1] == patches[-2]
    written = len(patches)
    page.evaluate("APP.data.current_card.id=124")
    page.fill("[name=query]", "Другая сделка")
    page.click("[data-save]")
    page.get_by_text("Откройте сделку заново.", exact=True).wait_for()
    assert len(patches) == written
    page.evaluate("APP.data.current_card.id=123")
    lead["custom_fields_values"] = []
    page.evaluate("widget.callbacks.destroy();openCard()")
    page.wait_for_selector("[name=query]")
    assert not page.input_value("[name=query]")

    def reopen(settings):
        page.evaluate(
            """cfg => {
            widget.callbacks.destroy();
            window.settings = cfg;
            openCard();
        }""",
            settings,
        )

    def open_invalid(raw):
        lead["custom_fields_values"] = [{"field_id": 60, "values": [{"value": raw}]}]
        before = len(patches)
        reopen({"widget_code": "sample"})
        page.wait_for_selector("[name=query]")
        assert len(patches) == before

    open_invalid("{broken")
    assert "Не удалось прочитать ТЗ" in page.locator("[role=status]").inner_text()
    page.fill("[name=query]", "Исправление")
    page.fill("[name=width]", "200")
    page.click("[data-save]")
    page.get_by_text("Укажите ширину и высоту", exact=False).wait_for()
    assert len(patches) == written and page.input_value("[name=query]") == "Исправление"
    page.fill("[name=height]", "250")
    fixed = save()
    assert fixed["layouts"][0]["height"] == 250
    open_invalid(json.dumps(fixed | {"request_id": "invalid"}))
    assert page.input_value("[name=query]") == "Исправление"
    repaired = save()
    assert repaired["layouts"] == fixed["layouts"] and repaired["request_id"] != fixed["request_id"]
    row = repaired["layouts"][0]
    open_invalid(json.dumps(repaired | {"layouts": [row, row | {"height": 0, "fit_all": "false"}]}))
    assert page.locator("[name=mode]").last.input_value() == "crop"
    assert page.locator("fieldset").count() == 2
    page.locator("[name=height]").last.fill("180")
    assert save()["layouts"] == [row, row | {"height": 180}]
    assert len(patches) == written + 3 and lead["status_id"] == 10
    written = len(patches)
    reopen({"storage_field_code": " other_tz "})
    page.fill("[name=query]", "Второе поле")
    page.fill("[name=width]", "100")
    page.fill("[name=height]", "80")
    save()
    assert patches[-1]["custom_fields_values"][0]["field_id"] == 61
    reopen({"field_map": '{"7":61}'})
    assert page.input_value("[name=query]") == "Второе поле"
    reopen({"storage_field_code": "   "})
    assert not page.input_value("[name=query]")
    assert len(creates) == 1
    fields.append({"id": 80, "code": "WRONG_TYPE", "type": "text"})
    reopen({"storage_field_code": "WRONG_TYPE"})
    page.get_by_text("многострочное", exact=False).wait_for()
    reopen({"storage_field_code": "BELLENNE_PROOF_DATA"})
    page.get_by_text("поле цветопроб", exact=False).wait_for()
    reopen({"storage_field_code": "bad code"})
    page.get_by_text("Проверьте код", exact=False).wait_for()
    assert len(creates) == 1
    creation_status = 403
    reopen({"storage_field_code": "NEW_TZ"})
    page.get_by_text("под администратором", exact=False).wait_for()
    creation_status = 502  # The field was created but the response failed.
    reopen({"storage_field_code": "NEW_TZ"})
    page.wait_for_selector("[name=query]")
    assert len(creates) == 3 and len(patches) == written + 1
    assert not errors, errors
    page.close()


def check_admin(browser, client):
    page = browser.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "one.invalid":
            errors.append(req.url)
            route.abort()
            return
        if url.path.startswith("/static/"):
            name = Path(url.path).name
            for folder in (
                "apps/shell/app/static",
                "apps/pulse/app/static/css",
                "apps/pulse/app/static/js",
            ):
                if (Path(folder) / name).is_file():
                    route.fulfill(path=Path(folder) / name)
                    return
            route.fulfill(status=204)
            return
        path = url.path.removeprefix("/designer")
        headers = ADMIN | {
            "X-CSRF-Token": req.headers.get("x-csrf-token", ""),
            "Content-Type": "application/json",
        }
        response = client.request(
            req.method, path + "?" + url.query, headers=headers, content=req.post_data_buffer
        )
        if response.status_code >= 400:
            errors.append((path, response.status_code, response.text[:300]))
        route.fulfill(
            status=response.status_code,
            content_type=response.headers["content-type"],
            body=response.content,
        )

    page.route("**/*", intercept)
    page.goto(ORIGIN + "/designer/")
    page.wait_for_selector("#filter")
    desktop = page.viewport_size
    page.set_viewport_size({"width": 375, "height": 812})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.locator("#view article").evaluate("el => el.scrollWidth > el.clientWidth")
    page.set_viewport_size(desktop)
    page.click("[data-tab=pipelines]")
    page.click("#open-connections")
    page.wait_for_selector("#connections")
    assert page.url.endswith("/designer/#settings")
    assert page.input_value("#config [name=max_height_increase_cm]") == "150"
    assert not page.locator("#config [name=max_height_increase_percent]").count()
    assert page.locator("#disk-oauth code").inner_text() == ORIGIN + "/designer/oauth/yandex"
    assert page.locator("#disk-oauth [name=client_secret]").get_attribute("type") == "password"
    assert page.is_visible("#check-disk")
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
        value: {writeText: async text => {window.copied = text}}
    })""")
    page.fill("#connections [name=account]", "1")
    page.fill("#connections [name=amo_url]", "https://sample.amocrm.ru/")
    page.fill("#connections [name=amo]", "private-amo-token")
    page.fill("#connections [name=disk]", "private-disk-token")
    page.click("#check-disk")
    page.get_by_text("Токен работает. Сохраните подключения.").wait_for()
    page.click("#generate-webhook")
    webhook = page.input_value("#connections [name=webhook_secret]")
    assert webhook and page.is_enabled("#copy-webhook")
    page.click("#copy-webhook")
    assert page.evaluate("window.copied") == ORIGIN + "/designer/webhooks/amocrm/" + webhook
    page.fill("#limits [name=artifact_limit]", "1048576")
    page.fill("#limits [name=unpacked_limit]", "2097152")
    page.click("#limits button")
    page.locator("#limits").get_by_text("Сохранено", exact=True).wait_for()
    assert page.input_value("#connections [name=webhook_secret]") == webhook
    for mode in ("production", "test"):
        for key in ("source_root", "output_root"):
            page.fill(f'input[name="{mode}.{key}"]', f"\\\\synthetic\\{key}")
    page.click("#connections button[type=submit]")
    page.locator("#connections").get_by_text("Сохранено", exact=True).wait_for()
    assert page.is_disabled("#copy-webhook")
    for key in ("amo", "disk", "webhook_secret"):
        assert not page.input_value(f"#connections [name={key}]")
    assert webhook not in page.content() and "private-amo-token" not in page.content()
    page.fill("#config [name=max_height_increase_cm]", "135")
    page.click("#config button")
    page.locator("#config").get_by_text("Сохранено", exact=True).wait_for()
    page.reload()
    page.wait_for_selector("#connections")
    for mode in ("production", "test"):
        for key in ("source_root", "output_root"):
            assert page.input_value(f'input[name="{mode}.{key}"]') == f"\\\\synthetic\\{key}"
    assert page.input_value("#config [name=max_height_increase_cm]") == "135"
    assert page.input_value("#connections [name=account]") == "1"
    assert page.input_value("#connections [name=amo_url]") == "https://sample.amocrm.ru"
    assert page.input_value("#limits [name=artifact_limit]") == "1048576"
    assert page.input_value("#limits [name=unpacked_limit]") == "2097152"
    page.check("#connections [name=remove_disk]")
    page.click("#connections button[type=submit]")
    page.locator("#connections").get_by_text("Сохранено", exact=True).wait_for()
    assert not page.locator("#connections [name=remove_disk]").count()
    page.click("[data-tab=workers]")
    page.fill("#register input", "mock")
    page.click("#register button")
    page.wait_for_selector("[data-index]")
    page.click("[data-worker]")
    page.get_by_text("Возобновить", exact=True).wait_for()
    page.click("[data-tab=pipelines]")
    page.wait_for_selector("[data-route]")
    assert page.input_value("[name=spec_field]") == "60"
    assert not page.locator("#mapping").count()
    assert not page.locator("[data-route] [name=order_field]").count()
    assert not page.locator("[data-route] [name=manager]").count()
    for key, value in {
        "input_status": 1,
        "in_progress": 6,
        "success": 2,
        "designer": 3,
        "error": 5,
        "spec_field": 61,
        "trigger_field": 72,
    }.items():
        page.select_option(f"select[name={key}]", str(value))
    page.check("[name=enabled]")
    page.click("[data-route] button")
    page.locator("#feedback").get_by_text("Сохранено", exact=True).wait_for()
    assert page.input_value("[name=spec_field]") == "61"
    assert page.input_value("[name=in_progress]") == "6"
    assert page.input_value("[name=trigger_field]") == "72"
    assert page.locator("[name=trigger_field] option").count() == 2
    assert not page.locator('[name=spec_field] option[value="72"]').count()
    page.click("[data-tab=trial]")
    page.fill("textarea", '[{"query":"Синтетика","width":30,"height":30}]')
    page.click("#trial button")
    page.wait_for_selector("dialog[open]")
    page.click("[data-close]")
    page.click("[data-tab=queue]")
    page.click("[data-job]")
    page.click("[data-action=priority]")
    page.wait_for_selector("#dialog-feedback:not([hidden])")
    with client.app.state.database.transaction() as db:
        waiting_id = route_lead(db, 1, 987654, {
            "id": 987654,
            "pipeline_id": 7,
            "status_id": 1,
            "custom_fields_values": [
                {"field_id": 61, "values": [{"value": "{broken"}]},
                {"field_id": 72, "values": [{"value": True}]},
            ],
        })
    page.click("[data-close]")
    page.locator("[data-state=waiting_spec]").get_by_text("1", exact=True).wait_for()
    page.click("[data-state=waiting_spec]")
    page.wait_for_selector("#filter [name=state] option[value=waiting_spec]:checked", state="attached")
    assert page.locator("tbody tr").count() == 1
    assert page.locator("tbody").get_by_text("Ожидает заполнения ТЗ", exact=True).is_visible()
    page.click(f"[data-job='{waiting_id}']")
    page.get_by_text("Примечание для менеджера · Ожидает", exact=True).wait_for()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Отменить ожидание").click()
    page.wait_for_selector("#dialog-feedback:not([hidden])")
    assert "Отменено" in page.locator("#detail").inner_text()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with (
        sync_playwright() as pw,
        tempfile.TemporaryDirectory() as root,
    ):
        browser = pw.chromium.launch(
            channel="chrome", headless=True, args=["--disable-background-networking"]
        )
        try:
            check_widget(browser, sys.argv[1])
            app = create_app(root, poll=False)
            with TestClient(app) as client:
                catalog = {
                    "fields": [
                        {"id": 60, "name": "ТЗ", "type": "textarea", "code": "BELLENNE_DESIGNER_DATA"},
                        {"id": 61, "name": "Прежнее ТЗ", "type": "textarea"},
                        {"id": 72, "name": "Запуск", "type": "checkbox"},
                    ],
                    "statuses": [
                        {"id": i, "pipeline_id": 7, "pipeline_name": "Тест", "name": str(i), "sort": i}
                        for i in range(1, 7)
                    ],
                }
                with app.state.database.transaction() as db:
                    db.execute(
                        "INSERT INTO designer_catalogs(account_id,catalog) VALUES(1,?)",
                        (json.dumps(catalog),),
                    )
                with patch("apps.designer.app.connections.check_disk") as check:
                    check_admin(browser, client)
                    assert check.call_count == 2
                    check.assert_called_with("private-disk-token")
        finally:
            browser.close()
    print("Widget and One checks passed")
