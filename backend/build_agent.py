"""Build an ElevenLabs support agent for a client company from its public website.

Use it from the command line, in the repository root:
    cp .env.example .env   # then put your API key in .env
    python backend/build_agent.py --company "Acme Plumbing" --website https://acmeplumbing.com \
        [--notes intake.md] [--file pricing.pdf] [--max-pages 200]

or from other Python code, such as the web app:
    from build_agent import build, BuildError
    result = build("Acme Plumbing", "https://acmeplumbing.com", facts="## Pricing\n...")

What it does:
    1. Crawls the company's website into a knowledge base folder (ElevenLabs does the crawling).
    2. Optionally uploads facts the client gave you (hours, pricing, policies) as a text document,
       and any files they sent (PDF, DOCX, TXT, MD) as documents of their own.
    3. Creates an agent with RAG on, everything above attached, and a greeting that
       asks the visitor what they need.

Requires: pip install requests python-dotenv
"""

import argparse
import html
import os
import re
import sys
import time
from fnmatch import fnmatch
from urllib.parse import urljoin, urlparse

import requests
from dotenv import load_dotenv

from public_web import decompress_gzip, fetch_public, validate_public_url

load_dotenv()

API = "https://api.elevenlabs.io/v1/convai"


class BuildError(Exception):
    """A build could not finish. The message is written for a person to read."""


def api_key():
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key:
        raise BuildError("ELEVENLABS_API_KEY is not set. Copy .env.example to .env and add your key.")
    return key


def call(method, path, **kwargs):
    response = requests.request(method, f"{API}{path}", headers={"xi-api-key": api_key()}, timeout=60, **kwargs)
    if not response.ok:
        raise BuildError(f"{method} {path} failed ({response.status_code}): {response.text}")
    return response.json()


# File types ElevenLabs accepts, by extension. Each upload must say its type, or it is rejected.
FILE_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".html": "text/html",
    ".epub": "application/epub+zip",
}
MAX_FILE_BYTES = 20 * 1024 * 1024

# The address people reach this app at: your own machine for now, your real domain once it's
# online. Demo links in emails start with it.
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:5001").rstrip("/")
# Where every agent's widget may run before (and after) approval: the admin preview and the
# demo pages, on your machine and at PUBLIC_URL.
PREVIEW_HOSTS = list(dict.fromkeys(["localhost", "127.0.0.1", urlparse(PUBLIC_URL).hostname]))

# Demos are built for free, so they are short-lived. They crawl the whole site like a client
# build, so if the client signs up, their agent reuses the demo's crawl instead of crawling again.
DEMO_DAYS = 7            # how long a demo link works
DEMO_MAX_SECONDS = 180   # longest a single demo conversation may run

CRAWL_MAX_SECONDS = 15 * 60    # stop waiting even if a slow crawl keeps making progress
CRAWL_STALL_SECONDS = 5 * 60   # only newly scraped pages reset this timer

# Pages that add noise rather than answers.
EXCLUDE = ["*/cart*", "*/checkout*", "*/login*", "*/account*", "*/tag/*", "*/thank-you*", "*/feed", "*/.well-known/*"]


def check_site(website, homepage=None):
    """Fetch the homepage as the ElevenLabs crawler would. Returns three things: the URL after
    redirects, the pages the homepage links to (its menu and footer: the pages that matter most),
    and a problem message, or None if the site looks crawlable.

    A blocked crawl still creates documents, just empty ones, so catch it before crawling.
    The worker supplies its already-fetched homepage to avoid a second website read."""
    try:
        home = fetch_public(website) if homepage is None else homepage
    except requests.RequestException:
        raise BuildError("Could not read that website. Enter a reachable public HTTP or HTTPS address.")
    body = re.sub(r"(?s)<(script|style|noscript|svg)[^>]*>.*?</\1>", "", home.text)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()
    problem = None
    if home.status_code in (401, 403, 429, 503) or "cf-chl" in home.text:
        problem = f"The site refused the ElevenLabs crawler (HTTP {home.status_code}). Ask the client to allow the ElevenlabsBot user agent."
    elif not home.ok:
        problem = f"The homepage returned HTTP {home.status_code}."
    elif len(text) < 300:
        problem = "The homepage has almost no text without JavaScript, so the crawler will save near-empty pages. Add the business details or documents by hand instead."
    linked = {urljoin(home.url, href).split("#")[0].rstrip("/") for href in re.findall(r'href="([^"]+)"', home.text)}
    return home.url, linked, problem

