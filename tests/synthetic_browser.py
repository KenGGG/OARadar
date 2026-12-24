"""Launch isolated Chromium for synthetic browser tests."""
import os
import shutil
from pathlib import Path

# conftest isolates USERPROFILE for application storage. Windows Chromium uses
# the real profile root to initialize PathService even with its own temporary
# user-data-dir; a fabricated USERPROFILE makes it reject remote debugging.
_BROWSER_USERPROFILE = os.environ.get('USERPROFILE')


CHROME_EXECUTABLE = os.environ.get("OARADAR_TEST_CHROME") or shutil.which("google-chrome")
if os.name == "nt" and not CHROME_EXECUTABLE and not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        directory = os.environ.get(variable)
        if directory:
            chrome = Path(directory) / "Google/Chrome/Application/chrome.exe"
            if chrome.is_file():
                CHROME_EXECUTABLE = str(chrome)
                break


def launch_chromium(playwright):
    executable = CHROME_EXECUTABLE
    browser_env = dict(os.environ)
    if os.name == "nt" and _BROWSER_USERPROFILE:
        browser_env["USERPROFILE"] = _BROWSER_USERPROFILE
    return playwright.chromium.launch(headless=True, executable_path=executable, env=browser_env)
