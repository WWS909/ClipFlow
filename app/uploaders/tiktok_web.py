"""
TikTok Studio in the server's browser.

The order of steps follows dreammis/social-auto-upload (MIT), rewritten for
this project: open Studio's upload page, give it the file, type the caption
and the hashtags, wait until the "Post" button comes alive, press it, confirm
the dialogs TikTok may show, and save the refreshed sign-in.

Sites change their pages: when something is not found, a screenshot of the
page is saved and sent to the errors topic, so it is clear what changed.
"""

from __future__ import annotations

import re
import time

from .. import browser as br
from ..safety import REVIEW_WORDS
from . import Job, Result, SessionExpired, UploadError, split_hashtags

UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?lang=en"
SETTINGS_URL = "https://www.tiktok.com/setting?lang=en"
EDIT_PROFILE_URL = "https://www.tiktok.com/edit-profile?lang=en"
# The settings page moves fields around. One of these finds the nickname
# input, in order; the first that is visible wins.
NICKNAME_SELECTORS = [
    'input[data-e2e="profile-nickname"]',
    'input[maxlength="30"][type="text"]',
    'label:has-text("Name") >> xpath=following::input[1]',
    'label:has-text("Nickname") >> xpath=following::input[1]',
    'input[placeholder*="ame" i]',
]
BIO_SELECTORS = [
    'textarea[data-e2e="profile-bio"]',
    'textarea[maxlength="80"]',
    'label:has-text("Bio") >> xpath=following::textarea[1]',
    'textarea[placeholder*="bio" i]',
]
AVATAR_INPUT_SELECTORS = [
    'input[type="file"][accept*="image"]',
    'input[type="file"]',
]
SAVE_BUTTONS = [
    'button[data-e2e="profile-save"]',
    'button:has-text("Save")',
    'button:has-text("Confirm")',
    'button:has-text("Done")',
]
# the older address of the same page (also used by wkaisertexas/tiktok-uploader)
FALLBACK_URL = "https://www.tiktok.com/creator-center/upload?lang=en"
CONTENT_URL = "tiktokstudio/content"
ACCOUNT_INFO_URL = "https://www.tiktok.com/passport/web/account/info/?aid=1459"
IFRAME = 'iframe[data-tt="Upload_index_iframe"]'
POST_BUTTONS = ['button[data-e2e="post_video_button"]',
                'div.button-group button:has-text("Post")',
                'button:has-text("Post"):not(:has-text("Posts"))']
CONFIRM = ["Post now"]
DISMISS = ["Not now", "Decline optional cookies"]   # "split into parts?", cookie banner
DONE_TEXT = re.compile(r"(your video has been (uploaded|posted)|video published|视频已发布)", re.I)
FAILED_TEXT = re.compile(r"(couldn.t upload|upload failed|try again later|video is too long|"
                         r"too many attempts|rate limit exceeded)", re.I)


def _visible_notices(root) -> str:
    """Ignore hidden labels and creator text when checking Studio notices."""
    return root.locator("body").evaluate("""body => {
        let text = body.innerText;
        for (const el of body.querySelectorAll('textarea,input,[contenteditable]')) {
            if (el.innerText) text = text.replace(el.innerText, '');
        }
        return text;
    }""", timeout=2000)


def _check_restriction(page) -> None:
    try:
        body = _visible_notices(page)
    except Exception:  # noqa: BLE001 — page may still be loading
        return
    match = REVIEW_WORDS.search(body or "")
    if match:
        raise UploadError("TikTok requires an account check: " + match.group(0))


def _base(page):
    if page.locator(IFRAME).count():
        return page.frame_locator(IFRAME)
    return page


def _first_visible(base, selectors: list[str], timeout_ms: int = 0):
    end = time.time() + timeout_ms / 1000
    while True:
        for sel in selectors:
            loc = base.locator(sel)
            try:
                if loc.count() and loc.first.is_visible():
                    return loc.first
            except Exception:  # noqa: BLE001 — a detached frame while the page changes
                pass
        if time.time() >= end:
            return None
        time.sleep(0.5)


def _shot(page, job: Job) -> str:
    if job.shot is None:
        return ""
    try:
        page.screenshot(path=str(job.shot), full_page=False)
        return str(job.shot)
    except Exception:  # noqa: BLE001
        return ""


def _dismiss(base) -> None:
    """Pop-ups that stand in the way: "Split into parts?" and the cookie banner."""
    for label in DISMISS:
        try:
            b = base.get_by_role("button", name=label)
            if b.count() and b.first.is_visible():
                b.first.click()
                time.sleep(0.4)
        except Exception:  # noqa: BLE001
            pass


