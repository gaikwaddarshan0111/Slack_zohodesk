import os
import re
import logging
import json

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from zoho_ticket import create_zoho_ticket


# ------------------------------------------
# 1. Environment Configuration
# ------------------------------------------

load_dotenv(override=False)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = App(token=os.environ["SLACK_BOT_TOKEN"])

# Use each token only for conversations it is authorized to access.
slack_bot_client = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
slack_user_client = (
    WebClient(token=os.environ["SLACK_USER_TOKEN"])
    if os.getenv("SLACK_USER_TOKEN")
    else None
)


# ------------------------------------------
# External Slack Channel Validation
# ------------------------------------------

def is_external_channel(channel_id):
    """Allow ticket creation only in slack connect channels."""

    if not channel_id:
        logger.warning("CHANNEL_VALIDATION_FAILED missing_channel_id")
        return False

    clients = []

    if slack_user_client is not None:
        clients.append(("user", slack_user_client))

    clients.append(("bot", slack_bot_client))

    for token_type, slack_client in clients:
        try:
            response = slack_client.conversations_info(
                channel=channel_id
            )

            channel = response.get("channel") or {}


            is_external = channel.get("is_ext_shared") is True

            is_conversation_channel = (
                channel.get("is_channel") is True
                or channel.get("is_group") is True
            )

            is_dm = (
                channel.get("is_im") is True
                or channel.get("is_mpim") is True
            )

            allowed = (
                is_external
                and is_conversation_channel
                and not is_dm
            )


            logger.info(
                "CHANNEL_VALIDATION channel=%s token=%s "
                "external=%s allowed=%s",
                channel_id,
                token_type,
                is_external,
                allowed
            )

            return allowed

        except SlackApiError as error:
            logger.warning(
                "CHANNEL_VALIDATION_ERROR channel=%s "
                "token=%s error=%s",
                channel_id,
                token_type,
                error.response.get("error")
            )
    return False


# ------------------------------------------
# 2. Build Description from Slack Conversation
# ------------------------------------------

MAX_DESCRIPTION_LENGTH = 2999
MAX_REPLIES = 10
MAX_CHAT_MESSAGES = 10


# ------------------------------------------
# Slack User Mention Resolver
# ------------------------------------------

slack_user_cache = {}

def resolve_slack_mentions(text):
    """Replace Slack user mentions with readable display names."""

    if not text:
        return ""

    def replace_user(match):
        user_id = match.group(1)

        if user_id in slack_user_cache:
            return "@" + slack_user_cache[user_id]

        clients = [slack_bot_client]

        if slack_user_client is not None:
            clients.append(slack_user_client)

        for client in clients:
            try:
                result = client.users_info(user=user_id)
                user = result.get("user") or {}
                profile = user.get("profile") or {}

                name = (
                    profile.get("display_name")
                    or profile.get("real_name")
                    or user.get("real_name")
                    or user.get("name")
                )

                if name:
                    slack_user_cache[user_id] = name
                    return "@" + name

            except SlackApiError as error:
                logger.warning(
                    "MENTION_RESOLUTION_FAILED user=%s error=%s",
                    user_id,
                    error.response.get("error"),
                )

        return match.group(0)

    return re.sub(
        r"<@([A-Z0-9]+)(?:\|[^>]+)?>",
        replace_user,
        text,
    )