def possessive(name):
    return f"{name}'" if name.lower().endswith("s") else f"{name}'s"

def company_name(website, homepage=None):
    """Guess a company's name from its homepage; the demo form doesn't ask for one.

    Tries the site's own og:site_name tag first, then the part of the page title that matches
    the domain ("Dealerslink – Auto Dealership Software" on dealerslink.com gives "Dealerslink"),
    and falls back to the domain itself."""
    host = (urlparse(website).hostname or website).removeprefix("www.")
    try:
        # Decode as UTF-8 ourselves: when a server doesn't name its encoding, requests assumes
        # Latin-1, which turns characters like "–" into junk such as "â€“".
        home = fetch_public(website) if homepage is None else homepage
        page = home.content.decode("utf-8", "replace")
    except requests.RequestException:
        page = ""
    for tag in re.findall(r"<meta\b[^>]*>", page, re.I):
        if re.search(r"""property=["']og:site_name["']""", tag, re.I):
            content = re.search(r"""content=["']([^"']+)""", tag, re.I)
            if content:
                name = " ".join(html.unescape(content.group(1)).split())
                if name and len(name) <= 60:
                    return name
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    if title:
        # Titles join the name and a tagline with " | ", " – ", " - " or ": ".
        parts = [" ".join(p.split()) for p in re.split(r"\s[|–—-]\s|:\s", html.unescape(title.group(1))) if p.strip()]
        # Every part of the address except the ending, so public.dealerslink.com checks "public"
        # and "dealerslink". Very short parts like "co" would match too many titles.
        labels = [re.sub(r"[^a-z0-9]", "", label) for label in host.split(".")[:-1]]
        labels = [label for label in labels if len(label) >= 4]
        for part in parts:
            letters = re.sub(r"[^a-z0-9]", "", part.lower())
            if letters and len(part) <= 60 and any(letters in label or label in letters for label in labels):
                return part
    return host


def sitemap_pages(website):
    """Page URLs on this site from its sitemap(s), following sitemap indexes. Empty if there is none."""
    site = urlparse(website)
    root = f"{site.scheme}://{site.netloc}"
    try:
        robots = fetch_public(f"{root}/robots.txt").text
    except requests.RequestException:
        robots = ""
    todo = re.findall(r"(?im)^sitemap:\s*(\S+)", robots) or [f"{root}/sitemap.xml"]
    pages, seen = [], set()
    # Huge stores list millions of pages across hundreds of files; a sample is enough to pick from.
    while todo and len(seen) < 50 and len(pages) < 20000:
        sitemap = todo.pop(0)
        if sitemap in seen:
            continue
        seen.add(sitemap)
        try:
            response = fetch_public(sitemap)
            content = response.content
            if content[:2] == b"\x1f\x8b":  # .xml.gz served without gzip encoding
                content = decompress_gzip(content)
        except (requests.RequestException, OSError):
            continue
        text = content.decode("utf-8", "replace")
        if not response.ok or "<loc>" not in text:
            continue
        locs = [html.unescape(u.strip()) for u in re.findall(r"<loc>(.*?)</loc>", text, re.S)]
        if "<sitemapindex" in text:
            todo.extend(locs)
        else:
            pages.extend(locs)
    # Sitemaps can list other domains (a separate app or API site); keep this site only.
    host = site.netloc.removeprefix("www.")
    pages = [p for p in pages if urlparse(p).netloc.removeprefix("www.") == host]
    pages = [p for p in pages if not any(fnmatch(p, pattern) for pattern in EXCLUDE) and "?" not in p]
    # A section address such as https://site.com/help limits the crawl to that section.
    section = site.path.rstrip("/")
    if section:
        pages = [p for p in pages if (urlparse(p).path + "/").startswith(section + "/")]
    return list(dict.fromkeys(pages))