def _type_caption(page, base, caption: str) -> None:
    editor = None
    for sel in ("div.public-DraftEditor-content", 'div[contenteditable="true"]'):
        loc = base.locator(sel)
        try:
            loc.first.wait_for(state="visible", timeout=120000)
            editor = loc.first
            break
        except Exception:  # noqa: BLE001
            continue
    if editor is None:
        raise UploadError("the caption field did not appear")
    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    page.wait_for_timeout(500)
    text, tags = split_hashtags(caption)
    if text:
        page.keyboard.insert_text(text[:2000])
    for tag in tags[:30]:
        page.keyboard.insert_text((" " if text else "") + "#" + tag)
        page.wait_for_timeout(1200)          # the suggestion list comes up
        page.keyboard.press("Space")
        page.wait_for_timeout(300)
        text = text or " "


def _disclose_own_brand(base) -> None:
    """Never silently publish without a requested disclosure."""
    try:
        switch = base.get_by_role("switch", name="Disclose post content").first
        if switch.get_attribute("aria-checked", timeout=3000) != "true":
            switch.click(timeout=3000)
        brand = base.get_by_role("checkbox", name="Your brand").first
        if not brand.is_checked(timeout=3000):
            brand.click(timeout=3000)
        if brand.is_checked(timeout=3000) and switch.get_attribute("aria-checked", timeout=3000) == "true":
            return
    except Exception:
        pass
    raise UploadError("TikTok: could not confirm the brand disclosure. Check it manually.", retry=False)


def _wait_uploaded(page, base, minutes: int = 12):
    end = time.time() + minutes * 60
    while time.time() < end:
        _check_restriction(page)
        btn = _first_visible(base, POST_BUTTONS)
        if btn is not None:
            disabled = btn.get_attribute("disabled")
            aria = btn.get_attribute("aria-disabled")
            loading = btn.get_attribute("data-loading")
            if disabled is None and aria != "true" and loading != "true":
                return btn
        try:
            body = _visible_notices(base)
            if FAILED_TEXT.search(body or ""):
                raise UploadError("TikTok refused the file: " + FAILED_TEXT.search(body).group(1))
        except UploadError:
            raise
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    raise UploadError("the upload did not finish in time")


def _confirm_and_wait(page, base) -> None:
    end = time.time() + 120
    while time.time() < end:
        if CONTENT_URL in page.url:
            return
        _check_restriction(page)
        for label in CONFIRM:
            try:
                b = base.get_by_role("button", name=label, exact=True)
                if b.count() and b.first.is_visible():
                    b.first.click()
                    time.sleep(1)
            except Exception:  # noqa: BLE001
                pass
        try:
            if page.get_by_text(DONE_TEXT).first.is_visible():
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    raise UploadError("TikTok did not confirm the post")


def _last_video_url(page) -> str:
    try:
        if CONTENT_URL not in page.url:
            page.goto("https://www.tiktok.com/tiktokstudio/content?lang=en", wait_until="domcontentloaded")
        link = page.locator('a[href*="/video/"]').first
        link.wait_for(state="attached", timeout=20000)
        href = link.get_attribute("href") or ""
        return href if href.startswith("http") else ("https://www.tiktok.com" + href if href else "")
    except Exception:  # noqa: BLE001
        return ""


