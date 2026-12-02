"""Envio de e-mail pelo SMTP (alertas do portal) e teste de conexao (alertas e login do Supabase).

`smtp` e um dict com servidor, porta, usuario, senha, remetente e nome. Porta 465 usa SSL direto;
as outras usam STARTTLS quando o servidor oferece (servidores de teste, como o Mailpit, nao oferecem).
"""

from __future__ import annotations

import smtplib
import ssl
import time
from typing import Callable
from email.message import EmailMessage
from email.utils import formataddr, make_msgid


class ErroCorreio(Exception):
    """Mensagem pronta para a tela."""


def _conectar(smtp: dict) -> smtplib.SMTP:
    porta = int(smtp.get("porta") or 587)
    servidor = smtp["servidor"]
    try:
        ctx = ssl.create_default_context()
        if porta == 465:
            con: smtplib.SMTP = smtplib.SMTP_SSL(servidor, porta, timeout=15, context=ctx)
        else:
            con = smtplib.SMTP(servidor, porta, timeout=15)
            con.ehlo()
            if con.has_extn("starttls"):
                con.starttls(context=ctx)
                con.ehlo()
        if smtp.get("usuario"):
            con.login(smtp["usuario"], smtp.get("senha") or "")
        return con
    except smtplib.SMTPAuthenticationError:
        raise ErroCorreio("O servidor de e-mail recusou o usuário ou a senha.") from None
    except (OSError, smtplib.SMTPException) as exc:
        raise ErroCorreio(f"Não foi possível conectar em {servidor}:{porta}: {exc}") from None


def testar(smtp: dict) -> str:
    """Conecta e confere usuario e senha, sem enviar nada. Devolve a mensagem de sucesso."""
    con = _conectar(smtp)
    with con:
        pass
    porta = int(smtp.get("porta") or 587)
    return f"Conexão com {smtp['servidor']}:{porta} OK" + (" e usuário/senha aceitos." if smtp.get("usuario") else " (sem usuário).")


def _mensagem(smtp: dict, para: list[str], assunto: str, texto: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = formataddr((smtp.get("nome") or "Portal LOG20", smtp["remetente"]))
    msg["To"] = ", ".join(para)
    msg["Message-ID"] = make_msgid(domain=smtp["remetente"].rsplit("@", 1)[-1])
    msg.set_content(texto)
    return msg


def enviar(smtp: dict, para: list[str], assunto: str, texto: str) -> None:
    if not para:
        raise ErroCorreio("Nenhum destinatário informado.")
    if not smtp.get("remetente"):
        raise ErroCorreio("O e-mail do remetente não está configurado.")
    msg = _mensagem(smtp, para, assunto, texto)
    con = _conectar(smtp)
    try:
        with con:
            con.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        raise ErroCorreio(f"O servidor de e-mail não aceitou a mensagem: {exc}") from None


def enviar_varios(smtp: dict, mensagens: list[tuple[str, str, str]], intervalo: float = 0.0,
                  progresso: Callable[[int, str], None] | None = None, espera_limite: float = 60.0,
                  max_repetidos: int = 3) -> list[str]:
    """Envia varias mensagens (para, assunto, texto) por uma conexao so.

    Devolve o erro de cada uma, na mesma ordem ("" = enviada), e avisa `progresso(i, erro)` a cada
    resultado. `intervalo`: segundos entre uma mensagem e outra (limite de envio do provedor).
    Falha temporaria (codigo 4xx, ex.: limite de envio): espera `espera_limite` e tenta de novo uma
    vez. Se a conexao cair, reconecta uma vez. O mesmo erro `max_repetidos` vezes seguidas (ex.:
    remetente recusado) ou a falta de conexao param o envio: as restantes recebem o mesmo motivo."""
    if not smtp.get("remetente"):
        raise ErroCorreio("O e-mail do remetente não está configurado.")
    erros = [""] * len(mensagens)
    con = None
    ultimo, repetidos = "", 0

    def fechar() -> None:
        nonlocal con
        if con is not None:
            try:
                con.close()
            except (OSError, smtplib.SMTPException):
                pass
        con = None

    def parar(desde: int, motivo: str) -> list[str]:
        for j in range(desde, len(mensagens)):
            erros[j] = motivo
            if progresso:
                progresso(j, motivo)
        return erros

    try:
        for i, (para, assunto, texto) in enumerate(mensagens):
            if i and intervalo:
                time.sleep(intervalo)
            msg = _mensagem(smtp, [para], assunto, texto)
            for tentativa in (1, 2):
                try:
                    if con is None:
                        con = _conectar(smtp)
                    con.send_message(msg)
                    erros[i] = ""
                    break
                except smtplib.SMTPRecipientsRefused:
                    erros[i] = f"O servidor de e-mail recusou o endereço {para}."
                    break
                except ErroCorreio as exc:  # nao conectou (servidor fora, senha recusada...)
                    con = None
                    if tentativa == 2:
                        return parar(i, str(exc))
                except (OSError, smtplib.SMTPException) as exc:
                    erros[i] = f"O servidor de e-mail não aceitou a mensagem: {exc}"
                    fechar()
                    codigo = getattr(exc, "smtp_code", 0) or 0
                    if tentativa == 1 and 400 <= codigo < 500 and espera_limite:
                        time.sleep(espera_limite)  # limite de envio ou falha passageira do servidor
            erro = erros[i]
            if erro and not erro.startswith("O servidor de e-mail recusou o endereço"):
                repetidos = repetidos + 1 if erro == ultimo else 1
                ultimo = erro
                if repetidos >= max_repetidos:
                    if progresso:
                        progresso(i, erro)
                    return parar(i + 1, f"{erro} (envio interrompido depois de {repetidos} falhas iguais seguidas)")
            else:
                ultimo, repetidos = "", 0
            if progresso:
                progresso(i, erro)
    finally:
        if con is not None:
            try:
                con.quit()
            except (OSError, smtplib.SMTPException):
                pass
    return erros