def get_slack_thread_description(body):
    """Build a ticket description from authorized Slack conversation context.

    Try the User OAuth Token first, followed by the Bot OAuth Token.
    Neither token can read private conversations it is not permitted to see.
    In that case, use the selected message provided in the shortcut payload.
    """
    channel = body.get("channel") or {}
    selected = body.get("message") or {}
    channel_id = channel.get("id")
    selected_ts = selected.get("ts")
    selected_text = (selected.get("text") or "").strip()
    parent_ts = selected.get("thread_ts") or selected_ts

    is_thread = (
        parent_ts != selected_ts
        or int(selected.get("reply_count") or 0) > 0
    )

    def selected_fallback(reason):
        logger.warning(
            "SLACK_SELECTED_MESSAGE_FALLBACK reason=%s channel=%s "
            "selected_text_length=%s",
            reason, channel_id, len(selected_text),
        )
        warning = (
            "[Full Slack conversation unavailable. Only the selected "
            "message is included. Review before submitting.]"
        )
        content = resolve_slack_mentions(selected_text) or (
            "[No text in selected Slack message. "
            "Please enter the issue details manually.]"
        )
        return (warning + "\n\n" + content)[:MAX_DESCRIPTION_LENGTH]

    if not channel_id or not selected_ts:
        return selected_fallback("missing_shortcut_context")

    def get_thread(client, ts):
        """Retrieve parent and replies, up to 100 messages."""
        messages = []
        cursor = None
        while len(messages) < 100:
            params = {
                "channel": channel_id,
                "ts": ts,
                "limit": min(100, 100 - len(messages)),
            }
            if cursor:
                params["cursor"] = cursor
            response = client.conversations_replies(**params)
            page = response.get("messages", [])
            messages.extend(page)
            cursor = (
                response.get("response_metadata") or {}
            ).get("next_cursor")
            if not cursor or not page:
                break
        return messages, bool(cursor)

    def retrieve_with(client, label):
        if is_thread:
            return get_thread(client, parent_ts)

        # Shortcut payloads may omit reply_count for parent messages.
        # A failure here must NOT stop us from trying channel/DM history.
        try:
            thread_messages, truncated = get_thread(client, selected_ts)
            if len(thread_messages) > 1:
                return thread_messages, truncated
        except SlackApiError as error:
            logger.info(
                "SLACK_THREAD_PROBE_FAILED token=%s error=%s",
                label, error.response.get("error"),
            )

        result = client.conversations_history(
            channel=channel_id,
            latest=selected_ts,
            inclusive=True,
            limit=MAX_CHAT_MESSAGES,
        )
        return result.get("messages", []), bool(result.get("has_more"))

    def format_description(messages, truncated):
        unique = {}
        for msg in messages:
            ts = msg.get("ts")
            if ts:
                unique[str(ts)] = msg

        # Always retain the message on which the employee clicked.
        if selected_text and str(selected_ts) not in unique:
            unique[str(selected_ts)] = selected

        ordered = sorted(
            unique.values(),
            key=lambda item: float(item.get("ts") or 0),
        )
        parts = [
            resolve_slack_mentions(
                 (msg.get("text") or "").strip()
            )
            for msg in ordered
            if (msg.get("text") or "").strip()
        ]
        if not parts:
            return ""

        result = "\n\n---\n\n".join(parts)
        suffix = "\n\n[Conversation truncated; review before submitting.]"
        if len(result) > MAX_DESCRIPTION_LENGTH or truncated:
            return result[:MAX_DESCRIPTION_LENGTH - len(suffix)] + suffix
        return result

    clients = []
    if slack_user_client is not None:
        clients.append(("user", slack_user_client))
    clients.append(("bot", slack_bot_client))

    for label, client in clients:
        try:
            messages, truncated = retrieve_with(client, label)
            description = format_description(messages, truncated)
            if description:
                logger.info(
                    "SLACK_RETRIEVAL_SUCCESS token=%s channel=%s "
                    "messages=%s chars=%s",
                    label, channel_id, len(messages), len(description),
                )
                return description
        except SlackApiError as error:
            logger.warning(
                "SLACK_RETRIEVAL_DENIED token=%s channel=%s error=%s",
                label, channel_id, error.response.get("error"),
            )
        except Exception:
            logger.exception(
                "SLACK_RETRIEVAL_ERROR token=%s channel=%s",
                label, channel_id,
            )

    return selected_fallback("no_authorized_history_access")


# ------------------------------------------
# 3. Slack Ticket Modal Builder
# ------------------------------------------