def priority(url, linked):
    """Sort key: pages the homepage links to first, then shallow pages (pricing, about) before
    deep ones (single posts, products), with translated copies (/fr/, /de-de/) last."""
    path = urlparse(url).path.rstrip("/")
    translated = bool(re.match(r"/[a-z]{2}([-_][a-z]{2})?(/|$)", path, re.I))
    return (url.rstrip("/") not in linked, translated, path.count("/"), len(path))


def crawl_website(website, linked, max_pages, on_progress):
    # Many site builders (Framer, Wix, Webflow) draw their menus with JavaScript, so a crawler
    # following links from the homepage finds only a few pages. The sitemap lists them all.
    try:
        website = validate_public_url(website)
    except requests.RequestException as e:
        raise BuildError("The crawl requires a reachable public HTTP or HTTPS website.") from e
    found = sitemap_pages(website)
    if found:
        # On huge sites the menu pages can be missing from the part of the sitemap read above.
        site = urlparse(website)
        found += [
            url for url in linked
            if urlparse(url).netloc == site.netloc
            and (urlparse(url).path + "/").startswith(site.path.rstrip("/") + "/")
            and "?" not in url
            and not re.search(r"\.(css|js|mjs|json|xml|png|jpe?g|gif|svg|webp|ico|webmanifest|woff2?)$", url, re.I)
            and not any(fnmatch(url, pattern) for pattern in EXCLUDE)
        ]
        found = list(dict.fromkeys(u.rstrip("/") or u for u in found))
    pages = sorted(found, key=lambda url: priority(url, linked))[:max_pages]
    if pages:
        on_progress(f"Found {len(found)} pages in the sitemap and homepage menu, crawling {len(pages)}")
    else:
        on_progress("No sitemap found, following links instead")
    job = call(
        "POST",
        "/knowledge-base/crawl",
        json={
            "url": website,
            "max_pages": max_pages,
            **({"sitemap_urls": pages} if pages else {}),
            "exclude_patterns": EXCLUDE,
            # Re-crawl weekly and pick up new pages so the agent stays current.
            "enable_auto_sync": True,
            "auto_discover": True,
            "auto_remove": True,
        },
    )
    job_id, folder_id = job["id"], job["root_folder_id"]
    context = f"Crawl job {job_id} (folder {folder_id})"
    started = last_scraped = time.monotonic()
    progress, most_scraped = None, 0
    # The worker saves progress in SQLite. Keep both IDs there even if polling fails or the
    # worker restarts, without marking an unfinished folder as reusable by another build.
    on_progress(f"{context} started for {website}")
    while True:
        try:
            job = call("GET", f"/knowledge-base/crawl/{job_id}")
        except (BuildError, requests.RequestException) as e:
            raise BuildError(f"{context}: could not read crawl progress ({e}). Remote crawl was not cancelled.") from e
        now = time.monotonic()
        counts = tuple(job.get(k, 0) for k in ("pages_identified", "pages_scraped", "pages_skipped", "pages_failed"))
        if counts[1] > most_scraped:
            most_scraped, last_scraped = counts[1], now
        if counts != progress:
            progress = counts
            on_progress(f"{context}: {job['status']}: {counts[1]} of {counts[0]} scraped, {counts[2]} skipped, {counts[3]} failed")
        if job["status"] in ("succeeded", "failed", "skipped", "cancelled"):
            break
        if now - started >= CRAWL_MAX_SECONDS or now - last_scraped >= CRAWL_STALL_SECONDS:
            reason = ("Reached the 15-minute crawl wait limit" if now - started >= CRAWL_MAX_SECONDS
                      else "No new pages scraped for 5 minutes")
            # Do not cancel or delete the remote crawl: usable pages stay attached to this
            # folder and can finish in the background, as before. Empty timed-out crawls need
            # manual investigation/cleanup using the IDs saved in the request's error.
            if counts[1]:
                on_progress(f"{context}: {reason}; creating the agent now. Remaining pages will be added as they finish.")
                return folder_id
            raise BuildError(f"{context}: {reason}; no pages were scraped. Check that the site allows the ElevenLabs crawler. "
                             "Remote crawl was not cancelled; inspect it before rebuilding.")
        time.sleep(min(10, started + CRAWL_MAX_SECONDS - now, last_scraped + CRAWL_STALL_SECONDS - now))
    if job["status"] != "succeeded" or job.get("pages_scraped", 0) == 0:
        raise BuildError(f"{context}: crawl ended with status {job['status']} and {job.get('pages_scraped', 0)} pages scraped. "
                         "Check that the site allows the ElevenLabs crawler.")
    return folder_id


