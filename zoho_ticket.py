
import os
import html
import re
import logging
import requests

from dotenv import load_dotenv
from zoho_token import refresh_access_token

load_dotenv(override=False)

logger = logging.getLogger(__name__)


# ------------------------------------------
# 1. Format Ticket Description
# ------------------------------------------

def format_ticket_description(description):
    """Format Slack conversation for Zoho Desk."""

    text = (description or "").replace("\r\n", "\n").strip()

    # Remove old conversation headers.
    text = re.sub(
        r"^(Recent Slack Conversation|Slack Thread Conversation)\s*",
        "",
        text,
        flags=re.IGNORECASE
    )

    # Escape HTML content.
    text = html.escape(text)

    # Replace Slack message separators with blank lines.
    text = re.sub(
        r"\n\s*---\s*\n",
        "\n\n",
        text
    )

    return (
        '<div style="font-family:Arial,sans-serif;'
        'font-size:14px;line-height:1.7;">'
        + text.replace("\n", "<br>")
        + "</div>"
    )


# ------------------------------------------
# 2. Create Zoho Desk Ticket Directly
# ------------------------------------------

def create_zoho_ticket(subject, description, email, priority):

    logger.info("ZOHO_TICKET_PROCESS_STARTED")

    # ------------------------------------------
    # 3. Validate Input
    # ------------------------------------------

    email = (email or "").strip().lower()
    subject = (subject or "").strip()
    priority = (priority or "").strip().upper()

    if not email or "@" not in email:
        raise ValueError("Invalid customer email.")

    if not subject:
        raise ValueError("Ticket subject is required.")

    allowed_priorities = {"P1", "P2", "P3", "P4"}

    if priority not in allowed_priorities:
        raise ValueError(
            "Invalid priority. Allowed values: P1, P2, P3, P4"
        )

    logger.info(
        "ZOHO_TICKET_PRIORITY=%s",
        priority
    )

    # ------------------------------------------
    # 4. Refresh OAuth Access Token
    # ------------------------------------------

    access_token = refresh_access_token()

    base_url = os.environ[
        "ZOHO_DESK_API_URL"
    ].rstrip("/")

    if base_url.endswith("/tickets"):
        base_url = base_url[:-len("/tickets")]

    if not base_url.endswith("/api/v1"):
        base_url += "/api/v1"

    ticket_url = f"{base_url}/tickets"

    headers = {
        "Authorization": f"Zoho-oauthtoken {access_token}",
        "orgId": os.environ["ZOHO_ORG_ID"],
        "Content-Type": "application/json",
        "Accept": "application/json"
    }

    # ------------------------------------------
    # 5. Prepare Ticket Payload
    # ------------------------------------------

    # Zoho Desk can use an existing contact by email
    # or create a new contact during ticket creation.
    contact_last_name = email.split("@")[0]

    payload = {
        "subject": subject,
        "description": format_ticket_description(description),
        "departmentId": os.environ["ZOHO_DEPARTMENT_ID"],
        "contact": {
            "lastName": contact_last_name,
            "email": email
        },
        "email": email,
        "channel": "Web",
        "priority": priority,
        "status": "Open"
    }

    logger.info("ZOHO_DIRECT_TICKET_CREATION_STARTED")
    logger.info("ZOHO_TICKET_API_CALL_STARTED")

    # ------------------------------------------
    # 6. Execute Ticket Creation API
    # ------------------------------------------

    try:
        response = requests.post(
            ticket_url,
            headers=headers,
            json=payload,
            timeout=30
        )

        logger.info(
            "ZOHO_TICKET_HTTP_STATUS=%s",
            response.status_code
        )

        # ------------------------------------------
        # 7. Handle Zoho API Errors
        # ------------------------------------------

        if not response.ok:

            logger.error(
                "ZOHO_TICKET_CREATION_FAILED status=%s",
                response.status_code
            )

            logger.error(
                "ZOHO_RESPONSE_CONTENT_TYPE=%s",
                response.headers.get(
                    "Content-Type",
                    "Unavailable"
                )
            )

            logger.error(
                "ZOHO_REQUEST_ID=%s",
                response.headers.get(
                    "X-Request-ID",
                    "Unavailable"
                )
            )

            try:
                error = response.json()

                if isinstance(error, dict):

                    error_code = error.get(
                        "errorCode",
                        error.get("error", "UNKNOWN")
                    )

                    error_message = error.get(
                        "message",
                        "Unavailable"
                    )

                    logger.error(
                        "ZOHO_ERROR_CODE=%s",
                        error_code
                    )

                    logger.error(
                        "ZOHO_ERROR_MESSAGE=%s",
                        error_message
                    )

                else:
                    logger.error(
                        "ZOHO_UNEXPECTED_ERROR_JSON_TYPE=%s",
                        type(error).__name__
                    )

            except ValueError:

                body = response.text.strip()

                logger.error(
                    "ZOHO_NON_JSON_RESPONSE "
                    "status=%s body_length=%s",
                    response.status_code,
                    len(response.content)
                )

                if body == "Internal Server Error":
                    logger.error(
                        "ZOHO_ERROR_DETAIL=Internal Server Error"
                    )
                else:
                    logger.error(
                        "ZOHO_ERROR_DETAIL=Unexpected non-JSON response"
                    )

            return None

        # ------------------------------------------
        # 8. Process Successful API Response
        # ------------------------------------------

        try:
            result = response.json()

        except ValueError:
            logger.error(
                "ZOHO_SUCCESS_RESPONSE_NOT_JSON"
            )
            return None

        if not isinstance(result, dict):
            logger.error(
                "ZOHO_UNEXPECTED_SUCCESS_RESPONSE"
            )
            return None

        ticket_id = result.get("id")
        ticket_number = result.get("ticketNumber")
        contact_id = result.get("contactId")

        if not ticket_id:
            logger.error(
                "ZOHO_TICKET_ID_MISSING_IN_RESPONSE"
            )
            return None

        logger.info(
            "ZOHO_TICKET_CREATED "
            "ticket_id=%s "
            "ticket_number=%s "
            "contact_id=%s "
            "priority=%s",
            ticket_id,
            ticket_number,
            contact_id,
            priority
        )

        return result

    # ------------------------------------------
    # 9. Handle Request Exceptions
    # ------------------------------------------

    except requests.Timeout:

        logger.exception(
            "ZOHO_TICKET_REQUEST_TIMEOUT"
        )

        return None

    except requests.RequestException:

        logger.exception(
            "ZOHO_TICKET_REQUEST_FAILED"
        )

        return None


# ------------------------------------------
# 10. Standalone Test
# ------------------------------------------

if __name__ == "__main__":

    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s: %(message)s"
    )

    result = create_zoho_ticket(
        subject="Slack Zoho Desk Integration Test",
        description=(
            "Testing direct Zoho Desk ticket creation "
            "using the Slack integration."
        ),
        email=os.environ["ZOHO_TEST_EMAIL"],
        priority="P3"
    )

    if result:
        print("\nTicket created successfully!")
        print("Ticket Number:", result.get("ticketNumber"))
        print("Ticket ID:", result.get("id"))
        print("Contact ID:", result.get("contactId"))
        print("Priority:", result.get("priority"))
    else:
        print("\nTicket creation failed.")
