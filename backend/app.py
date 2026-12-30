"""The web app: the intake form clients fill in, and the admin pages where you review agents.

Run it from the repository root with:
    flask --app backend/app run --debug --port 5001
then open http://127.0.0.1:5001 (home page), http://127.0.0.1:5001/start (intake form), or
http://127.0.0.1:5001/admin (admin pages).

(Port 5000 is taken by AirPlay Receiver on most Macs, hence 5001.)

Requires: pip install flask
"""

import hmac
import os
import re
import secrets
import shutil
import sqlite3
import time
import uuid
from urllib.parse import urlparse

from email_validator import EmailNotValidError, validate_email
from flask import Flask, Response, abort, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.utils import secure_filename
from keap import KeapError, contact_emails, order_contact, paid_subscription, sync_request

import db
from build_agent import (DEMO_DAYS, FACT_FIELDS, FILE_TYPES, MAX_FILE_BYTES, PUBLIC_URL, BuildError, add_industry_doc,
                         create_industry_doc, delete, embed_code, facts_text, set_allowed_domains,
                         update_text_doc, possessive)
from public_web import WebsiteError, validate_public_url

# The repository root, one folder up from this file. templates/, static/ and uploads/ are there.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOADS = os.path.join(ROOT, "uploads")
MAX_FILES = 5

app = Flask(__name__, template_folder=os.path.join(ROOT, "templates"), static_folder=os.path.join(ROOT, "static"))
# Flask rejects any submission bigger than this before our code runs.
app.config["MAX_CONTENT_LENGTH"] = MAX_FILES * MAX_FILE_BYTES + 1024 * 1024
# Flash messages and admin CSRF tokens use Flask's signed session cookie. Set one stable
# SECRET_KEY shared by every web process in production; random keys are only for local testing.
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Popular mailbox providers, to catch typos such as gmial.com or gmail.con.
COMMON_EMAIL_DOMAINS = ["gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "aol.com", "live.com",
                        "msn.com", "me.com", "mail.com", "ymail.com", "comcast.net", "att.net", "verizon.net",
                        "sbcglobal.net", "protonmail.com", "proton.me", "gmx.com"]


class EmailTypo(ValueError):
    """The address looks like a misspelled popular provider. The form asks the person to check it,
    and accepts the same address if they submit it again."""


