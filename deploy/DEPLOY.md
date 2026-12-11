# Serverga joylash (24/7 ishlashi uchun)

Kerak bo'ladi: Ubuntu 22.04/24.04 VPS (1 GB RAM yetadi) va domen (masalan `sayt.uz`).
Telegram sayt tugmasi uchun **https** shart, shuning uchun domen kerak.

## 1. Domenni serverga ulang
Domen sozlamalarida A-yozuv qo'shing: `sayt.uz` -> server IP manzili.

## 2. Serverga kiring va dasturlarni o'rnating
```
ssh root@SERVER_IP
apt update && apt install -y python3-venv python3-pip nginx certbot python3-certbot-nginx unzip
adduser --system --group ustaxona
```

## 3. Loyihani yuklang (o'z kompyuteringizdagi PowerShell'dan)
```
scp telefon_ustaxonasi.zip root@SERVER_IP:/opt/
```
Serverda:
```
cd /opt && unzip telefon_ustaxonasi.zip
cd telefon_ustaxonasi
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 4. .env yarating
```
cp deploy/.env.production.example .env
nano .env
```
`SAYT.UZ` o'rniga domeningizni, `BOT_TOKEN`, `OWNER_IDS` (sizning Telegram ID'ingiz) va karta/Payme/Click ma'lumotlaringizni yozing. `SECRET_KEY` uchun:
```
python3 -c "import secrets; print(secrets.token_urlsafe(50))"
```

## 5. Baza va statik fayllar
```
.venv/bin/python manage.py migrate
.venv/bin/python manage.py seed
.venv/bin/python manage.py collectstatic --noinput
.venv/bin/python manage.py createsuperuser
mkdir -p /opt/telefon_ustaxonasi/media
chown -R ustaxona:ustaxona /opt/telefon_ustaxonasi
```

## 6. Doimiy ishlaydigan xizmatlar
```
cp deploy/telefon-web.service deploy/telefon-bot.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now telefon-web telefon-bot
```

## 7. nginx va https
```
cp deploy/nginx-site.conf /etc/nginx/sites-available/telefon
nano /etc/nginx/sites-available/telefon        # SAYT.UZ ni o'zgartiring
ln -s /etc/nginx/sites-available/telefon /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
certbot --nginx -d sayt.uz
```

## 8. Tekshirish
- Brauzerda `https://sayt.uz` ochiladi
- Superadmin panel: `https://sayt.uz/owner/` (`createsuperuser` bilan kirasiz)
- `systemctl status telefon-bot` (active/running)
- Loglar: `journalctl -u telefon-bot -f`
- Telegramda botga `/start` va `/owner`

## MUHIM
- **Kompyuteringizdagi `runbot` va tunnelni o'chiring.** Bir token bilan ikkita bot bir vaqtda ishlasa, Telegram xato beradi.
- Payme webhook manzili: `https://sayt.uz/api/payme/`
- Click Prepare/Complete webhook manzili: `https://sayt.uz/api/click/`
- Yangilash: yangi fayllarni yuklab, `systemctl restart telefon-web telefon-bot`.
- Zaxira: `db.sqlite3` va `media/` papkasini muntazam nusxalab turing (yoki botda `/backup` yozing).
