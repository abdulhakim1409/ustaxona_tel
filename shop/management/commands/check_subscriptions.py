from django.core.management.base import BaseCommand

from shop.telegram import run_subscription_checks, send_daily_reports


class Command(BaseCommand):
    help = "Obuna muddatlarini va kunlik hisobotlarni tekshiradi"

    def handle(self, *args, **opts):
        res = run_subscription_checks()
        rep = send_daily_reports()
        self.stdout.write(
            self.style.SUCCESS(
                f"Tekshirildi: {res['checked']}, ogohlantirildi: {res['warned']}, "
                f"muddati tugadi: {res['expired']}, kunlik hisobot: {rep}"
            )
        )
