"""Builds agents for queued requests, one at a time.

Run it in its own terminal, next to the web app, from the repository root:
    python backend/worker.py

It checks the database every few seconds. Stop it with Ctrl+C.

Intake requests end at 'ready_for_review' for you to check. Demo requests (from the free demo
form) are finished here instead: the worker takes a screenshot of the homepage, makes a secret
link, and emails it to the person who asked.

It also writes the sales playbook for each new industry a client names, as a draft for you to
approve on the admin's Industries page. Builds use an industry's questions once you approve them.
"""

import logging
import os
import re
import secrets
import smtplib
import time
import traceback
from urllib.parse import urlparse

import requests

import db
from build_agent import (DEMO_DAYS, PUBLIC_URL, BuildError, add_industry_doc, build, company_name, facts_text,
                         industry_doc_entry, possessive)
from industry import IndustryError, write_questions
from mailer import DeliveryUncertain, send_email, smtp_settings
from public_web import WebsiteError, fetch_public, normalize_url

POLL_SECONDS = 5
MAX_DELIVERY_ATTEMPTS = 5
# uploads/ sits in the repository root, one folder up from this file.
SCREENSHOTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "uploads", "demos")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("worker")


def recover_interrupted():
    """A request still marked 'building' when the worker starts was cut off by a crash or Ctrl+C.

    Restarting it automatically would start a second crawl and leave the first crawl's folder
    behind, so mark it failed and let a person decide whether to rebuild it."""
    for request in db.list_requests():
        if request["status"] == "building":
            db.update(request["id"], status="failed",
                      error="The worker stopped during this build. Rebuild it from the admin page.")
            log.info("Request %s was interrupted mid-build; marked failed", request["id"])


COOKIE_BUTTON = re.compile(r"^\s*(accept( all)?( cookies)?|allow( all)?( cookies)?|i agree|agree|got it|ok(ay)?)\s*$", re.I)


def dismiss_cookie_banner(page):
    """Click a cookie popup's accept button, if there is one, so it isn't in the screenshot.

    The pattern must match the button's whole label, so "Accept payments" is never clicked.
    Some consent popups live in an iframe, so every frame is checked."""
    for frame in page.frames:
        try:
            button = frame.get_by_role("button", name=COOKIE_BUTTON).first
            if button.is_visible():
                button.click(timeout=2_000)
                page.wait_for_timeout(1_000)  # let the popup's closing animation finish
                return
        except Exception:  # a frame that went away or a button that won't click: no harm done
            continue