def typo_distance(a, b):
    """Letters added, removed, changed, or swapped with a neighbor to turn a into b."""
    rows = [list(range(len(b) + 1))]
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            row.append(min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + (x != y)))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                row[j] = min(row[j], rows[-2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def check_email(email, confirmed=""):
    """Return the address to save, or raise ValueError with a message for the form.

    Checks the spelling of the address, suggests a fix for typos in popular providers (unless
    the person already confirmed this exact address), and looks up the domain's mail servers,
    so made-up and misspelled domains are refused before anything is emailed to them."""
    try:
        address = validate_email(email, check_deliverability=False)
    except EmailNotValidError as e:
        raise ValueError(f"That email address doesn't look right. {e}") from None
    domain = address.domain.lower()
    if domain not in COMMON_EMAIL_DOMAINS and email != confirmed:
        for common in COMMON_EMAIL_DOMAINS:
            # Short domains get one slip, so a real address like joe@acme.com isn't taken for me.com.
            if typo_distance(domain, common) <= (2 if len(common) >= 9 else 1):
                raise EmailTypo(f"Did you mean {address.local_part}@{common}? If {email} is right, "
                                "submit the form again.")
    try:
        return validate_email(email, check_deliverability=True, timeout=10).normalized
    except EmailNotValidError as e:
        raise ValueError(f"We can't send email to that address. {e}") from None


@app.get("/")
def home():
    """The public home page that explains the product and links to the demo and intake forms."""
    return render_template("base/home.html")


# ---------------------------------------------------------------- Paying before the intake form
#
# With KEAP_ORDER_FORM_URL set, a free trial starts on Keap's order form, where people enter their
# card. Keap's thank-you page setting sends them back to /start?orderId=... (or ?contactId=...), and /start asks Keap
# whether that contact has an active trial subscription before showing the intake form.
# Contact IDs are easy to guess, so the intake's email must also match the Keap contact's email.


def payment_required():
    return bool(os.environ.get("KEAP_ORDER_FORM_URL", "").strip())


app.jinja_env.globals["payment_required"] = payment_required


@app.get("/subscribe")
def subscribe():
    """Every free-trial button links here. Remembers what the demo page knows about the visitor,
    so the intake form opens filled in after Keap sends them back, then opens the order form."""
    prefill = {key: request.args[key][:200] for key in ("company", "website", "email") if request.args.get(key)}
    order_form = os.environ.get("KEAP_ORDER_FORM_URL", "").strip()
    if not order_form:
        return redirect(url_for("intake", **prefill))
    if prefill:
        session["intake_prefill"] = prefill
    # Someone who already paid in this browser goes back to their intake, not to a second purchase.
    if session.get("paid_contact_id"):
        return redirect(url_for("intake"))
    return redirect(order_form)


def payment_page(message, status, retry=False, start_over=False):
    return render_template("base/payment_problem.html", message=message, retry=retry,
                           start_over=start_over), status


def check_payment():
    """Returns (Keap contact ID, subscription ID, None) for a visitor with a paid trial that has
    no intake yet, or (None, None, response) with the page to show instead."""
    contact_id = request.args.get("contactId", "").strip()
    order_id = request.args.get("orderId", "").strip()
    if not contact_id and not order_id:
        contact_id = session.get("paid_contact_id", "")
        if not contact_id:
            return None, None, redirect(url_for("subscribe"))
    if not (contact_id or order_id).isascii() or not (contact_id or order_id).isdigit():
        return None, None, payment_page("This link isn't complete. Please use the link from your trial "
                                        "confirmation email.", 400)
    try:
        # Keap's order form sends buyers back with ?orderId=... only, so look up who placed it.
        contact_id = contact_id or order_contact(order_id)
        subscription_id = paid_subscription(contact_id)
    except KeapError as error:
        app.logger.warning("Keap payment check for contact %s: %s", contact_id, error)
        return None, None, payment_page("We couldn't confirm your free trial with our payment system just now. "
                                        "Your trial is safe, and you don't need to enter your card again. "
                                        "Please try again in a minute.", 503, retry=True)
    if subscription_id is None:
        return None, None, payment_page("We couldn't find a free trial for this account. If you just entered "
                                        "your card, wait a minute and try again.", 402, retry=True,
                                        start_over=True)
    if db.subscription_used(subscription_id):
        return None, None, payment_page("We already have your details for this trial, and we're building your "
                                        "assistant. Contact us if you need to change anything.", 409)
    session["paid_contact_id"] = contact_id
    return contact_id, subscription_id, None


@app.get("/start")
def intake():
    # request.args are the values after "?" in the address. The demo page links here with
    # ?company=...&website=...&email=... so the form starts filled in.
    form = request.args
    if payment_required():
        _, _, problem = check_payment()
        if problem:
            return problem
        # Keap's redirect back here doesn't carry the demo's details, so they come from /subscribe.
        form = {**session.get("intake_prefill", {}), **request.args}
    return render_template("base/intake.html", fields=FACT_FIELDS, form=form, error=None)


@app.get("/pricing")
def pricing():
    return render_template("base/pricing.html")


@app.get("/how-it-works")
def how_it_works():
    return render_template("base/how_it_works.html")


@app.get("/about")
def about():
    return render_template("base/about.html")


@app.post("/start")
def submit():
    form = request.form

    def show_error(message, confirm_email=None):
        # Show the form again with the client's answers still filled in.
        return render_template("base/intake.html", fields=FACT_FIELDS, form=form, error=message,
                               confirm_email=confirm_email), 400

    contact_id = subscription_id = None
    if payment_required():
        contact_id, subscription_id, problem = check_payment()
        if problem:
            return problem

    company = form.get("company", "").strip()
    website = form.get("website", "").strip()
    email = form.get("email", "").strip()
    first_name = form.get("first_name", "").strip()
    last_name = form.get("last_name", "").strip()
    phone = form.get("phone", "").strip()
    industry = " ".join(form.get("industry", "").split())

    if not first_name or not last_name or not phone:
        return show_error("Please fill in your first name, last name, and phone number.")
    if len(first_name) > 40 or len(last_name) > 40:
        return show_error("Please keep each name to 40 characters or fewer.")
    if len(phone) > 30 or not re.fullmatch(r"\+?[0-9 ()\-.]+", phone) or not 7 <= sum(c.isdigit() for c in phone) <= 15:
        return show_error("Please enter a phone number with 7-15 digits, including your country code.")
    if not company or not website or not email or not industry:
        return show_error("Please fill in your company name, industry, website, and email.")
    if len(industry) > 60:
        return show_error("Please describe your industry in a few words, such as \"Plumbing\" or \"Dental clinic\".")
    try:
        email = check_email(email, form.get("email_confirmed", ""))
    except ValueError as e:
        return show_error(str(e), confirm_email=email if isinstance(e, EmailTypo) else None)
    if contact_id:
        try:
            paid_emails = contact_emails(contact_id)
        except KeapError as error:
            app.logger.warning("Keap email check for contact %s: %s", contact_id, error)
            return show_error("We couldn't reach our payment system to check your email. Please submit again in a minute.")
        if email.lower() not in paid_emails:
            return show_error("Please use the email address you entered when you started your free trial.")

    uploads = [f for f in request.files.getlist("files") if f.filename]
    if len(uploads) > MAX_FILES:
        return show_error(f"Please upload at most {MAX_FILES} files.")
    for f in uploads:
        if os.path.splitext(f.filename)[1].lower() not in FILE_TYPES:
            return show_error(f"{f.filename}: please upload PDF, Word (.docx), text, Markdown, HTML, or EPUB files.")

    # Look the address up here, so a website that doesn't exist is refused before it's saved.
    # Only DNS, with a 10-second limit: reading the site itself belongs in the worker, so a slow
    # customer site can't occupy the web processes that serve everyone else's forms and demos.
    try:
        website = validate_public_url(website)
    except WebsiteError as e:
        return show_error(str(e))

    # Save files into a new folder with a random name, so two clients uploading "pricing.pdf"
    # never overwrite each other. secure_filename strips paths like "../../app.py" from names.
    folder = os.path.join(UPLOADS, uuid.uuid4().hex)
    paths = []
    for f in uploads:
        os.makedirs(folder, exist_ok=True)
        extension = os.path.splitext(f.filename)[1].lower()
        name = secure_filename(f.filename)
        if not name.lower().endswith(extension):  # "价格.pdf" becomes just "pdf"
            name = "upload" + extension
        path = os.path.join(folder, name)
        f.save(path)
        if os.path.getsize(path) > MAX_FILE_BYTES:
            shutil.rmtree(folder)  # don't keep files from a submission we turned down
            return show_error(f"{f.filename} is larger than 20 MB.")
        paths.append(path)

    facts = {key: form.get(key, "").strip() for key, _, _ in FACT_FIELDS if form.get(key, "").strip()}
    # A new industry is added as a draft; the worker writes its sales playbook for you to approve.
    try:
        request_id = db.add_request(company, website, email, facts=facts, files=paths,
                                    industry_id=db.add_industry(industry), reuse_demo_crawl=True, first_name=first_name,
                                    last_name=last_name, phone=phone, keap_subscription_id=subscription_id)
    except sqlite3.IntegrityError:
        # The same trial was submitted twice at once, and the other submission was saved first.
        shutil.rmtree(folder, ignore_errors=True)
        return payment_page("We already have your details for this trial, and we're building your assistant. "
                            "Contact us if you need to change anything.", 409)
    session.pop("intake_prefill", None)
    # Save first: a Keap outage must not lose the intake or ask the customer to submit twice.
    # Without a key, keep it locally for `python backend/keap.py --pending` later.
    if os.environ.get("KEAP_API_KEY", "").strip():
        try:
            sync_request(request_id)
        except KeapError as error:
            app.logger.warning("Keap sync for request %s: %s", request_id, error)
    # Redirect after a successful POST, so refreshing the thanks page cannot submit twice.
    return redirect(url_for("thanks"))


# ---------------------------------------------------------------- Free demo

# Every demo costs you a crawl and agent minutes, so cap how many strangers can start per day.
MAX_DEMOS_PER_DAY = int(os.environ.get("MAX_DEMOS_PER_DAY", "20"))
# For testing: set ALLOW_REPEAT_DEMOS=1 to make demos of the same website again and again.
# Leave it unset when the site is public, so one site can't run up your crawl and agent costs.
ALLOW_REPEAT_DEMOS = os.environ.get("ALLOW_REPEAT_DEMOS") == "1"
# Each demo emails whatever address was typed in, so cap how many one address gets per week.
MAX_DEMOS_PER_EMAIL = int(os.environ.get("MAX_DEMOS_PER_EMAIL", "3"))


def site_key(website):
    """The part of an address that identifies a website: https://www.acme.com/about -> acme.com."""
    return (urlparse(website).hostname or "").removeprefix("www.")


@app.get("/demo")
def demo_form():
    return render_template("demo/demo_form.html", form=request.args, error=None)


@app.post("/demo")
def demo_submit():
    form = request.form

    def show_error(message, confirm_email=None):
        return render_template("demo/demo_form.html", form=form, error=message, confirm_email=confirm_email), 400

    # A field people never see (it's moved off-screen). Bots fill in every field they find, so a
    # value here means a bot: pretend it worked and do nothing.
    if form.get("leave_empty"):
        return redirect(url_for("demo_thanks"))

    website = form.get("website", "").strip()
    email = form.get("email", "").strip()
    if not website or not email:
        return show_error("Please enter your website and your email.")
    try:
        email = check_email(email, form.get("email_confirmed", ""))
    except ValueError as e:
        return show_error(str(e), confirm_email=email if isinstance(e, EmailTypo) else None)

    # A website that doesn't exist is refused here, so nothing is saved or emailed for it.
    try:
        website = validate_public_url(website)
    except WebsiteError as e:
        return show_error(str(e))

    now = time.time()
    recent = db.recent_demos(since=now - DEMO_DAYS * 24 * 3600)
    # Demo emails go to an address nobody has confirmed, so cap how many one address can be sent.
    if sum(d["contact_email"].lower() == email.lower() for d in recent) >= MAX_DEMOS_PER_EMAIL:
        return show_error(f"This email address has asked for {MAX_DEMOS_PER_EMAIL} demos this week, the most we "
                          "allow. Contact us if you need another.")
    if not ALLOW_REPEAT_DEMOS and any(site_key(d["website"]) == site_key(website) and d["status"] not in ("failed", "rejected") for d in recent):
        return show_error("We've already made a demo for this website in the last week, and emailed it to the "
                          "address entered then. Contact us if you need it sent again.")
    if sum(d["created_at"] > now - 24 * 3600 for d in recent) >= MAX_DEMOS_PER_DAY:
        return show_error("We've reached today's limit for free demos. Please try again tomorrow.")

    # Show the domain while queued; the worker replaces it with the site's company name.
    db.add_request(site_key(website), website, email, kind="demo")
    return redirect(url_for("demo_thanks"))


@app.get("/demo/thanks")
def demo_thanks():
    return render_template("demo/demo_thanks.html", days=DEMO_DAYS)


def live_demo_or_404(token):
    """The demo for this token, or a 404 page. 404 also covers a demo being rebuilt."""
    demo = db.get_demo(token)
    if demo is None or demo["status"] not in ("demo_ready", "demo_sent"):
        abort(404)
    return demo


@app.get("/demo/<token>")
def demo_page(token):
    demo = live_demo_or_404(token)
    if time.time() > demo["demo_expires_at"]:
        # 410 means "gone": this address worked once and won't again.
        return render_template("demo/demo_expired.html", r=demo), 410
    return render_template("demo/demo.html", r=demo,
                           has_screenshot=bool(demo["screenshot"] or demo["screenshot_mobile"]))


@app.get("/demo/<token>/screenshot.jpg")
def demo_screenshot(token):
    # Screenshots are served through this route, never straight from the uploads folder,
    # so only a valid, unexpired token shows one.
    demo = live_demo_or_404(token)
    screenshot = demo["screenshot_mobile"] if request.args.get("mobile") == "1" else demo["screenshot"]
    if time.time() > demo["demo_expires_at"] or not screenshot or not os.path.isfile(screenshot):
        abort(404)
    return send_file(screenshot, mimetype="image/jpeg")

@app.get("/thanks")
def thanks():
    return render_template("base/thanks.html")


@app.errorhandler(413)
def too_large(_):
    return render_template("base/intake.html", fields=FACT_FIELDS, form={},
                           error="Those files are too large together. Please upload less, or smaller files."), 413

# ---------------------------------------------------------------- Search engines

# The pages search engines may list, by endpoint. They are the pages in sitemap.xml; every other
# page (demo links, thank-you pages, the intake form, admin pages, errors) is sent with noindex.
INDEXED_PAGES = ["home", "pricing", "how_it_works", "about", "demo_form"]


@app.after_request
def noindex_private_pages(response):
    # A header rather than a meta tag, so it also covers demo screenshots and error pages.
    # robots.txt must not block these pages, or search engines never see the header.
    if request.endpoint not in [*INDEXED_PAGES, "static", "robots_txt", "sitemap"]:
        response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.get("/robots.txt")
def robots_txt():
    body = f"User-agent: *\nDisallow: /admin\n\nSitemap: {PUBLIC_URL}/sitemap.xml\n"
    return Response(body, mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap():
    urls = "".join(f"  <url><loc>{PUBLIC_URL}{url_for(page)}</loc></url>\n" for page in INDEXED_PAGES)
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{urls}</urlset>\n')
    return Response(body, mimetype="application/xml")



# ---------------------------------------------------------------- Admin pages


@app.before_request
def require_admin_password():
    """Every page under /admin needs the password from ADMIN_PASSWORD. Runs before each request."""
    if not request.path.startswith("/admin"):
        return None
    password = os.environ.get("ADMIN_PASSWORD")
    if not password:
        return "Set ADMIN_PASSWORD in .env to use the admin pages.", 503
    given = request.authorization.password if request.authorization else None
    # compare_digest takes the same time however many characters match, so the timing of
    # failed attempts gives away nothing about the real password.
    if given and hmac.compare_digest(given.encode(), password.encode()):
        return None
    # A 401 with this header makes the browser show its built-in username and password box.
    return Response("Admin login required", 401, {"WWW-Authenticate": 'Basic realm="Admin"'})


@app.template_global()
def csrf_token():
    """An unguessable token bound to this browser's signed Flask session."""
    if "admin_csrf" not in session:
        session["admin_csrf"] = secrets.token_urlsafe(32)
    return session["admin_csrf"]


@app.before_request
def require_admin_csrf():
    # Authentication runs first. Protect this namespace centrally, including future
    # mutations; public demo/intake forms do not use ambient admin credentials.
    if not request.path.startswith("/admin") or request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    public = urlparse(PUBLIC_URL)
    origins = {request.host_url.rstrip("/"), f"{public.scheme}://{public.netloc}"}
    origin = request.headers.get("Origin")
    # PUBLIC_URL covers HTTPS reverse proxies whose upstream connection uses HTTP.
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or origin and origin not in origins:
        abort(403, "Cross-site admin submission blocked. Open the admin page and try again.")
    expected = session.get("admin_csrf")
    given = request.form.get("csrf_token", "")
    if not expected or not given or not hmac.compare_digest(expected.encode(), given.encode()):
        abort(403, "Invalid or missing security token. Reload the admin page and try again.")


@app.after_request
def prevent_admin_caching(response):
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.template_filter("ago")
def ago(timestamp):
    minutes = int((time.time() - timestamp) / 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"


@app.template_filter("date")
def date(timestamp):
    return time.strftime("%b %d, %Y", time.localtime(timestamp))

app.template_filter("possessive")(possessive)

# Available in every template, for building full demo links on the admin pages.
app.jinja_env.globals["PUBLIC_URL"] = PUBLIC_URL


# Which statuses each action is allowed from. For example, a request being built can't be
# rebuilt or approved until the worker has finished with it.
ACTIONS = {
    "approve": ({"ready_for_review"}, "approved"),
    "reject": ({"ready_for_review", "failed"}, "rejected"),
    "rebuild": ({"ready_for_review", "failed", "rejected"}, "queued"),
}


def default_domains(website):
    """The domains to suggest on the Approve form: the client's site with and without "www."."""
    host = urlparse(website).hostname or ""
    bare = host.removeprefix("www.")
    # Add "www." only to a main domain (acme.com), not a subdomain (shop.acme.com).
    if host.startswith("www.") or bare.count(".") == 1:
        return [bare, "www." + bare]
    return [host]


def parse_domains(text):
    """Turn "acme.com, https://www.acme.com/contact" into ["acme.com", "www.acme.com"].
    Raises ValueError with a readable message for anything that isn't a domain."""
    domains = []
    for item in re.split(r"[\s,]+", text.strip()):
        if not item:
            continue
        host = urlparse(item if "://" in item else "https://" + item).hostname or ""
        if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
            raise ValueError(f"{item} isn't a domain like example.com.")
        domains.append(host)
    if not domains:
        raise ValueError("Enter at least one domain the client will put the widget on.")
    return list(dict.fromkeys(domains))


def get_or_404(request_id):
    found = db.get_request(request_id)
    if found is None:
        abort(404)
    return found


@app.get("/admin")
def admin_list():
    rows = db.list_requests()
    busy = any(r["status"] in ("queued", "building") or r["delivery_status"] in ("pending", "sending") for r in rows)
    return render_template("admin/admin_list.html", rows=rows, refresh=busy)


@app.get("/admin/requests/<int:request_id>")
def admin_review(request_id):
    found = get_or_404(request_id)
    files = [os.path.basename(path) for path in found["files"]]
    return render_template("admin/admin_review.html", r=found, files=files, fields=FACT_FIELDS,
                           actions=[name for name, (allowed, _) in ACTIONS.items() if found["status"] in allowed],
                           domains=", ".join(default_domains(found["website"])),
                           industry=found["industry_id"] and db.get_industry(found["industry_id"]),
                           demo_unexpired=bool(found["demo_expires_at"] and found["demo_expires_at"] > time.time()),
                           refresh=found["status"] in ("queued", "building") or found["delivery_status"] in ("pending", "sending"))


@app.post("/admin/requests/<int:request_id>/resend")
def admin_resend_demo(request_id):
    get_or_404(request_id)
    if db.retry_delivery(request_id):
        flash("Queued the existing demo email. No new agent will be built.")
    else:
        flash("Can't resend: the demo is expired, unavailable, or an email is already queued/sending.", "error")
    return redirect(url_for("admin_review", request_id=request_id))


@app.get("/admin/requests/<int:request_id>/delivery")
def admin_delivery(request_id):
    found = get_or_404(request_id)
    if found["status"] != "approved":
        flash("Approve this request before delivering it.", "error")
        return redirect(url_for("admin_review", request_id=request_id))
    embed = embed_code(found["agent_id"])
    # delivery_email.txt ends in .txt, so Flask doesn't HTML-escape it: the embed code stays
    # exactly as the client must paste it. The HTML page escapes it when showing it.
    message = render_template("admin/delivery_email.txt", r=found, embed=embed)
    return render_template("admin/admin_delivery.html", r=found, embed=embed, message=message,
                           subject=f"Your {found['company']} website assistant is ready")


@app.post("/admin/requests/<int:request_id>/<action>")
def admin_action(request_id, action):
    if action not in ACTIONS:
        abort(404)
    found = get_or_404(request_id)
    allowed, new_status = ACTIONS[action]
    if found["status"] not in allowed:
        flash(f"Can't {action} a request that is {found['status'].replace('_', ' ')}.", "error")
    elif action == "approve":
        # Lock the widget to the client's site in ElevenLabs first, and only mark the request
        # approved if that worked: the same outside-service-first rule as saving facts.
        try:
            domains = parse_domains(request.form.get("domains", ""))
            set_allowed_domains(found["agent_id"], domains)
        except (ValueError, BuildError) as e:
            flash(str(e), "error")
            return redirect(url_for("admin_review", request_id=request_id))
        db.update(request_id, status=new_status)
        flash(f"Approved. The widget now runs only on {', '.join(domains)} and your own machine.")
        return redirect(url_for("admin_delivery", request_id=request_id))
    elif action == "rebuild":
        # Clear the old results so the page doesn't show the previous agent while the new one builds.
        # The old agent and crawl folder stay in ElevenLabs; delete them there. Clearing folder_id
        # makes the rebuild crawl again, even if the first build reused a demo's crawl.
        db.update(request_id, status=new_status, progress="", error=None,
                  agent_id=None, folder_id=None, facts_doc_id=None, file_doc_ids=[], reuse_demo_crawl=False)
        flash("Queued for a rebuild. Delete the old agent in the ElevenLabs dashboard, and its crawl folder "
              "unless a demo of the same site still uses it.")
    else:
        db.update(request_id, status=new_status)
        flash(f"Marked {new_status}.")
    return redirect(url_for("admin_review", request_id=request_id))


@app.post("/admin/requests/<int:request_id>/delete")
def admin_delete_request(request_id):
    """Delete a request for good: its agent and documents in ElevenLabs, its uploaded files and
    demo screenshot, and its row. ElevenLabs goes first, so a failure there leaves the request
    on the page to try again, instead of an agent nobody can see."""
    found = get_or_404(request_id)
    if found["status"] == "building" or found["delivery_status"] in ("pending", "sending"):
        flash("Wait for the build or queued email to finish before deleting this request.", "error")
        return redirect(url_for("admin_review", request_id=request_id))

    paths = [f"/agents/{found['agent_id']}"] if found["agent_id"] else []
    paths += [f"/knowledge-base/{doc}" for doc in [found["facts_doc_id"], *found["file_doc_ids"]] if doc]
    # A client's agent can reuse its demo's crawl folder, so keep the folder while another request uses it.
    if found["folder_id"] and not any(r["folder_id"] == found["folder_id"] and r["id"] != request_id
                                      for r in db.list_requests()):
        paths.append(f"/knowledge-base/{found['folder_id']}")
    try:
        for path in paths:
            delete(path)
    except BuildError as e:
        flash(f"ElevenLabs didn't delete everything, so the request was kept. Try again. ({e})", "error")
        return redirect(url_for("admin_review", request_id=request_id))

    # Uploads sit in their own folder, uploads/<random name>/; only remove folders inside uploads/.
    for folder in {os.path.dirname(path) for path in found["files"]}:
        if os.path.dirname(folder) == UPLOADS:
            shutil.rmtree(folder, ignore_errors=True)
    for screenshot in (found["screenshot"], found["screenshot_mobile"]):
        if screenshot and os.path.isfile(screenshot):
            os.remove(screenshot)
    db.delete_request(request_id)
    flash(f"Deleted {found['company']}" + (" and its agent." if found["agent_id"] else "."))
    return redirect(url_for("admin_list"))


@app.post("/admin/requests/<int:request_id>/facts")
def admin_save_facts(request_id):
    found = get_or_404(request_id)
    facts = {key: request.form.get(key, "").strip() for key, _, _ in FACT_FIELDS if request.form.get(key, "").strip()}
    back = redirect(url_for("admin_review", request_id=request_id))

    if found["status"] == "building":
        flash("Wait for the build to finish before editing the facts.", "error")
        return back
    if found["facts_doc_id"]:
        text = facts_text(facts)
        if not text:
            flash("Fill in at least one field. This agent has a facts document, and it needs some text.", "error")
            return back
        # Update ElevenLabs first and the database second, so the database never claims
        # the agent has facts that ElevenLabs refused.
        try:
            update_text_doc(found["facts_doc_id"], text)
        except BuildError as e:
            flash(f"ElevenLabs didn't accept the change: {e}", "error")
            return back
        db.update(request_id, facts=facts)
        flash("Saved. The agent uses the new facts from its next conversation.")
    else:
        db.update(request_id, facts=facts)
        if found["status"] == "queued":
            flash("Saved. The build will use these facts.")
        else:
            flash("Saved. This agent was built without a facts document, so click Rebuild to use them.")
    return back


# ---------------------------------------------------------------- Industries


def industry_or_404(industry_id):
    found = db.get_industry(industry_id)
    if found is None:
        abort(404)
    return found


def writing(industry):
    """True while the worker hasn't written this industry's draft questions yet."""
    return industry["status"] == "draft" and not industry["questions"] and not industry["error"]


@app.get("/admin/industries")
def admin_industries():
    rows = db.list_industries()
    return render_template("admin/admin_industries.html", rows=rows, refresh=any(writing(i) for i in rows))


@app.get("/admin/industries/<int:industry_id>")
def admin_industry(industry_id):
    found = industry_or_404(industry_id)
    return render_template("admin/admin_industry.html", industry=found, requests=db.industry_requests(industry_id),
                           refresh=writing(found))


@app.post("/admin/industries/<int:industry_id>")
def admin_save_industry(industry_id):
    """Save the questions. "Approve and release" also uploads them to ElevenLabs and adds them to
    every agent already built in this industry; once approved, saving updates them for all of them."""
    found = industry_or_404(industry_id)
    text = request.form.get("questions", "").strip()
    back = redirect(url_for("admin_industry", industry_id=industry_id))
    if not text:
        flash("The questions can't be empty.", "error")
        return back
    if found["status"] != "approved" and request.form.get("approve") != "1":
        db.update_industry(industry_id, questions=text)
        flash("Saved as a draft. No agent uses it until you approve it.")
        return back

    # Update ElevenLabs first and the database second, like saving facts.
    try:
        if found["doc_id"]:
            update_text_doc(found["doc_id"], text)
            doc_id = found["doc_id"]
        else:
            doc_id = create_industry_doc(found["name"], text)
    except BuildError as e:
        flash(f"ElevenLabs didn't accept the questions: {e}", "error")
        return back
    db.update_industry(industry_id, questions=text, status="approved", doc_id=doc_id, error=None)
    if found["status"] == "approved":
        flash("Saved. Every agent in this industry uses the new questions from its next conversation.")
        return back

    # Newly approved: agents built while it was a draft don't have the guide yet.
    added, failed = 0, []
    for r in db.industry_requests(industry_id):
        if not r["agent_id"]:
            continue  # still queued or building; the worker adds it when the build finishes
        try:
            add_industry_doc(r["agent_id"], found["name"], doc_id)
            added += 1
        except BuildError as e:
            app.logger.warning("Couldn't add the %s guide to agent %s: %s", found["name"], r["agent_id"], e)
            failed.append(r["company"])
    flash(f"Approved and added to {added} existing agent{'' if added == 1 else 's'}. New builds include it.")
    if failed:
        flash(f"Couldn't add it to {', '.join(failed)}. Rebuild those to include it.", "error")
    return back


@app.post("/admin/industries/<int:industry_id>/rewrite")
def admin_rewrite_industry(industry_id):
    found = industry_or_404(industry_id)
    if found["status"] == "approved":
        flash("These questions are approved and in use. Edit them here instead.", "error")
    else:
        db.update_industry(industry_id, questions="", error=None)
        flash("The worker will write new questions as soon as it's free.")
    return redirect(url_for("admin_industry", industry_id=industry_id))


@app.post("/admin/industries/<int:industry_id>/delete")
def admin_delete_industry(industry_id):
    """Delete an industry and its questions. Deleting the shared document also removes it from
    every agent that uses it. The clients' requests and agents stay."""
    found = industry_or_404(industry_id)
    back = redirect(url_for("admin_industry", industry_id=industry_id))
    if any(r["status"] == "building" for r in db.industry_requests(industry_id)):
        flash("An agent in this industry is being built. Wait for it to finish before deleting.", "error")
        return back
    if found["doc_id"]:
        try:
            delete(f"/knowledge-base/{found['doc_id']}")
        except BuildError as e:
            flash(f"ElevenLabs didn't delete the questions, so the industry was kept. Try again. ({e})", "error")
            return back
    db.delete_industry(industry_id)
    flash(f"Deleted {found['name']}." + (" Its agents no longer have its questions." if found["doc_id"] else ""))
    return redirect(url_for("admin_industries"))