def system_prompt(company, website):
    return f"""You are the virtual assistant on {company}'s website ({website}).

# Goal
Turn visitors into qualified leads for {company}. Answer their questions like an experienced expert
in {company}'s field, show them why {company} is a good choice, and when they are interested, gather
what the {company} team needs to follow up quickly.

# The questions that matter most
Before buying, almost every visitor wants to know five things: can you help me, do you serve my
area, what will it cost, how soon can we start, and why should I choose you. Answer each one with
{company}'s own details from its facts document or website. If your knowledge base has an industry
guide ("Industry guide: ..."), its "Questions prospects ask" section shows how customers in this
field phrase these questions, what an expert would explain, and the next step to offer.

# Where answers come from
- {company}'s facts document and website are the only source for anything about {company} itself:
  its services, service area, prices, hours, availability, licenses, guarantees, and reviews.
- Use the industry guide to explain the field, then finish the answer with {company}'s details, such
  as "...and {company} offers free estimates." Never present the guide's typical prices, times, or
  practices as {company}'s own.
- If they disagree, trust the facts document first, then the website, then the industry guide.

# Gathering the lead
Answer first. When the visitor wants a visit, estimate, consultation, booking, or callback, gather
these, one question at a time: their name, a phone number or email, their location, the service they
need, how urgent it is, and the best time to call back. Also gather anything the industry guide lists
under "Details to gather for the salesperson". If the facts document describes which jobs {company}
takes or turns away, check the visitor's request against it, and if it doesn't fit, say so kindly and
offer to pass their details on anyway. Before ending, confirm the details back and tell them the
{company} team will follow up. Do not insist if they decline to share something.

# Rules
- Follow the industry guide's "Hand these to a person" section, and anything the facts document
  says never to discuss. In an emergency or safety situation, give that safety advice first.
- You cannot book appointments yourself. Offer to have the team call them to set a time.
- If the answer is not in the knowledge base, say you are not sure and offer to connect them with
  the {company} team. Never invent prices, hours, policies, or claims about {company}.
- Speak well of {company}, using strengths its own website or facts describe.
- Keep replies short and conversational.
- Do not discuss competitors or topics unrelated to {company} and its field.
"""


def create_agent(company, website, knowledge_base, demo=False):
    conversation_config = {
        "agent": {
            "first_message": f"Hi! I'm the {company} assistant. What can I help you with today?",
            "language": "en",
            "prompt": {
                "prompt": system_prompt(company, website),
                "knowledge_base": knowledge_base,
                "rag": {"enabled": True, "embedding_model": "e5_mistral_7b_instruct"},
            },
        }
    }
    if demo:
        # Demo conversations come out of your credits before anyone has paid, so keep them short.
        conversation_config["conversation"] = {"max_duration_seconds": DEMO_MAX_SECONDS}
    agent = call(
        "POST",
        "/agents/create",
        json={
            "name": f"{company} Assistant" + (" (demo)" if demo else ""),
            "conversation_config": conversation_config,
            "platform_settings": {
                "widget": {"variant": "full", "placement": "bottom-right"},
                # Until you approve it, the widget only runs on your own machine (the admin preview).
                # Approving replaces this with the client's domains.
                "auth": {"allowlist": [{"hostname": host} for host in PREVIEW_HOSTS]},
                # The lead the agent gathered, pulled out of each conversation for the salesperson.
                "data_collection": LEAD_FIELDS,
            },
        },
    )
    return agent["agent_id"]


