# Bepul 24/7 joylash (PythonAnywhere — karta shart emas)

PythonAnywhere bepul tarifida **sayt ham, Telegram bot ham (Webhook orqali) 24/7 tekin ishlaydi**, `db.sqlite3` o'chib ketmaydi va bepul `https://LOGIN.pythonanywhere.com` manzil beriladi.

---

## 1. Ro'yxatdan o'tish
1. [pythonanywhere.com](https://www.pythonanywhere.com/) ga kiring → **Pricing & signup** → **Create a Beginner account** (bepul).
2. Login tanlang (masalan: `ustahub` → saytingiz `https://ustahub.pythonanywhere.com` bo'ladi).

## 2. Loyihani yuklash
1. **Files** bo'limiga kiring → kompyuterdagi `dist/telefon_ustaxonasi.zip` faylini yuklang (**Upload a file**).
2. **Consoles** → **Bash** konsolini oching va quyidagilarni bajaring:

```bash
unzip telefon_ustaxonasi.zip
cd telefon_ustaxonasi
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 3. `.env` yaratish
Bash konsolida:
```bash
cp deploy/.env.production.example .env
nano .env
```
Ichiga yozing (`LOGIN` o'rniga o'z loginingizni qo'ying):
```env
BOT_TOKEN=8835319866:...
BOT_USERNAME=telustaxonabot
ADMIN_IDS=8134888252
OWNER_IDS=8134888252
SITE_URL=https://LOGIN.pythonanywhere.com
HTTPS_PROXY=http://proxy.server:3128
DEBUG=0
ALLOWED_HOSTS=LOGIN.pythonanywhere.com
SECRET_KEY=bu-yerga-uzun-tasodifiy-matn-yozing
```
*(Eslatma: PythonAnywhere bepul tarifida Telegramga chiqish uchun `HTTPS_PROXY=http://proxy.server:3128` bo'lishi shart!)*

## 4. Baza va statik fayllar
```bash
python manage.py migrate
python manage.py seed
python manage.py createsuperuser
python manage.py collectstatic --noinput
mkdir -p media
```

## 5. Web ilovani yoqish
1. PythonAnywhere → **Web** bo'limi → **Add a new web app** → **Manual configuration** → **Python 3.12**.
2. **Virtualenv** bo'limiga yozing:
   `/home/LOGIN/telefon_ustaxonasi/.venv`
3. **Static files** jadvaliga 2 ta qator qo'shing:
   - URL: `/static/` → Directory: `/home/LOGIN/telefon_ustaxonasi/staticfiles`
   - URL: `/media/` → Directory: `/home/LOGIN/telefon_ustaxonasi/media`
4. **WSGI configuration file** havolasini oching, ichidagi hamma narsani o'chirib, shuni yozing (`LOGIN` ni almashtiring):

```python
import os, sys
from dotenv import load_dotenv

path = '/home/LOGIN/telefon_ustaxonasi'
if path not in sys.path:
    sys.path.insert(0, path)

load_dotenv(os.path.join(path, '.env'))
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'

from django.core.wsgi import get_wsgi_application
application = get_wsgi_application()
```

5. Yuqoridagi yashil **Reload** tugmasini bosing.

## 6. Telegram botni ulash (Webhook)
Bash konsolida:
```bash
cd ~/telefon_ustaxonasi
source .venv/bin/activate
python manage.py setwebhook
```
*(Muhim: kompyuteringizdagi lokal `runbot` ni o'chiring — endi bot serverda 24/7 o'zi ishlaydi!)*

## 7. Kunlik obuna tekshiruvi (1 ta bepul task)
PythonAnywhere → **Tasks** → **Scheduled tasks** ga qo'shing:
`/home/LOGIN/telefon_ustaxonasi/.venv/bin/python /home/LOGIN/telefon_ustaxonasi/manage.py check_subscriptions`
Har kuni 1 marta ishlab, muddati tugagan ustaxonalarni avtomatik bloklaydi va ogohlantirish yuboradi.
