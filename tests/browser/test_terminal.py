import os
import threading

import pytest
from werkzeug.serving import make_server

from rice_reborn.config import Environment
from rice_reborn.service import Service
from rice_reborn.web import create_web_app

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright


@pytest.fixture(scope="session")
def chromium():
    executable = os.environ.get("RICE_TEST_CHROMIUM")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=executable,
            args=["--disable-background-networking", "--disable-component-update"],
        )
        yield browser
        browser.close()


@pytest.fixture
def demo_url(tmp_path):
    service = Service(Environment(tmp_path, demo=True))
    server = make_server("127.0.0.1", 0, create_web_app(service), threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    service.start()
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()
    service.close()


@pytest.fixture
def terminal(chromium, demo_url):
    context = chromium.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")

    def loopback_only(route):
        if route.request.url.startswith(demo_url + "/"):
            route.continue_()
        else:
            route.abort()

    context.route("**/*", loopback_only)
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.goto(demo_url)
    expect(page.locator("#health-time")).to_have_text("DEMO · OFFLINE")
    yield page
    context.close()
    assert not page_errors


def select_order(page, pair="SOLUSDT", kind="MARKET", quantity="0.1", price=None):
    page.locator("#order-symbol").select_option(pair)
    page.get_by_label("Loại lệnh").select_option(kind)
    page.locator("#order-form input[name=quantity]").fill(quantity)
    if price is not None:
        page.get_by_label("Giá LIMIT", exact=True).fill(price)


def test_terminal_layout_and_dialogs(terminal):
    page = terminal
    for width, height, layout in [(1440, 900, "grid"), (1024, 768, "grid"), (390, 844, "block")]:
        page.set_viewport_size({"width": width, "height": height})
        assert page.locator(".terminal").evaluate("el => getComputedStyle(el).display") == layout
        assert page.locator("#running-table").evaluate("el => el.scrollWidth > el.clientWidth")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(page.locator("#submit-order")).to_be_visible()

    for name, content in [
        ("rules", "#rules-form"),
        ("connections", "#connection-priority"),
        ("history", "#history-content"),
        ("backtest", "#backtest-form"),
        ("health", "#health-details"),
    ]:
        page.locator(f"button[data-modal={name}]").first.click()
        expect(page.locator(content)).to_be_attached()
        if name == "backtest":
            page.locator("#backtest-form button").click()
            expect(page.locator("#toast")).to_contain_text("demo không gọi mạng")
        if name == "health":
            expect(page.locator("#health-details")).to_contain_text("Build ")
            expect(page.locator("#health-details tbody tr")).to_have_count(6)
        page.locator("#modal-close").click()

    rows = page.locator("#running-table [data-row-select]")
    expect(rows).to_have_count(3)
    rows.first.check()
    rows.nth(1).check()
    expect(page.locator("#table-summary")).to_contain_text("2 đã chọn")
    rows.nth(1).focus()
    page.evaluate("poll()")
    expect(rows.nth(1)).to_be_focused()
    rows.nth(1).press("Escape")
    expect(page.locator("#table-summary")).to_contain_text("0 đã chọn")


@pytest.mark.parametrize("edit", ["symbol", "book", "type"])
def test_auto_preview_does_not_submit_a_changed_ticket(terminal, edit):
    page = terminal
    writes = []
    page.on("request", lambda request: writes.append(request) if request.url.endswith("/api/orders") else None)
    page.evaluate("""() => {
        const original = window.fetch.bind(window);
        window.fetch = (path, options) => {
            if (path === '/api/preview' && !window.releasePreview) {
                return new Promise(resolve => {
                    window.releasePreview = () => resolve(Response.json({quantity: '0.003'}));
                });
            }
            return original(path, options);
        };
        document.querySelector('#submit-order').click();
    }""")
    page.wait_for_function("typeof window.releasePreview === 'function'")
    if edit == "symbol":
        page.locator("#order-symbol").select_option("ETHUSDT")
    elif edit == "book":
        page.locator("#mode-real").click()
    else:
        page.get_by_label("Loại lệnh").select_option("LIMIT")
        page.get_by_label("Giá LIMIT", exact=True).fill("120")
    page.evaluate("window.releasePreview()")
    expect(page.locator("#toast")).to_contain_text("Phiếu lệnh đã thay đổi")
    assert not writes


def test_buy_retries_the_same_payload_after_missing_response(terminal):
    page = terminal
    select_order(page)
    page.evaluate("""() => {
        const original = window.fetch.bind(window);
        window.orderBodies = [];
        window.fetch = (path, options) => {
            if (path === '/api/orders') {
                window.orderBodies.push(JSON.parse(options.body));
                if (window.orderBodies.length === 1) {
                    return new Promise((resolve, reject) => {
                        window.failWrite = () => reject(new TypeError('Mất phản hồi thử nghiệm'));
                    });
                }
            }
            return original(path, options);
        };
    }""")
    button = page.locator("#submit-order")
    button.click()
    page.wait_for_function("typeof window.failWrite === 'function'")
    page.evaluate("poll()")
    expect(button).to_be_disabled()
    page.locator("#order-form").evaluate("form => form.requestSubmit()")
    assert len(page.evaluate("window.orderBodies")) == 1

    page.evaluate("window.failWrite()")
    expect(page.locator("#toast")).to_contain_text("Chưa xác nhận yêu cầu")
    button.click()
    expect(page.locator("#toast")).to_contain_text("Đã tiếp nhận lệnh")
    first, retry = page.evaluate("window.orderBodies")
    assert first == retry
    assert retry["symbol"] == "SOLUSDT" and retry["mode"] == "PAPER"


def test_removing_selected_pair_resets_the_ticket(terminal):
    page = terminal
    select_order(page, kind="LIMIT", price="140")
    page.locator("button[data-modal=rules]").click()
    page.locator("button[data-tab=p3]").click()
    page.locator("#rules-form input[name=watchlist]").fill("ETHUSDT, LINKUSDT")
    page.locator("#rules-form button[type=submit]").click()

    expect(page.locator("#order-symbol")).to_have_value("ETHUSDT")
    expect(page.locator("#preview-title")).to_contain_text("ETHUSDT · PAPER")
    expect(page.locator("#quantity-unit")).to_have_text("ETH")
    expect(page.locator("#order-form input[name=quantity]")).to_have_value("")
    expect(page.get_by_label("Giá LIMIT", exact=True)).to_have_value("")
    page.get_by_label("Take profit riêng").fill("0")
    page.get_by_label("Stop loss riêng").fill("0")
    expect(page.locator("#ticket-tp")).to_have_text("OFF")
    expect(page.locator("#ticket-sl")).to_have_text("OFF")


def test_paper_keeps_local_limit_when_amending_and_can_cancel(terminal):
    page = terminal
    select_order(page, kind="LOCAL_LIMIT", price="140")
    page.locator("#submit-order").click()
    expect(page.locator("#toast")).to_contain_text("Đã tiếp nhận lệnh")

    row = page.locator("#running-table tr[data-symbol=SOLUSDT][data-row]")
    expect(row).to_contain_text("LIMIT KÍCH HOẠT")
    row.locator("button[data-replace]").click()
    page.get_by_label("Giá LIMIT mới (USDT)").fill("130")
    with page.expect_request(lambda request: request.url.endswith("/replace")) as submitted:
        page.locator("#replace-review button[type=submit]").click()
    body = submitted.value.post_data_json
    assert body["expected_filled"] == "0"
    assert body["price"] == "130" and body["request_id"]
    expect(page.locator("#toast")).to_contain_text("Đã tiếp nhận lệnh thay")
    expect(row).to_contain_text("LIMIT KÍCH HOẠT @ 130.00")

    row.locator("[data-row-select]").check()
    page.locator("#cancel-selected").click()
    page.locator("#confirm-modal button[type=submit]").click()
    expect(page.locator("#toast")).to_contain_text("CANCELED")
    expect(row).to_have_count(0)


def test_sell_preview_closes_when_book_changes(terminal):
    page = terminal
    rows = page.locator("#running-table [data-row-select]")
    rows.first.check()
    rows.nth(1).check()
    page.evaluate("""() => {
        const original = window.fetch.bind(window);
        window.sellPreviews = [];
        window.fetch = (path, options) => {
            if (path === '/api/preview' && JSON.parse(options.body).side === 'SELL') {
                window.sellPreviews.push(JSON.parse(options.body));
                return new Promise(resolve => {
                    window.releaseSell = () => resolve(Response.json({quantity: '0.003'}));
                });
            }
            return original(path, options);
        };
    }""")
    page.locator("#sell-selected").click()
    page.wait_for_function("typeof window.releaseSell === 'function'")
    page.locator("#book-real").click()
    page.evaluate("window.releaseSell()")
    expect(page.locator("#toast")).to_contain_text("Sổ hoặc quyền giao dịch đã thay đổi")
    expect(page.locator("#modal")).not_to_be_visible()
    assert [request["mode"] for request in page.evaluate("window.sellPreviews")] == ["PAPER"]


def test_real_read_controls_keep_bot_off_available(terminal, demo_url):
    page = terminal
    bot_on = True
    can_cancel = False

    def status(route):
        response = route.fetch()
        snapshot = response.json()
        snapshot["bot"]["REAL"] = bot_on
        snapshot["capabilities"]["can_cancel"] = can_cancel
        snapshot["orders"].append({
            "id": "demo-test-real-order", "mode": "REAL", "symbol": "SOLUSDT",
            "side": "BUY", "type": "LIMIT", "source": "MANUAL", "status": "NEW",
            "price": "140", "quantity": "1", "filled": "0", "remaining": "1", "broker_id": "simulated",
        })
        route.fulfill(response=response, json=snapshot)

    def bot(route):
        nonlocal bot_on
        assert route.request.post_data_json == {"mode": "REAL", "enabled": False}
        bot_on = False
        route.fulfill(json={"bot": {"REAL": False, "PAPER": False}})

    page.route(demo_url + "/api/status", status)
    page.route(demo_url + "/api/bot", bot)
    page.evaluate("poll()")
    page.locator("#mode-real").click()
    expect(page.locator("#submit-order")).to_be_disabled()
    expect(page.locator("[data-cancel]")).to_be_disabled()
    expect(page.locator("[data-replace]")).to_be_disabled()
    button = page.locator("#bot-toggle")
    expect(button).to_be_enabled()
    expect(button).to_have_text("BOT · ON")
    button.click()
    expect(button).to_have_text("BOT · OFF")
    expect(button).to_be_disabled()

    can_cancel = True
    page.evaluate("poll()")
    expect(page.locator("[data-cancel]")).to_be_enabled()
    expect(page.locator("[data-replace]")).to_be_disabled()
    expect(page.locator("#submit-order")).to_be_disabled()