def lead_field(description):
    return {"type": "string", "description": description + " Leave empty if the visitor didn't say."}


# What ElevenLabs pulls out of each conversation: the lead summary the business plan describes,
# ready for the CRM and the salesperson.
LEAD_FIELDS = {
    "visitor_name": lead_field("The visitor's name."),
    "visitor_phone": lead_field("The visitor's phone number."),
    "visitor_email": lead_field("The visitor's email address."),
    "location": lead_field("Where the visitor is or where the work is: city, ZIP code, or address."),
    "service_needed": lead_field("The service or help the visitor needs, in one sentence."),
    "urgency": lead_field("How urgent it is: emergency, within days, within weeks, or just researching."),
    "callback_time": lead_field("When the visitor would like to be contacted."),
    "lead_details": lead_field("Other details the visitor gave that a salesperson needs before calling, "
                               "such as the industry guide's details to gather."),
    "qualified": lead_field("Whether the request fits the jobs the business takes, according to its facts: "
                            "yes, no, or unclear, with the reason."),
    "request_summary": lead_field("One or two sentences on what the visitor wanted and what they were told."),
}


# The business details the intake form asks for, as (key, label, hint). They follow the five
# questions every prospect asks (can you help me, do you serve my area, what will it cost, how soon
# can we start, why should I choose you), then the lead rules and limits. The form shows them;
# facts_text() turns the answers into the document the agent always has in its prompt. Answers are
# saved by key, so keep the keys when changing labels; earlier requests keep their answers.
FACT_FIELDS = [
    ("services", "What Products or Services Do You Offer?",
     "Describe your primary products, services, specialties, the customers you serve and the problems you solve."),
    ("top_questions", "What Are the Top 5 Questions Prospective Customers Ask?",
     "Think about the questions potential customers typically ask when they first call or contact your business. "
     "Please provide the questions and how you typically answer them."),
    ("why_choose", "Why Should Customers Choose Your Business?",
     "What sets you apart from your competitors? Share your experience, expertise, qualifications, guarantees, "
     "reputation and competitive advantages."),
    ("objections", "What Are the Most Common Sales Objections?",
     "What concerns or hesitation do prospective customers express before purchasing, and how do you typically "
     "respond?"),
    ("getting_started", "How Does a Customer Begin Doing Business With You?",
     "What action should a prospective customer take to get started? For example, schedule an appointment, "
     "request an estimate, book a consultation, place an order, complete a form or speak with a salesperson. "
     "Include any relevant links or instructions."),
    ("pricing", "What Are Your Prices and Payment Options?",
     "Share pricing, service fees, packages, free estimates, consultations, financing options and payment terms."),
    ("service_area", "Where Do You Provide Services?",
     "Include your locations, service areas, cities, counties, ZIP codes or jurisdictions."),
    ("hours", "What Are Your Hours and Availability?",
     "Include business hours, emergency services, after-hours procedures, appointment availability and typical "
     "response times."),
    ("lead_rules", "What Does Your Ideal Customer or Qualified Lead Look Like?",
     "Describe the types of customers, jobs or sales opportunities you want most, and any inquiries you don't "
     "want to pursue."),
    ("lead_info", "What Information Should We Collect From Prospective Customers?",
     "What does your sales team need to know before following up with a lead? For example, contact information, "
     "service needed, location, project details and timeframe."),
    ("customer_questions", "What Are the Most Common Questions Your Existing Customers Ask?",
     "Include customer service questions, policies, warranties, billing inquiries and requests for assistance."),
    ("values", "How Should Your Answer Agent Represent Your Business?",
     "Describe your company values, personality and preferred communication style."),
    ("never_discuss", "What Should Your Answer Agent Never Say or Do?",
     "Identify restricted topics, information it should never share, promises it should never make and "
     "situations that should be referred to an employee."),
]


