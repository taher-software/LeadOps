"""The alert email sent to `ADMIN_EMAIL` when a leads file is stopped as failed, or when the AI
search of missing addresses is refused by OpenAI.

    await send_admin_alert(file_id=file_id, reason=AlertReason.TRACK_FILE_CONFLICT, job_id=job_id)

`build_alert` returns its subject and HTML body: the subject names the failure, the body names the
leads file (`file_id`), the reason, an optional detail (the message of the error, which never
holds personal data) and what to do. For a name conflict of the track file it asks to merge the
files into one and never to delete both: the track file is the only record of who was already
emailed. Every inserted value is HTML-escaped. No lead address is ever put in it.

`AlertReason.AI_CONFIG` is a warning, not a stop: OpenAI refused the address searches (key,
credit, model setting) and the batch went on without them. Its text names OpenAI, never Resend.

`send_admin_alert` never raises: `ADMIN_EMAIL` unset, or any error of the send (sender
misconfigured, provider refusal or outage), is logged (error type only) and the call returns, so
that the failure of the job is answered as it would be without the alert. Its idempotency key is
the sha256 of `alert:{job_id}`: a redelivered or retried job sends the alert once within the
provider's window. The AI_CONFIG warning has its own key, the sha256 of `alert:{job_id}:ai_config`,
so that a stop of the same job later in the batch (sender misconfigured, track file not writable)
still sends its own alert.
"""

import hashlib
import html
import logging
from enum import StrEnum

from pydantic import BaseModel

from ..core.config import get_settings

logger = logging.getLogger(__name__)


class AlertReason(StrEnum):
    """Why a leads file was stopped as failed (AI_CONFIG: a warning, the file goes on)."""

    SOURCE_FILE_REFUSED = "source_file_refused"
    SENDER_CONFIG = "sender_config"
    TRACK_FILE_UNREADABLE = "track_file_unreadable"
    TRACK_FILE_CONFLICT = "track_file_conflict"
    TRACK_FILE_NOT_WRITABLE = "track_file_not_writable"
    AI_CONFIG = "ai_config"


class Alert(BaseModel):
    """Subject and HTML body of an alert."""

    subject: str
    html: str


# Per reason: what failed (subject and body) and what to do (body), in French, for the operator.
_TEXTS: dict[AlertReason, tuple[str, str]] = {
    AlertReason.SOURCE_FILE_REFUSED: (
        "le fichier de leads est illisible",
        "Corrigez le fichier sur Drive (CSV séparé par des virgules, encodé en UTF-8, avec les "
        "colonnes <code>email</code> et <code>denomination</code>), puis relancez-le.",
    ),
    AlertReason.SENDER_CONFIG: (
        "l'envoi des emails est mal configuré",
        "Vérifiez les paramètres d'envoi (clé API Resend, adresse d'expéditeur, page de réponse "
        "de la newsletter), puis relancez le fichier.",
    ),
    AlertReason.TRACK_FILE_UNREADABLE: (
        "le fichier de suivi track_prospection.csv est illisible",
        "Corrigez track_prospection.csv sur Drive (CSV encodé en UTF-8, avec au moins les "
        "colonnes <code>email</code> et <code>sent</code>) sans supprimer ses lignes : il est la "
        "seule trace des personnes déjà contactées. Relancez ensuite le fichier de leads.",
    ),
    AlertReason.TRACK_FILE_CONFLICT: (
        "plusieurs fichiers track_prospection.csv",
        "Fusionnez les fichiers track_prospection.csv du dossier en un seul, en gardant toutes "
        "leurs lignes, puis supprimez les autres. Ne supprimez jamais tous les fichiers : le "
        "fichier de suivi est la seule trace des personnes déjà contactées, et sans lui elles "
        "pourraient recevoir l'invitation une seconde fois. Relancez ensuite le fichier de leads.",
    ),
    AlertReason.TRACK_FILE_NOT_WRITABLE: (
        "le fichier de suivi track_prospection.csv ne peut pas être modifié",
        "Donnez au compte Google utilisé par LeadOps le droit de modifier "
        "track_prospection.csv (rôle Éditeur), ou libérez de l'espace sur son Drive si le "
        "stockage est plein, puis relancez le fichier de leads. Si des invitations ont déjà été "
        "envoyées, elles ne sont pas renvoyées en double si la relance a lieu dans les 24 heures.",
    ),
    AlertReason.AI_CONFIG: (
        "la recherche par OpenAI des adresses manquantes est refusée",
        "Vérifiez la configuration OpenAI : la clé API (<code>OPENAI_API_KEY</code>), le crédit "
        "restant du compte OpenAI et le modèle configuré (<code>LLM_MODEL_MEDIUM</code>). Le lot "
        "a continué : les leads sans adresse de ce lot sont suivis sans adresse et ne seront pas "
        "recherchés à nouveau. Rien n'est à relancer.",
    ),
}

