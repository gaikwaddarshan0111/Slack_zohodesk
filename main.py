
import os
import sys
import time
import logging
import json
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from slack_bolt import App
from slack_bolt.adapter.fastapi import SlackRequestHandler

# ------------------------------------------
# 1. Environment Configuration
# ------------------------------------------

load_dotenv(dotenv_path=".env", override=True)

sys.path.insert(
    0,
    os.path.dirname(os.path.abspath(__file__))
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ------------------------------------------
# 2. Import Existing Bot Functions
# ------------------------------------------

from bot import (
    get_slack_thread_description,
    build_ticket_modal,
    build_status_modal,
    create_zoho_ticket,
    is_external_channel,
)

# ------------------------------------------
# 3. Initialize Slack Bolt
# ------------------------------------------

bolt_app = App(
    token=os.environ["SLACK_BOT_TOKEN"],
    signing_secret=os.environ["SLACK_SIGNING_SECRET"],
    process_before_response=True,
)

# ------------------------------------------
# 4. Helper: Mask Email for Logging
# ------------------------------------------

def mask_email(email):
    """Hide part of the email in Vercel logs."""

    if not email or "@" not in email:
        return "[invalid email]"

    username, domain = email.rsplit("@", 1)

    masked_name = (
        username[:2] + "***"
        if len(username) > 2
        else "***"
    )

    return f"{masked_name}@{domain}"


# ------------------------------------------
# 5. Slack Request Logging
# ------------------------------------------

@bolt_app.middleware
def log_slack_interaction(body, logger, next):
    logger.info(
        "SLACK_INTERACTION type=%s callback_id=%s",
        body.get("type"),
        body.get("callback_id")
        or body.get("view", {}).get("callback_id"),
    )
    next()


# ------------------------------------------
# 6. Slack Message Shortcut
# ------------------------------------------


def handle_shortcut(ack, body, client, logger):
    logger.info("SHORTCUT_HANDLER_STARTED")

    ack()
    logger.info("SHORTCUT_ACK_CALLED")

    channel_id = (body.get("channel") or {}).get("id")

    try:
        # Allow only external Slack Connect channels
        if not is_external_channel(channel_id):
            logger.warning(
                "INTERNAL_CHANNEL_BLOCKED channel=%s",
                channel_id
            )

            client.views_open(
                trigger_id=body["trigger_id"],
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket Creation Restricted*\n\n"
                        "Zoho Desk tickets can only be created "
                        "from external Slack Connect channels."
                    )
                )
            )
            return

        logger.info(
            "EXTERNAL_CHANNEL_ALLOWED channel=%s",
            channel_id
        )

        logger.info("FETCHING_SLACK_CONVERSATION")

        description = get_slack_thread_description(body)

        if not description:
            description = (
                (body.get("message") or {}).get("text")
                or "No Slack conversation available."
            )

        logger.info(
            "CONVERSATION_FETCHED length=%s",
            len(description)
        )

        # Preserve originating channel for submission validation
        ticket_view = build_ticket_modal(
            description=description
        )

        ticket_view["private_metadata"] = json.dumps({
            "channel_id": channel_id
        })

        result = client.views_open(
            trigger_id=body["trigger_id"],
            view=ticket_view
        )

        logger.info(
            "TICKET_MODAL_OPEN_SUCCESS: %s",
            result.get("ok")
        )

    except Exception:
        logger.exception("SHORTCUT_HANDLER_FAILED")


bolt_app.shortcut("create_zoho_ticket")(
    handle_shortcut
)



# ------------------------------------------
# 6A. Slack Slash Command
# ------------------------------------------

def handle_slash_command(ack, body, client, logger):
    ack()

    channel_id = body.get("channel_id")

    logger.info(
        "SLASH_COMMAND_STARTED channel=%s",
        channel_id
    )

    try:
        # Open immediately to avoid trigger_id expiration
        result = client.views_open(
            trigger_id=body["trigger_id"],
            view=build_status_modal(
                title="Loading Conversation",
                message=":hourglass_flowing_sand: Retrieving Slack conversation..."
            )
        )

        view_id = result["view"]["id"]

        # Preserve existing external channel restriction
        if not channel_id or not is_external_channel(channel_id):
            client.views_update(
                view_id=view_id,
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket Creation Restricted*\n\n"
                        "Zoho Desk tickets can only be created "
                        "from external Slack Connect channels."
                    )
                )
            )
            return

        # Normalize slash command payload
        conversation_body = {
            "channel": {"id": channel_id},
            "message": {}
        }

        # Reuse existing conversation retrieval logic
        description = get_slack_thread_description(
            conversation_body
        )

        if not description:
            description = "No Slack conversation available."

        # Reuse existing ticket modal
        ticket_view = build_ticket_modal(
            description=description
        )

        ticket_view["private_metadata"] = json.dumps({
            "channel_id": channel_id
        })

        client.views_update(
            view_id=view_id,
            view=ticket_view
        )

        logger.info(
            "SLASH_COMMAND_MODAL_SUCCESS channel=%s",
            channel_id
        )

    except Exception:
        logger.exception("SLASH_COMMAND_HANDLER_FAILED")


bolt_app.command("/createticket")(
    handle_slash_command
)


# ------------------------------------------
# 7. Ticket Submission
# ------------------------------------------

