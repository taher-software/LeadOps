"""The Azibodin invitation email (campaign `ai_video_demonstrations_nov_2026`).

`build_invitation(address)` returns its subject and HTML body. The body has two links to the
newsletter answer page, `{NEWSLETTER_BASE_URL}/newsletter-response?token=...&answer=yes|no`.
The token is an `itsdangerous` `URLSafeTimedSerializer` token, signed with
`NEWSLETTER_SECRET_KEY` and the salt `azibodin-video-newsletter`, of
`{email, campaign, nonce}`: the format the deployed answer page reads.

Deterministic body: a retry must send the exact same email with the same idempotency key, or the
provider refuses it. So the nonce is derived from the idempotency key (instead of random), and the
token timestamp is the start of the current UTC day (instead of the current second). The body
depends on the address and the UTC day only. The answer page accepts a token for 90 days from
that timestamp.

A missing `NEWSLETTER_BASE_URL` or `NEWSLETTER_SECRET_KEY` raises `EmailConfigError`.
"""

import html
import time
from typing import Any
from urllib.parse import urlencode

from itsdangerous import TimestampSigner, URLSafeTimedSerializer
from pydantic import BaseModel

from ..core.config import get_settings
from .address import idempotency_key, normalize_address
from .errors import EmailConfigError

SUBJECT = "Souhaitez-vous découvrir des cas d'utilisation concrets de l'IA ?"
CAMPAIGN = "ai_video_demonstrations_nov_2026"
TOKEN_SALT = "azibodin-video-newsletter"
NONCE_LENGTH = 16
_DAY_SECONDS = 24 * 60 * 60


class Invitation(BaseModel):
    """Subject and HTML body of the invitation of one address."""

    subject: str
    html: str


class _FixedTimestampSigner(TimestampSigner):
    """A `TimestampSigner` that signs with a given timestamp instead of the current second."""

    def __init__(self, *args: Any, timestamp: int, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._timestamp = timestamp

    def get_timestamp(self) -> int:
        return self._timestamp


def build_invitation(address: str) -> Invitation:
    """Return the invitation of `address` (normalized here), with its signed yes / no links."""
    settings = get_settings()
    base_url = (settings.newsletter_base_url or "").strip().rstrip("/")
    if not base_url:
        raise EmailConfigError("The setting NEWSLETTER_BASE_URL is missing")
    secret = settings.newsletter_secret_key
    if secret is None or not secret.get_secret_value():
        raise EmailConfigError("The setting NEWSLETTER_SECRET_KEY is missing")

    token = _token(normalize_address(address), secret.get_secret_value())
    page = f"{base_url}/newsletter-response"
    yes_url = f"{page}?{urlencode({'token': token, 'answer': 'yes'})}"
    no_url = f"{page}?{urlencode({'token': token, 'answer': 'no'})}"
    return Invitation(subject=SUBJECT, html=_html(yes_url, no_url))


def _token(address: str, secret: str) -> str:
    day_start = int(time.time()) // _DAY_SECONDS * _DAY_SECONDS
    serializer = URLSafeTimedSerializer(
        secret,
        salt=TOKEN_SALT,
        signer=_FixedTimestampSigner,
        signer_kwargs={"timestamp": day_start},
    )
    payload = {
        "email": address,
        "campaign": CAMPAIGN,
        "nonce": idempotency_key(address)[:NONCE_LENGTH],
    }
    return str(serializer.dumps(payload))


def _html(yes_url: str, no_url: str) -> str:
    yes_href = html.escape(yes_url, quote=True)
    no_href = html.escape(no_url, quote=True)
    return f"""\
<html>
<body style="
    font-family:Arial,sans-serif;
    color:#333;
    line-height:1.6;
">

    <p>Bonjour,</p>

    <p>
        L'intelligence artificielle représente une transition
        technologique importante qui va progressivement transformer
        la manière dont les entreprises organisent leurs activités,
        gèrent leurs opérations et prennent leurs décisions.
    </p>

    <p>
        Se préparer dès aujourd'hui à cette évolution, comprendre
        les nouvelles possibilités et identifier les applications
        concrètes de l'IA devient un véritable enjeu pour les entreprises.
    </p>

    <p>
        Chez <strong>Azibodin</strong>, nous préparons une série de
        <strong>courtes vidéos pratiques, accessibles gratuitement</strong>,
        pour présenter des exemples concrets autour de :
    </p>

    <ul>
        <li>Digitalisation des processus terrain.</li>
        <li>Suivi de production et performance industrielle.</li>
        <li>Automatisation des tâches répétitives.</li>
        <li>Intelligence artificielle et aide à la prise de décision.</li>
    </ul>

    <p>
        L'objectif est simple : vous permettre de découvrir ces
        technologies, de mieux comprendre leurs applications et
        de commencer à préparer votre entreprise à cette transition.
    </p>

    <p>
        <strong>Ces vidéos sont entièrement gratuites et sans engagement.</strong>
    </p>

    <p>
        Souhaitez-vous recevoir les prochaines vidéos et démonstrations ?
    </p>

    <table role="presentation" cellpadding="0" cellspacing="0"
           border="0" style="margin:30px 0;">
        <tr>
            <td width="190" align="center" style="padding-right:10px;">
                <a href="{yes_href}"
                   style="
                    display:block;
                    width:190px;
                    box-sizing:border-box;
                    background:#167d52;
                    color:#ffffff;
                    padding:13px 10px;
                    text-align:center;
                    text-decoration:none;
                    border-radius:5px;
                    font-weight:bold;
                   ">
                    Oui, avec plaisir
                </a>
            </td>

            <td width="190" align="center" style="padding-left:10px;">
                <a href="{no_href}"
                   style="
                    display:block;
                    width:190px;
                    box-sizing:border-box;
                    background:#eeeeee;
                    color:#333333;
                    padding:13px 10px;
                    text-align:center;
                    text-decoration:none;
                    border-radius:5px;
                    font-weight:bold;
                   ">
                    Non, merci
                </a>
            </td>
        </tr>
    </table>

    <p>
        Bien cordialement,<br>
        <strong>Équipe Azibodin</strong>
    </p>

</body>
</html>
"""