def take_screenshot(url, path, mobile=False):
    """Save a picture of the top of a homepage for the demo page, and return its path.

    Use ScreenshotOne when SCREENSHOTONE_ACCESS_KEY is set; otherwise use the restricted
    local browser. Capture failures return None, so the demo uses a plain background.
    For local capture, install:
        pip install playwright && playwright install chromium"""
    viewport = {"width": 390, "height": 844} if mobile else {"width": 1920, "height": 1080}
    key = os.environ.get("SCREENSHOTONE_ACCESS_KEY", "").strip()
    if key:
        try:
            # Only the provider receives our key. The customer website executes on its
            # servers, never in a JavaScript-enabled browser on the app's VPS.
            # Scrolling requires full-page mode; cap its height to keep the demo's
            # existing desktop framing rather than shrink an entire long website.
            with requests.post(
                "https://api.screenshotone.com/take",
                headers={"X-Access-Key": key},
                json={"url": normalize_url(url), "format": "jpg", "image_quality": 80,
                      **({"viewport_device": "iphone_13"} if mobile else {}),
                      "viewport_width": viewport["width"], "viewport_height": viewport["height"],
                      "device_scale_factor": 2 if mobile else 1,
                      "full_page": True, "full_page_max_height": viewport["height"], "full_page_scroll": True,
                      "full_page_scroll_by": 500, "full_page_scroll_delay": 400,
                      "delay": 3, "block_cookie_banners": True, "block_chats": True,
                      "timeout": 60},
                timeout=(10, 100), allow_redirects=False, stream=True,
            ) as response:
                if response.status_code != 200:
                    # Do not log response bodies or request headers, which may contain keys.
                    log.info("ScreenshotOne returned HTTP %s; continuing without a screenshot",
                             response.status_code)
                    return None
                if response.headers.get("Content-Type", "").split(";")[0].strip().lower() != "image/jpeg":
                    log.info("ScreenshotOne returned a non-JPEG response; continuing without a screenshot")
                    return None
                image = bytearray()
                deadline = time.monotonic() + 30
                for chunk in response.iter_content(64 * 1024):
                    image.extend(chunk)
                    if len(image) > 10 * 1024 * 1024 or time.monotonic() > deadline:
                        log.info("ScreenshotOne image exceeded download limits; continuing without a screenshot")
                        return None
                if not image.startswith(b"\xff\xd8\xff") or not image.endswith(b"\xff\xd9"):
                    log.info("ScreenshotOne returned an incomplete JPEG; continuing without a screenshot")
                    return None
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as output:
                output.write(image)
            return path
        except (requests.RequestException, OSError) as e:
            log.info("ScreenshotOne capture failed (%s); continuing without a screenshot", type(e).__name__)
            return None

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.info("Playwright isn't installed, so the demo page will have no screenshot")
        return None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            try:
                # A screenshot does not need to run arbitrary website code. Disable scripts
                # and service workers (which can bypass routing); fetch every HTML/CSS/image/
                # font through the same IP-pinned policy as the homepage and sitemap checks.
                context_options = dict(p.devices["iPhone 13"]) if mobile else {}
                context_options.update(viewport=viewport, device_scale_factor=2 if mobile else 1)
                context = browser.new_context(java_script_enabled=False, service_workers="block",
                                              **context_options)
                deadline, resources = time.monotonic() + 30, 0

                def public_resource(route):
                    nonlocal resources
                    resources += 1
                    remaining = deadline - time.monotonic()
                    if (resources > 60 or remaining <= 0 or route.request.method != "GET"
                            or route.request.resource_type not in ("document", "stylesheet", "image", "font")):
                        route.abort()
                        return
                    try:
                        response = fetch_public(route.request.url, follow_redirects=False, timeout=min(5, remaining))
                        # Chromium may follow a fulfilled redirect without routing its next
                        # hop. Missing an optional asset is safer than an unchecked request.
                        if 300 <= response.status_code < 400:
                            route.abort()
                            return
                        # Bodies have already been decoded; do not ask Chromium to decompress
                        # them again or forward hop-by-hop framing from the upstream server.
                        headers = {k: v for k, v in response.headers.items() if k.lower() not in
                                   ("content-encoding", "content-length", "transfer-encoding", "connection")}
                        route.fulfill(status=response.status_code, headers=headers, body=response.content)
                    except Exception:
                        route.abort()

                context.route("**/*", public_resource)
                # Capture the matching desktop or mobile layout at the top of the page.
                page = context.new_page()
                page.goto(normalize_url(url), wait_until="domcontentloaded", timeout=30_000)
                page.wait_for_timeout(3_000)  # let fonts, images and entrance animations settle
                dismiss_cookie_banner(page)
                # JPEG is about 10 times smaller than PNG for a photo-heavy page, so the demo loads fast.
                page.screenshot(path=path, type="jpeg", quality=80)
            finally:
                browser.close()
        return path
    except Exception as e:  # any browser problem only costs us the picture, not the demo
        log.info("Couldn't take a screenshot of %s (%s); continuing without one", url, e)
        return None


def demo_email(request, link):
    return f"""Hi,

Here's the free demo you asked for: an AI assistant that has read {possessive(request['company'])} website and answers questions about it.

See it on your homepage: {link}

Click the button in the bottom-right corner and ask it what a customer would: what you offer, what it costs, when you're open. You can talk to it or type.

The link expires on {time.strftime('%B %d, %Y at %H:%M UTC', time.gmtime(request['demo_expires_at']))}. If you'd like the assistant on your real website, there's a button on the demo page to get started.

Thanks,

The Touchstone AI Automations Team
"""


def fail(request, error, notify=True):
    """Mark a request failed. notify=False skips the demo failure email, for a website that
    couldn't be reached: the address was never confirmed, so don't email a stranger about it."""
    db.update(request["id"], status="failed", error=error)
    if request["kind"] != "demo" or not notify:
        return
    # Someone is waiting for a demo email, so tell them instead of leaving them wondering.
    # The real reason stays in the admin page; they get a plain message.
    try:
        send_email(request["contact_email"], "About your assistant demo", f"""Hi,

Thanks for asking for a demo. We couldn't build one for {request['website']} automatically. Some websites block automated visitors or need a little setup by hand.

We've been notified and will get in touch to set it up for you.

Thanks,

The Touchstone AI Automations Team
""")
    except (smtplib.SMTPException, OSError):
        log.exception("Couldn't email request %s about its failed demo", request["id"])


