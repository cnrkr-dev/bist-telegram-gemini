"""
Cloudflare Python Worker — BIST Telegram Bot Webhook
--------------------------------------------------
Listens for Telegram webhook updates, queries `public.bist_daily_scores_gemini`
in Supabase via PostgREST, and replies with price, scores, support/resistance
levels, and buy recommendation.

Required Cloudflare Worker Secrets:
  - SUPABASE_URL
  - SUPABASE_SERVICE_KEY
  - TELEGRAM_BOT_TOKEN
  - TELEGRAM_CHAT_ID (optional restriction: single or comma-separated chat IDs)
"""

from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import quote

from pyodide.http import pyfetch
from workers import Response, WorkerEntrypoint

TABLE_NAME = "bist_daily_scores_gemini"

REC_EMOJIS = {
    "GUCLU_AL": "🟢",
    "AL": "🔵",
    "TEPKI_ALIMI": "🟡",
    "IZLE": "⚪",
    "ZAYIF": "🔴",
}

REC_LABELS = {
    "GUCLU_AL": "🟢 GÜÇLÜ AL",
    "AL": "🔵 AL",
    "TEPKI_ALIMI": "🟡 TEPKİ ALIMI",
    "IZLE": "⚪ İZLE",
    "ZAYIF": "🔴 ZAYIF",
}


def fmt_num(val: Any, decimals: int = 2, suffix: str = "") -> str:
    if val is None:
        return "-"
    try:
        return f"{float(val):.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return "-"


def fmt_signed_pct(val: Any) -> str:
    if val is None:
        return "-"
    try:
        v = float(val)
        sign = "+" if v > 0 else ""
        return f"{sign}{v:.2f}%"
    except (TypeError, ValueError):
        return "-"


def normalize_ticker(raw_text: str) -> str:
    token = raw_text.strip().split()[0]
    token = token.lstrip("/")
    if "@" in token:
        token = token.split("@", 1)[0]
    token = token.upper()
    if token.endswith(".E"):
        token = token[:-2]
    return re.sub(r"[^A-Z0-9]", "", token)