def build_ticket_modal(description=""):
    """Build the redesigned, Slack-native ticket creation form."""
    description_element = {
        "type": "plain_text_input",
        "action_id": "description",
        "multiline": True,
        "max_length": MAX_DESCRIPTION_LENGTH,
        "placeholder": {
            "type": "plain_text",
            "text": "Enter or review the issue description"
        }
    }
    if description:
        description_element["initial_value"] = description[:MAX_DESCRIPTION_LENGTH]

    return {
        "type": "modal",
        "callback_id": "ticket_modal",
        "title": {"type": "plain_text", "text": "Create Support Ticket"},
        "submit": {"type": "plain_text", "text": "Create Ticket"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        ":ticket: *Zoho Desk Support*\n"
                        "Create a support ticket from this Slack conversation."
                    )
                }
            },
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": (
                        ":information_source: *Conversation auto-filled.* "
                        "Review and edit the details before creating the ticket."
                    )
                }]
            },
            {"type": "divider"},
            {
                "type": "input",
                "block_id": "subject_block",
                "label": {"type": "plain_text", "text": "Ticket Subject"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "subject",
                    "max_length": 200,
                    "placeholder": {
                        "type": "plain_text",
                        "text": "e.g. SMS History not visible in Zoho CRM"
                    }
                }
            },
            {
                "type": "input",
                "block_id": "description_block",
                "label": {"type": "plain_text", "text": "Conversation Description"},
                "hint": {
                    "type": "plain_text",
                    "text": "Auto-filled from Slack. Editable before submission."
                },
                "element": description_element
            },
            {"type": "divider"},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Ticket Details*"}
            },
            {
                "type": "input",
                "block_id": "email_block",
                "label": {"type": "plain_text", "text": "Customer Email"},
                "element": {
                    "type": "email_text_input",
                    "action_id": "email",
                    "placeholder": {
                        "type": "plain_text",
                        "text": "customer@example.com"
                    }
                }
            },
            {
                "type": "input",
                "block_id": "priority_block",
                "label": {"type": "plain_text", "text": "Ticket Priority"},
                "element": {
                    "type": "static_select",
                    "action_id": "priority",
                    "placeholder": {
                        "type": "plain_text",
                        "text": "Select ticket priority"
                    },
                    "initial_option": {
                        "text": {"type": "plain_text", "text": "P3"},
                        "value": "P3"
                    },
                    "options": [
                        {
                            "text": {"type": "plain_text", "text": priority},
                            "value": priority
                        }
                        for priority in ["P1", "P2", "P3", "P4"]
                    ]
                }
            },
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": ":office: *Department:* Ayon (configured in Zoho Desk)"
                }]
            },
            {"type": "divider"},
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": (
                        ":lock: Remove unrelated or sensitive content "
                        "from the description before submitting."
                    )
                }]
            }
        ]
    }


# ------------------------------------------
# 4. Loading / Result Modal
# ------------------------------------------

def build_status_modal(title, message):

    return {
        "type": "modal",

        "title": {
            "type": "plain_text",
            "text": title
        },

        "close": {
            "type": "plain_text",
            "text": "Close"
        },

        "blocks": [
            {
                "type": "section",

                "text": {
                    "type": "mrkdwn",
                    "text": message
                }
            }
        ]
    }


# ------------------------------------------
# 5. Slack Message Shortcut
# ------------------------------------------

@app.shortcut("create_zoho_ticket")
def create_ticket(ack, body, client):

    # Acknowledge Slack immediately
    ack()

    selected = body.get("message") or {}
    channel = body.get("channel") or {}

    channel_id = channel.get("id")

    # Restrict ticket creation to external channels
    if not is_external_channel(channel_id):

        logger.warning(
            "TICKET_CREATION_BLOCKED channel=%s",
            channel_id
        )

        try:
            client.views_open(
                trigger_id=body["trigger_id"],
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket Creation Restricted*\n\n"
                        "Zoho Desk tickets can only be created "
                        "from external Slack Connect channels.\n\n"
                        "Internal channels and direct messages "
                        "are not supported."
                    )
                )
            )

        except SlackApiError:
            logger.exception("Unable to display restriction modal")

        return


    logger.warning(
        "DM_SHORTCUT_DEBUG channel_id=%s channel_name=%s "
        "message_present=%s message_ts=%s thread_ts=%s "
         "text_length=%s user_id=%s",
        channel.get("id"),
        channel.get("name"),
        bool(selected),
        selected.get("ts"),
        selected.get("thread_ts"),
        len(selected.get("text") or ""),
        body.get("user", {}).get("id"),

    )

    try:

        # First open a loading modal
        loading_view = build_status_modal(
            title="Zoho Desk Ticket",
            message=(
                "Fetching Slack conversation..."
            )
        )

        opened = client.views_open(
            trigger_id=body["trigger_id"],
            view=loading_view
        )

        view_id = opened["view"]["id"]

        logger.info(
            "Slack ticket modal opened."
        )

        # Fetch the original message and replies
        description = (
            get_slack_thread_description(body)
        )

        logger.info(
            "Conversation description retrieved. "
            "Length: %s characters",
            len(description)
        )

        # Create final form with description
        ticket_view = build_ticket_modal(
            description=description
        )

        ticket_view["private_metadata"] = json.dumps({
            "channel_id": channel_id
        })

        # Replace loading modal with ticket form
        response = client.views_update(
            view_id=view_id,
            view=ticket_view
        )

        logger.info(
            "Modal update successful: %s",
            response["ok"]
        )

        # Verify description in Slack response
        for block in response["view"]["blocks"]:

            if (
                block.get("block_id")
                == "description_block"
            ):

                populated_value = (
                    block["element"].get(
                        "initial_value", ""
                    )
                )

                logger.info(
                    "Prefilled description length: %s",
                    len(populated_value)
                )

                break

        logger.info(
            "Ticket form displayed successfully."
        )

    except SlackApiError as error:

        logger.error(
            "Slack shortcut API error: %s",
            error.response.get("error")
        )

    except Exception:

        logger.exception(
            "Unexpected shortcut error"
        )