def finish_demo(request, result):
    request_id = request["id"]
    # Keep the token on a rebuild, so a link that was already emailed keeps working.
    token = request["demo_token"] or secrets.token_urlsafe(16)
    # Persist the agent, live link, and pending delivery together. A restart can send
    # this email without creating another agent, even if the optional screenshot crashes.
    db.update(request_id, status="demo_ready", error=None, demo_token=token, screenshot=None, screenshot_mobile=None,
              demo_expires_at=time.time() + DEMO_DAYS * 24 * 3600, delivery_status="pending",
              delivery_attempts=0, delivery_next_at=0, delivery_error=None, **result)
    for field, mobile in (("screenshot", False), ("screenshot_mobile", True)):
        try:
            path = os.path.join(SCREENSHOTS, f"{token}{'-mobile' if mobile else ''}.jpg")
            screenshot = take_screenshot(request["website"], path, mobile=mobile)
            db.update(request_id, **{field: screenshot})
        except Exception:
            log.exception("Request %s: optional %s failed; demo remains ready", request_id, field)


def deliver_demo(request):
    """Send a claimed email; do not change build readiness on a transport failure."""
    request_id = request["id"]
    token = request["demo_token"]
    link = f"{PUBLIC_URL}/demo/{token}"
    try:
        outcome = send_email(request["contact_email"], f"Your {request['company']} assistant demo is ready",
                             demo_email(request, link))
    except DeliveryUncertain as e:
        db.update(request_id, delivery_status="uncertain", delivery_error=str(e))
        log.warning("Request %s: email outcome uncertain; manual review required", request_id)
    except (smtplib.SMTPException, OSError) as e:
        codes = [code for code, _ in e.recipients.values()] if isinstance(e, smtplib.SMTPRecipientsRefused) else []
        transient = (all(400 <= code < 500 for code in codes) if codes else
                     400 <= e.smtp_code < 500 if isinstance(e, smtplib.SMTPResponseException) else
                     isinstance(e, smtplib.SMTPServerDisconnected) or
                     isinstance(e, OSError) and not isinstance(e, smtplib.SMTPException))
        retry = transient and request["delivery_attempts"] < MAX_DELIVERY_ATTEMPTS
        delay = min(60 * 2 ** (request["delivery_attempts"] - 1), 3600)
        db.update(request_id, delivery_status="pending" if retry else "failed",
                  delivery_next_at=time.time() + delay if retry else 0, delivery_error=str(e))
        log.warning("Request %s: email failed (%s); %s", request_id, e,
                    f"retry in {delay}s" if retry else "manual retry required")
    else:
        fields = {"status": "demo_sent"} if outcome == "sent" else {}
        db.update(request_id, delivery_status=outcome, delivery_error=None, delivery_next_at=0, **fields)
        log.info("Request %s: demo email %s (%s)", request_id, outcome, link)


def write_new_industries():
    """Write the draft questions for industries that have none yet. A failure is saved on the
    industry, so it isn't retried every few seconds; the admin page's Write button retries it."""
    for industry in db.list_industries():
        if industry["status"] != "draft" or industry["questions"] or industry["error"]:
            continue
        log.info("Writing the sales playbook for %s", industry["name"])
        try:
            db.update_industry(industry["id"], questions=write_questions(industry["name"]))
            log.info("Questions for %s are ready for your approval", industry["name"])
        except IndustryError as e:
            db.update_industry(industry["id"], error=str(e))
            log.info("Couldn't write the questions for %s: %s", industry["name"], e)
        except Exception:
            db.update_industry(industry["id"], error="Unexpected error:\n" + traceback.format_exc())
            log.exception("Writing the questions for %s crashed", industry["name"])


def approved_industry(request):
    """The request's industry if its questions are approved and uploaded, else None."""
    industry = request["industry_id"] and db.get_industry(request["industry_id"])
    return industry if industry and industry["status"] == "approved" and industry["doc_id"] else None


def demo_crawl(website):
    """The newest demo crawl matching the canonical site's host and section, or None.

    Look it up after redirects, not in the intake handler. A section such as /help must
    not reuse a different section's crawl; www. and trailing slashes may differ."""
    def page(url):
        parsed = urlparse(url)
        return (parsed.hostname or "").removeprefix("www."), parsed.path.rstrip("/")
    demos = [d for d in db.recent_demos(since=0) if d["folder_id"] and page(d["website"]) == page(website)]
    return max(demos, key=lambda d: d["id"])["folder_id"] if demos else None


