"""
Bot de abertura de solicitações para o time de OfficeIT.

Fluxo:
  1. Alguém digita /solicitar no canal permitido.
  2. O bot posta uma mensagem no canal, abre uma thread e entrevista a pessoa:
     título -> descrição -> urgência.
  3. Ao escolher a urgência, o bot cria a tarefa no ClickUp (status "não iniciada")
     e responde na thread com o link da tarefa.

Menções ao bot (@OfficeIT Bot) não abrem solicitação: o bot apenas orienta a
usar o comando /solicitar.
"""
import logging
import os
import re
import time

import certifi
import requests
from dotenv import load_dotenv

os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from slack_bolt import App  # noqa: E402
from slack_bolt.adapter.socket_mode import SocketModeHandler  # noqa: E402

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("officeit-bot")

# --------------------------------------------------------------------------- #
# Configuração
# --------------------------------------------------------------------------- #
SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]  # xoxb-...
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]  # xapp-...
CLICKUP_API_TOKEN = os.environ["CLICKUP_API_TOKEN"]  # pk_...

# Aceita tanto o ID da lista (901423411733) quanto o ID de view (6-901423411733-2)
_raw_list_id = os.environ["CLICKUP_LIST_ID"].strip()
_m = re.fullmatch(r"\d+-(\d+)-\d+", _raw_list_id)
CLICKUP_LIST_ID = _m.group(1) if _m else _raw_list_id

# Nome EXATO do status "não iniciada" na sua lista (ex.: "to do", "open", "a fazer").
# Se ficar vazio, o ClickUp usa o status padrão da lista.
CLICKUP_STATUS = os.environ.get("CLICKUP_STATUS", "").strip()

# Canal onde o /solicitar é permitido (ex.: C0123ABCD). Vazio = qualquer canal.
SOLICITAR_CHANNEL_ID = os.environ.get("SOLICITAR_CHANNEL_ID", "").strip()

# Prioridades do ClickUp: 1 = Urgent, 2 = High, 3 = Normal, 4 = Low
URGENCIAS = {
    "urgente": {"label": "🔴 Urgente", "priority": 1, "hours": 2},
    "alta": {"label": "🟠 Alta", "priority": 2, "hours": 4},
    "media": {"label": "🟡 Média", "priority": 3, "hours": 6},
    "baixa": {"label": "🟢 Baixa", "priority": 4, "hours": 8},
}

CANCEL_WORDS = {"cancelar", "cancel", "sair"}

app = App(token=SLACK_BOT_TOKEN)

# Estado das conversas em andamento: {(channel_id, thread_ts): {...}}
# Obs.: fica em memória; se o bot reiniciar, conversas em andamento são perdidas.
sessions = {}


# --------------------------------------------------------------------------- #
# ClickUp
# --------------------------------------------------------------------------- #
def create_clickup_task(title, description, priority, requester, permalink, due_date_ms):
    url = f"https://api.clickup.com/api/v2/list/{CLICKUP_LIST_ID}/task"
    payload = {
        "name": title,
        "markdown_description": (
            f"{description}\n\n---\n"
            f"**Solicitante:** {requester}\n"
            f"**Origem (Slack):** {permalink}"
        ),
        "priority": priority,
        "due_date": due_date_ms,
        "due_date_time": True,  # inclui o horário, não só o dia
    }
    if CLICKUP_STATUS:
        payload["status"] = CLICKUP_STATUS

    response = requests.post(
        url,
        json=payload,
        headers={
            "Authorization": CLICKUP_API_TOKEN,
            "Content-Type": "application/json",
        },
        timeout=15,
    )
    if not response.ok:
        logger.error(
            "ClickUp respondeu %s para %s: %s",
            response.status_code, url, response.text,
        )
    response.raise_for_status()
    return response.json()


# --------------------------------------------------------------------------- #
# Helpers do Slack
# --------------------------------------------------------------------------- #
def reply(client, channel, thread_ts, text, blocks=None):
    return client.chat_postMessage(
        channel=channel, thread_ts=thread_ts, text=text, blocks=blocks
    )


def urgency_blocks():
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "Qual é a *urgência* do problema?"},
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": f"urgency_{key}",
                    "text": {"type": "plain_text", "text": f"{info['label']} · {info['hours']}h"},
                    "value": key,
                }
                for key, info in URGENCIAS.items()
            ],
        },
    ]


def clean_text(text):
    """Remove menções (<@U123>) e espaços extras."""
    return re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()


