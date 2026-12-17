import base64
import io
import json
import shutil
import tempfile
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from unittest.mock import patch

from .models import BillingPayment, Order, PlatformSettings, Service, Shop, seed_shop_services
from .payutil import build_click_url, build_payme_url, click_signature, parse_narx_args, to_tiyin, verify_payme_auth
from .telegram import run_subscription_checks, webhook_secret

User = get_user_model()
TEMP_MEDIA = tempfile.mkdtemp()


def make_png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(31, 111, 235)).save(buf, format="PNG")
    return buf.getvalue()


TINY_PNG = make_png_bytes()


@override_settings(BOT_TOKEN="", ORDER_COOLDOWN_SECONDS=0, MEDIA_ROOT=TEMP_MEDIA)
class SaaSPlatformTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.ps = PlatformSettings.get_solo()
        self.ps.monthly_price = 5_000_000
        self.ps.payme_merchant_id = "payme_test_id"
        self.ps.payme_secret_key = "payme_secret"
        self.ps.click_service_id = "111"
        self.ps.click_merchant_id = "222"
        self.ps.click_secret_key = "click_secret"
        self.ps.save()

        self.super_user = User.objects.create_superuser("super", "super@test.uz", "superpass123")
        self.owner_a = User.objects.create_user("shopa", password="password123")
        self.owner_b = User.objects.create_user("shopb", password="password123")

        self.shop_a = Shop.objects.create(
            owner=self.owner_a,
            name="Alpha Servis",
            slug="alpha-servis",
            phone="+998901112233",
            address="Chilonzor",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=15),
        )
        seed_shop_services(self.shop_a)

        self.shop_b = Shop.objects.create(
            owner=self.owner_b,
            name="Beta Servis",
            slug="beta-servis",
            phone="+998904445566",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=15),
        )
        seed_shop_services(self.shop_b)

    def test_shop_registration_creates_trial_and_seeds(self):
        resp = self.client.post(
            reverse("register_shop"),
            {
                "shop_name": "Gamma Fix",
                "phone": "+998907778899",
                "address": "Yunusobod",
                "tg_admin_id": "1234567",
                "username": "gammafix",
                "password": "strongpassword",
            },
        )
        shop = Shop.objects.get(slug="gamma-fix")
        self.assertRedirects(resp, reverse("panel", kwargs={"slug": shop.slug}))
        self.assertEqual(shop.sub_status, "trial")
        self.assertTrue(shop.is_active)
        self.assertGreater(shop.categories.count(), 0)

    def test_order_creation_tracking_approval_and_review(self):
        svc = Service.objects.filter(category__shop=self.shop_a).first()
        photo = SimpleUploadedFile("dev.png", TINY_PNG, content_type="image/png")
        resp = self.client.post(
            reverse("shop_detail", kwargs={"slug": self.shop_a.slug}),
            {
                "service": svc.id,
                "model": "iPhone 14",
                "notes": "Ekran sinib ketdi",
                "photo": photo,
                "name": "Ali",
                "phone": "+998909998877",
                "delivery": "on",
                "address": "Navoiy 10",
                "latitude": "41.31",
                "longitude": "69.24",
            },
        )
        order = Order.objects.filter(shop=self.shop_a).first()
        self.assertIsNotNone(order)
        self.assertEqual(order.notes, "Ekran sinib ketdi")
        self.assertTrue(bool(order.photo))
        self.assertEqual(resp.status_code, 302)

        # Track order and approve diagnosis quote
        order.status = "wait_approve"
        order.final_price = 450000
        order.save()

        track_url = reverse("shop_track", kwargs={"slug": self.shop_a.slug})
        r_get = self.client.get(f"{track_url}?code={order.code}&phone=909998877")
        self.assertIn("450\xa0000 so'm", r_get.content.decode("utf-8"))

        self.client.post(
            track_url,
            {"code": order.code, "phone": "909998877", "action": "approve", "val": "1"},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, "repair")
        self.assertTrue(order.customer_approved)

        # Complete order -> warranty set, then customer leaves review
        order.status = "done"
        order.save()
        order.refresh_from_db()
        self.assertIsNotNone(order.warranty_until)

        self.client.post(
            track_url,
            {
                "code": order.code,
                "phone": "909998877",
                "action": "review",
                "rating": "5",
                "review_text": "Juda tez tuzatishdi!",
            },
        )
        order.refresh_from_db()
        self.assertEqual(order.rating, 5)
        self.assertEqual(order.review_text, "Juda tez tuzatishdi!")

        # Receipt accessible with matching phone
        r_rec = self.client.get(
            reverse("order_receipt", kwargs={"slug": self.shop_a.slug, "pk": order.id}) + "?phone=909998877"
        )
        self.assertEqual(r_rec.status_code, 200)
        self.assertContains(r_rec, order.code)

    def test_cross_tenant_isolation_and_superadmin_restriction(self):
        self.client.force_login(self.owner_a)
        r_other = self.client.get(reverse("panel", kwargs={"slug": self.shop_b.slug}))
        self.assertEqual(r_other.status_code, 403)
        r_owner = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(r_owner.status_code, 403)

    def test_subscription_expiry_locks_shop_and_billing_unlocks(self):
        self.shop_a.expires_at = timezone.now() - timedelta(hours=1)
        self.shop_a.save()

        res = run_subscription_checks()
        self.assertEqual(res["expired"], 1)
        self.shop_a.refresh_from_db()
        self.assertFalse(self.shop_a.is_active)

        # Public shop page shows paused state
        r_pub = self.client.get(reverse("shop_detail", kwargs={"slug": self.shop_a.slug}))
        self.assertContains(r_pub, "vaqtincha faol emas")

        # Shop owner redirected from panel to billing, but billing stays open
        self.client.force_login(self.owner_a)
        r_panel = self.client.get(reverse("panel", kwargs={"slug": self.shop_a.slug}))
        self.assertRedirects(r_panel, reverse("shop_billing", kwargs={"slug": self.shop_a.slug}))

        receipt = SimpleUploadedFile("chek.png", TINY_PNG, content_type="image/png")
        self.client.post(
            reverse("shop_billing", kwargs={"slug": self.shop_a.slug}),
            {"months": "1", "receipt": receipt, "comment": "5 mln o'tkazdim"},
        )
        bp = BillingPayment.objects.get(shop=self.shop_a)
        self.assertEqual(bp.amount, 5_000_000)
        self.assertEqual(bp.status, "pending")

        # Superadmin approves payment -> shop unlocks
        self.client.force_login(self.super_user)
        self.client.post(
            reverse("owner_dashboard"),
            {"action": "approve_payment", "payment_id": bp.id},
        )
        bp.refresh_from_db()
        self.shop_a.refresh_from_db()
        self.assertEqual(bp.status, "paid")
        self.assertTrue(self.shop_a.is_active)

        self.client.force_login(self.owner_a)
        r_panel_ok = self.client.get(reverse("panel", kwargs={"slug": self.shop_a.slug}))
        self.assertEqual(r_panel_ok.status_code, 200)

    def test_payme_and_click_webhooks_and_utils(self):
        self.assertEqual(parse_narx_args("UST-1005 350000"), (5, 350000))
        self.assertIn("checkout.paycom.uz/", build_payme_url("m1", 10, 5_000_000))
        self.assertIn("my.click.uz/services/pay", build_click_url("111", "222", 10, 5_000_000))

        # Payme flow
        bp = BillingPayment.objects.create(shop=self.shop_a, amount=5_000_000, months=1, method="payme")
        old_exp = self.shop_a.expires_at
        auth = "Basic " + base64.b64encode(b"Paycom:payme_secret").decode()
        self.assertTrue(verify_payme_auth(auth, "payme_secret"))

        r1 = self.client.post(
            reverse("payme_webhook"),
            data=json.dumps({
                "id": 1,
                "method": "CheckPerformTransaction",
                "params": {"amount": to_tiyin(5_000_000), "account": {"billing_id": bp.id}},
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertTrue(r1.json()["result"]["allow"])

        r2 = self.client.post(
            reverse("payme_webhook"),
            data=json.dumps({
                "id": 2,
                "method": "CreateTransaction",
                "params": {"id": "tx_payme_1", "amount": to_tiyin(5_000_000), "account": {"billing_id": bp.id}},
            }),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(r2.json()["result"]["state"], 1)

        r3 = self.client.post(
            reverse("payme_webhook"),
            data=json.dumps({"id": 3, "method": "PerformTransaction", "params": {"id": "tx_payme_1"}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(r3.json()["result"]["state"], 2)
        bp.refresh_from_db()
        self.shop_a.refresh_from_db()
        self.assertEqual(bp.status, "paid")
        self.assertGreater(self.shop_a.expires_at, old_exp + timedelta(days=29))

        # Click flow
        bp2 = BillingPayment.objects.create(shop=self.shop_b, amount=5_000_000, months=1, method="click")
        sig0 = click_signature("ck1", "111", "click_secret", str(bp2.id), "5000000", "0", "2026-12-06 12:00:00")
        rc0 = self.client.post(
            reverse("click_webhook"),
            {
                "click_trans_id": "ck1",
                "service_id": "111",
                "merchant_trans_id": str(bp2.id),
                "amount": "5000000",
                "action": "0",
                "error": "0",
                "sign_time": "2026-12-06 12:00:00",
                "sign_string": sig0,
            },
        )
        self.assertEqual(rc0.json()["error"], 0)

        sig1 = click_signature("ck1", "111", "click_secret", str(bp2.id), "5000000", "1", "2026-12-06 12:00:01", str(bp2.id))
        rc1 = self.client.post(
            reverse("click_webhook"),
            {
                "click_trans_id": "ck1",
                "service_id": "111",
                "merchant_trans_id": str(bp2.id),
                "merchant_prepare_id": str(bp2.id),
                "amount": "5000000",
                "action": "1",
                "error": "0",
                "sign_time": "2026-12-06 12:00:01",
                "sign_string": sig1,
            },
        )
        self.assertEqual(rc1.json()["error"], 0)
        bp2.refresh_from_db()
        self.assertEqual(bp2.status, "paid")

    def test_panel_services_and_stats_profit(self):
        self.client.force_login(self.owner_a)
        Order.objects.create(
            shop=self.shop_a,
            device="Telefon",
            problem="Ekran",
            name="Vali",
            phone="+998901234567",
            status="done",
            final_price=500_000,
            parts_cost=200_000,
            paid=True,
        )
        r_stats = self.client.get(reverse("panel_stats", kwargs={"slug": self.shop_a.slug}))
        self.assertIn("300\xa0000 so'm", r_stats.content.decode("utf-8"))

        r_svc = self.client.post(
            reverse("panel_services", kwargs={"slug": self.shop_a.slug}),
            {"action": "add_cat", "name": "Planshet", "icon": "📲", "order": 5},
        )
        self.assertEqual(r_svc.status_code, 302)
        self.assertTrue(self.shop_a.categories.filter(name="Planshet").exists())

    @override_settings(BOT_TOKEN="123456:TESTTOKEN")
    def test_telegram_webhook_security_and_routing(self):
        bad = self.client.post(
            reverse("telegram_webhook", kwargs={"secret": "wrong"}),
            data=json.dumps({"update_id": 1}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 403)

        sec = webhook_secret()
        with patch("shop.management.commands.runbot.process_webhook_update") as mocked:
            ok = self.client.post(
                reverse("telegram_webhook", kwargs={"secret": sec}),
                data=json.dumps({"update_id": 99}),
                content_type="application/json",
                HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=sec,
            )
            self.assertEqual(ok.status_code, 200)
            mocked.assert_called_once_with({"update_id": 99})


@override_settings(BOT_TOKEN="", MEDIA_ROOT=TEMP_MEDIA)
class BotBillingTests(TransactionTestCase):
    def test_bot_billing_card_and_receipt_helper(self):
        import asyncio
        from .management.commands.runbot import _create_bot_billing_payment, send_shop_billing_card

        ps = PlatformSettings.get_solo()
        ps.monthly_price = 5_000_000
        ps.card_number = "8600 1234 5678 9012"
        ps.card_holder = "Test Owner"
        ps.save()

        owner = User.objects.create_user("botowner", password="password123")
        shop = Shop.objects.create(
            owner=owner,
            name="Bot Servis",
            slug="bot-servis",
            phone="+998901112233",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=10),
        )

        sent = []

        class DummyMsg:
            async def answer(self, text, reply_markup=None):
                sent.append((text, reply_markup))

        asyncio.run(send_shop_billing_card(DummyMsg(), shop))
        self.assertEqual(len(sent), 1)
        self.assertIn("8600 1234 5678 9012", sent[0][0])
        self.assertIn("5 000 000 so'm", sent[0][0])

        bp = _create_bot_billing_payment(shop, 1, 5_000_000, TINY_PNG, "png", "usta_admin")
        self.assertEqual(bp.status, "pending")
        self.assertTrue(bool(bp.receipt))

    def test_admin_parts_paid_service_edit_and_daily_report(self):
        import asyncio
        from .management.commands.runbot import mark_paid_cb, save_es_price
        from .telegram import admin_keyboard, build_daily_report_text, order_text, send_daily_reports

        owner = User.objects.create_user("repowner", password="password123")
        shop = Shop.objects.create(
            owner=owner,
            name="Hisobot Servis",
            slug="hisobot-servis",
            phone="+998901234567",
            tg_admin_ids="555555",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=10),
        )
        seed_shop_services(shop)
        svc = Service.objects.filter(category__shop=shop).first()
        o = Order.objects.create(
            shop=shop,
            device="Telefon",
            problem="Ekran",
            name="Aziz",
            phone="+998901112233",
            status="done",
            final_price=400_000,
            parts_cost=150_000,
            paid=False,
        )

        # Admin keyboard includes new buttons; customer view hides profit
        kb_str = json.dumps(admin_keyboard(o))
        self.assertIn("markpaid:", kb_str)
        self.assertIn("askparts:", kb_str)
        self.assertIn("askphoto:", kb_str)
        self.assertNotIn("Foyda", order_text(o, admin_view=False))
        self.assertIn("Foyda: 250 000 so'm", order_text(o, admin_view=True))

        # Mark paid callback
        class DummyUser:
            id = 555555

        class DummyMsg:
            async def edit_text(self, text, reply_markup=None):
                self.last = text

            async def answer(self, text, reply_markup=None):
                self.last = text

        class DummyCb:
            data = f"markpaid:{o.id}"
            from_user = DummyUser()
            message = DummyMsg()

            async def answer(self, txt="", show_alert=False):
                self.ans = txt

        asyncio.run(mark_paid_cb(DummyCb()))
        o.refresh_from_db()
        self.assertTrue(o.paid)
        self.assertIsNotNone(o.paid_at)

        # Service price edit via bot helper
        class DummyState:
            async def get_data(self):
                return {"edit_svc_id": svc.id}

            async def clear(self):
                pass

        msg = DummyMsg()
        msg.from_user = DummyUser()
        msg.text = "300000 550000"
        asyncio.run(save_es_price(msg, DummyState()))
        svc.refresh_from_db()
        self.assertEqual((svc.price_min, svc.price_max), (300000, 550000))

        # Daily report
        rep = build_daily_report_text(shop)
        self.assertIn("400 000 so'm", rep)
        self.assertIn("250 000 so'm", rep)
        sent = send_daily_reports(force=True)
        self.assertGreaterEqual(sent, 1)
        shop.refresh_from_db()
        self.assertEqual(shop.last_report_date, timezone.localdate())

    def test_help_guide_customer_and_admin(self):
        import asyncio
        from .management.commands.runbot import cb_guide, help_guide, site_kb

        owner = User.objects.create_user("helpowner", password="password123")
        Shop.objects.create(
            owner=owner,
            name="Help Servis",
            slug="help-servis",
            phone="+998901234567",
            tg_admin_ids="777888",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=10),
        )

        # /start inline markup always includes Qo'llanma button
        kb_start = site_kb()
        self.assertIn("guide:menu", str(kb_start.model_dump()))

        class DummyUser:
            def __init__(self, uid):
                self.id = uid

        class DummyMsg:
            def __init__(self, uid):
                self.from_user = DummyUser(uid)
                self.out = ""
                self.kb = None

            async def answer(self, text, reply_markup=None):
                self.out = text
                self.kb = reply_markup

            async def edit_text(self, text, reply_markup=None):
                self.out = text
                self.kb = reply_markup

        cust = DummyMsg(111222)
        asyncio.run(help_guide(cust))
        self.assertIn("Qo'llanma", cust.out)
        self.assertIn("guide:start", str(cust.kb.model_dump()))
        self.assertIn("guide:obuna", str(cust.kb.model_dump()))

        class DummyCb:
            def __init__(self, uid, data, msg):
                self.from_user = DummyUser(uid)
                self.data = data
                self.message = msg

            async def answer(self, txt="", show_alert=False):
                pass

        asyncio.run(cb_guide(DummyCb(111222, "guide:start", cust)))
        self.assertIn("/start", cust.out)
        asyncio.run(cb_guide(DummyCb(777888, "guide:obuna", cust)))
        self.assertIn("/obuna", cust.out)

        r_web = self.client.get(reverse("guide"))
        self.assertEqual(r_web.status_code, 200)
        self.assertContains(r_web, "Boshlash (/start)")

    def test_location_buttons_and_shop_coordinates(self):
        import asyncio
        from .management.commands.runbot import main_kb, send_shop_location, site_kb

        owner = User.objects.create_user("locowner", password="password123")
        shop = Shop.objects.create(
            owner=owner,
            name="Toshloq Servis",
            slug="toshloq-servis",
            phone="+998916551409",
            address="Toshloq tumani",
            latitude=40.4783,
            longitude=71.7636,
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=10),
        )
        self.assertIn("40.4783,71.7636", shop.effective_map_url)
        self.assertIn("loc:", str(site_kb(shop).model_dump()))
        kb_main = asyncio.run(main_kb(0))
        self.assertIn("📍 Lokatsiya", str(kb_main.model_dump()))

        sent_locs = []
        sent_msgs = []

        class DummyTarget:
            async def answer_location(self, latitude, longitude):
                sent_locs.append((latitude, longitude))

            async def answer(self, text, reply_markup=None):
                sent_msgs.append((text, reply_markup))

        asyncio.run(send_shop_location(DummyTarget(), shop))
        self.assertEqual(sent_locs, [(40.4783, 71.7636)])
        self.assertIn("Toshloq tumani", sent_msgs[0][0])

        r_home = self.client.get(reverse("index"))
        self.assertContains(r_home, "📍 Lokatsiya")
        r_shop = self.client.get(reverse("shop_detail", kwargs={"slug": shop.slug}))
        self.assertContains(r_shop, "📍 Lokatsiya")

        from .management.commands.runbot import save_shop_pin

        class DummyLoc:
            latitude = 40.481234
            longitude = 71.771234

        class DummyUser:
            id = 8134888252

        class DummyPinMsg:
            from_user = DummyUser()
            location = DummyLoc()

            async def answer(self, text, reply_markup=None):
                self.out = text

        class DummyPinState:
            async def get_data(self):
                return {"loc_shop_id": shop.id}

            async def clear(self):
                pass

        asyncio.run(save_shop_pin(DummyPinMsg(), DummyPinState()))
        shop.refresh_from_db()
        self.assertEqual((shop.latitude, shop.longitude), (40.481234, 71.771234))

    def test_bot_deduplicates_categories_and_skips_other_problem_button(self):
        import asyncio
        from .models import Category, Service
        from .management.commands.runbot import Flow, pick_device, start_shop_order

        owner = User.objects.create_user("dupowner", password="password123")
        shop = Shop.objects.create(
            owner=owner,
            name="Dup Servis",
            slug="dup-servis",
            phone="+998901234567",
            sub_status="active",
            expires_at=timezone.now() + timedelta(days=10),
        )
        seed_shop_services(shop)
        # Deliberately create a duplicate category to ensure start_shop_order shows each once
        dup = Category.objects.create(shop=shop, name="Telefon", icon="📱", order=99)
        Service.objects.create(category=dup, name="Ekran almashtirish", price_min=100, price_max=200, days="1 kun")

        class DummyState:
            def __init__(self):
                self.data = {}
                self.state = None

            async def update_data(self, **kwargs):
                self.data.update(kwargs)

            async def set_state(self, s):
                self.state = s

            async def clear(self):
                pass

        sent = []

        class DummyMsg:
            async def answer(self, text, reply_markup=None):
                sent.append(("answer", text, reply_markup))

            async def edit_text(self, text, reply_markup=None):
                sent.append(("edit", text, reply_markup))

        st = DummyState()
        asyncio.run(start_shop_order(DummyMsg(), st, shop))
        btns = [b.text for row in sent[0][2].inline_keyboard for b in row]
        self.assertEqual(btns.count("📱 Telefon"), 1)

        other_cat = Category.objects.get(shop=shop, name="Boshqa qurilma")
        other_svc = other_cat.services.first()
        sent.clear()

        class DummyCb:
            data = f"dev:{other_cat.id}"
            message = DummyMsg()

            async def answer(self, text="", show_alert=False):
                self.ans = text

        asyncio.run(pick_device(DummyCb(), st))
        self.assertEqual(st.state, Flow.model)
        self.assertEqual(st.data.get("sid"), other_svc.id)
        self.assertFalse(any("Boshqa muammo" in str(item) for item in sent))

    def test_webhook_handles_multiple_updates_without_router_error(self):
        import json
        from unittest.mock import patch
        from django.test import override_settings
        from .telegram import webhook_secret

        with override_settings(BOT_TOKEN="123456:TESTTOKEN", SECRET_KEY="sec"):
            sec = webhook_secret()
            payload = {
                "update_id": 1001,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 999001, "type": "private", "first_name": "Test"},
                    "from": {"id": 999001, "is_bot": False, "first_name": "Test"},
                    "text": "/start",
                    "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
                },
            }
            with patch("aiogram.client.bot.Bot.__call__", return_value=None):
                url = reverse("telegram_webhook", kwargs={"secret": sec})
                r1 = self.client.post(url, data=json.dumps(payload), content_type="application/json")
                payload["update_id"] = 1002
                payload["message"]["message_id"] = 2
                r2 = self.client.post(url, data=json.dumps(payload), content_type="application/json")
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)

    def test_safe_edit_text_and_fast_health_endpoints(self):
        import asyncio
        from aiogram.exceptions import TelegramBadRequest
        from .management.commands.runbot import safe_edit_text

        class DummyMsg:
            async def edit_text(self, text, reply_markup=None):
                raise TelegramBadRequest(method=None, message="Bad Request: message is not modified")

        msg = DummyMsg()
        res = asyncio.run(safe_edit_text(msg, "same"))
        self.assertIs(res, msg)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.head("/").status_code, 200)
