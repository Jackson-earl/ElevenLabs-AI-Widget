"""Talk to Keap: check that a visitor has paid for a trial, and sync saved intake contacts.

This app never sees card numbers or starts billing. People enter their card on Keap's order
form, and the intake form only asks Keap whether the purchase went through.

Set KEAP_API_KEY in the server environment or the repository's .env file. The key needs
access to contacts and subscriptions.
To require a card before the intake form, set KEAP_ORDER_FORM_URL to the order form's address
and KEAP_SUBSCRIPTION_PLAN_ID to the trial's subscription plan. Without the order form URL,
the intake form stays open to everyone.
Optionally set KEAP_TRIAL_TAG_ID to apply an existing campaign-trigger tag.
Applying this tag can immediately send emails from a published Keap campaign.
Retry one saved intake with `python backend/keap.py --request-id 123`, or
all pending contact/tag syncs with `python backend/keap.py --pending`.
"""

import argparse
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

import db

CONTACTS_URL = "https://api.infusionsoft.com/crm/rest/v2/contacts"
SUBSCRIPTIONS_URL = "https://api.infusionsoft.com/crm/rest/v2/subscriptions"


class KeapError(Exception):
    """A safe-to-display synchronization error, without API keys or contact data."""


def keap_get(url, params):
    """GET a Keap API address and return its JSON object, or raise KeapError."""
    key = os.environ.get("KEAP_API_KEY", "").strip()
    if not key:
        raise KeapError("Set KEAP_API_KEY before checking payments.")
    try:
        response = requests.get(url, params=params, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                                timeout=(5, 15), allow_redirects=False)
        if response.status_code != 200:
            raise KeapError(f"Keap returned HTTP {response.status_code}. Check the API key's access to contacts and subscriptions.")
        result = response.json()
    except requests.RequestException:
        raise KeapError("Keap could not be reached.") from None
    except ValueError:
        raise KeapError("Keap returned an invalid response.") from None
    if not isinstance(result, dict):
        raise KeapError("Keap returned an invalid response.")
    return result


def paid_subscription(contact_id):
    """The ID of this contact's active trial subscription (KEAP_SUBSCRIPTION_PLAN_ID), or None.

    Keap creates the subscription when the order form's purchase goes through, card included,
    so an active one means this person has started a paid trial."""
    plan = os.environ.get("KEAP_SUBSCRIPTION_PLAN_ID", "").strip()
    if not plan:
        raise KeapError("Set KEAP_SUBSCRIPTION_PLAN_ID before checking payments.")
    result = keap_get(SUBSCRIPTIONS_URL, {"filter": f"contact_id=={contact_id};subscription_plan_id=={plan}",
                                          "page_size": 100})
    subscriptions = result.get("subscriptions")
    if not isinstance(subscriptions, list):
        raise KeapError("Keap returned no subscription list.")
    for s in subscriptions:
        # Check the fields again rather than trusting the filter, so a filter Keap ignored
        # can't accept another contact's subscription or another product.
        if (isinstance(s, dict) and s.get("active") is True and s.get("id")
                and str(s.get("contact_id")) == contact_id and str(s.get("subscription_plan_id")) == plan):
            return str(s["id"])
    return None


def order_contact(order_id):
    """The ID of the contact who placed this order. Keap's order forms send buyers back with
    only ?orderId=..., not the contact ID."""
    result = keap_get(f"https://api.infusionsoft.com/crm/rest/v2/orders/{order_id}", {})
    contact = result.get("contact")
    contact_id = contact.get("id") if isinstance(contact, dict) else result.get("contact_id")
    if not isinstance(contact_id, (str, int)) or isinstance(contact_id, bool) or not str(contact_id).isdigit():
        raise KeapError("Keap returned no contact for this order.")
    return str(contact_id)


def contact_emails(contact_id):
    """The contact's email addresses in Keap, in lower case."""
    result = keap_get(f"{CONTACTS_URL}/{contact_id}", {"fields": "email_addresses"})
    return {e["email"].strip().lower() for e in result.get("email_addresses") or []
            if isinstance(e, dict) and isinstance(e.get("email"), str)}


def sync_contact(request_id):
    """Create/update by email, save Keap's ID, and leave failed submissions retryable.

    Already-synced requests are skipped. Keap's duplicate check also covers retries
    after a timeout where Keap may have saved the contact but we missed its response.
    This is contact synchronization, not email verification or trial enrollment.
    """
    intake = db.get_request(request_id)
    if intake is None:
        raise KeapError("No intake with that request ID.")
    if intake["kind"] != "client":
        raise KeapError("Demo requests are not synced to Keap.")
    if intake["keap_contact_id"]:
        return intake["keap_contact_id"]

    try:
        key = os.environ.get("KEAP_API_KEY", "").strip()
        if not key:
            raise KeapError("Set KEAP_API_KEY before syncing contacts.")
        if not all(intake[field] for field in ("first_name", "last_name", "phone")):
            raise KeapError("This intake is missing first name, last name, or phone.")

        payload = {
            "given_name": intake["first_name"],
            "family_name": intake["last_name"],
            "email_addresses": [{"email": intake["contact_email"], "field": "EMAIL1"}],
            "phone_numbers": [{"number": intake["phone"], "field": "PHONE1", "type": "Work"}],
            "company": {"company_name": intake["company"]},
        }
        # Do not set opt_in_reason: submitting an intake is not marketing consent.
        try:
            response = requests.post(
                CONTACTS_URL,
                params={"duplicate_option": "Email"},
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                json=payload,
                timeout=(5, 15),
                allow_redirects=False,
            )
        except requests.RequestException:
            raise KeapError("Keap could not be reached. The saved intake can be retried.") from None
        if response.status_code not in (200, 201):
            # Provider bodies can contain personal information; do not persist or log them.
            raise KeapError(f"Keap returned HTTP {response.status_code}. Check the API access and contact fields before retrying.")
        try:
            result = response.json()
        except ValueError:
            raise KeapError("Keap returned an invalid response. Retry the saved intake.") from None
        contact_id = result.get("id") if isinstance(result, dict) else None
        if not isinstance(contact_id, (str, int)) or isinstance(contact_id, bool) or not str(contact_id).strip():
            raise KeapError("Keap returned no contact ID. Retry the saved intake.")
    except KeapError as error:
        db.update(request_id, keap_sync_error=str(error))
        raise

    db.update(request_id, keap_contact_id=str(contact_id), keap_sync_error=None)
    return str(contact_id)


