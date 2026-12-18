"""Envio de e-mail pelo SMTP do admin (mensagem de teste)."""

import smtplib
from email.message import EmailMessage


def send_mail(to, subject, body):
    """Envia e-mail pelo SMTP do admin (Serviços > E-mail).

    Respeita mail_enabled, remetente (nome + endereço) e o campo
    "conexão segura": ligado = TLS implícito (porta 465, SMTP_SSL) ou
    STARTTLS nas outras portas; desligado = conexão simples.
    Levanta RuntimeError com o motivo (nada de fingir que enviou)."""
    from database import get_settings, setting_bool
    settings = get_settings()
    # Legado: SMTP configurado antes do campo mail_enabled existir
    # continua enviando; com o campo gravado, ele manda.
    mail_on = setting_bool(settings, "mail_enabled", False) or (
        "mail_enabled" not in settings
        and bool(str(settings.get("smtp_host") or "").strip()))
    if not mail_on:
        raise RuntimeError(
            "Entrega de e-mail desativada nas configurações "
            "(mail_enabled).")
    host = str(settings.get("mail_smtp_host")
               or settings.get("smtp_host") or "").strip()
    if not host:
        raise RuntimeError("SMTP não configurado no admin")
    try:
        port = int(settings.get("mail_smtp_port")
                   or settings.get("smtp_port") or 587)
    except (TypeError, ValueError):
        port = 587
    if port <= 0:
        port = 587
    sender_email = str(settings.get("mail_sender_email")
                       or settings.get("smtp_from")
                       or settings.get("mail_smtp_username")
                       or settings.get("smtp_user") or "").strip()
    sender_name = str(settings.get("mail_sender_name") or "").strip()
    username = str(settings.get("mail_smtp_username")
                   or settings.get("smtp_user") or "").strip()
    password = str(settings.get("mail_smtp_password")
                   or settings.get("smtp_password") or "")
    secure = setting_bool(settings, "mail_smtp_secure", False)
    if "mail_smtp_secure" not in settings and "smtp_tls" in settings:
        secure = setting_bool(settings, "smtp_tls", False)
    msg = EmailMessage()
    msg["From"] = (f"{sender_name} <{sender_email}>"
                   if sender_name and sender_email else sender_email)
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if secure and port == 465:
        server_ctx = smtplib.SMTP_SSL(host, port, timeout=10)
    else:
        server_ctx = smtplib.SMTP(host, port, timeout=10)
    with server_ctx as server:
        if secure and port != 465:
            server.starttls()
        if username:
            server.login(username, password)
        server.send_message(msg)