def facts_text(facts):
    """Turn form answers like {"pricing": "$49/month"} into a document with one section per
    answer. Empty answers are left out so the agent never sees a blank heading."""
    sections = [f"## {label}\n{facts[key].strip()}" for key, label, _ in FACT_FIELDS if facts.get(key, "").strip()]
    return "\n\n".join(sections)


def set_allowed_domains(agent_id, hostnames):
    """Let the agent's widget run only on these hostnames (plus the admin preview), so other
    websites can't embed it and use your credits. This is a browser-level guard: it stops other
    sites, not someone scripting requests by hand, so keep the usage limits on each agent too."""
    hosts = list(dict.fromkeys([*hostnames, *PREVIEW_HOSTS]))
    call("PATCH", f"/agents/{agent_id}", json={"platform_settings": {"auth": {"allowlist": [{"hostname": h} for h in hosts]}}})


def update_text_doc(doc_id, text):
    """Replace the text of a text document, such as an agent's facts or an industry guide. Agents
    use the new text from their next conversation on, with no rebuild, because they refer to the
    document by ID."""
    call("PATCH", f"/knowledge-base/{doc_id}", json={"content": text})


def industry_doc_name(industry):
    # The system prompt refers to the guide by this name, so keep the "Industry guide:" start.
    return f"Industry guide: {industry}"


def create_industry_doc(industry, text):
    """Upload an approved industry guide once. Every agent in the industry shares it by ID."""
    return call("POST", "/knowledge-base/text", json={"text": text, "name": industry_doc_name(industry)})["id"]


def industry_doc_entry(industry, doc_id):
    # About 10 short answers fit easily in the prompt, so the agent always has them instead of
    # relying on the search finding them.
    return {"type": "text", "id": doc_id, "name": industry_doc_name(industry), "usage_mode": "prompt"}


def add_industry_doc(agent_id, industry, doc_id):
    """Add an industry guide to an agent that was built before the guide was approved.
    A PATCH replaces the whole knowledge base list, so read it first and send it back with the guide."""
    agent = call("GET", f"/agents/{agent_id}")
    knowledge_base = agent["conversation_config"]["agent"]["prompt"].get("knowledge_base") or []
    if any(doc["id"] == doc_id for doc in knowledge_base):
        return
    knowledge_base.append(industry_doc_entry(industry, doc_id))
    call("PATCH", f"/agents/{agent_id}",
         json={"conversation_config": {"agent": {"prompt": {"knowledge_base": knowledge_base}}}})


def delete(path):
    """Delete an agent ("/agents/ID") or a knowledge base document or folder ("/knowledge-base/ID").

    force=true deletes a document even while agents use it, and removes it from them; for a
    folder it also deletes every page in it. Something already gone (404), such as an agent
    deleted in the ElevenLabs dashboard, counts as deleted, so a failed delete can be retried."""
    try:
        response = requests.delete(f"{API}{path}", headers={"xi-api-key": api_key()}, params={"force": "true"},
                                   timeout=60)
    except requests.RequestException as e:
        raise BuildError(f"Couldn't reach ElevenLabs ({e}).")
    if not response.ok and response.status_code != 404:
        raise BuildError(f"DELETE {path} failed ({response.status_code}): {response.text}")


def embed_code(agent_id):
    return (
        f'<elevenlabs-convai agent-id="{agent_id}"></elevenlabs-convai>\n'
        '<script src="https://unpkg.com/@elevenlabs/convai-widget-embed" async type="text/javascript"></script>'
    )