# Reasons that warn without stopping the file: their own subject, intro and idempotency key.
_WARNINGS = frozenset({AlertReason.AI_CONFIG})


def build_alert(*, file_id: str, reason: AlertReason, detail: str | None = None) -> Alert:
    """Return the alert of a leads file stopped as failed, or of a warning (AI_CONFIG).

    Args:
        file_id: Drive ID of the leads file
        reason: Why it was stopped
        detail: The message of the error, when it helps (never personal data)
    """
    what, todo = _TEXTS[reason]
    detail_html = (
        f"<p><strong>Détail :</strong> {html.escape(detail, quote=True)}</p>" if detail else ""
    )
    file_html = html.escape(file_id, quote=True)
    if reason in _WARNINGS:
        intro = f"Le fichier de leads <code>{file_html}</code> continue, mais {what}."
        subject = f"[LeadOps] À vérifier : {what}"
    else:
        intro = (
            f"Le fichier de leads <code>{file_html}</code> est arrêté "
            f"(statut <code>failed</code>) : {what}."
        )
        subject = f"[LeadOps] Fichier de leads en échec : {what}"
    body = f"""\
<html>
<body style="font-family:Arial,sans-serif;color:#333;line-height:1.6;">
    <p>{intro}</p>
    {detail_html}
    <p><strong>À faire :</strong> {todo}</p>
</body>
</html>
"""
    return Alert(subject=subject, html=body)


def alert_idempotency_key(job_id: str, reason: AlertReason | None = None) -> str:
    """Return the sha256 hex digest of `alert:{job_id}`, or of `alert:{job_id}:{reason}` for a
    warning reason (it must not collide with a stop alert of the same job).
    """
    if reason in _WARNINGS:
        return hashlib.sha256(f"alert:{job_id}:{reason}".encode()).hexdigest()
    return hashlib.sha256(f"alert:{job_id}".encode()).hexdigest()


async def send_admin_alert(
    *, file_id: str, reason: AlertReason, job_id: str, detail: str | None = None
) -> None:
    """Email the alert of a failed leads file (or a warning) to `ADMIN_EMAIL`; never raises.

    Args:
        file_id: Drive ID of the leads file
        reason: Why it was stopped
        job_id: ID of the job that stopped it (gives the idempotency key)
        detail: The message of the error, when it helps (never personal data)
    """
    # Imported here: the package __init__ imports this module.
    from . import get_email_sender

    log_fields = {"job_id": job_id, "file_id": file_id, "reason": str(reason)}
    admin = (get_settings().admin_email or "").strip()
    if not admin:
        logger.warning("Admin alert not sent: ADMIN_EMAIL is not set", extra=log_fields)
        return
    try:
        alert = build_alert(file_id=file_id, reason=reason, detail=detail)
        await get_email_sender().send(
            to=admin,
            subject=alert.subject,
            html=alert.html,
            idempotency_key=alert_idempotency_key(job_id, reason),
        )
    except Exception as e:  # The alert must never change the answer of the job.
        logger.error("Admin alert not sent", extra=log_fields | {"error_type": type(e).__name__})
        return
    logger.info("Admin alert sent", extra=log_fields)
