"""Run from the One root with Playwright, Chrome and a local jQuery file. No HTTP listener."""

import json
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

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

    def intercept(route):
        req = route.request
        if req.url == ORIGIN + "/":
            route.fulfill(content_type="text/html", body="<main></main>")
        elif req.url.endswith("style.css?v=1.0.0"):
            route.fulfill(path=ROOT / "style.css")
        elif req.url == ORIGIN + "/api/v4/leads/123":
            if req.method == "PATCH":
                payload = req.post_data_json
                patches.append(payload)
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
        widget.get_settings=()=>({field_map:'{"7":60}',widget_code:'sample'});
        widget.render_template=({body})=>document.querySelector('main').innerHTML=body;
      };
      window.openCard=()=>{widget.callbacks.render();widget.callbacks.init()};
    }""")
    page.add_script_tag(path=ROOT / "script.js")
    page.evaluate("openCard()")
    page.click("[data-save]")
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
    assert first["layouts"][1]["crop_position"] is None
    assert first["layouts"][0]["panel_width"] == 100
    page.evaluate("widget.callbacks.destroy();openCard()")
    page.locator("fieldset").last.wait_for()
    assert page.locator("fieldset").count() == 2
    assert save() == first and len(patches) == 1
    page.locator("[data-remove]").last.click()
    changed = save()
    assert first["request_id"] != changed["request_id"]
    lead["custom_fields_values"] = []
    page.fill("[name=query]", "Новый")
    page.click("[data-save]")
    page.get_by_text("ТЗ уже изменено", exact=False).wait_for()
    assert len(patches) == 2 and lead["status_id"] == 10
    page.evaluate("widget.callbacks.destroy();openCard()")
    page.wait_for_selector("[name=query]")
    assert not page.input_value("[name=query]")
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
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
        value: {writeText: async text => {window.copied = text}}
    })""")
    page.fill("#connections [name=account]", "1")
    page.fill("#connections [name=amo_url]", "https://sample.amocrm.ru/")
    page.fill("#connections [name=amo]", "private-amo-token")
    page.fill("#connections [name=disk]", "private-disk-token")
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
            page.fill(f'input[name="{mode}.{key}"]', f"\\\\synthetic\\{mode}-{key}")
    page.click("#connections button[type=submit]")
    page.locator("#connections").get_by_text("Сохранено", exact=True).wait_for()
    assert page.is_disabled("#copy-webhook")
    for key in ("amo", "disk", "webhook_secret"):
        assert not page.input_value(f"#connections [name={key}]")
    assert webhook not in page.content() and "private-amo-token" not in page.content()
    page.click("#config button")
    page.locator("#config").get_by_text("Сохранено", exact=True).wait_for()
    page.reload()
    page.wait_for_selector("#connections")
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
    for key, value in {
        "input_status": 1,
        "success": 2,
        "designer": 3,
        "manager": 4,
        "error": 5,
        "spec_field": 60,
        "order_field": 70,
    }.items():
        page.select_option(f"select[name={key}]", str(value))
    page.check("[name=enabled]")
    page.click("[data-route] button")
    page.wait_for_function("document.querySelector('#mapping').value.includes('60')")
    page.click("[data-tab=trial]")
    page.fill("textarea", '[{"query":"Синтетика","width":30,"height":30}]')
    page.click("#trial button")
    page.wait_for_selector("dialog[open]")
    page.click("[data-close]")
    page.click("[data-tab=queue]")
    page.click("[data-job]")
    page.click("[data-action=priority]")
    page.wait_for_selector("#dialog-feedback:not([hidden])")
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
                    "fields": [{"id": 60, "name": "ТЗ"}, {"id": 70, "name": "Заказ"}],
                    "statuses": [
                        {"id": i, "pipeline_id": 7, "pipeline_name": "Тест", "name": str(i), "sort": i}
                        for i in range(1, 6)
                    ],
                }
                with app.state.database.transaction() as db:
                    db.execute(
                        "INSERT INTO designer_catalogs(account_id,catalog) VALUES(1,?)",
                        (json.dumps(catalog),),
                    )
                check_admin(browser, client)
        finally:
            browser.close()
    print("Widget and One checks passed")
