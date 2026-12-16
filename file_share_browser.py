"""Resolve a file share through its Download control in Chromium."""

from __future__ import annotations

import atexit
import logging
import os
import shlex
import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as conditions
from selenium.webdriver.support.ui import WebDriverWait


logger = logging.getLogger(__name__)
VERIFICATION_MESSAGE = (
    "The file host requires verification. Use Open share pages in browser to continue in your browser."
)

class FileShareVerificationRequired(ValueError):
    pass


CAPTURE_DOWNLOAD = """
const button = arguments[0];
window.downloadCentralResponse = null;
document.addEventListener('htmx:beforeOnLoad', event => {
    if (event.detail.elt !== button) return;
    const xhr = event.detail.xhr;
    window.downloadCentralResponse = {
        status: xhr.status,
        url: xhr.getResponseHeader('HX-Redirect') || xhr.getResponseHeader('Location')
    };
    event.preventDefault();
});
"""


class FileShareBrowser:
    def __init__(self):
        self.lock = threading.Lock()
        self.driver = None
        self.profile = None
        self.idle_timer = None

    def start(self):
        executable = shutil.which("chromium") or shutil.which("chromium-browser")
        driver_path = shutil.which("chromedriver")
        if not executable or not driver_path:
            raise ValueError("Chromium and ChromeDriver are required to use the host's Download button on the Pi.")

        self.profile = TemporaryDirectory(prefix="download-central-chromium-")
        profile = Path(self.profile.name)
        options = webdriver.ChromeOptions()
        options.page_load_strategy = "eager"
        virtual_display = shutil.which("xvfb-run")
        if virtual_display:
            launcher = profile / "chromium"
            launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(virtual_display)} -a {shlex.quote(executable)} "$@"\n')
            launcher.chmod(0o700)
            options.binary_location = str(launcher)
        else:
            options.binary_location = executable
            options.add_argument("--headless=new")
        options.add_argument(f"--user-data-dir={profile / 'profile'}")
        options.add_experimental_option("excludeSwitches", ["disable-popup-blocking"])
        env = {**os.environ, "XDG_CONFIG_HOME": str(profile / "config"), "XDG_CACHE_HOME": str(profile / "cache")}
        self.driver = webdriver.Chrome(options=options, service=Service(driver_path, env=env))
        self.driver.set_page_load_timeout(12)
        self.driver.execute_cdp_cmd("Browser.setDownloadBehavior", {"behavior": "deny"})
        return self.driver

    def close(self):
        if self.driver is not None:
            try:
                self.driver.quit()
            except WebDriverException:
                logger.warning("Could not close the file-share browser cleanly.", exc_info=True)
            finally:
                self.driver = None
        if self.profile is not None:
            self.profile.cleanup()
            self.profile = None

    def close_when_idle(self):
        with self.lock:
            if self.idle_timer is threading.current_thread():
                self.close()

    def resolve(self, page_url: str, file_id: str) -> str:
        with self.lock:
            if self.idle_timer is not None:
                self.idle_timer.cancel()
            try:
                driver = self.driver or self.start()
                return self.click_download(driver, page_url, file_id)
            except WebDriverException as error:
                logger.warning("The file-share browser could not complete the download action.", exc_info=True)
                self.close()
                raise ValueError("Chromium could not complete the file host's Download action.") from error
            finally:
                if self.driver is not None:
                    self.idle_timer = threading.Timer(60, self.close_when_idle)
                    self.idle_timer.daemon = True
                    self.idle_timer.start()

    @staticmethod
    def click_download(driver, page_url: str, file_id: str) -> str:
        tab = driver.current_window_handle
        try:
            driver.get(page_url)
            current_page = urlsplit(driver.current_url)
            if current_page.scheme != "https" or current_page.netloc not in {"fuckingfast.co", "www.fuckingfast.co"}:
                raise ValueError("The browser was redirected outside the file host.")
            action = f"/f/{file_id}/go"
            selector = f'[hx-post="{action}"], [hx-get="{action}"], [data-hx-post="{action}"], [data-hx-get="{action}"]'
            try:
                button = WebDriverWait(driver, 6).until(conditions.element_to_be_clickable((By.CSS_SELECTOR, selector)))
            except TimeoutException as error:
                if "just a moment" in driver.title.lower() or driver.find_elements(
                    By.CSS_SELECTOR, "#challenge-form, .cf-turnstile",
                ):
                    raise FileShareVerificationRequired(VERIFICATION_MESSAGE) from error
                raise ValueError("Chromium could not find the file host's Download button.") from error

            driver.execute_script(CAPTURE_DOWNLOAD, button)
            response = None
            for seconds in (3, 8):
                button.click()
                try:
                    response = WebDriverWait(driver, seconds).until(
                        lambda browser: browser.execute_script("return window.downloadCentralResponse")
                    )
                    break
                except TimeoutException:
                    continue
            if response is not None and response["url"] and 200 <= response["status"] < 400:
                return response["url"]
            if response is not None and response["status"] == 403:
                raise FileShareVerificationRequired(VERIFICATION_MESSAGE)
            raise ValueError("The Download button did not return a file URL.")
        finally:
            for popup in driver.window_handles:
                if popup != tab:
                    driver.switch_to.window(popup)
                    driver.close()
            driver.switch_to.window(tab)


file_share_browser = FileShareBrowser()
atexit.register(file_share_browser.close)
