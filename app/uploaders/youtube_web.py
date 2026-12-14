"""
YouTube Studio in the server's browser.

Why not the YouTube Data API: videos uploaded by an API project that Google
has not audited are locked to private. The steps follow
dreammis/social-auto-upload (MIT), rewritten here: open the upload page, give
the file, fill the title and the description, "not made for kids", go to
Visibility, wait until the upload reaches 100%, publish.

A vertical video up to 3 minutes becomes a Short by itself.
"""

from __future__ import annotations

import re
import time

from .. import browser as br
from ..safety import REVIEW_WORDS
from . import Job, Result, SessionExpired, UploadError

UPLOAD_URL = "https://www.youtube.com/upload"
STUDIO_URL = "https://studio.youtube.com"
VISIBILITY = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}


def _shot(page, job: Job) -> str:
    if job.shot is None:
        return ""
    try:
        page.screenshot(path=str(job.shot))
        return str(job.shot)
    except Exception:  # noqa: BLE001
        return ""


def _click(page, selector: str, timeout: int = 5000) -> bool:
    try:
        el = page.locator(selector).first
        el.wait_for(state="visible", timeout=timeout)
        el.click()
        return True
    except Exception:  # noqa: BLE001
        return False


def _fill(page, selector: str, text: str) -> None:
    box = page.locator(selector).first
    box.wait_for(state="visible", timeout=60000)
    box.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    try:
        box.fill(text)          # all at once: "#" typed letter by letter opens a popup
    except Exception:  # noqa: BLE001
        box.type(text, delay=5)
    page.wait_for_timeout(400)
    try:                        # close the hashtag popup if it opened anyway
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        if page.locator("tp-yt-iron-dropdown:visible").count():
            page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass


_QUOTA = re.compile(r"daily upload limit reached|(?:суточный|дневной) лимит загрузок", re.I)


def _check_notice(page) -> None:
    # Inspect Studio warnings only. Captions and titles are creator input.
    notices = page.locator('[role="alert"]:visible, ytcp-error-screen:visible, '
                           'ytcp-uploads-dialog .error-message:visible, .progress-label:visible, '
                           'ytcp-video-upload-progress:visible, ytcp-toast:visible')
    for text in notices.all_inner_texts():
        match = _QUOTA.search(text) or REVIEW_WORDS.search(text)
        if match:
            raise UploadError("YouTube Studio: " + match.group(0))
        if re.search(r"upload (?:abandoned|failed)|processing failed|video blocked|"
                     r"загрузка прервана|видео заблокировано", text, re.I):
            raise UploadError("YouTube Studio rejected the upload. Check the video.", retry=False)


def _wait_upload(page, minutes: int = 30) -> None:
    end = time.time() + minutes * 60
    done = re.compile(r"(Checks complete|Upload complete|Processing|Finished|No issues found|"
                      r"Video uploaded|SD|HD)", re.I)
    while time.time() < end:
        _check_notice(page)
        for sel in ("ytcp-video-upload-progress", ".progress-label", "span.progress-label"):
            try:
                loc = page.locator(sel).first
                if loc.count():
                    text = (loc.inner_text() or "").strip()
                    if text and done.search(text) and "Uploading" not in text:
                        return
            except Exception:  # noqa: BLE001
                pass
        time.sleep(4)
    raise UploadError("the upload did not reach 100% in time")


def publish(account, job: Job) -> Result:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise UploadError("playwright is not installed", retry=False) from e
    if not br.has_session(account.id):
        raise SessionExpired("not signed in — sign in in the app")
    first = job.caption.strip().splitlines()[0] if job.caption.strip() else ""
    title = (job.title or first)[:100] or "Video"
    # with a separate title the caption is the description; otherwise the
    # caption's first line became the title and the whole caption describes
    description = job.caption
    visibility = VISIBILITY.get(job.options.get("visibility", "public"), "PUBLIC")
    with sync_playwright() as pw:
        browser, ctx = br.open_context(pw, account)
        page = ctx.new_page()
        page.set_default_timeout(60000)
        submitted = False
        try:
            page.goto(UPLOAD_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            if "accounts.google.com" in page.url or "signin" in page.url.lower():
                raise SessionExpired("YouTube asks to sign in again", _shot(page, job))
            _check_notice(page)
            page.locator('input[type="file"]').first.wait_for(state="attached", timeout=60000)
            page.locator('input[type="file"]').first.set_input_files(str(job.path))
            page.locator("#title-textarea").wait_for(state="visible", timeout=120000)
            _fill(page, "#title-textarea #textbox", title)
            if description.strip():
                _fill(page, "#description-textarea #textbox", description[:4900])
            kids = "VIDEO_MADE_FOR_KIDS_MFK" if job.options.get("made_for_kids") else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
            if not _click(page, f"tp-yt-paper-radio-button[name='{kids}']", 15000):
                raise UploadError("Could not confirm the YouTube audience setting", retry=False)
            for _ in range(6):
                vis = page.locator("tp-yt-paper-radio-button[name='PUBLIC']")
                if vis.count() and vis.first.is_visible():
                    break
                _click(page, "#next-button", 6000)
                page.wait_for_timeout(1200)
            if not _click(page, f"tp-yt-paper-radio-button[name='{visibility}']", 15000):
                raise UploadError("the Visibility step did not open")
            _wait_upload(page)
            url = ""
            try:
                link = page.locator("a[href*='youtu.be'], a[href*='/shorts/'], a[href*='watch?v=']").first
                if link.count():
                    url = link.get_attribute("href") or ""
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(1000)
            _check_notice(page)
            submitted = True
            if not _click(page, "#done-button", 20000):
                raise UploadError("the Publish button did not become available")
            page.wait_for_timeout(5000)
            _check_notice(page)
            if not _click(page, "ytcp-button#close-button, ytcp-button:has-text('Close')", 8000):
                _check_notice(page)
                raise UploadError("YouTube Studio did not confirm the submission")
            br.refresh_cookies(account, ctx)
            vid = (re.search(r"(?:youtu\.be/|/shorts/|v=)([\w-]{11})", url) or [None, ""])[1]
            return Result(url=f"https://www.youtube.com/shorts/{vid}" if vid else url, remote_id=vid)
        except SessionExpired:
            raise
        except UploadError as e:
            e.shot = e.shot or _shot(page, job)
            if submitted:
                raise UploadError(f"{e}. Check YouTube Studio before retrying.", e.shot, uncertain=True) from e
            raise
        except Exception as e:  # noqa: BLE001
            try:
                _check_notice(page)
            except UploadError as notice:
                raise UploadError(str(notice), _shot(page, job), retry=notice.retry,
                                  uncertain=submitted) from e
            except Exception:
                pass  # The tab may already have closed.
            message = "YouTube submission was interrupted. Check Studio before retrying." if submitted \
                else str(e).splitlines()[0][:300]
            raise UploadError(message, _shot(page, job), uncertain=submitted) from e
        finally:
            browser.close()


def check(account) -> tuple[bool, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False, "playwright is not installed"
    if not br.has_session(account.id):
        return False, "not signed in"
    with sync_playwright() as pw:
        browser, ctx = br.open_context(pw, account)
        try:
            page = ctx.new_page()
            page.goto(STUDIO_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
            if "accounts.google.com" in page.url or "/signin" in page.url.lower():
                return False, "sign-in expired"
            _check_notice(page)
            m = re.search(r"/channel/(UC[\w-]{22})", page.url)
            return True, m.group(1) if m else ""
        except Exception as e:  # noqa: BLE001
            return False, str(e).splitlines()[0][:200]
        finally:
            browser.close()
