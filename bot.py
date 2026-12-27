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

# Evita enviar más de una vez el mensaje de cierre si el proceso recibe SIGTERM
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


def now_culiacan_str() -> str:
    return datetime.now(CULIACAN_TZ).strftime("%d/%m/%Y %I:%M %p (Culiacán UTC-7)")


def parse_price(raw_extracted: Any, raw_text: Any) -> Optional[float]:
    if isinstance(raw_extracted, (int, float)) and raw_extracted > 0:
        return float(raw_extracted)
    if not raw_text:
        return None
    cleaned = re.sub(r"[^\d.,]", "", str(raw_text))
    if not cleaned:
        return None
    # Formato típico México: 14,999.00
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
    # GREEN-API requiere URL directa http/https y caption <= 1024 caracteres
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

    # 1. Debe ser Xbox Series X
    if "xbox" not in title_l:
        return False, "No es Xbox"
    if not ("series x" in title_l or "serie x" in title_l):
        return False, "No es Series X"

    # 2. Debe ser versión de 1TB
    has_1tb = bool(re.search(r"\b1\s*tb\b", title_l))
    if not has_1tb:
        return False, "No especifica 1TB"

    # 3. Excluir accesorios, Series S, 2TB, usados, reacondicionados
    for kw in config.get("excluded_keywords", []):
        if kw.lower() in title_l:
            return False, f"Excluido por palabra clave: {kw}"

    # 4. Excluir si Google Shopping marca condición de segunda mano/usado
    if item.get("second_hand_condition"):
        return False, f"Condición no nueva: {item.get('second_hand_condition')}"

    # 5. Validar tienda oficial (allowlist)
    if not any(store.lower() in source_l for store in config.get("official_stores", [])):
        return False, f"Tienda fuera de lista oficial: {source}"

    # 6. Validar disponibilidad de envío / stock
    for dkw in config.get("excluded_delivery_keywords", []):
        if dkw.lower() in delivery_l:
            return False, f"Sin envío/stock ({delivery})"

    # 7. Validar precio razonable (filtra controles, skins o fraudes)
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
        "sort_by": "1",  # Precio de menor a mayor
        "api_key": SERPAPI_KEY,
    }
    resp = requests.get("https://serpapi.com/search.json", params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"Error de SerpApi: {data['error']}")
    return data.get("shopping_results", []) or []


def resolve_direct_store_link(offer: Dict[str, Any], config: Dict[str, Any]) -> str:
    """
    Si hay oferta real que notificar, intenta obtener el enlace directo a la tienda
    usando SerpApi Immersive Product API (solo consume 1 búsqueda extra al avisar).
    """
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

        # Prioriza la misma tienda oficial encontrada
        for s in stores:
            s_name = str(s.get("name") or "").lower()
            s_link = s.get("link")
            if s_link and (target_source in s_name or s_name in target_source):
                return s_link

        # Si no coincide el nombre exacto, toma el primer link directo
        for s in stores:
            if s.get("link"):
                return s["link"]
    except Exception as exc:
        print(f"[AVISO] No se pudo resolver link directo, uso product_link: {exc}")

    return fallback


