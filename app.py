import os
import time
import asyncio
import threading
import logging
from collections import deque
from flask import Flask, jsonify, Response, request

# Buffer circular en memoria para capturar los últimos 300 logs
log_buffer = deque(maxlen=300)

class BufferHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            log_buffer.append(msg)
        except Exception:
            pass

# Configurar logging global
formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
buffer_handler = BufferHandler()
buffer_handler.setFormatter(formatter)

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
root_logger.addHandler(buffer_handler)

for logger_name in ["render_service", "bot_telegram", "gemini_parser", "sheets_client", "telegram", "httpx"]:
    l = logging.getLogger(logger_name)
    l.setLevel(logging.INFO)
    l.addHandler(buffer_handler)

app = Flask(__name__)
logger = logging.getLogger("render_service")

RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "https://asistente-siniestros.onrender.com").strip().rstrip("/")
WEBHOOK_PATH = "/telegram-webhook"
WEBHOOK_URL = f"{RENDER_URL}{WEBHOOK_PATH}"

# Estado global del bot (modo Webhook persistente)
bot_status = {
    "running": False,
    "mode": "webhook",
    "webhook_url": WEBHOOK_URL,
    "started_at": None,
    "restart_count": 0,
    "last_error": None,
    "updates_received": 0,
}

bot_loop = None
ptb_app = None
bot_ready = threading.Event()


async def _safe_process_update(update):
    try:
        await ptb_app.process_update(update)
    except Exception as e:
        bot_status["last_error"] = str(e)
        logger.exception(f"Error procesando update de Telegram: {e}")


def _start_bot_event_loop():
    """Inicializa python-telegram-bot en modo Webhook sobre un event loop asyncio dedicado."""
    global bot_loop, ptb_app

    while True:
        try:
            import bot_telegram
            from telegram import Update

            bot_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(bot_loop)

            async def _init_and_register():
                global ptb_app
                logger.info("Construyendo aplicación de Telegram en modo Webhook...")
                ptb_app = bot_telegram.build_application()
                await ptb_app.initialize()
                await ptb_app.start()
                await ptb_app.bot.set_webhook(
                    url=WEBHOOK_URL,
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=False,
                )
                bot_status["running"] = True
                bot_status["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                bot_status["last_error"] = None
                bot_ready.set()
                logger.info(f"Webhook de Telegram registrado y activo en: {WEBHOOK_URL}")

            bot_loop.run_until_complete(_init_and_register())
            bot_loop.run_forever()
        except Exception as e:
            bot_ready.clear()
            bot_status["running"] = False
            bot_status["restart_count"] += 1
            bot_status["last_error"] = str(e)
            logger.exception(f"Error inicializando bot en modo Webhook: {e}. Reintentando en 5s...")
            time.sleep(5)


@app.route("/", methods=["GET", "HEAD"])
@app.route("/ping", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def ping():
    """Endpoint ultra-ligero (2 bytes) para cron-job.org y health checks."""
    return Response("OK", status=200, mimetype="text/plain", headers={"Content-Length": "2"})


@app.route(WEBHOOK_PATH, methods=["POST"])
def telegram_webhook():
    """
    Recibe eventos directamente de los servidores de Telegram.
    Si Render estaba dormido, esta petición entrante de Telegram lo despierta
    automáticamente sin intervención manual ni cron-job obligatorio.
    """
    if not bot_ready.wait(timeout=35):
        logger.warning("Webhook recibido pero bot aún inicializando; devolviendo 503 para reintento de Telegram.")
        return Response("Initializing", status=503, mimetype="text/plain")

    payload = request.get_json(force=True, silent=True)
    if not payload:
        return Response("OK", status=200, mimetype="text/plain")

    try:
        from telegram import Update

        update = Update.de_json(payload, ptb_app.bot)
        bot_status["updates_received"] += 1
        asyncio.run_coroutine_threadsafe(_safe_process_update(update), bot_loop)
        return Response("OK", status=200, mimetype="text/plain")
    except Exception as e:
        bot_status["last_error"] = str(e)
        logger.exception(f"Error recibiendo webhook: {e}")
        return Response("OK", status=200, mimetype="text/plain")


@app.route("/status")
def status_endpoint():
    """Diagnóstico detallado en JSON con verificación de variables y estado del bot."""
    tg = os.getenv("TELEGRAM_BOT_TOKEN", "").strip().strip("\"'")
    gem = os.getenv("GEMINI_API_KEY", "").strip().strip("\"'")
    sh = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip().strip("\"'")

    return jsonify({
        "status": "online",
        "service": "Asistente de Siniestros Telegram Bot",
        "mode": bot_status["mode"],
        "webhook_url": bot_status["webhook_url"],
        "bot_active": bot_status["running"],
        "started_at": bot_status["started_at"],
        "updates_received": bot_status["updates_received"],
        "bot_restarts": bot_status["restart_count"],
        "last_error": bot_status["last_error"],
        "env_check": {
            "TELEGRAM_BOT_TOKEN": f"Configurado ({tg[:6]}...)" if tg else "FALTANTE",
            "GEMINI_API_KEY": f"Configurado ({gem[:6]}...)" if gem else "FALTANTE",
            "GOOGLE_SHEETS_WEBHOOK_URL": f"Configurado ({sh[:25]}...)" if sh else "FALTANTE"
        }
    }), 200


@app.route("/logs")
def logs():
    """Endpoint para ver los logs en vivo desde el navegador."""
    return Response("\n".join(log_buffer), mimetype="text/plain; charset=utf-8")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))

    # Iniciar el event loop de Telegram en hilo secundario
    logger.info("Iniciando hilo de Telegram (modo Webhook auto-despertable)...")
    bot_thread = threading.Thread(target=_start_bot_event_loop, daemon=True)
    bot_thread.start()

    # Levantar Flask inmediatamente en el hilo principal para responder pings y webhooks al instante
    logger.info(f"Levantando servidor web en puerto {port}...")
    app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)
