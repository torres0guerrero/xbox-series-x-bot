import json
import os
import re
import signal
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"

# Culiacán, Sinaloa (America/Mazatlan) usa UTC-7 todo el año (sin horario de verano)
CULIACAN_TZ = timezone(timedelta(hours=-7))

SERPAPI_KEY = os.environ.get("SERPAPI_API_KEY", "").strip()
GREEN_API_URL = os.environ.get("GREEN_API_URL", "https://api.green-api.com").rstrip("/")
GREEN_API_ID = os.environ.get("GREEN_API_ID_INSTANCE", "").strip()
GREEN_API_TOKEN = os.environ.get("GREEN_API_TOKEN", "").strip()
ENV_RECIPIENTS = os.environ.get("WHATSAPP_RECIPIENTS", "").strip()

_shutdown_notified = False
_sent_message_in_run = False


def load_json(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return default.copy()
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def get_recipients(config: Dict[str, Any]) -> List[str]:
    if ENV_RECIPIENTS:
        return [r.strip() for r in ENV_RECIPIENTS.split(",") if r.strip()]
    return [r.strip() for r in config.get("whatsapp_recipients", []) if r.strip()]


def format_mxn(value: float) -> str:
    return f"${value:,.2f} MXN"


def now_culiacan_dt() -> datetime:
    return datetime.now(CULIACAN_TZ)


def now_culiacan_str() -> str:
    return now_culiacan_dt().strftime("%d/%m/%Y %I:%M %p (Culiacán UTC-7)")


def make_offer_fingerprint(offer: Dict[str, Any]) -> str:
    price = round(float(offer["price"]), 2)
    store = re.sub(r"\s+", " ", str(offer.get("source") or "").strip().lower())
    title = re.sub(r"\s+", " ", str(offer.get("title") or "").strip().lower())
    return f"{price:.2f}|{store}|{title}"


def parse_price(raw_extracted: Any, raw_text: Any) -> Optional[float]:
    if isinstance(raw_extracted, (int, float)) and raw_extracted > 0:
        return float(raw_extracted)
    if not raw_text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", str(raw_text))
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def send_whatsapp_text(chat_id: str, message: str) -> bool:
    if not (GREEN_API_ID and GREEN_API_TOKEN):
        print("[SIMULACIÓN WHATSAPP TEXTO] ->", chat_id)
        print(message)
        return True

    url = f"{GREEN_API_URL}/waInstance{GREEN_API_ID}/sendMessage/{GREEN_API_TOKEN}"
    payload = {
        "chatId": chat_id,
        "message": message[:20000],
        "linkPreview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=20)
        ok = resp.status_code == 200
        if not ok:
            print(f"[ERROR sendMessage {chat_id}] {resp.status_code}: {resp.text}")
        return ok
    except requests.RequestException as exc:
        print(f"[EXCEPCIÓN sendMessage {chat_id}] {exc}")
        return False


def send_whatsapp_image(chat_id: str, image_url: str, caption: str) -> bool:
    if not image_url or not image_url.startswith(("http://", "https://")):
        return send_whatsapp_text(chat_id, caption)

    if len(caption) > 1000:
        caption = caption[:997] + "..."

    if not (GREEN_API_ID and GREEN_API_TOKEN):
        print("[SIMULACIÓN WHATSAPP IMAGEN] ->", chat_id, image_url)
        print(caption)
        return True

    url = f"{GREEN_API_URL}/waInstance{GREEN_API_ID}/sendFileByUrl/{GREEN_API_TOKEN}"
    payload = {
        "chatId": chat_id,
        "urlFile": image_url,
        "fileName": "xbox_series_x.jpg",
        "caption": caption,
    }
    try:
        resp = requests.post(url, json=payload, timeout=30)
        if resp.status_code == 200:
            return True
        print(f"[AVISO sendFileByUrl {chat_id}] {resp.status_code}: {resp.text} -> Fallback a texto")
    except requests.RequestException as exc:
        print(f"[EXCEPCIÓN sendFileByUrl {chat_id}] {exc} -> Fallback a texto")

    return send_whatsapp_text(chat_id, caption)


def broadcast_whatsapp(
    recipients: List[str],
    message: str,
    image_url: Optional[str] = None,
) -> bool:
    global _sent_message_in_run
    any_ok = False
    for chat_id in recipients:
        if image_url:
            ok = send_whatsapp_image(chat_id, image_url, message)
        else:
            ok = send_whatsapp_text(chat_id, message)
        any_ok = any_ok or ok
    if any_ok:
        _sent_message_in_run = True
    return any_ok


def is_valid_xbox_series_x_1tb(
    item: Dict[str, Any],
    config: Dict[str, Any],
) -> Tuple[bool, Optional[str]]:
    title = str(item.get("title") or "").strip()
    title_l = title.lower()
    source = str(item.get("source") or "").strip()
    source_l = source.lower()
    delivery = str(item.get("delivery") or "").strip()
    delivery_l = delivery.lower()

    if "xbox" not in title_l:
        return False, "No es Xbox"
    if not ("series x" in title_l or "serie x" in title_l):
        return False, "No es Series X"
    if not re.search(r"\b1\s*tb\b", title_l):
        return False, "No especifica 1TB"

    for kw in config.get("excluded_keywords", []):
        if kw.lower() in title_l:
            return False, f"Excluido por palabra clave: {kw}"

    if item.get("second_hand_condition"):
        return False, f"Condición no nueva: {item.get('second_hand_condition')}"

    if not any(store.lower() in source_l for store in config.get("official_stores", [])):
        return False, f"Tienda fuera de lista oficial: {source}"

    for dkw in config.get("excluded_delivery_keywords", []):
        if dkw.lower() in delivery_l:
            return False, f"Sin envío/stock ({delivery})"

    price = parse_price(item.get("extracted_price"), item.get("price"))
    min_price = float(config.get("min_sane_price_mxn", 7000.0))
    if price is None or price < min_price:
        return False, f"Precio inválido o sospechosamente bajo: {price}"

    return True, None


def fetch_google_shopping(query: str, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    params = {
        "engine": "google_shopping",
        "q": query,
        "google_domain": "google.com.mx",
        "gl": "mx",
        "hl": "es",
        "location": config.get("location", "Culiacan, Sinaloa, Mexico"),
        "sort_by": "1",
        "api_key": SERPAPI_KEY,
    }
    resp = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"Error de SerpApi: {data['error']}")
    return data.get("shopping_results", []) or []


def resolve_direct_store_link(offer: Dict[str, Any], config: Dict[str, Any]) -> str:
    fallback = offer.get("product_link") or offer.get("link") or ""
    if not config.get("use_immersive_direct_link", True):
        return fallback

    page_token = offer.get("immersive_product_page_token")
    if not page_token:
        return fallback

    try:
        params = {
            "engine": "google_immersive_product",
            "page_token": page_token,
            "api_key": SERPAPI_KEY,
        }
        resp = requests.get("https://serpapi.com/search.json", params=params, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        stores = (data.get("product_results") or {}).get("stores") or []
        target_source = str(offer.get("source") or "").lower()

        for s in stores:
            s_name = str(s.get("name") or "").lower()
            s_link = s.get("link")
            if s_link and (target_source in s_name or s_name in target_source):
                return s_link

        for s in stores:
            if s.get("link"):
                return s["link"]
    except Exception as exc:
        print(f"[AVISO] No se pudo resolver link directo, uso product_link: {exc}")

    return fallback


def find_best_offer(config: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
    valid_offers: List[Dict[str, Any]] = []
    any_query_ok = False

    for query in config.get("search_queries", []):
        try:
            items = fetch_google_shopping(query, config)
            any_query_ok = True
        except Exception as exc:
            print(f"[ERROR consultando '{query}'] {exc}")
            continue

        for item in items:
            ok, _reason = is_valid_xbox_series_x_1tb(item, config)
            if not ok:
                continue
            price = parse_price(item.get("extracted_price"), item.get("price"))
            old_price = parse_price(item.get("extracted_old_price"), item.get("old_price"))
            thumbnail = str(item.get("thumbnail") or "").strip()

            valid_offers.append({
                "title": str(item.get("title") or "").strip(),
                "price": price,
                "old_price": old_price,
                "source": str(item.get("source") or "").strip(),
                "delivery": str(item.get("delivery") or "").strip(),
                "product_link": item.get("product_link") or "",
                "link": item.get("link") or "",
                "immersive_product_page_token": item.get("immersive_product_page_token"),
                "thumbnail": thumbnail if thumbnail.startswith(("http://", "https://")) else None,
                "tag": item.get("tag") or "",
            })

    if not valid_offers:
        return None, any_query_ok

    valid_offers.sort(key=lambda x: x["price"])
    return valid_offers[0], True


def build_offer_message(
    offer: Dict[str, Any],
    direct_link: str,
    config: Dict[str, Any],
    prev_price: Optional[float],
    reason_header: str,
) -> str:
    price = round(float(offer["price"]), 2)
    old_price = offer.get("old_price")
    ref_price = round(float(config.get("reference_price_mxn", 14999.0)), 2)
    cp = config.get("target_postal_code", "80050")

    badges: List[str] = []

    # Comparación directa contra el último precio reportado (baja, subida o igual)
    if prev_price is not None:
        prev_r = round(float(prev_price), 2)
        if price < prev_r:
            drop = prev_r - price
            pct_drop = (drop / prev_r) * 100
            badges.append(
                f"📉 Bajó {format_mxn(drop)} (-{pct_drop:.1f}%) vs reporte anterior ({format_mxn(prev_r)})"
            )
        elif price > prev_r:
            rise = price - prev_r
            pct_rise = (rise / prev_r) * 100
            badges.append(
                f"📈 Subió {format_mxn(rise)} (+{pct_rise:.1f}%) vs reporte anterior ({format_mxn(prev_r)})"
            )
        else:
            badges.append(f"➖ Igual al reporte anterior ({format_mxn(prev_r)})")

    # Oferta tachada en la tienda
    if old_price and round(float(old_price), 2) > price:
        old_r = round(float(old_price), 2)
        pct = ((old_r - price) / old_r) * 100
        badges.append(f"🔥 Oferta en tienda: -{pct:.1f}% (antes {format_mxn(old_r)})")

    # Comparación contra tu precio de referencia
    if price < ref_price:
        pct_ref = ((ref_price - price) / ref_price) * 100
        badges.append(f"🏷️ -{pct_ref:.1f}% debajo de tu referencia ({format_mxn(ref_price)})")
    elif price > ref_price:
        pct_ref = ((price - ref_price) / ref_price) * 100
        badges.append(f"🏷️ +{pct_ref:.1f}% arriba de tu referencia ({format_mxn(ref_price)})")
    else:
        badges.append(f"🏷️ Igual a tu referencia ({format_mxn(ref_price)})")

    if offer.get("tag"):
        badges.append(f"Etiqueta: {offer['tag']}")

    badge_block = "\n".join(badges)

    delivery_raw = offer.get("delivery") or ""
    if delivery_raw:
        delivery_text = f"Disponible hacia Culiacán (CP {cp}) — {delivery_raw} (confirmar CP en checkout)"
    else:
        delivery_text = f"En stock (confirmar cobertura exacta a CP {cp} en checkout)"

    lines = [
        reason_header,
        "",
        f"💰 *Precio:* {format_mxn(price)}",
        f"{badge_block}",
        f"🎮 *Producto:* {offer['title']}",
        f"🏪 *Tienda:* {offer['source']}",
        f"📦 *Envío:* {delivery_text}",
        f"🛒 *Link directo:* {direct_link}",
        "",
        f"⚠️ Verifica que diga nuevo y vendido por {offer['source']}.",
        f"🕒 {now_culiacan_str()}",
    ]
    return "\n".join(lines)


def handle_sleep_signal(signum, _frame):
    global _shutdown_notified
    if _shutdown_notified or _sent_message_in_run:
        sys.exit(0)
    _shutdown_notified = True
    try:
        config = load_json(CONFIG_PATH, {})
        if config.get("send_notice_before_sleep", True):
            recipients = get_recipients(config)
            if recipients:
                msg = (
                    "😴 *No se ha encontrado ofertas*\n"
                    "Aviso preventivo antes de entrar en inactividad / pausa del servicio.\n"
                    f"🕒 {now_culiacan_str()}"
                )
                broadcast_whatsapp(recipients, msg)
    finally:
        sys.exit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, handle_sleep_signal)

    if not SERPAPI_KEY:
        print("[ERROR] Falta la variable de entorno SERPAPI_API_KEY.")
        sys.exit(1)

    config = load_json(CONFIG_PATH, {})
    state = load_json(STATE_PATH, {
        "last_notified_price": None,
        "in_stock": None,
        "last_product_title": None,
        "last_store": None,
        "last_check_utc": None,
        "last_notification_utc": None,
        "last_day_culiacan": None,
        "seen_today": [],
    })

    recipients = get_recipients(config)
    if not recipients:
        print("[ERROR] No hay destinatarios de WhatsApp configurados.")
        sys.exit(1)

    now_iso = datetime.now(timezone.utc).isoformat()
    today_culiacan = now_culiacan_dt().strftime("%Y-%m-%d")

    # Reinicia el registro del día al cambiar de fecha en Culiacán (UTC-7)
    seen_today: List[str] = state.get("seen_today") if isinstance(state.get("seen_today"), list) else []
    if state.get("last_day_culiacan") != today_culiacan:
        seen_today = []
        state["last_day_culiacan"] = today_culiacan

    best_offer, query_ok = find_best_offer(config)

    if not query_ok:
        print("[ERROR] Fallaron todas las consultas a SerpApi; no se actualiza estado.")
        sys.exit(1)

    state["last_check_utc"] = now_iso
    prev_in_stock: Optional[bool] = state.get("in_stock")
    prev_price: Optional[float] = state.get("last_notified_price")

    # CASO 1: Sin stock disponible en tiendas oficiales
    if best_offer is None:
        print("[INFO] No se encontraron ofertas válidas en stock.")
        out_fp = "AGOTADO"

        if out_fp in seen_today:
            print("[INFO] Ya se reportó agotado hoy -> enviando 'no se encontro nada nuevo'.")
            if broadcast_whatsapp(recipients, "no se encontro nada nuevo"):
                state["last_notification_utc"] = now_iso
        else:
            if prev_in_stock is True:
                msg = (
                    "🚫 *Xbox Series X 1TB AGOTADA*\n\n"
                    "No se encontró stock nuevo con envío en las tiendas oficiales de México "
                    f"(referencia previa: {state.get('last_store') or 'N/A'}).\n"
                    f"🕒 {now_culiacan_str()}"
                )
            else:
                msg = (
                    "🚫 *Reporte de revisión: Sin stock disponible*\n\n"
                    "No se encontró Xbox Series X 1TB nueva con envío en tiendas oficiales.\n"
                    f"🕒 {now_culiacan_str()}"
                )
            if broadcast_whatsapp(recipients, msg):
                seen_today.append(out_fp)
                state["last_notification_utc"] = now_iso

        state["in_stock"] = False
        state["seen_today"] = seen_today
        save_json(STATE_PATH, state)
        return

    # CASO 2: Sí hay oferta válida en stock
    current_price = round(float(best_offer["price"]), 2)
    offer_fp = make_offer_fingerprint(best_offer)
    print(f"[INFO] Mejor oferta: {format_mxn(current_price)} | {best_offer['source']} | {best_offer['title']}")

    # Si ya se encontró exactamente la misma oferta hoy (precio + tienda + producto)
    if offer_fp in seen_today:
        print("[INFO] Misma oferta ya reportada hoy -> enviando 'no se encontro nada nuevo'.")
        if broadcast_whatsapp(recipients, "no se encontro nada nuevo"):
            state["last_notification_utc"] = now_iso
        state["in_stock"] = True
        state["seen_today"] = seen_today
        save_json(STATE_PATH, state)
        return

    # Primera revisión del día o cambio de precio / tienda / producto
    if prev_in_stock is False:
        header = "✅ *¡XBOX SERIES X 1TB VOLVIÓ A ESTAR DISPONIBLE!*"
    elif prev_price is None:
        header = "🎮 *REPORTE DE PRECIO (INICIAL)*"
    elif current_price < round(float(prev_price), 2):
        header = "📉 *¡BAJÓ DE PRECIO!*"
    elif current_price > round(float(prev_price), 2):
        header = "📈 *SUBIÓ DE PRECIO*"
    else:
        header = "🎮 *REPORTE DE PRECIO (SIN CAMBIO)*"

    direct_link = resolve_direct_store_link(best_offer, config)
    msg = build_offer_message(
        offer=best_offer,
        direct_link=direct_link,
        config=config,
        prev_price=prev_price,
        reason_header=header,
    )
    sent = broadcast_whatsapp(recipients, msg, image_url=best_offer.get("thumbnail"))
    if sent:
        seen_today.append(offer_fp)
        state["last_notified_price"] = current_price
        state["last_product_title"] = best_offer["title"]
        state["last_store"] = best_offer["source"]
        state["last_notification_utc"] = now_iso

    state["in_stock"] = True
    state["seen_today"] = seen_today
    save_json(STATE_PATH, state)


if __name__ == "__main__":
    main()