def where_to_use():
    """Texto que indica onde usar o comando."""
    if SOLICITAR_CHANNEL_ID:
        return f"`/solicitar` no canal <#{SOLICITAR_CHANNEL_ID}>"
    return "`/solicitar`"


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
@app.command("/solicitar")
def start_request(ack, command, client):
    channel = command["channel_id"]
    user = command["user_id"]

    # Bloqueia o uso fora do canal permitido (mensagem só a pessoa vê)
    if SOLICITAR_CHANNEL_ID and channel != SOLICITAR_CHANNEL_ID:
        ack(f"O comando `/solicitar` só pode ser usado em <#{SOLICITAR_CHANNEL_ID}>.")
        return

    ack()

    # O slash command não gera mensagem no canal, então o bot cria uma para abrir a thread
    msg = client.chat_postMessage(
        channel=channel,
        text=f"🎫 <@{user}> abriu uma nova solicitação para o time de OfficeIT.",
    )
    thread_ts = msg["ts"]

    sessions[(channel, thread_ts)] = {"user": user, "step": "title", "data": {}}
    reply(
        client,
        channel,
        thread_ts,
        (
            f"Olá, <@{user}>! 👋 Vou abrir uma solicitação para o time de "
            "OfficeIT. Se quiser desistir, é só digitar *cancelar*.\n\n"
            "Primeiro: qual é o *título* do problema? (resuma em uma frase)"
        ),
    )


@app.event("app_mention")
def redirect_mention(event, client):
    # Menções não abrem mais solicitação: só orienta a usar o comando
    client.chat_postEphemeral(
        channel=event["channel"],
        user=event["user"],
        thread_ts=event.get("thread_ts"),
        text=f"Para abrir uma solicitação, use o comando {where_to_use()}.",
    )


@app.event("message")
def handle_message(event, client):
    # Ignora bots, edições, uploads etc.
    if event.get("bot_id") or event.get("subtype"):
        return

    thread_ts = event.get("thread_ts")
    if not thread_ts:
        return

    channel = event["channel"]
    key = (channel, thread_ts)
    session = sessions.get(key)

    # Só responde a quem iniciou a solicitação
    if not session or event.get("user") != session["user"]:
        return

    text = clean_text(event.get("text"))

    if text.lower() in CANCEL_WORDS:
        sessions.pop(key, None)
        reply(
            client,
            channel,
            thread_ts,
            f"Solicitação cancelada. Quando precisar, é só usar {where_to_use()}! 👍",
        )
        return

    if not text:
        reply(client, channel, thread_ts, "Não consegui ler sua resposta. Pode escrever novamente?")
        return

    step = session["step"]

    if step == "title":
        session["data"]["title"] = text
        session["step"] = "description"
        reply(
            client,
            channel,
            thread_ts,
            "Anotado! Agora me conte com mais detalhes: qual é a *descrição* do problema? "
            "(o que aconteceu, desde quando, equipamento/sistema envolvido, local...)",
        )

    elif step == "description":
        session["data"]["description"] = text
        session["step"] = "urgency"
        reply(client, channel, thread_ts, "Qual é a urgência do problema?", blocks=urgency_blocks())

    elif step == "urgency":
        reply(client, channel, thread_ts, "Para a urgência, use os botões acima 👆")


@app.action(re.compile(r"^urgency_"))
def handle_urgency(ack, body, action, client):
    ack()

    channel = body["channel"]["id"]
    message_ts = body["message"]["ts"]
    thread_ts = body["message"].get("thread_ts", message_ts)
    user_id = body["user"]["id"]
    key = (channel, thread_ts)
    session = sessions.get(key)

    if not session or session["step"] != "urgency":
        return

    if user_id != session["user"]:
        client.chat_postEphemeral(
            channel=channel,
            user=user_id,
            thread_ts=thread_ts,
            text="Só quem iniciou a solicitação pode responder.",
        )
        return

    urgency = URGENCIAS[action["value"]]
    data = session["data"]

    deadline_ts = int(time.time()) + urgency["hours"] * 3600

    # Substitui os botões pela escolha feita
    client.chat_update(
        channel=channel,
        ts=message_ts,
        text=f"Urgência: {urgency['label']}",
        blocks=[
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"Urgência: *{urgency['label']}*"},
            }
        ],
    )

    try:
        permalink = client.chat_getPermalink(channel=channel, message_ts=thread_ts)["permalink"]
        user_info = client.users_info(user=user_id)["user"]
        requester = user_info.get("real_name") or user_info.get("name") or user_id

        task = create_clickup_task(
            title=data["title"],
            description=data["description"],
            priority=urgency["priority"],
            requester=requester,
            permalink=permalink,
            due_date_ms=deadline_ts * 1000,
        )
    except Exception:
        logger.exception("Erro ao criar tarefa no ClickUp")
        sessions.pop(key, None)
        reply(
            client,
            channel,
            thread_ts,
            f"😕 Não consegui criar a tarefa no ClickUp. Tente novamente usando {where_to_use()} "
            "ou avise o time de OfficeIT diretamente.",
        )
        return

    sessions.pop(key, None)
    reply(
        client,
        channel,
        thread_ts,
        f"✅ Solicitação registrada!\n"
        f"*Título:* {data['title']}\n"
        f"*Urgência:* {urgency['label']}\n"
        f"*Prazo:* <!date^{deadline_ts}^{{date_short_pretty}} às {{time}}|{urgency['hours']}h>\n"
        f"<{task['url']}|Ver tarefa no ClickUp>\n\n"
        "O time de OfficeIT vai dar andamento. Obrigado!",
    )


# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    logger.info("Bot iniciado (Socket Mode)")
    SocketModeHandler(app, SLACK_APP_TOKEN).start()
