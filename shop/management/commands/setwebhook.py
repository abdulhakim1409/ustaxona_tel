import asyncio

from django.conf import settings
from django.core.management.base import BaseCommand

from shop.management.commands.runbot import build_bot_and_dp, configure_bot_ui
from shop.telegram import webhook_secret


class Command(BaseCommand):
    help = "Telegram bot uchun webhook o'rnatadi (bepul hosting uchun) yoki o'chiradi"

    def add_arguments(self, parser):
        parser.add_argument("--delete", action="store_true", help="Webhookni o'chirib pollingga qaytarish")

    def handle(self, *args, **opts):
        if not settings.BOT_TOKEN:
            self.stderr.write("BOT_TOKEN topilmadi.")
            return

        async def run():
            bot, _ = build_bot_and_dp()
            try:
                if opts["delete"]:
                    await bot.delete_webhook(drop_pending_updates=False)
                    self.stdout.write(self.style.SUCCESS("Webhook o'chirildi (polling rejimi)."))
                    return
                if not settings.SITE_URL.startswith("https://"):
                    self.stderr.write("SITE_URL https:// bilan boshlanishi shart (.env ni tekshiring).")
                    return
                sec = webhook_secret()
                url = f"{settings.SITE_URL}/tg-webhook/{sec}/"
                await bot.set_webhook(
                    url=url,
                    secret_token=sec,
                    allowed_updates=["message", "callback_query", "pre_checkout_query"],
                    drop_pending_updates=False,
                )
                await configure_bot_ui(bot)
                self.stdout.write(self.style.SUCCESS(f"Webhook o'rnatildi: {url}"))
            finally:
                await bot.session.close()

        asyncio.run(run())