def publish(account, job: Job) -> Result:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise UploadError("playwright is not installed", retry=False) from e
    if not br.has_session(account.id):
        raise SessionExpired("not signed in — sign in in the app")
    with sync_playwright() as pw:
        browser, ctx = br.open_context(pw, account)
        page = ctx.new_page()
        submitted = False
        try:
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
            _check_restriction(page)
            if "/login" in page.url:
                raise SessionExpired("TikTok asks to sign in again", _shot(page, job))
            base = _base(page)
            file_input = base.locator('input[type="file"]').first
            try:
                file_input.wait_for(state="attached", timeout=45000)
            except Exception:  # noqa: BLE001 — try the older address of the page
                page.goto(FALLBACK_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(3000)
                _check_restriction(page)
                if "/login" in page.url:
                    raise SessionExpired("TikTok asks to sign in again", _shot(page, job))
                base = _base(page)
                file_input = base.locator('input[type="file"]').first
                file_input.wait_for(state="attached", timeout=45000)
            _dismiss(base)
            file_input.set_input_files(str(job.path))
            page.wait_for_timeout(1500)
            _dismiss(base)
            _type_caption(page, base, job.caption)
            if job.options.get("own_brand"):
                _disclose_own_brand(base)
            btn = _wait_uploaded(page, base)
            _dismiss(base)
            page.wait_for_timeout(1500)
            _check_restriction(page)
            submitted = True
            btn.click()
            _confirm_and_wait(page, base)
            url = _last_video_url(page)
            br.refresh_cookies(account, ctx)
            return Result(url=url, remote_id=(re.search(r"/video/(\d+)", url) or [None, ""])[1])
        except SessionExpired:
            raise
        except UploadError as e:
            e.shot = e.shot or _shot(page, job)
            if submitted:
                raise UploadError(f"{e}. Check TikTok before retrying.", e.shot, uncertain=True) from e
            raise
        except Exception as e:  # noqa: BLE001 — a selector changed, a timeout…
            message = "TikTok submission was interrupted. Check TikTok before retrying." if submitted \
                else str(e).splitlines()[0][:300]
            raise UploadError(message, _shot(page, job), uncertain=submitted) from e
        finally:
            browser.close()


def update_profile(account, *, nickname: str | None = None, bio: str | None = None,
                   avatar_path: str | None = None, timeout_s: int = 90) -> dict:
    """Open TikTok settings in the account's browser and change the asked
    fields. Nothing is saved on the platform if every field is empty — the
    function returns silently. On failure a screenshot is written next to
    the browser profile so the mini app can show what the page looked
    like at the moment it stopped.

    Returns a dict saying what was changed, for the UI."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise UploadError("playwright is not installed", retry=False) from e
    if not br.has_session(account.id):
        raise SessionExpired("not signed in — sign in in the app")
    changes: dict[str, bool] = {"nickname": False, "bio": False, "avatar": False}
    # Nothing to do? Short-circuit so we don't open a browser for free.
    if not (nickname or bio or avatar_path):
        return changes
    with sync_playwright() as pw:
        chrome, ctx = br.open_context(pw, account)
        page = ctx.new_page()
        shot_path = br.profile_dir(account.id) / "profile_edit_shot.jpg"
        try:
            # Both URLs land on the same form, settings loads faster.
            page.goto(SETTINGS_URL, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if "/login" in page.url:
                raise SessionExpired("TikTok asks to sign in again")
            # Dismiss a cookie banner if one is covering the form.
            for label in DISMISS:
                try:
                    b = page.get_by_role("button", name=label)
                    if b.count() and b.first.is_visible():
                        b.first.click()
                        page.wait_for_timeout(300)
                except Exception:  # noqa: BLE001
                    pass

            if nickname:
                field = _first_visible(page, NICKNAME_SELECTORS, 20000)
                if field is None:
                    raise UploadError("could not find the name field")
                field.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Delete")
                field.type(nickname[:30], delay=30)
                changes["nickname"] = True
                page.wait_for_timeout(600)

            if bio:
                field = _first_visible(page, BIO_SELECTORS, 20000)
                if field is None:
                    raise UploadError("could not find the bio field")
                field.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Delete")
                field.type(bio[:80], delay=25)
                changes["bio"] = True
                page.wait_for_timeout(600)

            if avatar_path:
                file_input = None
                for sel in AVATAR_INPUT_SELECTORS:
                    loc = page.locator(sel).first
                    try:
                        loc.wait_for(state="attached", timeout=4000)
                        file_input = loc
                        break
                    except Exception:  # noqa: BLE001
                        continue
                if file_input is None:
                    raise UploadError("could not find the avatar upload field")
                file_input.set_input_files(str(avatar_path))
                page.wait_for_timeout(2500)
                # TikTok shows a cropper after upload: click Apply/Save.
                for label in ("Apply", "Save", "Confirm", "Done"):
                    try:
                        b = page.get_by_role("button", name=label)
                        if b.count() and b.first.is_visible():
                            b.first.click()
                            page.wait_for_timeout(1500)
                            break
                    except Exception:  # noqa: BLE001
                        continue
                changes["avatar"] = True

            # Save. A disabled Save button means TikTok did not accept
            # what we typed (duplicate name, blocked word), so we surface
            # that rather than pretending the change went through.
            save = _first_visible(page, SAVE_BUTTONS, 10000)
            if save is not None:
                if save.get_attribute("disabled") is not None or \
                        save.get_attribute("aria-disabled") == "true":
                    raise UploadError("Save is greyed out — TikTok did not accept the values")
                save.click()
                page.wait_for_timeout(2500)

            br.refresh_cookies(account, ctx)
            return changes
        except SessionExpired:
            raise
        except UploadError as e:
            try:
                page.screenshot(path=str(shot_path), full_page=False)
                e.shot = str(shot_path)
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as e:  # noqa: BLE001 — a selector changed or a timeout
            try:
                page.screenshot(path=str(shot_path), full_page=False)
            except Exception:  # noqa: BLE001
                pass
            raise UploadError(str(e).splitlines()[0][:300], str(shot_path)) from e
        finally:
            chrome.close()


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
            r = ctx.request.get(ACCOUNT_INFO_URL, timeout=30000)
            data = r.json() if r.ok else {}
            user = (data or {}).get("data") or {}
            if user.get("username"):
                return True, "@" + user["username"]
            page = ctx.new_page()
            page.goto(UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)
            _check_restriction(page)
            if "/login" in page.url:
                return False, "sign-in expired"
            if _base(page).locator('input[type="file"]').count():
                return True, ""
            return False, "could not verify access to TikTok Studio"
        except Exception as e:  # noqa: BLE001
            return False, str(e).splitlines()[0][:200]
        finally:
            browser.close()
