"""Level-isolated weekly email digest and PR validator notifications."""

from digest.generator import generate_weekly_digest, send_weekly_digest
from digest.mailer import Mailer, MailerError, SMTPConfig

__all__ = [
    "Mailer",
    "MailerError",
    "SMTPConfig",
    "generate_weekly_digest",
    "send_weekly_digest",
]