def format_stock_reply(rows: list[dict[str, Any]]) -> str:
    row = rows[0]
    ticker = html.escape(str(row.get("ticker", "-")))
    trade_date = html.escape(str(row.get("trade_date", "-")))
    rec_raw = str(row.get("recommendation", "IZLE"))
    rec_label = REC_LABELS.get(rec_raw, rec_raw)
    bist100_tag = " • BIST 100" if row.get("bist_100_index") == 1 else ""

    signals = row.get("signals") or []
    signals_str = (
        "\n• " + "\n• ".join(html.escape(str(s)) for s in signals)
        if signals
        else "\n• Belirgin sinyal yok"
    )

    history_lines: list[str] = []
    for h in rows:
        h_date = html.escape(str(h.get("trade_date", "-"))[5:])  # MM-DD
        h_emoji = REC_EMOJIS.get(str(h.get("recommendation", "")), "⚪")
        history_lines.append(
            f"<code>{h_date}</code> | <b>{fmt_num(h.get('closing_price'), 2, '₺')}</b> "
            f"({fmt_signed_pct(h.get('change_pct'))}) | "
            f"Skor: <b>{fmt_num(h.get('total_score'), 1)}</b> "
            f"(Kur: {fmt_num(h.get('institutional_score'), 0)}) {h_emoji}"
        )

    score_trend_note = ""
    if len(rows) >= 2 and rows[0].get("total_score") is not None and rows[-1].get("total_score") is not None:
        diff = float(rows[0]["total_score"]) - float(rows[-1]["total_score"])
        sign = "+" if diff > 0 else ""
        score_trend_note = f" ({len(rows)}g değişim: {sign}{diff:.1f})"

    history_block = "\n".join(history_lines)

    return (
        f"📊 <b>{ticker}</b> ({trade_date}{bist100_tag})\n"
        f"📌 <b>Öneri:</b> {rec_label}\n\n"
        f"💰 <b>Fiyat Bilgileri</b>\n"
        f"• Kapanış: <b>{fmt_num(row.get('closing_price'), 2, ' ₺')}</b> ({fmt_signed_pct(row.get('change_pct'))})\n"
        f"• VWAP: {fmt_num(row.get('vwap'), 2, ' ₺')} (Fark: {fmt_signed_pct(row.get('close_vs_vwap_pct'))})\n\n"
        f"⭐ <b>Notlar (0–100)</b>\n"
        f"• Toplam Skor: <b>{fmt_num(row.get('total_score'), 1)}</b>\n"
        f"• Kurumsal Alım (VWAP): {fmt_num(row.get('institutional_score'), 1)}\n"
        f"• Teknik Skor: {fmt_num(row.get('technical_score'), 1)}\n"
        f"• Aşırı Satım Tepki: {fmt_num(row.get('oversold_rebound_score'), 1)}\n\n"
        f"🛡 <b>Destek &amp; Direnç Seviyeleri</b>\n"
        f"• Destek 1 / 2: <b>{fmt_num(row.get('support_1'), 2, ' ₺')}</b> / {fmt_num(row.get('support_2'), 2, ' ₺')}\n"
        f"• Direnç 1 / 2: <b>{fmt_num(row.get('resistance_1'), 2, ' ₺')}</b> / {fmt_num(row.get('resistance_2'), 2, ' ₺')}\n\n"
        f"📈 <b>Teknik Göstergeler</b>\n"
        f"• RSI(14): {fmt_num(row.get('rsi_14'), 1)} | MFI(14): {fmt_num(row.get('mfi_14'), 1)}\n"
        f"• Hacim (RVOL 20g): {fmt_num(row.get('rvol_20d'), 2, 'x')} | Emir Oranı: {fmt_num(row.get('avg_contract_ratio_20d'), 2, 'x')}\n\n"
        f"📅 <b>Son {len(rows)} Günlük Geçmiş</b>{score_trend_note}\n"
        f"{history_block}\n\n"
        f"🔎 <b>Öne Çıkan Sinyaller</b>{signals_str}"
    )


def format_list_reply(title: str, rows: list[dict[str, Any]], score_key: str) -> str:
    if not rows:
        return f"ℹ️ <b>{html.escape(title)}</b>\nBugün için uygun kayıt bulunamadı."

    trade_date = html.escape(str(rows[0].get("trade_date", "-")))
    lines = [f"🏆 <b>{html.escape(title)}</b> ({trade_date})\n"]
    for idx, r in enumerate(rows, start=1):
        ticker = html.escape(str(r.get("ticker", "-")))
        rec = REC_LABELS.get(str(r.get("recommendation", "")), "")
        lines.append(
            f"{idx}. <b>{ticker}</b> {rec} — Skor: <b>{fmt_num(r.get(score_key), 1)}</b> | "
            f"Fiyat: {fmt_num(r.get('closing_price'), 2, '₺')} ({fmt_signed_pct(r.get('change_pct'))}) | "
            f"D1: {fmt_num(r.get('support_1'), 2)} {fmt_num(r.get('support_2'), 2)}  / R1: {fmt_num(r.get('resistance_1'), 2)} {fmt_num(r.get('resistance_2'), 2)}"
        )
    return "\n".join(lines)