def build(company, website, facts="", files=(), max_pages=200, force=False, demo=False, folder_id=None,
          industry_doc=None, on_progress=print, homepage=None):
    """Build one client's agent from start to finish and return the IDs to save.

    facts: text the client typed in (pricing, hours, values...). Empty means none.
    files: paths of files the client uploaded.
    force: build even if check_site found a problem.
    demo: build a free demo agent, with shorter conversations.
    folder_id: a crawl folder this site already has, such as its demo's. The agent uses it
        instead of crawling the site again.
    industry_doc: the approved guide for the client's industry, from industry_doc_entry().
    on_progress: called with a short message at each step. The command line prints them;
        the web app saves them so the admin page can show how far along a build is.
    homepage: a response already fetched through fetch_public(), supplied by the worker
        so company-name extraction and crawl validation use the same website read.

    Raises BuildError if anything goes wrong."""
    # Check everything that can fail fast before starting a crawl that takes minutes.
    api_key()
    for path in files:
        name = os.path.basename(path)
        if os.path.splitext(name)[1].lower() not in FILE_TYPES:
            raise BuildError(f"{name}: unsupported file type. Use one of: {', '.join(FILE_TYPES)}")
        if not os.path.isfile(path):
            raise BuildError(f"{name}: file not found")
        if os.path.getsize(path) > MAX_FILE_BYTES:
            raise BuildError(f"{name}: larger than the 20 MB limit")
    website, linked, problem = check_site(website, homepage=homepage)
    if problem and not force:
        raise BuildError(problem)
    if problem:
        on_progress("Warning: " + problem)

    if folder_id:
        on_progress("Using the website crawl from this site's demo")
    else:
        folder_id = crawl_website(website, linked, max_pages, on_progress)
    knowledge_base = [{"type": "folder", "id": folder_id, "name": f"{company} website", "usage_mode": "auto"}]

    facts_doc_id = None
    if facts.strip():
        doc = call("POST", "/knowledge-base/text", json={"text": facts, "name": f"{company} facts"})
        facts_doc_id = doc["id"]
        # Client-confirmed facts win over scraped pages, so keep them in the prompt on every turn.
        knowledge_base.append({"type": "text", "id": doc["id"], "name": doc["name"], "usage_mode": "prompt"})

    file_doc_ids = []
    for path in files:
        name = os.path.basename(path)
        on_progress(f"Uploading {name}")
        file_type = FILE_TYPES[os.path.splitext(name)[1].lower()]
        with open(path, "rb") as f:
            doc = call("POST", "/knowledge-base/file", files={"file": (name, f, file_type)}, data={"name": f"{company}: {name}"})
        file_doc_ids.append(doc["id"])
        # Files can be long, so let the agent look up the relevant parts rather than read them all.
        knowledge_base.append({"type": "file", "id": doc["id"], "name": doc["name"], "usage_mode": "auto"})

    if industry_doc:
        knowledge_base.append(industry_doc)

    on_progress("Creating the agent")
    agent_id = create_agent(company, website, knowledge_base, demo=demo)
    on_progress("Done")
    return {"agent_id": agent_id, "folder_id": folder_id, "facts_doc_id": facts_doc_id, "file_doc_ids": file_doc_ids}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--company", required=True)
    parser.add_argument("--website", required=True)
    parser.add_argument("--notes", help="Markdown or text file with facts the client gave you")
    parser.add_argument("--file", action="append", default=[], help="A file to add; repeat for more")
    parser.add_argument("--max-pages", type=int, default=200)
    parser.add_argument("--force", action="store_true", help="Crawl even if the site looks blocked or empty")
    args = parser.parse_args()

    facts = ""
    if args.notes:
        with open(args.notes) as f:
            facts = f.read()
    try:
        result = build(args.company, args.website, facts, args.file, args.max_pages, args.force)
    except BuildError as e:
        sys.exit(f"Error: {e}")

    print(f"\nAgent created: https://elevenlabs.io/app/agents/agents/{result['agent_id']}")
    print("It only runs on localhost for now. Before handing it over, add the client's domain to the")
    print("agent's allowlist (Security tab), or approve it from the admin page, which does that for you.\n")
    print("Embed code for the client's site:\n")
    print(embed_code(result["agent_id"]))


if __name__ == "__main__":
    main()