def apply_trial_tag(contact_id, tag_id, key):
    """Check membership before applying, and verify it afterwards.

    Tag application is a batch API: HTTP 200 alone does not prove this contact
    was tagged. Reading membership also recovers an earlier timed-out write
    without deliberately reapplying the tag and restarting a campaign.
    """
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

    def has_tag():
        response = requests.get(
            f"{CONTACTS_URL}/{contact_id}", params={"fields": "tag_ids"},
            headers=headers, timeout=(5, 15), allow_redirects=False,
        )
        if response.status_code != 200:
            raise KeapError(f"Keap tag verification returned HTTP {response.status_code}. Retry the saved intake.")
        result = response.json()
        tags = result.get("tag_ids") if isinstance(result, dict) else None
        if not isinstance(tags, list):
            raise KeapError("Keap returned no tag list. Cannot safely confirm campaign tagging.")
        return tag_id in [str(tag) for tag in tags]

    try:
        if has_tag():
            return
        response = requests.post(
            f"https://api.infusionsoft.com/crm/rest/v2/tags/{tag_id}/contacts:applyTags",
            json={"contact_ids": [contact_id]}, headers=headers,
            timeout=(5, 15), allow_redirects=False,
        )
        if response.status_code != 200:
            raise KeapError(f"Keap tag application returned HTTP {response.status_code}. Retry the saved intake.")
        if not has_tag():
            raise KeapError("Keap has not confirmed the tag on this contact. Retry the saved intake.")
    except requests.RequestException:
        raise KeapError("Keap tag sync could not be completed. Retry the saved intake to check its status.") from None
    except ValueError:
        raise KeapError("Keap returned an invalid tag response. Retry the saved intake.") from None


def sync_request(request_id):
    """Sync the contact, then optionally apply the configured tag once per intake.

    Contact and tag progress are stored separately so a failed tag attempt can
    resume without creating/updating the contact again. Dates are not populated.
    """
    try:
        tag_id = os.environ.get("KEAP_TRIAL_TAG_ID", "").strip()
        if tag_id and (not tag_id.isascii() or not tag_id.isdigit() or int(tag_id) < 1):
            raise KeapError("KEAP_TRIAL_TAG_ID must be a positive numeric tag ID.")
        tag_id = str(int(tag_id)) if tag_id else ""
        contact_id = sync_contact(request_id)
        if tag_id and db.get_request(request_id)["keap_tag_id"] != tag_id:
            key = os.environ.get("KEAP_API_KEY", "").strip()
            if not key:
                raise KeapError("Set KEAP_API_KEY before syncing tags.")
            apply_trial_tag(contact_id, tag_id, key)
            db.update(request_id, keap_tag_id=tag_id)
        db.update(request_id, keap_sync_error=None)
        return contact_id
    except KeapError as error:
        if db.get_request(request_id) is not None:
            db.update(request_id, keap_sync_error=str(error))
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--request-id", type=int, help="Sync one saved client intake")
    target.add_argument("--pending", action="store_true", help="Sync pending client contacts and configured tags")
    args = parser.parse_args()
    if not os.environ.get("KEAP_API_KEY", "").strip():
        parser.error("Set KEAP_API_KEY in the server environment or .env first.")
    tag_id = os.environ.get("KEAP_TRIAL_TAG_ID", "").strip()
    if tag_id and (not tag_id.isascii() or not tag_id.isdigit() or int(tag_id) < 1):
        parser.error("KEAP_TRIAL_TAG_ID must be a positive numeric tag ID.")
    tag_id = str(int(tag_id)) if tag_id else ""
    if args.pending:
        ids = [r["id"] for r in db.list_requests()
               if r["kind"] == "client"
               and (not r["keap_contact_id"] or (tag_id and r["keap_tag_id"] != tag_id))
               and (r["keap_contact_id"] or all(r[field] for field in ("first_name", "last_name", "phone")))]
    else:
        ids = [args.request_id]
    failures = 0
    for request_id in ids:
        try:
            contact_id = sync_request(request_id)
            print(f"Request {request_id}: synced to Keap contact {contact_id}.")
            if tag_id:
                print(f"Request {request_id}: tag {tag_id} confirmed (campaign execution depends on Keap setup).")
        except KeapError as error:
            failures += 1
            print(f"Request {request_id}: {error}")
    print(f"{len(ids) - failures} synced, {failures} failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