def handle_ticket_submission(ack, view, logger):
    started = time.monotonic()

    logger.info("TICKET_SUBMISSION_STARTED")


    # Revalidate the original Slack channel
    try:
        metadata = json.loads(
            view.get("private_metadata") or "{}"
        )
        channel_id = metadata.get("channel_id")

    except (ValueError, TypeError):
        channel_id = None

    if not is_external_channel(channel_id):
        logger.warning(
            "TICKET_SUBMISSION_BLOCKED channel=%s",
            channel_id
        )

        ack(
            response_action="update",
            view=build_status_modal(
                title="Access Restricted",
                message=(
                    ":no_entry: *Ticket Creation Blocked*\n\n"
                    "Ticket creation is allowed only "
                    "from external Slack Connect channels."
                )
            )
        )
        return

    logger.info(
        "TICKET_SUBMISSION_CHANNEL_VERIFIED channel=%s",
        channel_id
    )


    message = (
        ":warning: Unable to create ticket. "
        "Please check the application logs."
    )

    try:
        values = view["state"]["values"]

        # ----------------------------------
        # Extract Ticket Subject
        # ----------------------------------

        subject = (
            values["subject_block"]["subject"]["value"]
            or ""
        ).strip()

        # ----------------------------------
        # Extract Description
        # ----------------------------------

        description = (
            values["description_block"]["description"]["value"]
            or ""
        ).strip()

        # ----------------------------------
        # Extract Customer Email
        # ----------------------------------

        email = (
            values["email_block"]["email"]["value"]
            or ""
        ).strip()

        logger.info(
            "FORM_EMAIL_RECEIVED: %s",
            mask_email(email),
        )

        # Ensure an email was entered.
        if not email or "@" not in email:
            raise ValueError(
                "Customer email is missing or invalid."
            )

        # ----------------------------------
        # Extract Priority (P1-P4)
        # ----------------------------------

        priority = "P3"

        logger.info(
            "TICKET_DETAILS_CAPTURED "
            "subject_length=%s "
            "description_length=%s "
            "priority=%s",
            len(subject),
            len(description),
            priority,
        )

        # ----------------------------------
        # Verify Email Before Zoho API
        # ----------------------------------

        logger.info(
            "ZOHO_API_EMAIL_ARGUMENT: %s",
            mask_email(email),
        )

        logger.info("ZOHO_API_CALL_STARTED")

        # ----------------------------------
        # Create Zoho Desk Ticket
        # ----------------------------------

        result = create_zoho_ticket(
            subject=subject,
            description=description,
            email=email,
            priority=priority,
        )

        logger.info(
            "ZOHO_API_CALL_FINISHED success=%s",
            bool(result),
        )

        # ----------------------------------
        # Handle Successful Creation
        # ----------------------------------

        if result:
            ticket_number = result.get(
                "ticketNumber", "N/A"
            )

            ticket_id = result.get(
                "id", "N/A"
            )

            ticket_url = result.get("webUrl")

            contact_id = result.get("contactId")

            logger.info(
                "ZOHO_TICKET_CREATED ticket_id=%s "
                "contact_id=%s",
                ticket_id,
                contact_id,
            )

            message = (
                ":white_check_mark: *Ticket Created Successfully!*\n\n"
                f"*Ticket Number:* {ticket_number}\n"
                f"*Ticket ID:* {ticket_id}\n"
                f"*Priority:* {priority}"
                )

            if ticket_url:
                message += (
                    f"\n\n<{ticket_url}|Open in Zoho Desk>"
                )

        # ----------------------------------
        # Handle Failed Creation
        # ----------------------------------

        else:
            logger.error(
                "ZOHO_TICKET_CREATION_FAILED"
            )

            message = (
                ":warning: Zoho Desk did not confirm "
                "ticket creation. Please check the logs "
                "and Zoho Desk before retrying."
            )

    except ValueError as error:
        logger.warning(
            "TICKET_VALIDATION_FAILED: %s",
            error,
        )

        message = (
            ":warning: Invalid ticket details. "
            "Please verify the customer email."
        )

    except Exception:
        logger.exception(
            "ZOHO_TICKET_SUBMISSION_ERROR"
        )

    finally:
        elapsed = time.monotonic() - started

        logger.info(
            "TICKET_PROCESSING_DURATION_SECONDS=%.3f",
            elapsed,
        )

        # This remains a synchronous diagnostic
        # implementation. Slack requires a response
        # within approximately 3 seconds.
        ack(
            response_action="update",
            view=build_status_modal(
                title=":🎖️Zoho Desk Result",
                message=message,
            ),
        )

        logger.info(
            "TICKET_SUBMISSION_ACK_SENT"
        )


bolt_app.view("ticket_modal")(
    handle_ticket_submission
)


# ------------------------------------------
# 8. FastAPI Application
# ------------------------------------------

app = FastAPI()

handler = SlackRequestHandler(bolt_app)


# ------------------------------------------
# 9. Slack HTTP Endpoint
# ------------------------------------------

@app.post("/slack/events")
async def slack_events(req: Request):
    logger.info("SLACK_HTTP_REQUEST_RECEIVED")

    try:
        response = await handler.handle(req)

        logger.info(
            "SLACK_HTTP_RESPONSE status=%s",
            response.status_code,
        )

        return response

    except Exception:
        logger.exception(
            "SLACK_HTTP_HANDLER_FAILED"
        )
        raise


# ------------------------------------------
# 10. Health Endpoint
# ------------------------------------------

@app.get("/")
async def health():
    return {
        "status": (
            "Slack Zoho Desk Bot is running on Vercel"
        )
    }