class Default(WorkerEntrypoint):
    async def _supabase_get(self, query_string: str) -> list[dict[str, Any]]:
        base_url = str(self.env.SUPABASE_URL).rstrip("/")
        service_key = str(self.env.SUPABASE_SERVICE_KEY)
        url = f"{base_url}/rest/v1/{TABLE_NAME}?{query_string}"
        resp = await pyfetch(
            url,
            method="GET",
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Accept": "application/json",
            },
        )
        if not resp.ok:
            err_text = await resp.text()
            raise RuntimeError(f"Supabase REST error {resp.status}: {err_text}")
        return await resp.json()

    async def _send_telegram(self, chat_id: int | str, text: str) -> None:
        token = str(self.env.TELEGRAM_BOT_TOKEN)
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        await pyfetch(
            url,
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps(payload),
        )

    def _is_chat_allowed(self, chat_id: int | str) -> bool:
        allowed_raw = getattr(self.env, "TELEGRAM_CHAT_ID", None)
        if not allowed_raw:
            return True
        allowed = {c.strip() for c in str(allowed_raw).split(",") if c.strip()}
        return not allowed or str(chat_id) in allowed

    async def _latest_trade_date(self) -> str | None:
        rows = await self._supabase_get("select=trade_date&order=trade_date.desc&limit=1")
        if not rows:
            return None
        return str(rows[0]["trade_date"])

    async def fetch(self, request):
        if request.method == "GET":
            return Response.json({"status": "ok", "table": TABLE_NAME})

        if request.method != "POST":
            return Response("Method Not Allowed", status=405)

        try:
            update = await request.json()
        except Exception:
            return Response("Invalid JSON", status=400)

        message = update.get("message") or update.get("edited_message")
        if not message:
            return Response("OK", status=200)

        chat_id = message.get("chat", {}).get("id")
        text = (message.get("text") or "").strip()
        if not chat_id or not text:
            return Response("OK", status=200)

        if not self._is_chat_allowed(chat_id):
            return Response("OK", status=200)

        lower_cmd = text.lower().split()[0].split("@")[0]

        try:
            if lower_cmd in ("/start", "/help", "yardim", "yardım"):
                help_msg = (
                    "🤖 <b>BIST Analiz Botu</b>\n\n"
                    "• Hisse sorgulamak için hisse kodunu yazın (ör. <code>THYAO</code>, <code>ASELS</code>, <code>ISCTR</code>).\n"
                    "• <code>/top</code> — En yüksek skorlu ilk 5 hisse\n"
                    "• <code>/kurumsal</code> — En yüksek VWAP kurumsal alım sinyali (ilk 5)\n"
                    "• <code>/tepki</code> — Aşırı düşmüş en iyi 5 tepki adayı\n"
                    "• <code>/bist100</code> — BIST 100 içindeki en iyi 5 hisse\n"
                    "• <code>/ozet</code> — Günün piyasa özeti ve dağılımı"
                )
                await self._send_telegram(chat_id, help_msg)
                return Response("OK", status=200)

            if lower_cmd in ("/top", "top"):
                latest_date = await self._latest_trade_date()
                if not latest_date:
                    await self._send_telegram(chat_id, "⚠️ Henüz skor verisi bulunamadı.")
                    return Response("OK", status=200)
                rows = await self._supabase_get(
                    f"trade_date=eq.{quote(latest_date)}"
                    f"&recommendation=in.(GUCLU_AL,AL)"
                    f"&order=total_score.desc&limit=15"
                )
                await self._send_telegram(
                    chat_id,
                    format_list_reply("En Yüksek Skorlu Alım Önerileri", rows, "total_score"),
                )
                return Response("OK", status=200)

            if lower_cmd in ("/kurumsal", "kurumsal"):
                latest_date = await self._latest_trade_date()
                if not latest_date:
                    await self._send_telegram(chat_id, "⚠️ Henüz skor verisi bulunamadı.")
                    return Response("OK", status=200)
                rows = await self._supabase_get(
                    f"trade_date=eq.{quote(latest_date)}"
                    f"&institutional_score=gte.55"
                    f"&order=institutional_score.desc,total_score.desc&limit=5"
                )
                await self._send_telegram(
                    chat_id,
                    format_list_reply("Kurumsal Alım (VWAP) Öne Çıkanlar", rows, "institutional_score"),
                )
                return Response("OK", status=200)

            if lower_cmd in ("/bist100", "bist100"):
                latest_date = await self._latest_trade_date()
                if not latest_date:
                    await self._send_telegram(chat_id, "⚠️ Henüz skor verisi bulunamadı.")
                    return Response("OK", status=200)
                rows = await self._supabase_get(
                    f"trade_date=eq.{quote(latest_date)}"
                    f"&bist_100_index=eq.1"
                    f"&order=total_score.desc&limit=15"
                )
                await self._send_telegram(
                    chat_id,
                    format_list_reply("BIST 100 En Yüksek Skorlar", rows, "total_score"),
                )
                return Response("OK", status=200)

            if lower_cmd in ("/ozet", "ozet", "özet"):
                latest_date = await self._latest_trade_date()
                if not latest_date:
                    await self._send_telegram(chat_id, "⚠️ Henüz skor verisi bulunamadı.")
                    return Response("OK", status=200)
                rows = await self._supabase_get(
                    f"select=ticker,recommendation,total_score,closing_price,change_pct"
                    f"&trade_date=eq.{quote(latest_date)}&order=total_score.desc&limit=1000"
                )
                counts: dict[str, int] = {}
                for r in rows:
                    rec = str(r.get("recommendation", "IZLE"))
                    counts[rec] = counts.get(rec, 0) + 1
                top3 = ", ".join(
                    f"<b>{html.escape(str(r.get('ticker', '')))}</b> ({fmt_num(r.get('total_score'), 1)})"
                    for r in rows[:3]
                )
                summary_msg = (
                    f"📋 <b>BIST Günlük Piyasa Özeti</b> ({html.escape(latest_date)})\n\n"
                    f"• Analiz Edilen Hisse: <b>{len(rows)}</b>\n"
                    f"• 🟢 Güçlü Al: <b>{counts.get('GUCLU_AL', 0)}</b>\n"
                    f"• 🔵 Al: <b>{counts.get('AL', 0)}</b>\n"
                    f"• 🟡 Tepki Alımı: <b>{counts.get('TEPKI_ALIMI', 0)}</b>\n"
                    f"• ⚪ İzle: <b>{counts.get('IZLE', 0)}</b>\n"
                    f"• 🔴 Zayıf: <b>{counts.get('ZAYIF', 0)}</b>\n\n"
                    f"🏆 Günün Liderleri: {top3 or '-'}"
                )
                await self._send_telegram(chat_id, summary_msg)
                return Response("OK", status=200)

            if lower_cmd in ("/tepki", "tepki"):
                latest_date = await self._latest_trade_date()
                if not latest_date:
                    await self._send_telegram(chat_id, "⚠️ Henüz skor verisi bulunamadı.")
                    return Response("OK", status=200)
                rows = await self._supabase_get(
                    f"trade_date=eq.{quote(latest_date)}"
                    f"&oversold_rebound_score=gte.50"
                    f"&order=oversold_rebound_score.desc&limit=15"
                )
                await self._send_telegram(
                    chat_id,
                    format_list_reply(
                        "Aşırı Düşmüş Tepki Adayları", rows, "oversold_rebound_score"
                    ),
                )
                return Response("OK", status=200)

            ticker = normalize_ticker(text)
            if not ticker or len(ticker) > 10:
                await self._send_telegram(
                    chat_id,
                    "❓ Lütfen geçerli bir BIST hisse kodu yazın (ör. <code>THYAO</code>) veya <code>/top</code> kullanın.",
                )
                return Response("OK", status=200)

            rows = await self._supabase_get(
                f"ticker=eq.{quote(ticker)}&order=trade_date.desc&limit=5"
            )
            if not rows:
                await self._send_telegram(
                    chat_id,
                    f"⚠️ <b>{html.escape(ticker)}</b> için <code>{TABLE_NAME}</code> tablosunda kayıt bulunamadı.",
                )
                return Response("OK", status=200)

            await self._send_telegram(chat_id, format_stock_reply(rows))
        except Exception as exc:
            await self._send_telegram(
                chat_id,
                f"⚠️ Sorgu sırasında hata oluştu: <code>{html.escape(str(exc)[:200])}</code>",
            )

        return Response("OK", status=200)
