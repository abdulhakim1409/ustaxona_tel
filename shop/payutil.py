"""To'lov (Telegram, Payme, Click) uchun yordamchi funksiyalar."""
import base64
import hashlib
from urllib.parse import urlencode

CURRENCY = "UZS"


def payload_for(order_id):
    return f"order:{int(order_id)}"


def payload_id(payload):
    """'order:5' -> 5, noto'g'ri bo'lsa None."""
    if isinstance(payload, str) and payload.startswith("order:") and payload[6:].isdigit():
        return int(payload[6:])
    return None


def to_tiyin(sum_amount):
    """So'm -> tiyin (1 so'm = 100 tiyin)."""
    return int(sum_amount) * 100


def from_tiyin(amount):
    return int(amount) // 100


def amount_ok(total_amount, currency, final_price):
    """To'lov summasi va valyutasi buyurtmadagi yakuniy narxga mosmi."""
    return bool(final_price) and currency == CURRENCY and int(total_amount) == to_tiyin(final_price)


def parse_narx_args(args):
    """'/narx UST-1005 350000' -> (buyurtma_pk, summa) yoki None."""
    parts = (args or "").split()
    if len(parts) < 2:
        return None
    t = parts[0].strip().upper().replace("UST-", "")
    amount = "".join(parts[1:])
    if not t.isdigit() or int(t) <= 1000 or not amount.isdigit() or int(amount) <= 0:
        return None
    return int(t) - 1000, int(amount)


def build_payme_url(merchant_id, billing_id, amount_sum, return_url=""):
    """Payme Checkout havolasi yaratadi."""
    if not merchant_id:
        return ""
    params = f"m={merchant_id};ac.billing_id={int(billing_id)};a={to_tiyin(amount_sum)}"
    if return_url:
        params += f";c={return_url}"
    encoded = base64.b64encode(params.encode()).decode()
    return f"https://checkout.paycom.uz/{encoded}"


def build_click_url(service_id, merchant_id, billing_id, amount_sum, return_url=""):
    """Click Checkout havolasi yaratadi."""
    if not service_id or not merchant_id:
        return ""
    q = {
        "service_id": service_id,
        "merchant_id": merchant_id,
        "amount": int(amount_sum),
        "transaction_param": str(int(billing_id)),
    }
    if return_url:
        q["return_url"] = return_url
    return f"https://my.click.uz/services/pay?{urlencode(q)}"


def click_signature(click_trans_id, service_id, secret_key, merchant_trans_id,
                    amount, action, sign_time, merchant_prepare_id=""):
    """Click MD5 imzo tekshiruvi."""
    parts = [
        str(click_trans_id),
        str(service_id),
        str(secret_key),
        str(merchant_trans_id),
    ]
    if str(action) == "1":
        parts.append(str(merchant_prepare_id))
    parts.extend([str(amount), str(action), str(sign_time)])
    return hashlib.md5("".join(parts).encode()).hexdigest()


def verify_payme_auth(auth_header, secret_key):
    """Payme HTTP Basic Auth ('Paycom:<secret_key>') tekshiruvi."""
    if not secret_key or not auth_header or not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
        return decoded == f"Paycom:{secret_key}"
    except Exception:
        return False
