from django.conf import settings
from django.core.management.base import BaseCommand

from shop.telegram import api


class Command(BaseCommand):
    help = "Bot tokeni va adminlarga xabar yuborilishini tekshiradi"

    def handle(self, *args, **opts):
        r = api("getMe")
        if not r.get("ok"):
            return self.stderr.write(f"❌ Token ishlamadi: {r.get('error')}")
        uname = r["result"]["username"]
        self.stdout.write(f"✅ Bot topildi: @{uname}")
        if uname.lower() != settings.BOT_USERNAME.lower():
            self.stdout.write(f"⚠️ .env dagi BOT_USERNAME ({settings.BOT_USERNAME}) noto'g'ri, @{uname} bo'lishi kerak")
        self.stdout.write("💳 To'lov: " + ("PAYMENT_TOKEN o'rnatilgan" if settings.PAYMENT_TOKEN
                                          else "PAYMENT_TOKEN yo'q (to'lov o'chiq, bu normal)"))
        if not settings.ADMIN_IDS:
            return self.stderr.write("❌ ADMIN_IDS bo'sh. Botga /myid yozib ID'ingizni oling.")
        for a in settings.ADMIN_IDS:
            x = api("sendMessage", chat_id=a, text="✅ Test: buyurtma xabarlari shu yerga keladi")
            if x.get("ok"):
                self.stdout.write(f"✅ Admin {a}: xabar bordi")
            else:
                self.stderr.write(f"❌ Admin {a}: bormadi → {x.get('error')}\n"
                                  "   Sabab: ID noto'g'ri yoki bu akkaunt botga hali /start yozmagan.")
