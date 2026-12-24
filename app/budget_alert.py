"""Email the site owner when AI spending nears the monthly budget.

app/ai_limits.py decides when to send, at most once a month across workers.
To check the email settings, send yourself a test: python -m app.budget_alert
"""

import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from threading import Thread

from app.config import settings

logger = logging.getLogger(__name__)
_SMTP_TIMEOUT_SECONDS = 15


def is_configured() -> bool:
    return bool(settings.budget_alert_email and settings.smtp_user and settings.smtp_password)


def send_alert(spent_micro_usd: int, *, test: bool = False) -> None:
    spent, budget = spent_micro_usd / 1_000_000, settings.ai_monthly_budget_usd
    message = EmailMessage()
    message["From"] = settings.smtp_user
    message["To"] = settings.budget_alert_email
    message["Subject"] = (
        "Test: chatbot budget alert" if test
        else f"Chatbot AI spending reached {spent / budget:.0%} of the monthly budget"
    )
    message.set_content(
        "This is a test. Budget alert emails are working.\n" if test else
        f"The chatbot has spent about ${spent:.2f} of its ${budget:.2f} AI budget this month.\n\n"
        "When the budget runs out, the chatbot stops answering until the 1st of next\n"
        "month (UTC). To raise it, change AI_MONTHLY_BUDGET_USD in .env and restart.\n\n"
        "The amount is the app's own estimate; check the provider's console for the bill.\n"
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=_SMTP_TIMEOUT_SECONDS) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(message)


def send_in_background(spent_micro_usd: int, on_failure: Callable[[], None]) -> None:
    """Never delays or breaks the visitor's answer."""

    def run() -> None:
        try:
            send_alert(spent_micro_usd)
        except Exception:
            logger.exception("Budget alert email failed; will retry after a later question")
            try:
                on_failure()
            except Exception:
                logger.exception("Could not schedule a budget alert retry")

    Thread(target=run, name="budget-alert").start()


if __name__ == "__main__":
    if not is_configured():
        raise SystemExit("Set BUDGET_ALERT_EMAIL, SMTP_USER and SMTP_PASSWORD in .env first.")
    send_alert(0, test=True)
    print("Test email sent.")
