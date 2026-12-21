"""Opens the TennisEdge Streamlit app in a headless browser so Streamlit doesn't put it to sleep."""
import asyncio
import os

from playwright.async_api import async_playwright

URL = os.environ.get("APP_URL", "").strip()


async def main():
    if not URL:
        raise SystemExit("APP_URL is not set: add it under Settings > Secrets and variables > Actions > Variables")
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        await page.goto(URL, wait_until="domcontentloaded", timeout=120_000)
        await page.wait_for_timeout(8_000)
        wake = page.get_by_role("button", name="Yes, get this app back up!")
        if await wake.count() > 0:
            await wake.first.click()
            print("App was asleep - woke it up.")
            await page.wait_for_timeout(90_000)      # give it time to start and load saved results
        else:
            print("App is awake.")
            await page.wait_for_timeout(20_000)
        await browser.close()


asyncio.run(main())