# ------------------------------------------
# 6. Handle Ticket Form Submission
# ------------------------------------------

@app.view("ticket_modal")
def handle_ticket_submission(
    ack,
    body,
    view,
    client
):

    logger.info(
        "Slack ticket form submitted."
    )

    values = view["state"]["values"]

    subject = (
        values["subject_block"]
        ["subject"]["value"]
    )

    description = (
        values["description_block"]
        ["description"]["value"]
    )

    email = (
        values["email_block"]
        ["email"]["value"]
    )

    priority = (
        values["priority_block"]
        ["priority"]["selected_option"]["value"]
    )

    # Keep modal open with processing status
    ack(
        response_action="update",
        view=build_status_modal(
            title="Creating Ticket",
            message=(
                "Creating your "
                "Zoho Desk ticket..."
            )
        )
    )

    logger.info(
        "Processing ticket request from Slack."
    )


    # Revalidate original Slack channel before ticket creation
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

        try:
            client.views_update(
                view_id=view["id"],
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket creation blocked.*\n\n"
                        "Tickets can only be created from "
                        "external Slack Connect channels."
                    )
                )
            )

        except SlackApiError:
            logger.exception(
                "Failed to show submission restriction"
            )

        return


    try:


        # FINAL SECURITY CHECK BEFORE ZOHO API CALL
        logger.warning(
            "FINAL_CHANNEL_CHECK channel_id=%s",
            channel_id
        )

        if not is_external_channel(channel_id):
            logger.error(
                "SECURITY_BLOCK: Internal channel attempted "
                "ticket creation. channel_id=%s",
                channel_id
            )

            message = (
                ":no_entry: *Ticket Creation Blocked*\n\n"
                "Zoho Desk tickets can only be created "
                "from external Slack Connect channels."
            )

        else:
            logger.info(
                "EXTERNAL_CHANNEL_VERIFIED channel_id=%s",
                channel_id
            )

            result = create_zoho_ticket(
                subject=subject,
                description=description,
                email=email,
                priority=priority
            )

        if result:

            ticket_number = result.get(
                "ticketNumber", "N/A"
            )

            ticket_id = result.get(
                "id", "N/A"
            )

            ticket_url = result.get(
                "webUrl"
            )

            message = (
                "*Ticket created successfully!*\n\n"
                f"*Ticket Number:* {ticket_number}\n"
                f"*Ticket ID:* {ticket_id}\n"
                f"*Priority:* {priority}"
            )

            if ticket_url:
                message += (
                    f"\n\n<{ticket_url}|Open in Zoho Desk>"
                )

            logger.info(
                "Zoho Desk ticket created: %s",
                ticket_number
            )

        else:

            message = (
                ":warning: *Ticket creation failed.*\n"
                "Check the Python terminal for "
                "the Zoho Desk API error."
            )

    except Exception:

        logger.exception(
            "Zoho Desk ticket creation error"
        )

        message = (
            ":warning: *Unable to create ticket.*\n"
            "Please check the application logs."
        )

    # Display final result in Slack
    try:

        response = client.views_update(
            view_id=view["id"],
            view=build_status_modal(
                title="Zoho Desk Result",
                message=message
            )
        )

        logger.info(
            "Ticket result modal updated: %s",
            response["ok"]
        )

    except SlackApiError as error:

        logger.error(
            "Result modal update failed: %s",
            error.response.get("error")
        )


# ------------------------------------------
# 7. Start Slack Bot
# ------------------------------------------

if __name__ == "__main__":

    print("Slack Zoho Desk Bot is running...")

    SocketModeHandler(
        app,
        os.environ["SLACK_APP_TOKEN"]
    ).start()
