"""Optional real-browser smoke check; run after installing Playwright + Chromium."""
from __future__ import annotations

import argparse
import os
import shutil
import tempfile
import threading
from pathlib import Path

from mizan.server import LocalServer
from mizan.service import Service
from mizan.storage import Repository


def main():
    from playwright.sync_api import sync_playwright

    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        service = Service(Repository(Path(directory) / "smoke.sqlite"))
        service.demo()
        with LocalServer(0, service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    executable = os.environ.get("CHROMIUM_PATH") or shutil.which("chromium")
                    browser = playwright.chromium.launch(headless=True, executable_path=executable)
                    page = browser.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(server.origin)
                    page.get_by_text("Cash inflow", exact=True).wait_for()
                    assert page.locator("#notice.error").count() == 0
                    if args.screenshot:
                        page.screenshot(path=str(args.screenshot), full_page=False)
                    for view, expected in [
                        ("transactions", "Transaction register"),
                        ("risk", "Highest priority signals"),
                        ("forecast", "Forecast distribution"),
                        ("reconciliation", "Exceptions first"),
                        ("economics", "Sensitivity · same fixed fees"),
                        ("budget", "Set category budget"),
                        ("cases", "Global case queue"),
                        ("quality", "Audit events"),
                        ("import", "Fictional demo data"),
                        ("anomalies", "Synthetic benchmark"),
                    ]:
                        page.locator(f'button[data-view="{view}"]').click()
                        page.get_by_role("heading", name=expected, exact=True).wait_for()
                        assert page.locator("#notice.error").count() == 0, view
                    page.get_by_role("button", name="Run anomaly analysis").click()
                    page.get_by_text("Training", exact=True).wait_for()
                    assert page.locator("#notice.error").count() == 0
                    page.locator('button[data-view="budget"]').click()
                    page.get_by_role("button", name="Save budget").click()
                    page.get_by_text("Budget saved.", exact=True).wait_for()
                    page.locator('button[data-view="risk"]').click()
                    page.get_by_role("button", name="Create review cases").click()
                    page.get_by_text("cases created.", exact=False).wait_for()
                    page.locator('button[data-view="cases"]').click()
                    page.get_by_role("button", name="REVIEW", exact=True).first.wait_for()
                    page.once("dialog", lambda dialog: dialog.accept("Synthetic review"))
                    page.get_by_role("button", name="REVIEW", exact=True).first.click()
                    page.get_by_role("button", name="RESOLVED", exact=True).first.wait_for()
                    assert not errors, errors
                    browser.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)
    print("Browser smoke check passed: 11 views, model, budget, case creation and transition.")


if __name__ == "__main__":
    main()
