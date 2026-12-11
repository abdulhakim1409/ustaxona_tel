from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone

from shop.models import PlatformSettings, Shop, seed_shop_services


class Command(BaseCommand):
    help = "Boshlang'ich platforma sozlamalari, namuna ustaxona va xizmatlarni qo'shadi"

    def handle(self, *args, **opts):
        PlatformSettings.get_solo()
        User = get_user_model()
        shop = Shop.objects.first()
        if not shop:
            owner, created = User.objects.get_or_create(
                username="ustaxona",
                defaults={"email": "ustaxona@example.com"},
            )
            if created:
                owner.set_password("ustaxona123")
                owner.save()
            shop = Shop.objects.create(
                owner=owner,
                name="Telefon ustaxonasi",
                slug="telefon-ustaxonasi",
                phone="+998 91 655 14 09",
                address="Toshloq tumani",
                sub_status="active",
                expires_at=timezone.now() + timedelta(days=30),
            )
        seed_shop_services(shop)
        self.stdout.write(self.style.SUCCESS(f"Tayyor: {shop.name} (/{shop.slug}/) xizmatlari mavjud."))