def process(request):
    request_id = request["id"]
    demo = request["kind"] == "demo"
    log.info("Building %s %s: %s (%s)", "demo" if demo else "request", request_id, request["company"], request["website"])

    def on_progress(message):
        log.info("  [%s] %s", request_id, message)
        db.update(request_id, progress=message)

    industry = approved_industry(request)
    try:
        on_progress("Checking the website")
        homepage = fetch_public(request["website"])
        request = {**request, "website": homepage.url,
                   "company": company_name(homepage.url, homepage=homepage) if demo else request["company"]}
        db.update(request_id, website=request["website"], company=request["company"])
        # The form cannot know a redirect's destination without waiting on the site.
        # Preserve the repeat-demo restriction before spending money on a crawl/agent.
        if demo and not request["demo_token"] and os.environ.get("ALLOW_REPEAT_DEMOS") != "1":
            host = (urlparse(homepage.url).hostname or "").removeprefix("www.")
            recent = db.recent_demos(since=time.time() - DEMO_DAYS * 24 * 3600)
            if any(d["id"] < request_id and d["status"] not in ("failed", "rejected")
                   and (urlparse(d["website"]).hostname or "").removeprefix("www.") == host for d in recent):
                raise BuildError("A demo for this website was already requested in the last week.")
        folder_id = request["folder_id"]
        if not demo and request["reuse_demo_crawl"]:
            folder_id = folder_id or demo_crawl(homepage.url)
            db.update(request_id, folder_id=folder_id, reuse_demo_crawl=False)
        result = build(
            request["company"],
            request["website"],
            facts=facts_text(request["facts"]),
            files=request["files"],
            demo=demo,
            folder_id=folder_id,
            industry_doc=industry and industry_doc_entry(industry["name"], industry["doc_id"]),
            on_progress=on_progress,
            homepage=homepage,
        )
    except (BuildError, WebsiteError) as e:
        # An expected problem, such as a blocked site or a rejected file. The message is readable as-is.
        log.info("Request %s failed: %s", request_id, e)
        fail(request, str(e), notify=not isinstance(e, WebsiteError))
        return
    except Exception:
        # A bug or a network outage. Save the full traceback so you can debug it, and keep running.
        log.exception("Request %s crashed", request_id)
        fail(request, "Unexpected error:\n" + traceback.format_exc())
        return

    if demo:
        finish_demo(request, result)
        return
    # The industry may have been approved during the build. Approving adds the guide only to
    # agents that existed then, so add it to this one now.
    late = approved_industry(request)
    if late and not industry:
        try:
            add_industry_doc(result["agent_id"], late["name"], late["doc_id"])
        except BuildError as e:
            log.info("Request %s: couldn't add the %s industry guide (%s)", request_id, late["name"], e)
    db.update(request_id, status="ready_for_review", error=None, **result)
    log.info("Request %s is ready for review (agent %s)", request_id, result["agent_id"])


def main():
    recovered = False
    while True:
        request = None
        try:
            # Bad mail configuration must not consume a queue full of demos before anyone
            # notices. Retry without claiming work, so a temporary startup problem is safe.
            smtp_settings()
            if not recovered:
                recover_interrupted()
                db.recover_deliveries()
                recovered = True
                log.info("Worker started; checking for requests every %s seconds", POLL_SECONDS)
            # One delivery per loop before one build prevents either queue starving the other.
            request = db.claim_delivery()
            if request is not None:
                deliver_demo(request)
            request = None
            write_new_industries()
            request = db.claim_next()
            if request is None:
                time.sleep(POLL_SECONDS)
                continue
            process(request)
        except Exception:
            # The build has its own error handling, but lookups, finalization, and even
            # recording a failure can fail too. None should terminate the queue loop.
            error = "Unexpected worker error:\n" + traceback.format_exc()
            log.exception("Worker iteration failed; retrying in %s seconds", POLL_SECONDS)
            if request is not None:
                try:
                    saved = db.get_request(request["id"])
                    if saved and saved["delivery_status"] == "sending":
                        db.update(request["id"], delivery_status="uncertain", delivery_error=error)
                    elif saved and saved["status"] not in ("demo_ready", "demo_sent"):
                        db.update(request["id"], status="failed", error=error)
                except Exception:
                    log.exception("Couldn't save the failure for request %s", request["id"])
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Worker stopped")
