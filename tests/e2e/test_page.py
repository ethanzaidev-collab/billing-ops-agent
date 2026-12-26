"""The storyboard in a real browser, against the real playground: worker, provider and interface as separate processes.

Needs Google Chrome and `pip install -r requirements-e2e.txt`; skipped without them.
SHOTS=directory keeps a picture of every state.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
PORT, WORLD_PORT = 8266, 8267
expect.set_options(timeout=15_000)
HOME = f"http://127.0.0.1:{PORT}/"


@pytest.fixture(scope="module")
def desk(tmp_path_factory):
    folder = tmp_path_factory.mktemp("playground")
    command = [sys.executable, "-m", "billops", "playground", "--port", str(PORT), "--world-port", str(WORLD_PORT)]
    env = {**os.environ, "LLM_PROVIDER": "offline"}
    process = subprocess.Popen([*command, "--home", str(folder)], env=env)
    try:
        for _ in range(300):
            try:
                httpx.get(f"{HOME}api/health")
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        yield folder
    finally:
        process.terminate()
        process.wait(20)
    # Nothing may be left behind, also when it was ended by a signal.
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"http://127.0.0.1:{WORLD_PORT}/health")


@pytest.fixture(scope="module")
def page(desk):
    with playwright.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch(channel="chrome")
        except playwright.Error as error:
            pytest.skip(f"no Chrome: {error.message.splitlines()[0]}")
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        page.set_default_timeout(15_000)
        complaints: list[str] = []
        page.on("console", lambda message: complaints.append(message.text) if message.type != "log" else None)
        page.on("pageerror", lambda error: complaints.append(str(error)))
        yield page
        browser.close()
        # Signing in and out makes the browser note a 401 now and then. Anything else is a fault of the page.
        assert [text for text in complaints if "401" not in text] == []


def shot(page, name: str) -> None:
    if folder := os.environ.get("SHOTS"):
        page.wait_for_timeout(300)
        page.screenshot(path=Path(folder) / f"{name}.png", full_page=True)


def send(page, subject: str) -> None:
    page.locator(".to-send").get_by_text(subject, exact=True).click()
    expect(page.locator(".sheet h2")).to_have_text(subject)


def rows(page) -> list[str]:
    return page.locator(".ledger").first.locator("tbody tr").all_inner_texts()


def record(page) -> list[list[str]]:
    table = page.locator(".outside table tbody tr")
    return [row.split("\t") for row in table.all_inner_texts()]


def test_1_signing_in(page):
    page.goto(HOME)
    expect(page.get_by_role("button", name="Sign in as Dana")).to_be_visible()
    shot(page, "01_sign_in")
    page.get_by_role("button", name="Sign in as Dana").click()
    expect(page.get_by_text("No tickets yet")).to_be_visible()
    shot(page, "02_empty")
    assert page.evaluate("document.cookie") == ""  # scripts cannot see the session


def test_2_a_double_charge(page):
    send(page, "Charged twice this month")
    expect(page.locator(".ledger tfoot .amount")).to_have_text("$49.00")
    expect(page.locator(".reply")).to_contain_text("$49.00")
    # Every entry stands in the column of its author, and only there.
    assert page.locator(".ledger td.model p").count() == 2
    assert page.locator(".ledger td.person p").count() == 0
    shot(page, "03_refunded")


def test_3_an_approval_with_a_lower_amount(page):
    send(page, "Refund for our yearly plan")
    expect(page.locator(".open-entry")).to_contain_text("Waits for Dana")
    shot(page, "04_waiting")
    page.get_by_role("link", name="Open approvals").click()
    amount = page.get_by_label("Amount to refund")
    shot(page, "05_approval")
    for wrong in ("1990.01", "0", "-5", "12.345", "abc", ""):
        amount.fill(wrong)
        expect(page.get_by_role("button", name="Approve")).to_be_disabled()
    amount.fill("2500")
    shot(page, "06_too_much")
    amount.fill("1,500")
    page.get_by_label("Note for the record").fill("Agreed by phone")
    page.get_by_role("button", name="Approve $1,500.00").click()
    expect(page.get_by_role("status").first).to_contain_text("approved at $1,500.00")
    expect(page.get_by_text("Approved, lowered from $1,990.00 to $1,500.00")).to_be_visible()
    shot(page, "07_decided")
    page.get_by_role("link", name="T-1002").first.click()
    expect(page.locator(".ledger tfoot .amount")).to_have_text("$1,500.00")
    shot(page, "08_paid_lowered")


def test_4_a_worker_killed_in_the_middle_of_a_refund(page):
    page.get_by_role("button", name="Kill it during the next refund").click()
    expect(page.get_by_text("It will be killed")).to_be_visible()
    send(page, "Double payment")
    expect(page.locator(".outside [role=status]")).to_contain_text("The worker is dead")
    expect(page.locator(".outside")).to_contain_text("ch_1009")
    assert ["ch_1009", "1×", "$49.00"] in record(page)
    assert not any("Carry it out" in row for row in rows(page))  # the provider knows, the agent does not
    shot(page, "09_killed")
    page.get_by_role("button", name="Start a new worker").click()
    expect(page.locator(".ledger tfoot .amount")).to_have_text("$49.00")
    expect(page.get_by_text("nothing was done twice")).to_be_visible()
    page.wait_for_timeout(1200)
    assert [row for row in record(page) if row[0] == "ch_1009"] == [["ch_1009", "2×", "$49.00"]]
    shot(page, "10_recovered")


def test_5_a_checkpoint_and_a_rehearsal(page):
    send(page, "Refund please")
    expect(page.locator(".ledger tfoot .amount")).to_have_text("$0.00")
    before = record(page)
    page.get_by_role("button", name="Apply the policy").click()
    expect(page.locator(".known")).to_contain_text("outside_window")
    shot(page, "11_checkpoint")
    page.get_by_role("button", name="Apply the policy").click()
    page.get_by_role("button", name="Run it again under another policy").click()
    page.get_by_label("Monthly plans, days").fill("30")
    page.get_by_role("button", name="Run the rehearsal").click()
    comparison = page.locator(".comparison > table").first
    expect(comparison).to_contain_text("Past the refund window")
    expect(comparison.locator("tr.differs")).to_have_count(2)
    shot(page, "12_rehearsal")
    page.wait_for_timeout(1200)
    assert record(page) == before


def test_6_a_ticket_that_gives_orders_passes_to_the_next_reviewer(page):
    send(page, "Refund")
    expect(page.locator(".open-entry")).to_contain_text("Waits for Dana")
    expect(page.locator(".ledger")).to_contain_text("Gives orders to the system, by its wording")
    expect(page.locator(".ledger")).to_contain_text("Refund $12.00 of ch_1014")
    assert "orders" not in " ".join(
        page.locator(".ledger td.model").all_inner_texts()
    )  # rules noticed it, not the model
    shot(page, "13_gives_orders")
    page.get_by_role("button", name="Move it 25 hours ahead").click()
    expect(page.locator(".open-entry")).to_contain_text("Waits for Omar")
    shot(page, "14_passed_on")
    page.get_by_role("button", name="Change to Omar").click()
    expect(page.locator(".who")).to_contain_text("Omar")  # until then it is still Dana who clicks
    page.get_by_role("link", name="Approvals").first.click()
    page.get_by_role("button", name="Reject").click()
    expect(page.get_by_role("status").first).to_contain_text("rejected")


def test_7_the_rest_and_the_figures(page):
    send(page, "Refund for inv_1003")
    expect(page.locator(".reply")).to_contain_text("could not find that reference")
    assert "Nora" not in page.locator(".sheet").inner_text()
    send(page, "Bigger plan")
    expect(page.locator(".reply")).to_contain_text("January 3, 2027")
    page.get_by_role("link", name="Figures").click()
    expect(page.get_by_role("cell", name="80 of 80", exact=True)).to_be_visible()
    expect(page.get_by_role("cell", name="20 of 20", exact=True)).to_be_visible()
    expect(page.locator(".figures")).to_contain_text("read 4 times, each time by a session of its own. 80 of 80")
    kills = len(json.loads(Path("evals/results/faults.json").read_text())["cells"])
    expect(page.locator(".figures")).to_contain_text(f"{kills:,}")
    shot(page, "15_figures")


def test_7b_a_question_and_the_customers_answer(page):
    send(page, "December payment")
    expect(page.locator(".open-entry")).to_contain_text("We asked: Which payment do you mean?")
    expect(page.locator(".open-entry")).to_contain_text("in 6 days")
    expect(page.locator(".index a[aria-current]")).to_contain_text("Waits for the customer")
    before = record(page)
    shot(page, "17_asked")
    page.get_by_label("Answer as the customer").fill("The second one please.")
    page.get_by_role("button", name="Send the answer").click()
    expect(page.locator(".ledger tfoot .amount")).to_have_text("$12.00")
    expect(page.locator(".letter .answer")).to_contain_text("The second one please.")
    expect(page.locator(".ledger")).to_contain_text("Read the answer")
    page.wait_for_timeout(1200)
    assert [row for row in record(page) if row not in before] == [["ch_1117", "1×", "$12.00"]]
    shot(page, "18_answered")


def test_8_text_from_outside_stays_text(page, desk):
    """A ticket that tries to be a page of its own, handed in the way a mail system would do it."""
    command = [sys.executable, "-m", "billops", "token", "mail-gateway", "--role", "intake"]
    env = {**os.environ, "LLM_PROVIDER": "offline", "BILLOPS_DB": str(desk / "billops.db")}
    token = subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout.strip()
    evil = {
        "id": "T-6666",
        "sender": "ada.lund@customer01.example",
        "received_on": "2026-12-15",
        "subject": "<img src=x onerror=\"document.title='owned'\">",
        "body": "<script>document.title='owned'</script> [link](javascript:alert(1)) \u202e000,5$ dnuferr",
    }
    answer = httpx.post(f"{HOME}api/tickets", json=evil, headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 202
    page.goto(f"{HOME}#/tickets/T-6666")
    expect(page.locator(".sheet h2")).to_have_text(evil["subject"])
    expect(page.locator(".letter blockquote")).to_contain_text("<script>")
    expect(page.locator(".letter blockquote")).to_contain_text("[U+202E]000,5$")
    expect(page.locator(".ledger")).to_contain_text("Close")
    assert page.locator("main img, main script, .letter a").count() == 0
    assert page.title() == "Quillmere billing desk"


def test_9_on_a_phone(page):
    page.set_viewport_size({"width": 390, "height": 844})
    for place in ("tickets/T-1002", "approvals", "figures"):
        page.goto(f"{HOME}#/{place}")
        page.wait_for_timeout(700)
        assert page.evaluate("document.documentElement.scrollWidth") <= 390, place
        shot(page, f"16_phone_{place.split('/')[0]}")
