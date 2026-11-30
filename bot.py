"""
Bot de abertura de solicitações para o time de OfficeIT.

Fluxo:
  1. Alguém menciona o bot no canal (@OfficeIT Bot).
  2. O bot abre uma thread e entrevista a pessoa: título -> descrição -> urgência.
  3. Ao escolher a urgência, o bot cria a tarefa no ClickUp (status "não iniciada")
     e responde na thread com o link da tarefa.
"""
import logging
import os
import re

import requests
import time
from dotenv import load_dotenv
import certifi
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("officeit-bot")

# --------------------------------------------------------------------------- #
# Configuração
# --------------------------------------------------------------------------- #
SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]  # xoxb-...
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]  # xapp-...
CLICKUP_API_TOKEN = os.environ["CLICKUP_API_TOKEN"]  # pk_...
CLICKUP_LIST_ID = os.environ["CLICKUP_LIST_ID"]
# Nome EXATO do status "não iniciada" na sua lista (ex.: "to do", "open", "a fazer").
# Se ficar vazio, o ClickUp usa o status padrão da lista.
CLICKUP_STATUS = os.environ.get("CLICKUP_STATUS", "").strip()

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


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #
@app.event("app_mention")
def start_interview(event, client):
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    key = (channel, thread_ts)

    # Já existe uma entrevista nesta thread: a resposta é tratada em handle_message
    if key in sessions:
        return

    sessions[key] = {"user": event["user"], "step": "title", "data": {}}
    reply(
        client,
        channel,
        thread_ts,
        (
            f"Olá, <@{event['user']}>! 👋 Vou abrir uma solicitação para o time de "
            "OfficeIT. Se quiser desistir, é só digitar *cancelar*.\n\n"
            "Primeiro: qual é o *título* do problema? (resuma em uma frase)"
        ),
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
        reply(client, channel, thread_ts, "Solicitação cancelada. Quando precisar, é só me chamar! 👍")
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
            "😕 Não consegui criar a tarefa no ClickUp. Tente novamente mencionando o bot "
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