def find_best_offer(config: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Retorna (mejor_oferta, consulta_exitosa).
    Si hubo error de red/API en TODAS las búsquedas, consulta_exitosa=False
    para no emitir una falsa alerta de 'agotado'.
    """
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
            ok, reason = is_valid_xbox_series_x_1tb(item, config)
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

    # Ordenar de menor a mayor precio y deducir la mejor oferta
    valid_offers.sort(key=lambda x: x["price"])
    return valid_offers[0], True


def build_offer_message(
    offer: Dict[str, Any],
    direct_link: str,
    config: Dict[str, Any],
    prev_price: Optional[float],
    reason_header: str,
) -> str:
    price = offer["price"]
    old_price = offer.get("old_price")
    ref_price = float(config.get("reference_price_mxn", 14999.0))
    cp = config.get("target_postal_code", "80050")

    # Calcular indicador de oferta / descuento % / bajada
    badges: List[str] = []
    if old_price and old_price > price:
        pct = ((old_price - price) / old_price) * 100
        badges.append(f"🔥 Oferta en tienda: -{pct:.1f}% (antes {format_mxn(old_price)})")
    if prev_price is not None and price < prev_price:
        drop = prev_price - price
        pct_drop = (drop / prev_price) * 100
        badges.append(
            f"📉 Bajó {format_mxn(drop)} (-{pct_drop:.1f}%) vs último aviso ({format_mxn(prev_price)})"
        )
    elif price < ref_price:
        diff = ref_price - price
        pct_ref = (diff / ref_price) * 100
        badges.append(
            f"🏷️ -{pct_ref:.1f}% debajo de tu referencia ({format_mxn(ref_price)})"
        )
    if offer.get("tag"):
        badges.append(f"Etiqueta: {offer['tag']}")

    badge_block = "\n".join(badges) if badges else "Precio regular monitoreado (nuevo mínimo detectado)"

    delivery_raw = offer.get("delivery") or ""
    if delivery_raw:
        delivery_text = f"Disponible hacia Culiacán (CP {cp}) — {delivery_raw} (confirmar CP en checkout)"
    else:
        delivery_text = f"En stock (confirmar cobertura exacta a CP {cp} en checkout)"

    # Mantener compacto (<= 1000 chars) para enviarlo como caption de la imagen en WhatsApp
    lines = [
        reason_header,
        "",
        f"💰 *Precio:* {format_mxn(price)}",
        f"🎮 *Producto:* {offer['title']}",
        f"🏪 *Tienda:* {offer['source']}",
        f"📦 *Envío:* {delivery_text}",
        f"{badge_block}",
        f"🛒 *Link directo:* {direct_link}",
        "",
        f"⚠️ Verifica que diga nuevo y vendido por {offer['source']}.",
        f"🕒 {now_culiacan_str()}",
    ]
    return "\n".join(lines)


def should_send_inactivity_notice(state: Dict[str, Any], config: Dict[str, Any]) -> bool:
    days_limit = int(config.get("inactivity_notice_days", 50))
    if days_limit <= 0:
        return False

    now = datetime.now(timezone.utc)
    ref_ts = state.get("last_notification_utc") or state.get("last_inactivity_notice_utc")
    if not ref_ts:
        return False
    try:
        last_dt = datetime.fromisoformat(ref_ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (now - last_dt) >= timedelta(days=days_limit)


def handle_sleep_signal(signum, _frame):
    """
    Si el bot corre en un servicio que se duerme o envía SIGTERM antes de pausarse
    (por ejemplo Render Free), avisa 'No se ha encontrado ofertas'.
    """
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
        "last_inactivity_notice_utc": None,
    })

    recipients = get_recipients(config)
    if not recipients:
        print("[ERROR] No hay destinatarios de WhatsApp configurados.")
        sys.exit(1)

    now_iso = datetime.now(timezone.utc).isoformat()
    best_offer, query_ok = find_best_offer(config)

    if not query_ok:
        print("[ERROR] Fallaron todas las consultas a SerpApi; no se actualiza stock para evitar falsas alertas.")
        sys.exit(1)

    state["last_check_utc"] = now_iso
    prev_in_stock: Optional[bool] = state.get("in_stock")
    prev_price: Optional[float] = state.get("last_notified_price")

    # CASO 1: Producto agotado (sin ofertas válidas en ninguna tienda oficial)
    if best_offer is None:
        print("[INFO] No se encontraron ofertas válidas en stock.")
        if prev_in_stock is True:
            msg = (
                "🚫 *Xbox Series X 1TB AGOTADA*\n\n"
                "Actualmente no se encontró stock nuevo con envío en las tiendas oficiales de México "
                f"(referencia previa: {state.get('last_store') or 'N/A'}).\n"
                "Te avisaremos en cuanto vuelva a estar disponible.\n"
                f"🕒 {now_culiacan_str()}"
            )
            if broadcast_whatsapp(recipients, msg):
                state["last_notification_utc"] = now_iso
        elif should_send_inactivity_notice(state, config):
            msg = (
                "😴 *No se ha encontrado ofertas*\n"
                "El bot sigue activo revisando tiendas oficiales 3 veces al día.\n"
                f"🕒 {now_culiacan_str()}"
            )
            if broadcast_whatsapp(recipients, msg):
                state["last_inactivity_notice_utc"] = now_iso

        state["in_stock"] = False
        save_json(STATE_PATH, state)
        return

    # CASO 2: Sí hay oferta válida en stock
    current_price = best_offer["price"]
    print(f"[INFO] Mejor oferta: {format_mxn(current_price)} | {best_offer['source']} | {best_offer['title']}")

    notify = False
    header = ""

    if prev_in_stock is False:
        notify = True
        header = "✅ *¡XBOX SERIES X 1TB VOLVIÓ A ESTAR DISPONIBLE!*"
    elif prev_price is None:
        notify = True
        header = "🎮 *MONITOR ACTIVO: MEJOR PRECIO INICIAL DETECTADO*"
    elif current_price < float(prev_price):
        notify = True
        header = "🚨 *¡BAJÓ DE PRECIO! NUEVO MÍNIMO DETECTADO*"

    if notify:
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
            state["last_notified_price"] = current_price
            state["last_product_title"] = best_offer["title"]
            state["last_store"] = best_offer["source"]
            state["last_notification_utc"] = now_iso
    else:
        print(
            f"[INFO] Sin mejora ({format_mxn(current_price)} >= último aviso {format_mxn(prev_price)}). "
            "No se envía mensaje."
        )
        if should_send_inactivity_notice(state, config):
            msg = (
                "😴 *No se ha encontrado ofertas*\n"
                f"Precio más bajo actual: {format_mxn(current_price)} en {best_offer['source']} "
                f"(no mejora tu último aviso de {format_mxn(prev_price)}).\n"
                f"🕒 {now_culiacan_str()}"
            )
            if broadcast_whatsapp(recipients, msg):
                state["last_inactivity_notice_utc"] = now_iso

    state["in_stock"] = True
    save_json(STATE_PATH, state)


if __name__ == "__main__":
    main()