import asyncio
import base64
import ctypes
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from playwright.async_api import async_playwright
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env_file(env_path: str) -> None:
    """Klasördeki .env dosyasını ekstra paket gerektirmeden ortam değişkenlerine yükler."""
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_env_file(os.path.join(BASE_DIR, ".env"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ag_bridge")
logging.getLogger("httpx").setLevel(logging.WARNING)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
_raw_user_id = os.environ.get("ALLOWED_USER_ID", "").strip()
ALLOWED_USER_ID = int(_raw_user_id) if _raw_user_id.isdigit() else None
CDP_URL = os.environ.get("ANTIGRAVITY_CDP_URL", "http://127.0.0.1:9222").strip()

_exit_code = 0
RESTART_MARKER = os.path.join(BASE_DIR, ".restarted")
# Uzun süren ajan görevleri için maksimum bekleme süresi (30 dakika)
MAX_WAIT_SECONDS = 1800
POLL_INTERVAL = 1.5
BG_POLL_INTERVAL = 2.5
PROGRESS_INTERVAL = 15.0
_prompt_lock: asyncio.Lock | None = None
_active_tasks: set[asyncio.Task] = set()
_bg_monitor_task: asyncio.Task | None = None
_last_forwarded_resp_text: str = ""
_last_plugin_sig: str = ""


def get_prompt_lock() -> asyncio.Lock:
    global _prompt_lock
    if _prompt_lock is None:
        _prompt_lock = asyncio.Lock()
    return _prompt_lock


APPROVE_PRIORITY = [
    "accept all",
    "accept changes",
    "accept",
    "keep all",
    "keep",
    "always allow",
    "allow once",
    "allow",
    "run command",
    "run",
]
REJECT_PRIORITY = [
    "reject all",
    "reject",
    "decline",
    "deny",
    "don't allow",
]


async def _scan_approval_buttons(page) -> dict:
    targets = list(page.frames) + [page]
    found = {"approve": [], "reject": []}
    for target in targets:
        try:
            res = await target.evaluate(
                """([approveList, rejectList]) => {
                    const approveSet = new Set(approveList);
                    const rejectSet = new Set(rejectList);
                    const modalApproveSet = new Set(['open', 'continue', 'allow', 'sign in']);
                    const modalRejectSet = new Set(['cancel']);
                    const norm = (s) => (s || '').trim().toLowerCase().replace(/\\s*\\([^)]*\\)$/, '').trim();
                    const out = { approve: [], reject: [] };
                    for (const el of document.querySelectorAll('button, [role="button"], a.monaco-button')) {
                        if (el.closest('[data-markdown-root], [data-testid="worked-for-collapsible"], [data-testid="user-message"], [role="navigation"], [data-ag-q-btn], [data-ag-plugin-btn]')) continue;
                        if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 10 || rect.height < 10) continue;
                        const rawTxt = (el.innerText || '').trim();
                        const txt = norm(rawTxt);
                        const aria = norm(el.getAttribute('aria-label'));
                        const inModal = !!el.closest('.monaco-dialog-box, [role="alertdialog"]');
                        if (approveSet.has(txt) || approveSet.has(aria) || (inModal && (modalApproveSet.has(txt) || modalApproveSet.has(aria)))) {
                            out.approve.push(rawTxt || el.getAttribute('aria-label') || txt);
                        } else if (rejectSet.has(txt) || rejectSet.has(aria) || (inModal && (modalRejectSet.has(txt) || modalRejectSet.has(aria)))) {
                            out.reject.push(rawTxt || el.getAttribute('aria-label') || txt);
                        }
                    }
                    return out;
                }""",
                [APPROVE_PRIORITY, REJECT_PRIORITY],
            )
            found["approve"].extend(res.get("approve", []))
            found["reject"].extend(res.get("reject", []))
        except Exception:
            continue
    return found


def _build_approval_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Onayla", callback_data="appr:approve"),
                InlineKeyboardButton("❌ Reddet", callback_data="appr:reject"),
            ]
        ]
    )


async def click_approval_button(page, mode: str) -> str | None:
    base_priority = APPROVE_PRIORITY if mode == "approve" else REJECT_PRIORITY
    modal_extra = ["open", "continue", "sign in"] if mode == "approve" else ["cancel"]
    priority = base_priority + [x for x in modal_extra if x not in base_priority]
    targets = list(page.frames) + [page]
    for label in priority:
        modal_only = label not in base_priority
        for target in targets:
            try:
                clicked = await target.evaluate(
                    """([wanted, modalOnly]) => {
                        const norm = (s) => (s || '').trim().toLowerCase().replace(/\\s*\\([^)]*\\)$/, '').trim();
                        for (const el of document.querySelectorAll('button, [role="button"], a.monaco-button')) {
                            if (el.closest('[data-markdown-root], [data-testid="worked-for-collapsible"], [data-testid="user-message"], [role="navigation"], [data-ag-q-btn], [data-ag-plugin-btn]')) continue;
                            if (modalOnly && !el.closest('.monaco-dialog-box, [role="alertdialog"]')) continue;
                            if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                            const rect = el.getBoundingClientRect();
                            if (rect.width < 10 || rect.height < 10) continue;
                            const rawTxt = (el.innerText || '').trim();
                            const txt = norm(rawTxt);
                            const aria = norm(el.getAttribute('aria-label'));
                            if (txt === wanted || aria === wanted) {
                                el.click();
                                return rawTxt || el.getAttribute('aria-label') || wanted;
                            }
                        }
                        return null;
                    }""",
                    [label, modal_only],
                )
                if clicked:
                    return clicked
            except Exception:
                continue
    return None


async def _scan_question_prompt(page) -> dict | None:
    """IDE sohbetinde çoktan seçmeli / 'Waiting for user input' kartı açık mı tarar."""
    targets = list(page.frames) + [page]
    for target in targets:
        try:
            res = await target.evaluate(
                r"""() => {
                    const isVisible = (el) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 10 && r.height > 10;
                    };

                    document.querySelectorAll('[data-ag-q-opt],[data-ag-q-btn]').forEach(e => {
                        e.removeAttribute('data-ag-q-opt');
                        e.removeAttribute('data-ag-q-btn');
                    });

                    // "Waiting for user input" başlığını içeren en dar görünür kartı bul
                    let headerEl = null;
                    for (const el of document.querySelectorAll('div, span, p, h1, h2, h3, h4, h5, h6')) {
                        if (!isVisible(el)) continue;
                        const t = (el.innerText || '').trim();
                        if (/^waiting for user input$/i.test(t)) {
                            headerEl = el;
                            break;
                        }
                    }
                    if (!headerEl) return null;

                    let card = headerEl.parentElement;
                    while (card && card !== document.body) {
                        const txt = (card.innerText || '');
                        const r = card.getBoundingClientRect();
                        const hasNumbered = /\n\s*1\s*\n/.test(txt) || /^\s*1\s*\n/m.test(txt);
                        const hasBtns = Array.from(card.querySelectorAll('button, [role="button"]'))
                            .some(b => /^(skip|continue|submit)$/i.test((b.innerText || '').trim()));
                        if (r.height > 110 && r.width > 180 && (hasNumbered || hasBtns)) break;
                        card = card.parentElement;
                    }
                    if (!card || card === document.body) return null;

                    const cardText = (card.innerText || '').trim();
                    const pageMatch = cardText.match(/\b(\d+\s*\/\s*\d+)\b/);
                    const pageInfo = pageMatch ? pageMatch[1].replace(/\s+/g, '') : '';

                    // Skip / Continue / Submit butonlarını etiketle
                    const buttons = [];
                    for (const b of card.querySelectorAll('button, [role="button"]')) {
                        if (!isVisible(b)) continue;
                        const bt = (b.innerText || '').trim();
                        const low = bt.toLowerCase().replace(/\s*↵$/, '').trim();
                        if (['skip', 'continue', 'submit'].includes(low)) {
                            const disabled = !!(b.disabled || b.getAttribute('aria-disabled') === 'true');
                            b.setAttribute('data-ag-q-btn', low);
                            buttons.push({ name: low, label: bt, disabled });
                        }
                    }

                    // Numaralı seçenek satırlarını bul (en dar kapsayıcıyı al)
                    const candByNum = new Map();
                    const allEls = Array.from(card.querySelectorAll('button, [role="button"], [role="option"], [role="radio"], [role="checkbox"], [tabindex], li, label, div'));
                    for (const el of allEls) {
                        if (!isVisible(el)) continue;
                        const txt = (el.innerText || '').trim();
                        const m = txt.match(/^(\d{1,2})\s*\n+([\s\S]+)$/);
                        if (!m) continue;
                        const num = parseInt(m[1], 10);
                        if (num < 1 || num > 20) continue;
                        let body = m[2].trim();
                        // Kartın tamamını veya altındaki başka numaraları kapsıyorsa atla
                        if (/\n\s*\d{1,2}\s*\n/.test(body)) continue;
                        // Alt düğmede aynı numaralı daha dar bir eleman varsa bunu atla
                        const hasTighter = Array.from(el.querySelectorAll('*')).some(ch => {
                            if (!isVisible(ch)) return false;
                            const ct = (ch.innerText || '').trim();
                            return ct === txt && ch.getBoundingClientRect().height <= el.getBoundingClientRect().height;
                        });
                        if (hasTighter) continue;
                        const prev = candByNum.get(num);
                        if (!prev || el.getBoundingClientRect().height < prev.rect.height) {
                            const hasInput = !!el.querySelector('input, textarea, [contenteditable="true"]');
                            candByNum.set(num, { el, num, text: body, hasInput, rect: el.getBoundingClientRect() });
                        }
                    }

                    const options = Array.from(candByNum.values())
                        .sort((a, b) => a.num - b.num)
                        .map(o => {
                            o.el.setAttribute('data-ag-q-opt', String(o.num));
                            return { num: o.num, text: o.text.replace(/\s+/g, ' ').trim(), hasInput: o.hasInput };
                        });

                    if (options.length === 0 && buttons.length === 0) return null;

                    // Soru metnini ayıkla
                    let qLines = cardText.split('\n').map(s => s.trim()).filter(Boolean);
                    const firstOptText = options.length > 0 ? options[0].text.slice(0, 30) : '';
                    const cleaned = [];
                    for (const line of qLines) {
                        if (/^waiting for user input$/i.test(line)) continue;
                        if (/^asking \d+ questions?$/i.test(line)) continue;
                        if (/^\d+\s*\/\s*\d+$/.test(line)) continue;
                        if (/^[←→v×x]$/i.test(line)) continue;
                        if (/^(skip|continue|submit)(\s*↵)?$/i.test(line)) continue;
                        if (options.some(o => line === String(o.num) || (firstOptText && line.startsWith(firstOptText.slice(0, 20))))) break;
                        cleaned.push(line);
                    }
                    const question = cleaned.join(' ').trim();
                    const sig = `${pageInfo}|${question.slice(0, 60)}|${options.map(o => o.num).join(',')}`;
                    return { signature: sig, page: pageInfo, question, options, buttons };
                }"""
            )
            if res:
                return res
        except Exception:
            continue
    return None


async def _answer_question_prompt(page, action: str, nums: list[int] | None = None, custom_text: str = "") -> str:
    """IDE'deki soru kartında seçenek işaretler, özel metin yazar veya Skip/Continue tıklar."""
    q_info = await _scan_question_prompt(page)
    if not q_info:
        raise RuntimeError("Şu an IDE'de bekleyen çoktan seçmeli soru kartı bulunamadı.")

    targets = list(page.frames) + [page]
    target_frame = None
    for t in targets:
        try:
            if await t.locator('[data-ag-q-opt], [data-ag-q-btn]').count() > 0:
                target_frame = t
                break
        except Exception:
            continue

    if target_frame is None:
        raise RuntimeError("Soru kartı etkileşim alanı bulunamadı.")

    if action == "skip":
        btn = target_frame.locator('[data-ag-q-btn="skip"]')
        if await btn.count() == 0:
            raise RuntimeError("Kartta 'Skip' butonu bulunamadı.")
        await btn.first.click()
        return "Soru atlandı (Skip)."

    if action == "continue":
        for name in ("continue", "submit"):
            btn = target_frame.locator(f'[data-ag-q-btn="{name}"]')
            if await btn.count() > 0:
                await btn.first.click()
                return f"Devam edildi ({name.capitalize()})."
        raise RuntimeError("Kartta 'Continue' veya 'Submit' butonu bulunamadı.")

    if not nums:
        raise RuntimeError("En az bir seçenek numarası belirtmelisin (örn. /sec 1).")

    valid_nums = {o["num"] for o in q_info["options"]}
    invalid = [n for n in nums if n not in valid_nums]
    if invalid:
        raise RuntimeError(f"Geçersiz seçenek numarası: {invalid}. Mevcut seçenekler: {sorted(valid_nums)}")

    chosen_labels = []
    for n in nums:
        opt_loc = target_frame.locator(f'[data-ag-q-opt="{n}"]')
        if await opt_loc.count() == 0:
            raise RuntimeError(f"{n}. seçenek IDE'de bulunamadı.")
        await opt_loc.first.click()
        await asyncio.sleep(0.2)
        if custom_text and n == nums[-1]:
            inp = opt_loc.first.locator('input, textarea, [contenteditable="true"]')
            if await inp.count() == 0:
                # Bazı kartlarda input seçildikten sonra kardeş/alt öğede açılır
                inp = target_frame.locator('input[type="text"], textarea, [contenteditable="true"]').last
            if await inp.count() > 0 and await inp.first.is_visible():
                await inp.first.click()
                await inp.first.fill(custom_text)
                await asyncio.sleep(0.2)
        chosen_labels.append(str(n))

    await asyncio.sleep(0.35)
    # Çoklu seçim veya çoklu soruda Continue/Submit aktifse otomatik ilerle
    for name in ("continue", "submit"):
        btn = target_frame.locator(f'[data-ag-q-btn="{name}"]')
        if await btn.count() > 0 and await btn.first.is_visible():
            disabled = await btn.first.get_attribute("aria-disabled") == "true" or await btn.first.is_disabled()
            if not disabled:
                await btn.first.click()
                return f"Seçildi ({', '.join(chosen_labels)}) ve '{name.capitalize()}' tıklandı."

    return f"Seçildi: {', '.join(chosen_labels)}"


def _safe_callback_data(raw: str, max_bytes: int = 60) -> str:
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _plugin_cards_signature(cards: list[dict]) -> str:
    if not cards:
        return ""
    return "|".join(
        f"{c.get('title', '')}:{c.get('actionKey', '')}:{c.get('action', '')}"
        for c in cards
    )


def _plugin_action_icon(action_key: str) -> str:
    if action_key in ("sign in", "log in", "login", "authorize", "authenticate"):
        return "🔑"
    if action_key in ("add", "install"):
        return "➕"
    if action_key in ("connect", "reconnect"):
        return "🔗"
    if action_key in ("enable", "set up", "setup"):
        return "⚡"
    if action_key == "proceed":
        return "▶️"
    return "🔘"


def _format_plugin_prompt(
    cards: list[dict], header: str | None = None
) -> tuple[str, InlineKeyboardMarkup]:
    has_signin = any(
        c.get("actionKey") in ("sign in", "log in", "login", "authorize", "authenticate")
        for c in cards
    )
    if not header:
        header = (
            "🔑 IDE eklenti girişi (Sign in) bekliyor:"
            if has_signin
            else "🧩 IDE eklenti / kart aksiyonu bekliyor:"
        )

    lines = [header, ""]
    kb_rows: list[list[InlineKeyboardButton]] = []
    multi = len(cards) > 1

    for c in cards:
        idx = c["idx"]
        title = c["title"]
        desc = c.get("description", "")
        action = c["action"]
        action_key = c["actionKey"]
        icon = _plugin_action_icon(action_key)

        lines.append(f"{idx}. {title} — [{action}]")
        if desc:
            lines.append(f"   {desc}")

        btn_prefix = f"{idx}. " if multi else ""
        btn_label = f"{icon} {btn_prefix}{title} — {action}"
        if len(btn_label) > 56:
            btn_label = btn_label[:53] + "..."
        cb_data = _safe_callback_data(f"plug:{idx}:{action_key}:{title}")
        kb_rows.append([InlineKeyboardButton(btn_label, callback_data=cb_data)])

    lines.append("")
    lines.append(
        "Aşağıdaki butona dokunarak veya /eklenti 1 yazarak IDE'de tıklayabilirsin:"
    )
    kb_rows.append([InlineKeyboardButton("✖️ Kapat", callback_data="plug:close")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


async def _scan_plugin_cards(page) -> list[dict]:
    """
    Son ajan yanıtı içindeki eklenti/aksiyon kartlarını (<plugin-card> vb.)
    ve üzerlerindeki aktif Add / Sign in / Enable / Connect / Proceed butonlarını tarar.
    """
    targets = list(page.frames) + [page]
    for target in targets:
        try:
            cards = await target.evaluate(
                r"""() => {
                    const isVisible = (el) => {
                        if (!el || !el.getBoundingClientRect) return false;
                        const st = window.getComputedStyle(el);
                        if (
                            st.display === 'none' ||
                            st.visibility === 'hidden' ||
                            parseFloat(st.opacity) === 0 ||
                            st.pointerEvents === 'none'
                        ) {
                            return false;
                        }
                        const r = el.getBoundingClientRect();
                        return r.width >= 16 && r.height >= 14;
                    };

                    const clearMarks = (root) => {
                        if (!root || !root.querySelectorAll) return;
                        root.querySelectorAll('[data-ag-plugin-btn]').forEach(e =>
                            e.removeAttribute('data-ag-plugin-btn')
                        );
                        root.querySelectorAll('*').forEach(e => {
                            if (e.shadowRoot) clearMarks(e.shadowRoot);
                        });
                    };
                    clearMarks(document);

                    const resps = Array.from(document.querySelectorAll('[data-testid="agent-response"]'));
                    if (resps.length === 0) return [];
                    const lastResp = resps[resps.length - 1];

                    const rawCandidates = [];
                    const walk = (root) => {
                        if (!root || !root.querySelectorAll) return;
                        for (const el of root.querySelectorAll('button, [role="button"], vscode-button, a.monaco-button')) {
                            rawCandidates.push(el);
                        }
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot) walk(el.shadowRoot);
                        }
                    };
                    walk(lastResp);

                    const exactActions = new Set([
                        'add', 'install', 'sign in', 'log in', 'login',
                        'connect', 'reconnect', 'enable', 'authorize',
                        'authenticate', 'set up', 'setup', 'proceed'
                    ]);
                    const prefixActions = ['sign in ', 'log in ', 'connect ', 'install ', 'enable '];
                    const busyWords = new Set([
                        'adding', 'added', 'installing', 'installed',
                        'signing in', 'signed in', 'connecting', 'connected',
                        'enabling', 'enabled'
                    ]);

                    const norm = (s) => (s || '')
                        .replace(/[\u2190-\u21ff\u25b6\u279c\u27a4↵]/g, '')
                        .replace(/\s+/g, ' ')
                        .trim();

                    const getHostParent = (node) => {
                        if (!node) return null;
                        if (node.parentElement) return node.parentElement;
                        const rn = node.getRootNode ? node.getRootNode() : null;
                        return rn && rn.host ? rn.host : null;
                    };

                    const matchedEls = [];
                    for (const el of rawCandidates) {
                        if (!isVisible(el)) continue;
                        if (
                            el.disabled ||
                            el.hasAttribute('disabled') ||
                            el.getAttribute('aria-disabled') === 'true'
                        ) {
                            continue;
                        }
                        const r = el.getBoundingClientRect();
                        if (r.width > 320 || r.height > 80) continue;

                        let anc = el;
                        let skip = false;
                        while (anc && anc !== lastResp) {
                            if (
                                anc.matches &&
                                anc.matches(
                                    'pre, code, [data-testid="worked-for-collapsible"], [data-testid="user-message"], [role="navigation"], [role="menu"], [role="menubar"], [data-ag-q-btn], [data-ag-q-opt]'
                                )
                            ) {
                                skip = true;
                                break;
                            }
                            anc = getHostParent(anc);
                        }
                        if (skip) continue;

                        const rawLabel = norm(
                            el.innerText || el.textContent || el.getAttribute('aria-label') || ''
                        );
                        if (!rawLabel || rawLabel.length > 36) continue;
                        if (rawLabel.endsWith('...') || rawLabel.endsWith('…')) continue;
                        const low = rawLabel.toLowerCase();
                        if (busyWords.has(low)) continue;

                        let actionKey = '';
                        if (exactActions.has(low)) {
                            actionKey = low;
                        } else {
                            const pref = prefixActions.find(p => low.startsWith(p));
                            if (pref) actionKey = pref.trim();
                        }
                        if (!actionKey) continue;

                        const hasInnerSame = rawCandidates.some(other => {
                            if (other === el || !isVisible(other)) return false;
                            const otherLow = norm(
                                other.innerText || other.textContent || ''
                            ).toLowerCase();
                            if (otherLow !== low) return false;
                            if (el.contains && el.contains(other)) return true;
                            if (el.shadowRoot && el.shadowRoot.contains(other)) return true;
                            return false;
                        });
                        if (hasInnerSame) continue;

                        matchedEls.push({ el, rawLabel, actionKey, rect: r });
                    }

                    if (matchedEls.length === 0) return [];

                    const containsAcrossShadow = (container, node) => {
                        let cur = node;
                        while (cur) {
                            if (cur === container) return true;
                            cur = getHostParent(cur);
                        }
                        return false;
                    };

                    return matchedEls.map((item, idx) => {
                        const num = idx + 1;
                        item.el.setAttribute('data-ag-plugin-btn', String(num));

                        let cardLines = null;
                        let cur = getHostParent(item.el);
                        while (cur && cur !== lastResp && cur !== document.body) {
                            if (
                                cur.matches &&
                                cur.matches('[data-markdown-root], [data-step-list="true"]')
                            ) {
                                break;
                            }
                            const cr = cur.getBoundingClientRect ? cur.getBoundingClientRect() : null;
                            if (cr && cr.height >= 32 && cr.height <= 260 && cr.width >= 150) {
                                const otherCount = matchedEls.filter(
                                    m => m.el !== item.el && containsAcrossShadow(cur, m.el)
                                ).length;
                                if (otherCount > 0) break;

                                const rawCardTxt = (cur.innerText || cur.textContent || '').trim();
                                const lines = rawCardTxt
                                    .split('\n')
                                    .map(s => s.trim())
                                    .filter(Boolean);
                                const nonBtnLines = lines.filter(
                                    l => l.toLowerCase() !== item.rawLabel.toLowerCase()
                                );
                                if (nonBtnLines.length >= 1) {
                                    cardLines = nonBtnLines;
                                    const tag = (cur.tagName || '').toLowerCase();
                                    if (tag.includes('plugin-card') || nonBtnLines.length >= 2) {
                                        break;
                                    }
                                }
                            }
                            cur = getHostParent(cur);
                        }

                        let title = 'Eklenti';
                        let description = '';
                        if (cardLines && cardLines.length > 0) {
                            title = cardLines[0];
                            description = cardLines.slice(1).join(' ');
                        }
                        return {
                            idx: num,
                            title,
                            description,
                            action: item.rawLabel,
                            actionKey: item.actionKey,
                        };
                    });
                }"""
            )
            if cards:
                return cards
        except Exception:
            continue
    return []


async def _click_plugin_card_button(
    page,
    idx: int | None = None,
    action_key: str = "",
    title_prefix: str = "",
) -> dict | None:
    """Eşleşen eklenti/kart aksiyon butonunu bulup IDE içinde tıklar."""
    cards = await _scan_plugin_cards(page)
    if not cards:
        return None

    chosen = None
    tp = (title_prefix or "").strip().lower()
    ak = (action_key or "").strip().lower()

    if tp and ak:
        for c in cards:
            if c["actionKey"].lower() == ak and c["title"].lower().startswith(tp):
                chosen = c
                break
    if chosen is None and ak and idx is not None:
        for c in cards:
            if c["idx"] == idx and c["actionKey"].lower() == ak:
                chosen = c
                break
    if chosen is None and idx is not None:
        for c in cards:
            if c["idx"] == idx:
                chosen = c
                break
    if chosen is None and len(cards) == 1 and idx is None:
        chosen = cards[0]
    if chosen is None:
        return None

    target_idx = str(chosen["idx"])
    targets = list(page.frames) + [page]
    for target in targets:
        try:
            loc = target.locator(f'[data-ag-plugin-btn="{target_idx}"]')
            if await loc.count() > 0:
                await loc.first.scroll_into_view_if_needed(timeout=2000)
                try:
                    await loc.first.click(timeout=3000)
                except Exception:
                    await loc.first.evaluate("el => el.click()")
                return chosen
        except Exception:
            pass
        try:
            clicked_js = await target.evaluate(
                """(wantedIdx) => {
                    const findMarked = (root) => {
                        if (!root || !root.querySelector) return null;
                        const direct = root.querySelector(`[data-ag-plugin-btn="${wantedIdx}"]`);
                        if (direct) return direct;
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot) {
                                const sub = findMarked(el.shadowRoot);
                                if (sub) return sub;
                            }
                        }
                        return null;
                    };
                    const btn = findMarked(document);
                    if (!btn) return false;
                    btn.scrollIntoView({ block: 'center' });
                    btn.click();
                    return true;
                }""",
                target_idx,
            )
            if clicked_js:
                return chosen
        except Exception:
            continue
    return None


async def _execute_plugin_click_and_followup(
    page,
    idx: int | None = None,
    action_key: str = "",
    title_prefix: str = "",
) -> tuple[dict | None, str | None, InlineKeyboardMarkup | None]:
    """
    Eklenti butonuna tıklar; 'Add/Install' sonrasında 'Sign in' butonu veya
    IDE onay penceresi açılırsa birkaç saniye bekleyip devam kartını da döndürür.
    """
    global _last_plugin_sig
    before_cards = await _scan_plugin_cards(page)
    before_sig = _plugin_cards_signature(before_cards)

    clicked = await _click_plugin_card_button(
        page, idx=idx, action_key=action_key, title_prefix=title_prefix
    )
    if not clicked:
        return None, None, None

    ak = clicked["actionKey"].lower()
    wait_rounds = 8 if ak in ("add", "install", "enable", "connect", "reconnect") else 2

    for _ in range(wait_rounds):
        await asyncio.sleep(1.0)
        approvals = await _scan_approval_buttons(page)
        if approvals["approve"]:
            labels = ", ".join(dict.fromkeys(approvals["approve"]))
            followup_text = (
                f"IDE onay penceresi açıldı ({labels}).\n"
                "Onaylamak için aşağıdaki butona dokunabilir veya /onayla yazabilirsin."
            )
            return clicked, followup_text, _build_approval_keyboard()

        after_cards = await _scan_plugin_cards(page)
        after_sig = _plugin_cards_signature(after_cards)
        if after_cards and after_sig != before_sig:
            _last_plugin_sig = after_sig
            f_text, f_kb = _format_plugin_prompt(
                after_cards,
                header=f"✅ '{clicked['title']} — {clicked['action']}' tamamlandı! Şimdi yeni adım açıldı:",
            )
            return clicked, f_text, f_kb
        if not after_cards:
            _last_plugin_sig = ""

    return clicked, None, None


async def check_auth(update: Update) -> bool:
    user = update.effective_user
    msg = update.effective_message
    query = update.callback_query
    if query:
        log_payload = f"Callback={query.data}"
    else:
        log_payload = msg.text if msg and msg.text else ""
    uid = user.id if user else None
    logger.info("[TELEGRAM] ID=%s | %s", uid, log_payload)
    if ALLOWED_USER_ID is None or uid != ALLOWED_USER_ID:
        if query:
            try:
                await query.answer(
                    f"Yetkisiz kullanıcı. ID: {uid}", show_alert=True
                )
            except Exception:
                pass
        elif msg:
            await msg.reply_text(f"Yetkisiz kullanıcı. Senin Telegram ID'n: {uid}")
        return False
    return True


async def get_ide_page(p):
    browser = await p.chromium.connect_over_cdp(CDP_URL)
    workbenches = []
    fallback = None
    for ctx in browser.contexts:
        for page in ctx.pages:
            url = page.url or ""
            if url.startswith("devtools://"):
                continue
            if "workbench.html" in url or url.startswith("vscode-file://"):
                workbenches.append(page)
            elif fallback is None:
                fallback = page
    for page in workbenches:
        _, box = await find_chat_box(page)
        if box is not None:
            return browser, page
    if workbenches:
        return browser, workbenches[0]
    if fallback is not None:
        return browser, fallback
    await browser.close()
    raise RuntimeError("Açık Antigravity IDE penceresi bulunamadı.")


async def find_chat_box(page):
    targets = [page] + list(page.frames)
    selectors = [
        '[contenteditable="true"][aria-label*="Message input" i]',
        'textarea[placeholder*="Ask" i]',
        '[contenteditable="true"][data-placeholder*="Ask" i]',
        '[contenteditable="true"][aria-label*="Ask" i]',
        # Genel yedek: sadece contenteditable. 'textarea' KASITLI olarak yok;
        # Monaco kod editörü ve terminal gizli textarea kullanır, onları seçmek
        # Ctrl+A + Backspace ile açık dosyanın silinmesine yol açıyordu.
        '[contenteditable="true"]',
    ]
    best_frame, best_el, best_score = None, None, -1
    for frame in targets:
        for idx, sel in enumerate(selectors):
            try:
                loc = frame.locator(sel)
                count = await loc.count()
                for i in range(count):
                    el = loc.nth(i)
                    if not await el.is_visible():
                        continue
                    # Kod editörü / terminal / arama kutusu içindeki alanları asla seçme
                    in_editor = await el.evaluate(
                        "el => !!el.closest('.monaco-editor, .xterm, .terminal, .editor-instance, .monaco-inputbox')"
                    )
                    if in_editor:
                        continue
                    box = await el.bounding_box()
                    if not box or box["width"] < 120 or box["height"] < 18:
                        continue
                    score = (1000 if idx < 4 else 0) + box["x"] + box["y"]
                    if score > best_score:
                        best_score = score
                        best_frame = frame
                        best_el = el
            except Exception:
                continue
    return best_frame, best_el


async def get_sidebar_text(frame, el) -> str:
    if frame is not None and frame != frame.page.main_frame:
        return await frame.evaluate(
            """() => {
                const resps = Array.from(document.querySelectorAll('[data-testid="agent-response"]'));
                for (let i = resps.length - 1; i >= 0; i--) {
                    const prose = Array.from(resps[i].querySelectorAll('[data-markdown-root]'))
                        .filter(n => !n.closest('[data-testid="worked-for-collapsible"]'))
                        .map(n => (n.innerText || '').trim())
                        .filter(Boolean);
                    if (prose.length > 0) return prose.join('\\n\\n');
                }
                return (document.body ? document.body.innerText : '') || '';
            }"""
        )
    return await el.evaluate(
        """(node) => {
            let cur = node;
            while (cur && cur.parentElement) {
                const rect = cur.parentElement.getBoundingClientRect();
                if (rect.width > window.innerWidth * 0.65) break;
                cur = cur.parentElement;
            }
            return cur ? cur.innerText : document.body.innerText;
        }"""
    )


async def mark_existing_turns(frame) -> int:
    return await frame.evaluate(
        """() => {
            document.querySelectorAll('[data-ag-old]').forEach(e => e.removeAttribute('data-ag-old'));
            document.querySelectorAll('[data-testid="user-message"], [data-testid="agent-response"]')
                .forEach(e => e.setAttribute('data-ag-old', '1'));
            let maxStep = -1;
            document.querySelectorAll('[data-step-index]').forEach(e => {
                const n = parseInt(e.getAttribute('data-step-index'), 10);
                if (!isNaN(n) && n > maxStep) maxStep = n;
            });
            return maxStep;
        }"""
    )


async def get_last_agent_response(frame, prev_max_step: int) -> dict:
    return await frame.evaluate(
        """(prevMaxStep) => {
            const newUser = document.querySelector('[data-testid="user-message"]:not([data-ag-old])');
            const newResps = Array.from(document.querySelectorAll('[data-testid="agent-response"]:not([data-ag-old])'));
            let last = newResps.length > 0 ? newResps[newResps.length - 1] : null;
            if (!last) {
                const allResps = Array.from(document.querySelectorAll('[data-testid="agent-response"]'));
                const candidate = allResps[allResps.length - 1];
                if (candidate) {
                    const hasNewStep = Array.from(candidate.querySelectorAll('[data-step-index]')).some(e => {
                        const n = parseInt(e.getAttribute('data-step-index'), 10);
                        return !isNaN(n) && n > prevMaxStep;
                    });
                    if (hasNewStep) last = candidate;
                }
            }
            if (!last) {
                return { userSent: !!newUser, ready: false, working: true, cancelled: false, text: '' };
            }
            const sr = (last.querySelector('h6.sr-only')?.innerText || '').toLowerCase();
            const working = sr.includes('working');
            const rawAll = (last.innerText || '').toLowerCase();
            const cancelled = rawAll.includes('user cancelled agent execution');
            const mdNodes = Array.from(last.querySelectorAll('[data-markdown-root]'))
                .filter(n => !n.closest('[data-testid="worked-for-collapsible"]'));
            let text = '';
            if (mdNodes.length > 0) {
                text = mdNodes
                    .map(n => (n.innerText || '').trim())
                    .filter(Boolean)
                    .join('\\n\\n');
            } else {
                const stepList = last.querySelector('[data-step-list="true"]');
                if (stepList) {
                    const clone = stepList.cloneNode(true);
                    clone.querySelectorAll('[data-testid="worked-for-collapsible"], .sr-only').forEach(e => e.remove());
                    text = (clone.innerText || '').trim();
                }
            }
            return { userSent: true, ready: true, working, cancelled, text };
        }""",
        prev_max_step,
    )


async def send_chunked(update: Update, text: str):
    msg = update.effective_message
    if not msg:
        return
    if not text:
        await msg.reply_text("Cevap alındı ancak metin boş döndü. /ekran ile kontrol edebilirsin.")
        return
    for i in range(0, len(text), 4000):
        await msg.reply_text(text[i : i + 4000])


HELP_TEXT = (
    "Antigravity Telegram Köprüsü - Komutlar\n\n"
    "Telegram Komutları:\n"
    "/yardim - Bu yardım listesini gösterir ve sabitler\n"
    "/durum - Aktif IDE penceresini ve sohbet kutusunu kontrol eder\n"
    "/model - Tüm model ve seviye seçeneklerini (Low/Med/High/Extra High) listeler; /model <no> ile seçer\n"
    "/ekran - IDE penceresinin anlık ekran görüntüsünü atar (arka planda veya simge durumunda olsa bile)\n"
    "/asagi_kaydir - IDE sohbetini tek seferde 1.5 ekran aşağı kaydırır (isteğe bağlı: /asagi_kaydir 2)\n"
    "/yukari_kaydir - IDE sohbetini tek seferde 1.5 ekran yukarı kaydırır (isteğe bağlı: /yukari_kaydir 2)\n"
    "/eklenti [no] - IDE sohbetindeki eklenti/kart butonlarını (Add, Sign in, Enable vb.) listeler veya tıklar\n"
    "/onayla - IDE'de bekleyen Accept / Run onayını uygular\n"
    "/reddet - IDE'de bekleyen onayı reddeder (Reject)\n"
    "/sec <no> [metin] - IDE çoktan seçmeli soru sorduğunda seçenek işaretler (örn. /sec 1, /sec 1,3, /sec 4 özel cevap)\n"
    "/atla - IDE soru kartındaki Skip butonuna tıklar\n"
    "/devam - IDE soru kartındaki Continue / Submit butonuna tıklar\n"
    "/iptal - IDE'de şu an devam eden işlemi durdurur\n"
    "/restart - Köprüyü yeniden başlatır ve hazır olunca bildirir\n\n"
    "Bilgisayar (PowerShell) Kısayolları:\n"
    "ag - Eski süreci kapatır ve köprüyü başlatır\n"
    "agstop - Çalışan köprüyü kapatır\n"
    "agdir - Proje klasörüne geçer\n\n"
    "Not: Köprü harici pencereden çalıştırıldığında IDE içinde başka proje açsan da çalışmaya devam eder."
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    await update.effective_message.reply_text(HELP_TEXT)


async def cmd_yardim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    sent = await update.effective_message.reply_text(HELP_TEXT)
    try:
        await sent.pin(disable_notification=True)
    except Exception:
        pass


async def cmd_durum(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                title = await page.title()
                frame, box = await find_chat_box(page)
                sidebar_len = len(await get_sidebar_text(frame, box)) if box else 0
            finally:
                await browser.close()
        durum = (
            f"Sohbet kutusu hazır (son yanıt metni: {sidebar_len} karakter)"
            if box
            else "Sohbet kutusu görünmüyor (sağ paneli aç)"
        )
        await msg.reply_text(f"Bağlantı aktif.\nPencere: {title}\nDurum: {durum}")
    except Exception as e:
        logger.exception("/durum sırasında hata")
        await msg.reply_text(f"IDE bağlantı hatası (IDE 9222 portuyla açık mı?): {e}")


def _find_ide_hwnd_windows(title_hint: str = "") -> int | None:
    """Windows'ta Antigravity IDE penceresinin HWND tanıtıcısını bulur."""
    if os.name != "nt":
        return None
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    found_hwnds: list[int] = []
    hint_low = (title_hint or "").strip().lower()

    @WNDENUMPROC
    def _enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        txt = buf.value.strip().lower()
        if not txt:
            return True
        if (hint_low and hint_low in txt) or "antigravity ide" in txt:
            found_hwnds.append(int(hwnd))
            return False
        return True

    try:
        user32.EnumWindows(_enum_cb, 0)
    except Exception:
        return None
    return found_hwnds[0] if found_hwnds else None


async def _capture_ide_screenshot_bytes(page) -> bytes:
    """
    Antigravity IDE arka planda (başka pencere altında) veya simge durumunda
    küçültülmüş olsa bile doğrudan CDP üzerinden ekran görüntüsü alır.
    """
    hwnd = None
    was_minimized = False
    user32 = ctypes.windll.user32 if os.name == "nt" else None

    if user32 is not None:
        try:
            title = await page.title()
            hwnd = _find_ide_hwnd_windows(title)
            if hwnd and user32.IsIconic(hwnd):
                was_minimized = True
                # SW_SHOWNOACTIVATE (4): odağı çalmadan pencereyi geçici olarak aç
                user32.ShowWindow(hwnd, 4)
                await asyncio.sleep(0.35)
        except Exception:
            hwnd = None
            was_minimized = False

    try:
        client = await page.context.new_cdp_session(page)
        try:
            res = await asyncio.wait_for(
                client.send("Page.captureScreenshot", {"format": "png", "fromSurface": True}),
                timeout=8.0,
            )
            data = res.get("data")
            if data:
                return base64.b64decode(data)
        except Exception as cdp_err:
            logger.debug("CDP Page.captureScreenshot yedeğe düşüyor: %s", cdp_err)
        finally:
            try:
                await client.detach()
            except Exception:
                pass
        return await page.screenshot(type="png", animations="disabled", timeout=10000)
    finally:
        if was_minimized and hwnd and user32 is not None:
            try:
                # SW_SHOWMINNOACTIVE (7): tekrar simge durumuna indir
                user32.ShowWindow(hwnd, 7)
            except Exception:
                pass


async def cmd_ekran(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                png_bytes = await _capture_ide_screenshot_bytes(page)
            finally:
                await browser.close()
        await msg.reply_photo(photo=png_bytes, caption="Antigravity IDE anlık görüntü")
    except Exception as e:
        logger.exception("/ekran sırasında hata")
        await msg.reply_text(f"Ekran görüntüsü alınamadı: {e}")


async def _scroll_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, default_direction: float):
    """IDE sohbet panelini tek seferde verilen katsayı kadar aşağı (+) veya yukarı (-) kaydırır."""
    if not await check_auth(update):
        return
    msg = update.effective_message
    multiplier = 1.5 * default_direction
    if context.args:
        raw = context.args[0].strip().replace(",", ".")
        try:
            multiplier = float(raw) * default_direction
        except ValueError:
            await msg.reply_text("Geçersiz değer. Örnek: /asagi_kaydir, /yukari_kaydir veya /yukari_kaydir 2")
            return

    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                frame, _ = await find_chat_box(page)
                if not frame:
                    await msg.reply_text("IDE sohbet paneli bulunamadı.")
                    return

                res = await frame.evaluate(
                    """(mult) => {
                        const candidates = Array.from(document.querySelectorAll('*')).filter(el => {
                            const st = window.getComputedStyle(el);
                            const oy = st.overflowY;
                            if (oy !== 'auto' && oy !== 'scroll' && oy !== 'overlay') return false;
                            return el.scrollHeight > el.clientHeight + 20 && el.clientHeight > 80;
                        });
                        let target = candidates.find(el =>
                            el.querySelector('[data-testid="agent-response"], [data-testid="user-message"]')
                        );
                        if (!target && candidates.length > 0) {
                            candidates.sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
                            target = candidates[0];
                        }
                        if (!target) {
                            target = document.scrollingElement || document.documentElement;
                        }
                        const maxScroll = Math.max(0, target.scrollHeight - target.clientHeight);
                        const before = target.scrollTop;
                        const delta = Math.round(target.clientHeight * mult);
                        target.scrollTop = Math.max(0, Math.min(maxScroll, before + delta));
                        const after = target.scrollTop;
                        const pctBefore = maxScroll > 0 ? Math.round((before / maxScroll) * 100) : 100;
                        const pctAfter = maxScroll > 0 ? Math.round((after / maxScroll) * 100) : 100;
                        return { before, after, maxScroll, delta, pctBefore, pctAfter };
                    }""",
                    multiplier,
                )
            finally:
                await browser.close()

        yon = "aşağı" if multiplier >= 0 else "yukarı"
        durum_ek = ""
        if res["pctAfter"] >= 99 and multiplier > 0:
            durum_ek = " (en alta ulaşıldı)"
        elif res["pctAfter"] <= 1 and multiplier < 0:
            durum_ek = " (en üste ulaşıldı)"
        await msg.reply_text(
            f"Sohbet {abs(multiplier):g} ekran {yon} kaydırıldı "
            f"(konum: %{res['pctBefore']} → %{res['pctAfter']}{durum_ek}).\n"
            "Görmek için /ekran yazabilirsin."
        )
    except Exception as e:
        logger.exception("Kaydırma komutu sırasında hata")
        await msg.reply_text(f"Kaydırma yapılamadı: {e}")


async def cmd_asagi_kaydir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _scroll_chat(update, context, 1.0)


async def cmd_yukari_kaydir(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _scroll_chat(update, context, -1.0)


async def is_box_focused(box) -> bool:
    """Klavye odağı gerçekten sohbet kutusunda mı? (iframe içinde de çalışır)"""
    try:
        return await box.evaluate(
            """el => {
                const a = el.ownerDocument.activeElement;
                if (!a || !(a === el || el.contains(a))) return false;
                return !a.closest('.monaco-editor, .xterm, .terminal');
            }"""
        )
    except Exception:
        return False


async def focus_chat_box(page, frame, box) -> bool:
    try:
        await box.evaluate("el => el.focus()")
        await box.click(timeout=3000)
    except Exception:
        try:
            await box.evaluate("el => el.focus()")
            await box.click(force=True, timeout=3000)
        except Exception:
            pass
    await asyncio.sleep(0.15)
    return await is_box_focused(box)


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    if mins == 0:
        return f"{secs} sn"
    return f"{mins} dk {secs} sn"


async def _safe_edit_status(wait_msg, new_text: str, last_status: str) -> str:
    if new_text == last_status:
        return last_status
    try:
        await wait_msg.edit_text(new_text)
        return new_text
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return new_text
        logger.debug("Durum mesajı düzenlenemedi: %s", e)
    except RetryAfter as e:
        await asyncio.sleep(float(e.retry_after))
    except Exception as e:
        logger.debug("Durum mesajı güncelleme hatası: %s", e)
    return last_status


async def _run_prompt_job(update: Update, prompt: str, wait_msg, initial_status: str):
    global _last_forwarded_resp_text, _last_plugin_sig
    msg = update.effective_message
    last_status = initial_status
    plugin_cards_at_end: list[dict] = []
    try:
        async with get_prompt_lock():
            async with async_playwright() as p:
                browser, page = await get_ide_page(p)
                last_text = ""
                finished = False
                cancelled_in_ide = False
                try:
                    frame, box = await find_chat_box(page)
                    if not box:
                        await _safe_edit_status(
                            wait_msg,
                            "Sağ sohbet kutusu bulunamadı. IDE'de sağ panelin açık olduğundan emin ol.",
                            last_status,
                        )
                        return

                    prev_max_step = await mark_existing_turns(frame)
                    logger.info("Mesaj IDE sohbet kutusuna yazılıyor...")

                    # GÜVENLİK: Odak sohbet kutusunda değilse HİÇBİR tuşa basma.
                    # Aksi halde Ctrl+A + Backspace açık kod dosyasını siler.
                    if not await focus_chat_box(page, frame, box):
                        raise RuntimeError(
                            "Sohbet kutusuna odaklanılamadı; güvenlik için tuş gönderilmedi. "
                            "IDE'de sağ sohbet panelini açıp tekrar dene."
                        )
                    await page.keyboard.press("Control+A")
                    if not await is_box_focused(box):
                        raise RuntimeError("Odak sohbet kutusundan kaydı; işlem durduruldu.")
                    await page.keyboard.press("Backspace")
                    await page.keyboard.insert_text(prompt)

                    if not (await box.inner_text()).strip():
                        await box.fill(prompt)

                    if not await is_box_focused(box) or not (await box.inner_text()).strip():
                        raise RuntimeError("Mesaj sohbet kutusuna yazılamadı; Enter gönderilmedi.")
                    await page.keyboard.press("Enter")
                    logger.info("Mesaj gönderildi, yanıt bekleniyor...")
                    last_status = await _safe_edit_status(
                        wait_msg,
                        "Antigravity IDE'ye iletildi, cevap bekleniyor...",
                        last_status,
                    )

                    await asyncio.sleep(0.8)
                    stable_count = 0
                    idle_empty_steps = 0
                    approval_notified = False
                    question_notified = False
                    last_question_sig = ""
                    start_ts = time.monotonic()
                    last_progress_ts = start_ts
                    step = 0

                    while (time.monotonic() - start_ts) < MAX_WAIT_SECONDS:
                        await asyncio.sleep(POLL_INTERVAL)
                        step += 1
                        try:
                            resp = await get_last_agent_response(frame, prev_max_step)
                            cancel_btn = frame.locator(
                                '[data-tooltip-id="input-send-button-cancel-tooltip"]'
                            )
                            cancel_active = (
                                await cancel_btn.count() > 0
                                and await cancel_btn.first.is_visible()
                            )
                        except Exception as cdp_err:
                            logger.warning("CDP bağlantısı yenileniyor: %s", cdp_err)
                            try:
                                await browser.close()
                            except Exception:
                                pass
                            await asyncio.sleep(1.5)
                            browser, page = await get_ide_page(p)
                            frame, _ = await find_chat_box(page)
                            if not frame:
                                continue
                            resp = await get_last_agent_response(frame, prev_max_step)
                            cancel_active = False

                        if resp.get("cancelled") and not cancel_active:
                            cancelled_in_ide = True
                            break

                        if not resp["ready"] and not resp["userSent"] and not cancel_active and step >= 10:
                            raise RuntimeError(
                                "Mesaj IDE sohbetine gönderilemedi (yeni yanıt başlamadı)."
                            )

                        if step % 2 == 0:
                            approvals = await _scan_approval_buttons(page)
                            if approvals["approve"]:
                                if not approval_notified:
                                    labels = ", ".join(dict.fromkeys(approvals["approve"]))
                                    await msg.reply_text(
                                        f"IDE onay bekliyor ({labels}).\n"
                                        "Onaylamak için butona dokunabilir veya /onayla, reddetmek için /reddet, "
                                        "ekranı görmek için /ekran yazabilirsin.",
                                        reply_markup=_build_approval_keyboard(),
                                    )
                                    approval_notified = True
                            else:
                                approval_notified = False

                            q_info = await _scan_question_prompt(page)
                            if q_info:
                                question_notified = True
                                if q_info["signature"] != last_question_sig:
                                    last_question_sig = q_info["signature"]
                                    baslik = f"IDE soru soruyor ({q_info['page']}):" if q_info["page"] else "IDE soru soruyor:"
                                    secenek_metni = "\n".join(
                                        f"{o['num']}. {o['text']}" for o in q_info["options"]
                                    )
                                    await msg.reply_text(
                                        f"{baslik}\n{q_info['question']}\n\n"
                                        f"{secenek_metni}\n\n"
                                        "Seçmek için: /sec 1 (çoklu: /sec 1,2)\n"
                                        "Özel metin için: /sec 4 <yazın>\n"
                                        "Atlamak için: /atla | Devam: /devam"
                                    )
                            else:
                                question_notified = False
                                last_question_sig = ""

                        current = resp["text"].strip()
                        now = time.monotonic()

                        if resp["ready"] and not resp["working"] and not cancel_active and current:
                            idle_empty_steps = 0
                            if current == last_text:
                                stable_count += 1
                                if stable_count >= 1:
                                    finished = True
                                    await asyncio.sleep(0.3)
                                    plugin_cards_at_end = await _scan_plugin_cards(page)
                                    break
                            else:
                                stable_count = 0
                                last_text = current
                        else:
                            stable_count = 0
                            if current:
                                last_text = current
                                idle_empty_steps = 0
                            elif not cancel_active and not resp["working"] and not approval_notified and not question_notified:
                                idle_empty_steps += 1
                                if idle_empty_steps >= 6:
                                    cancelled_in_ide = True
                                    break
                            else:
                                idle_empty_steps = 0

                        if (now - last_progress_ts) >= PROGRESS_INTERVAL:
                            elapsed_str = _format_duration(now - start_ts)
                            if question_notified:
                                status_text = f"Soru yanıtı bekleniyor ({elapsed_str})... /sec <no> veya /atla"
                            elif approval_notified:
                                status_text = f"Onay bekleniyor ({elapsed_str})... /onayla veya /reddet"
                            elif current:
                                status_text = f"Yanıt yazılıyor ({elapsed_str} | {len(current)} karakter)..."
                            else:
                                status_text = f"Ajan çalışıyor ({elapsed_str})..."
                            last_status = await _safe_edit_status(wait_msg, status_text, last_status)
                            last_progress_ts = now
                finally:
                    try:
                        await browser.close()
                    except Exception:
                        pass

        if cancelled_in_ide:
            await _safe_edit_status(
                wait_msg,
                "İşlem IDE'de iptal edildi veya yanıt dönmeden sonlandı.",
                last_status,
            )
            return

        if not finished:
            await msg.reply_text(
                "30 dk bekleme süresi doldu; işlem IDE'de sürüyor olabilir (/durum veya /ekran ile bakabilirsin)."
            )
            if last_text:
                _last_forwarded_resp_text = last_text
                await send_chunked(update, last_text)
            try:
                await wait_msg.delete()
            except Exception:
                pass
            return

        logger.info("Yanıt hazır (%d karakter), Telegram'a gönderiliyor.", len(last_text))
        _last_forwarded_resp_text = last_text
        try:
            await wait_msg.delete()
        except Exception:
            pass
        await send_chunked(update, last_text)
        if plugin_cards_at_end:
            sig = _plugin_cards_signature(plugin_cards_at_end)
            _last_plugin_sig = sig
            p_text, p_kb = _format_plugin_prompt(plugin_cards_at_end)
            await msg.reply_text(p_text, reply_markup=p_kb)
    except asyncio.CancelledError:
        logger.info("Aktif prompt görevi iptal edildi.")
        try:
            await _safe_edit_status(wait_msg, "İşlem iptal edildi.", last_status)
        except Exception:
            pass
        raise
    except Exception as e:
        logger.exception("Mesaj işlenirken hata")
        await _safe_edit_status(wait_msg, f"Hata oluştu: {e}", last_status)


async def handle_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    prompt = (msg.text or "").strip() if msg else ""
    if not prompt:
        return

    initial_status = (
        "Önceki işlem sürüyor, mesaj sıraya alındı..."
        if get_prompt_lock().locked()
        else "Antigravity IDE'ye iletiliyor..."
    )
    wait_msg = await msg.reply_text(initial_status)
    task = asyncio.create_task(_run_prompt_job(update, prompt, wait_msg, initial_status))
    _active_tasks.add(task)
    task.add_done_callback(_active_tasks.discard)


async def _handle_approval_command(update: Update, mode: str):
    if not await check_auth(update):
        return
    msg = update.effective_message
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                clicked = await click_approval_button(page, mode)
            finally:
                await browser.close()
        if clicked:
            action_tr = "Onaylandı" if mode == "approve" else "Reddedildi"
            await msg.reply_text(f"{action_tr}: {clicked}")
        else:
            await msg.reply_text("Şu an IDE'de bekleyen bir onay/red butonu bulunamadı.")
    except Exception as e:
        logger.exception("Onay komutu sırasında hata")
        await msg.reply_text(f"İşlem yapılamadı: {e}")


async def cmd_onayla(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_approval_command(update, "approve")


async def cmd_reddet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _handle_approval_command(update, "reject")


async def cmd_eklenti(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    args = context.args or []
    choice_num: int | None = None
    if args:
        raw = args[0].strip()
        if not raw.isdigit() or int(raw) < 1:
            await msg.reply_text("Kullanım: /eklenti (listeler) veya /eklenti 1 (1. kart butonuna tıklar)")
            return
        choice_num = int(raw)

    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                if choice_num is None:
                    cards = await _scan_plugin_cards(page)
                    if not cards:
                        await msg.reply_text(
                            "Şu an IDE sohbetinde bekleyen bir eklenti/kart (Add, Sign in, Enable vb.) butonu görünmüyor."
                        )
                        return
                    global _last_plugin_sig
                    _last_plugin_sig = _plugin_cards_signature(cards)
                    p_text, p_kb = _format_plugin_prompt(cards)
                    await msg.reply_text(p_text, reply_markup=p_kb)
                    return

                clicked, f_text, f_kb = await _execute_plugin_click_and_followup(
                    page, idx=choice_num
                )
            finally:
                await browser.close()

        if not clicked:
            await msg.reply_text(
                f"{choice_num} numaralı aktif bir eklenti/kart butonu bulunamadı. Kontrol için /eklenti yazabilirsin."
            )
            return

        is_signin = clicked["actionKey"] in ("sign in", "log in", "login", "authorize", "authenticate")
        ek_not = (
            "\nNot: PC'de tarayıcı giriş ekranı açıldıysa hesabı seçebilir veya /ekran ile IDE'ye bakabilirsin."
            if is_signin and not f_text
            else ""
        )
        await msg.reply_text(f"✅ IDE'de tıklandı: {clicked['title']} — {clicked['action']}{ek_not}")
        if f_text:
            await msg.reply_text(f_text, reply_markup=f_kb)
    except Exception as e:
        logger.exception("/eklenti sırasında hata")
        await msg.reply_text(f"Eklenti işlemi yapılamadı: {e}")


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data

    if data == "plug:close":
        await query.answer("Kapatıldı.")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if data.startswith("appr:"):
        mode = "approve" if data == "appr:approve" else "reject"
        await query.answer("IDE'de uygulanıyor...")
        try:
            async with async_playwright() as p:
                browser, page = await get_ide_page(p)
                try:
                    clicked = await click_approval_button(page, mode)
                finally:
                    await browser.close()
            if clicked:
                action_tr = "✅ Onaylandı" if mode == "approve" else "❌ Reddedildi"
                try:
                    orig = (query.message.text or "") if query.message else ""
                    await query.edit_message_text(f"{orig}\n\n{action_tr}: {clicked}")
                except Exception:
                    if query.message:
                        await query.message.reply_text(f"{action_tr}: {clicked}")
            else:
                if query.message:
                    await query.message.reply_text("Şu an IDE'de bekleyen bir onay/red butonu bulunamadı.")
        except Exception as e:
            logger.exception("Onay butonu callback hatası")
            if query.message:
                await query.message.reply_text(f"İşlem yapılamadı: {e}")
        return

    if data.startswith("plug:"):
        parts = data.split(":", 3)
        idx = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        action_key = parts[2] if len(parts) > 2 else ""
        title_prefix = parts[3] if len(parts) > 3 else ""

        await query.answer("IDE'de tıklanıyor...")
        try:
            async with async_playwright() as p:
                browser, page = await get_ide_page(p)
                try:
                    clicked, f_text, f_kb = await _execute_plugin_click_and_followup(
                        page,
                        idx=idx,
                        action_key=action_key,
                        title_prefix=title_prefix,
                    )
                finally:
                    await browser.close()

            if not clicked:
                if query.message:
                    await query.message.reply_text(
                        "Bu eklenti/aksiyon butonu artık IDE'de aktif görünmüyor (zaten tıklanmış olabilir). "
                        "Güncel durum için /eklenti veya /ekran yazabilirsin."
                    )
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return

            is_signin = clicked["actionKey"] in ("sign in", "log in", "login", "authorize", "authenticate")
            ek_not = (
                "\n(PC'de tarayıcı giriş penceresi açıldıysa girişi tamamlayabilir veya /ekran ile bakabilirsin.)"
                if is_signin and not f_text
                else ""
            )
            done_line = f"✅ IDE'de tıklandı: {clicked['title']} — {clicked['action']}{ek_not}"
            try:
                orig = (query.message.text or "") if query.message else ""
                await query.edit_message_text(f"{orig}\n\n{done_line}")
            except Exception:
                if query.message:
                    await query.message.reply_text(done_line)

            if f_text and query.message:
                await query.message.reply_text(f_text, reply_markup=f_kb)
        except Exception as e:
            logger.exception("Eklenti callback sırasında hata")
            if query.message:
                await query.message.reply_text(f"Butona tıklanamadı: {e}")


async def cmd_sec(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    args = context.args or []
    if not args:
        await msg.reply_text("Kullanım: /sec <numara> (örn. /sec 1, /sec 1,3 veya /sec 4 özel cevabım)")
        return

    raw_nums = args[0].strip()
    parts = [p.strip() for p in raw_nums.split(",") if p.strip()]
    if not parts or not all(p.isdigit() for p in parts):
        await msg.reply_text("İlk argüman seçenek numarası olmalı. Örnek: /sec 2 veya /sec 1,3")
        return

    nums = [int(p) for p in parts]
    custom_text = " ".join(args[1:]).strip() if len(args) > 1 else ""
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                res_msg = await _answer_question_prompt(page, "select", nums=nums, custom_text=custom_text)
            finally:
                await browser.close()
        await msg.reply_text(res_msg)
    except Exception as e:
        logger.exception("/sec sırasında hata")
        await msg.reply_text(f"Seçim yapılamadı: {e}")


async def cmd_atla(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                res_msg = await _answer_question_prompt(page, "skip")
            finally:
                await browser.close()
        await msg.reply_text(res_msg)
    except Exception as e:
        logger.exception("/atla sırasında hata")
        await msg.reply_text(f"Atlanamadı: {e}")


async def cmd_devam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                res_msg = await _answer_question_prompt(page, "continue")
            finally:
                await browser.close()
        await msg.reply_text(res_msg)
    except Exception as e:
        logger.exception("/devam sırasında hata")
        await msg.reply_text(f"Devam edilemedi: {e}")


async def cmd_iptal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message

    # Önce Python tarafında kilit tutan/sırada bekleyen görevleri iptal et
    pending = [t for t in list(_active_tasks) if not t.done()]
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    ide_cancelled = False
    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                frame, _ = await find_chat_box(page)
                if frame:
                    cancel_btn = frame.locator('[data-tooltip-id="input-send-button-cancel-tooltip"]')
                    if await cancel_btn.count() > 0 and await cancel_btn.first.is_visible():
                        await cancel_btn.first.click()
                        ide_cancelled = True
            finally:
                await browser.close()
    except Exception as e:
        logger.exception("/iptal sırasında hata")
        if pending:
            await msg.reply_text(f"Bekleyen görev kuyruğu temizlendi (IDE tarafında hata: {e}).")
        else:
            await msg.reply_text(f"İptal edilemedi: {e}")
        return

    if ide_cancelled:
        await msg.reply_text("IDE'deki aktif işlem durduruldu.")
    elif pending:
        await msg.reply_text("Bekleyen görev kuyruğu temizlendi, yeni mesaj gönderebilirsin.")
    else:
        await msg.reply_text("Şu an durdurulacak aktif bir işlem görünmüyor.")


async def list_or_switch_model(page, frame, choice_num: int | None = None) -> dict:
    btn_loc = frame.locator('button[aria-label^="Select model" i]')
    if await btn_loc.count() == 0:
        raise RuntimeError("IDE'de model seçici butonu bulunamadı.")
    btn = btn_loc.first
    current = (await btn.inner_text()).strip()

    if await frame.locator('[role="menu"]').count() == 0:
        await btn.click(timeout=3000)
        await asyncio.sleep(0.35)

    try:
        top_models = await frame.evaluate(
            r"""() => {
                const ignorePatterns = ['view usage', 'opens in your browser', 'upgrade to', 'google ai pro'];
                const rootMenu = document.querySelector('[role="menu"]');
                if (!rootMenu) return [];
                rootMenu.querySelectorAll('[data-ag-model-idx]').forEach(e => e.removeAttribute('data-ag-model-idx'));
                const items = Array.from(rootMenu.querySelectorAll('[role="menuitem"]'));
                const out = [];
                items.forEach((el) => {
                    if (el.closest('[role="menu"]') !== rootMenu) return;
                    const rect = el.getBoundingClientRect();
                    if (rect.width < 10 || rect.height < 10) return;
                    const lines = (el.innerText || '')
                        .split('\n')
                        .map(s => s.trim())
                        .filter(s => s && s.toLowerCase() !== 'new');
                    if (!lines.length) return;
                    const full = lines.join(' - ');
                    const lower = full.toLowerCase();
                    if (ignorePatterns.some(p => lower.includes(p))) return;
                    const idx = out.length;
                    el.setAttribute('data-ag-model-idx', String(idx));
                    out.push({
                        idx,
                        base: lines[0],
                        full,
                        hasPopup: el.getAttribute('aria-haspopup') === 'menu',
                    });
                });
                return out;
            }"""
        )

        options = []

        for m in top_models:
            sub_efforts = []
            item_loc = frame.locator(f'[data-ag-model-idx="{m["idx"]}"]')
            submenu_open = False
            if m["hasPopup"]:
                try:
                    await item_loc.focus()
                    await asyncio.sleep(0.08)
                    await page.keyboard.press("ArrowRight")
                    await asyncio.sleep(0.22)
                    submenu_open = (await item_loc.get_attribute("aria-expanded")) == "true"
                    if submenu_open:
                        sub_efforts = await frame.evaluate(
                            r"""() => {
                                const menus = Array.from(document.querySelectorAll('[role="menu"]'));
                                if (menus.length < 2) return [];
                                const sub = menus[menus.length - 1];
                                return Array.from(sub.querySelectorAll('[role="menuitem"], [role="menuitemradio"]'))
                                    .map(el => (el.innerText || '').trim().split('\n')[0].trim())
                                    .filter(Boolean);
                            }"""
                        )
                except Exception:
                    sub_efforts = []

            if sub_efforts:
                for eff in sub_efforts:
                    opt = {
                        "idx": m["idx"],
                        "model": m["base"],
                        "effort": eff,
                        "label": f"{m['base']} — {eff}",
                    }
                    options.append(opt)
                    if choice_num is not None and len(options) == choice_num:
                        clicked = await frame.evaluate(
                            """(wantedEffort) => {
                                const menus = Array.from(document.querySelectorAll('[role="menu"]'));
                                if (menus.length < 2) return false;
                                const sub = menus[menus.length - 1];
                                const items = Array.from(sub.querySelectorAll('[role="menuitem"], [role="menuitemradio"]'));
                                for (const el of items) {
                                    const txt = (el.innerText || '').trim().split('\\n')[0].trim();
                                    if (txt.toLowerCase() === wantedEffort.toLowerCase()) {
                                        el.click();
                                        return true;
                                    }
                                }
                                return false;
                            }""",
                            eff,
                        )
                        if not clicked:
                            raise RuntimeError(f"Alt menüde '{eff}' seçeneğine tıklanamadı.")
                        await asyncio.sleep(0.4)
                        new_current = (await btn.inner_text()).strip()
                        return {
                            "current": new_current,
                            "options": [o["label"] for o in options],
                            "switched": opt["label"],
                        }
            else:
                opt = {
                    "idx": m["idx"],
                    "model": m["base"],
                    "effort": None,
                    "label": m["full"],
                }
                options.append(opt)
                if choice_num is not None and len(options) == choice_num:
                    await item_loc.click(force=True, timeout=2000)
                    await asyncio.sleep(0.4)
                    new_current = (await btn.inner_text()).strip()
                    return {
                        "current": new_current,
                        "options": [o["label"] for o in options],
                        "switched": opt["label"],
                    }

            if submenu_open:
                await page.keyboard.press("ArrowLeft")
                await asyncio.sleep(0.12)

        if choice_num is None:
            return {
                "current": current,
                "options": [o["label"] for o in options],
                "switched": None,
            }

        return {
            "current": current,
            "options": [o["label"] for o in options],
            "switched": None,
            "out_of_range": True,
        }
    finally:
        try:
            for _ in range(3):
                if await frame.locator('[role="menu"]').count() == 0:
                    break
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.15)
        except Exception:
            pass


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update):
        return
    msg = update.effective_message
    raw_arg = " ".join(context.args).strip() if context.args else ""
    choice_num = None
    if raw_arg:
        if not raw_arg.isdigit():
            await msg.reply_text("Lütfen sadece numara yaz. Örnek: /model 3 (listeyi görmek için /model)")
            return
        choice_num = int(raw_arg)

    try:
        async with async_playwright() as p:
            browser, page = await get_ide_page(p)
            try:
                frame, _ = await find_chat_box(page)
                if not frame:
                    await msg.reply_text("IDE sohbet paneli bulunamadı.")
                    return
                res = await list_or_switch_model(page, frame, choice_num)
            finally:
                await browser.close()

        options = res["options"]
        listed = "\n".join(f"{i + 1}. {name}" for i, name in enumerate(options))

        if choice_num is None:
            await msg.reply_text(
                f"Aktif model: {res['current']}\n\n"
                f"Tüm modeller ve seviyeler:\n{listed}\n\n"
                "Seçmek için sadece numara yaz: /model <numara>\n"
                "Örnek: /model 3"
            )
            return

        if res.get("out_of_range"):
            await msg.reply_text(
                f"Geçersiz numara ({choice_num}). 1 ile {len(options)} arasında bir numara yaz.\n\n"
                f"{listed}"
            )
            return

        await msg.reply_text(
            f"Model değiştirildi: {res['switched']}\n"
            f"Aktif model: {res['current']}"
        )
    except Exception as e:
        logger.exception("/model sırasında hata")
        await msg.reply_text(f"Model işlemi yapılamadı: {e}")


async def cmd_restart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _exit_code
    if not await check_auth(update):
        return
    await update.effective_message.reply_text("Köprü yeniden başlatılıyor...")
    try:
        with open(RESTART_MARKER, "w", encoding="utf-8") as f:
            f.write("1")
    except Exception:
        pass
    if os.environ.get("AG_BRIDGE_LOOP") == "1":
        _exit_code = 42
    else:
        subprocess.Popen([sys.executable, os.path.abspath(__file__)])
        _exit_code = 0
    context.application.stop_running()


async def _send_bot_chunked(bot, chat_id: int, text: str):
    if not text:
        return
    for i in range(0, len(text), 4000):
        await bot.send_message(chat_id=chat_id, text=text[i : i + 4000])


async def _get_latest_ide_turn(frame) -> dict:
    """PC veya Telegram kaynaklı son IDE mesajının anlık durumunu okur."""
    return await frame.evaluate(
        """() => {
            const users = Array.from(document.querySelectorAll('[data-testid="user-message"]'));
            const userText = users.length > 0 ? (users[users.length - 1].innerText || '').trim() : '';
            const resps = Array.from(document.querySelectorAll('[data-testid="agent-response"]'));
            if (resps.length === 0) {
                return { userText, working: false, cancelled: false, text: '' };
            }
            const last = resps[resps.length - 1];
            const sr = (last.querySelector('h6.sr-only')?.innerText || '').toLowerCase();
            const working = sr.includes('working');
            const rawAll = (last.innerText || '').toLowerCase();
            const cancelled = rawAll.includes('user cancelled agent execution');
            const mdNodes = Array.from(last.querySelectorAll('[data-markdown-root]'))
                .filter(n => !n.closest('[data-testid="worked-for-collapsible"]'));
            let text = '';
            if (mdNodes.length > 0) {
                text = mdNodes.map(n => (n.innerText || '').trim()).filter(Boolean).join('\\n\\n');
            } else {
                const stepList = last.querySelector('[data-step-list="true"]');
                if (stepList) {
                    const clone = stepList.cloneNode(true);
                    clone.querySelectorAll('[data-testid="worked-for-collapsible"], .sr-only').forEach(e => e.remove());
                    text = (clone.innerText || '').trim();
                }
            }
            return { userText, working, cancelled, text: text.trim() };
        }"""
    )


async def _ide_background_monitor(application: Application):
    """
    Telegram'dan mesaj atılmasa bile IDE'yi (PC'den sohbetleri) arka planda izler;
    yeni yanıtları, onay butonlarını, soru kartlarını ve eklenti (Add / Sign in)
    kartlarını Telegram'a iletir.
    """
    global _last_forwarded_resp_text, _last_plugin_sig
    initialized = False
    prev_text = ""
    stable_text = ""
    stable_hits = 0
    last_approval_sig = ""
    last_question_sig = ""

    while True:
        await asyncio.sleep(BG_POLL_INTERVAL)
        if get_prompt_lock().locked():
            if _last_forwarded_resp_text:
                prev_text = _last_forwarded_resp_text
            stable_hits = 0
            continue

        try:
            async with async_playwright() as p:
                browser, page = await get_ide_page(p)
                try:
                    frame, _ = await find_chat_box(page)
                    if not frame:
                        continue

                    turn = await _get_latest_ide_turn(frame)
                    cancel_btn = frame.locator(
                        '[data-tooltip-id="input-send-button-cancel-tooltip"]'
                    )
                    cancel_active = (
                        await cancel_btn.count() > 0
                        and await cancel_btn.first.is_visible()
                    )

                    if not initialized:
                        initialized = True
                        if not turn["working"] and not cancel_active and turn["text"]:
                            prev_text = turn["text"]
                            if not _last_forwarded_resp_text:
                                _last_forwarded_resp_text = turn["text"]

                    # 1. Bekleyen onay butonları (PC sohbetlerinde de bildir)
                    approvals = await _scan_approval_buttons(page)
                    if approvals["approve"]:
                        sig = "|".join(dict.fromkeys(approvals["approve"]))
                        if sig != last_approval_sig:
                            last_approval_sig = sig
                            labels = ", ".join(dict.fromkeys(approvals["approve"]))
                            await application.bot.send_message(
                                chat_id=ALLOWED_USER_ID,
                                text=(
                                    f"IDE onay bekliyor ({labels}).\n"
                                    "Onaylamak için butona dokunabilir veya /onayla, reddetmek için /reddet, "
                                    "ekranı görmek için /ekran yazabilirsin."
                                ),
                                reply_markup=_build_approval_keyboard(),
                            )
                    else:
                        last_approval_sig = ""

                    # 2. Çoktan seçmeli soru kartı (PC sohbetlerinde de bildir)
                    q_info = await _scan_question_prompt(page)
                    if q_info:
                        if q_info["signature"] != last_question_sig:
                            last_question_sig = q_info["signature"]
                            baslik = (
                                f"IDE soru soruyor ({q_info['page']}):"
                                if q_info["page"]
                                else "IDE soru soruyor:"
                            )
                            secenek_metni = "\n".join(
                                f"{o['num']}. {o['text']}" for o in q_info["options"]
                            )
                            await application.bot.send_message(
                                chat_id=ALLOWED_USER_ID,
                                text=(
                                    f"{baslik}\n{q_info['question']}\n\n"
                                    f"{secenek_metni}\n\n"
                                    "Seçmek için: /sec 1 (çoklu: /sec 1,2)\n"
                                    "Özel metin için: /sec 4 <yazın>\n"
                                    "Atlamak için: /atla | Devam: /devam"
                                ),
                            )
                    else:
                        last_question_sig = ""

                    # 3. PC'den üretilen yeni IDE yanıtı tamamlandıysa Telegram'a gönder
                    txt = turn["text"]
                    cards_now = [] if (turn["working"] or cancel_active) else await _scan_plugin_cards(page)

                    if turn["working"] or cancel_active:
                        stable_hits = 0
                        stable_text = txt
                    elif txt and txt != prev_text and txt != _last_forwarded_resp_text:
                        # Yalnızca en alttaki eklenti kartı durumu (örn. Add -> Sign in) değiştiyse
                        # koca yanıt metnini baştan tekrar atma, sadece yeni buton kartını bildir.
                        only_card_mutated = False
                        if cards_now and prev_text and len(prev_text) > 200 and len(txt) > 200:
                            common_check_len = min(len(prev_text), len(txt)) - 160
                            if common_check_len > 100 and txt[:common_check_len] == prev_text[:common_check_len]:
                                only_card_mutated = True

                        if only_card_mutated:
                            prev_text = txt
                            _last_forwarded_resp_text = txt
                            stable_hits = 0
                        else:
                            if txt == stable_text:
                                stable_hits += 1
                            else:
                                stable_text = txt
                                stable_hits = 0

                            if stable_hits >= 1:
                                u_txt = turn["userText"]
                                if u_txt:
                                    kisa_soru = (u_txt[:75] + "...") if len(u_txt) > 75 else u_txt
                                    payload = f"💻 IDE Yanıtı ({kisa_soru}):\n\n{txt}"
                                else:
                                    payload = f"💻 IDE Yanıtı:\n\n{txt}"
                                await _send_bot_chunked(application.bot, ALLOWED_USER_ID, payload)
                                prev_text = txt
                                _last_forwarded_resp_text = txt
                                stable_hits = 0

                    # 4. Eklenti / kart aksiyon butonları (Add, Sign in, Enable vb.)
                    if not turn["working"] and not cancel_active and (
                        not txt or txt == prev_text or txt == _last_forwarded_resp_text
                    ):
                        if cards_now:
                            p_sig = _plugin_cards_signature(cards_now)
                            if p_sig != _last_plugin_sig:
                                _last_plugin_sig = p_sig
                                p_text, p_kb = _format_plugin_prompt(cards_now)
                                await application.bot.send_message(
                                    chat_id=ALLOWED_USER_ID,
                                    text=p_text,
                                    reply_markup=p_kb,
                                )
                        else:
                            _last_plugin_sig = ""
                finally:
                    await browser.close()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Arka plan IDE izleyici uyarısı: %s", e)


async def post_init(application: Application):
    await application.bot.set_my_commands(
        [
            BotCommand("yardim", "Tüm komutları ve kısayolları göster"),
            BotCommand("durum", "IDE bağlantı ve sohbet durumunu kontrol et"),
            BotCommand("model", "Aktif modeli gör veya modeller arası geçiş yap"),
            BotCommand("ekran", "IDE ekran görüntüsü gönder (arka planda bile)"),
            BotCommand("asagi_kaydir", "IDE sohbetini 1.5 ekran aşağı kaydır"),
            BotCommand("yukari_kaydir", "IDE sohbetini 1.5 ekran yukarı kaydır"),
            BotCommand("eklenti", "Eklenti kartındaki Add / Sign in butonuna tıkla"),
            BotCommand("onayla", "IDE'de bekleyen Accept/Run onayını uygula"),
            BotCommand("reddet", "IDE'de bekleyen onayı reddet"),
            BotCommand("sec", "IDE soru kartında seçenek işaretle (/sec 1)"),
            BotCommand("atla", "IDE soru kartını atla (Skip)"),
            BotCommand("devam", "IDE soru kartında devam et (Continue)"),
            BotCommand("iptal", "IDE'deki aktif yanıtı durdur"),
            BotCommand("restart", "Köprüyü kapatıp yeniden başlat"),
        ]
    )
    restarted = os.path.exists(RESTART_MARKER)
    if restarted:
        try:
            os.remove(RESTART_MARKER)
        except Exception:
            pass
    notice = (
        "Köprü yeniden başlatıldı ve hazır!"
        if restarted
        else "Antigravity köprüsü başlatıldı ve hazır!"
    )
    try:
        await application.bot.send_message(chat_id=ALLOWED_USER_ID, text=notice)
    except Exception as e:
        logger.warning("Başlangıç bildirimi gönderilemedi: %s", e)

    global _bg_monitor_task
    _bg_monitor_task = asyncio.create_task(_ide_background_monitor(application))


async def post_shutdown(application: Application):
    if _bg_monitor_task and not _bg_monitor_task.done():
        _bg_monitor_task.cancel()
        try:
            await _bg_monitor_task
        except asyncio.CancelledError:
            pass
    pending = [t for t in list(_active_tasks) if not t.done()]
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Telegram bot hatası: %s", context.error, exc_info=context.error)


def _is_placeholder_token(token: str) -> bool:
    return not token or token in ("__TOKEN__", "BURAYA_TELEGRAM_BOT_TOKEN_YAZIN")


def ensure_env_config(env_path: str | None = None) -> None:
    """İlk çalıştırmada .env eksik veya boşsa terminalden sorup oluşturur."""
    global BOT_TOKEN, ALLOWED_USER_ID, CDP_URL

    env_path = env_path or os.path.join(BASE_DIR, ".env")
    need_token = _is_placeholder_token(BOT_TOKEN)
    need_uid = ALLOWED_USER_ID is None
    if not need_token and not need_uid:
        return

    if not (sys.stdin and sys.stdin.isatty()):
        if need_token:
            raise SystemExit(
                "HATA: TELEGRAM_BOT_TOKEN tanımlı değil. "
                ".env dosyasını (.env.example kopyasından) oluşturup token'ını yaz."
            )
        raise SystemExit(
            "HATA: ALLOWED_USER_ID geçerli bir Telegram kullanıcı ID'si değil. "
            ".env dosyasına sayısal Telegram kullanıcı ID'ni yaz."
        )

    print("\n--- İlk Kurulum (.env) ---")
    print("Gerekli bilgiler .env dosyasına kaydedilecek (bu dosya bilgisayarda kalır).\n")

    token = BOT_TOKEN
    if need_token:
        print("1) Telegram'da @BotFather botuna /newbot yazıp bot token'ını al.")
        while True:
            entered = input("TELEGRAM_BOT_TOKEN: ").strip().strip('"').strip("'")
            if entered and ":" in entered:
                token = entered
                break
            print("Geçersiz görünüyor; token içinde ':' olmalı (örn. 123456789:ABCdef...). Tekrar dene.")

    uid = ALLOWED_USER_ID
    if need_uid:
        print("\n2) Kendi sayısal Telegram ID'ni öğrenmek için @userinfobot'a mesaj at.")
        while True:
            entered = input("ALLOWED_USER_ID: ").strip()
            if entered.isdigit():
                uid = int(entered)
                break
            print("Sadece rakamlardan oluşan Telegram kullanıcı ID'ni yaz (örn. 987654321).")

    cdp = CDP_URL or "http://127.0.0.1:9222"
    extra_exe = os.environ.get("ANTIGRAVITY_EXE", "").strip()

    lines = [
        f"TELEGRAM_BOT_TOKEN={token}",
        f"ALLOWED_USER_ID={uid}",
        f"ANTIGRAVITY_CDP_URL={cdp}",
    ]
    if extra_exe:
        lines.append(f"ANTIGRAVITY_EXE={extra_exe}")

    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    BOT_TOKEN = token
    ALLOWED_USER_ID = uid
    CDP_URL = cdp
    os.environ["TELEGRAM_BOT_TOKEN"] = token
    os.environ["ALLOWED_USER_ID"] = str(uid)
    os.environ["ANTIGRAVITY_CDP_URL"] = cdp
    print(f"\nAyarlar kaydedildi: {env_path}\n")


def _is_cdp_ready(cdp_url: str, timeout: float = 1.5) -> bool:
    url = f"{cdp_url.rstrip('/')}/json/version"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _find_running_antigravity() -> list[tuple[str, str]]:
    """Çalışan Antigravity IDE süreçlerinin (ad, exe_yolu) bilgisini döndürür."""
    if os.name != "nt":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process "
        "-Filter \"Name = 'Antigravity IDE.exe' OR Name = 'Antigravity.exe'\" "
        "| Select-Object -Unique Name, ExecutablePath "
        "| ForEach-Object { \"$($_.Name)|$($_.ExecutablePath)\" }"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=6,
        )
    except Exception:
        return []
    found = []
    seen = set()
    for raw in out.splitlines():
        raw = raw.strip()
        if "|" not in raw:
            continue
        name, exe = raw.split("|", 1)
        name, exe = name.strip(), exe.strip()
        if name and (name, exe) not in seen:
            seen.add((name, exe))
            found.append((name, exe))
    return found


def _find_antigravity_exe(preferred: str | None = None) -> str | None:
    candidates = []
    if preferred:
        candidates.append(preferred)
    env_exe = os.environ.get("ANTIGRAVITY_EXE", "").strip().strip('"')
    if env_exe:
        candidates.append(env_exe)

    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        candidates.extend(
            [
                os.path.join(local_app, "Programs", "Antigravity IDE", "Antigravity IDE.exe"),
                os.path.join(local_app, "Programs", "Antigravity", "Antigravity.exe"),
                os.path.join(prog_files, "Antigravity IDE", "Antigravity IDE.exe"),
                os.path.join(prog_files, "Antigravity", "Antigravity.exe"),
            ]
        )
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Antigravity IDE.app/Contents/MacOS/Antigravity IDE",
                "/Applications/Antigravity.app/Contents/MacOS/Antigravity",
            ]
        )

    for path in candidates:
        if path and os.path.isfile(path):
            return path

    for cmd in ("antigravity", "antigravity-ide"):
        which = shutil.which(cmd)
        if which:
            return which
    return None


def _launch_antigravity(exe_path: str, port: int) -> None:
    args = [exe_path, f"--remote-debugging-port={port}"]
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            args,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    else:
        subprocess.Popen(
            args,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _close_antigravity_windows(proc_names: list[str], wait_timeout: float = 10.0) -> bool:
    if os.name != "nt":
        return False
    unique_names = list(dict.fromkeys(proc_names))
    for name in unique_names:
        subprocess.run(
            ["taskkill", "/IM", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    deadline = time.monotonic() + min(4.0, wait_timeout)
    while time.monotonic() < deadline:
        if not _find_running_antigravity():
            return True
        time.sleep(0.4)

    for name in unique_names:
        subprocess.run(
            ["taskkill", "/F", "/IM", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    deadline = time.monotonic() + max(2.0, wait_timeout - 4.0)
    while time.monotonic() < deadline:
        if not _find_running_antigravity():
            return True
        time.sleep(0.4)
    return not _find_running_antigravity()


def _wait_for_cdp(cdp_url: str, timeout: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_cdp_ready(cdp_url, timeout=1.0):
            return True
        time.sleep(0.8)
    return False


def ensure_ide_cdp_ready() -> None:
    """Antigravity IDE 9222 portu kapalıysa IDE'yi otomatik (veya onayla) başlatır."""
    parsed = urllib.parse.urlparse(CDP_URL)
    host = (parsed.hostname or "127.0.0.1").lower()
    port = parsed.port or 9222

    if host not in ("127.0.0.1", "localhost", "::1"):
        return

    if _is_cdp_ready(CDP_URL):
        return

    running = _find_running_antigravity()
    running_exe = next((exe for _, exe in running if exe and os.path.isfile(exe)), None)
    exe_path = _find_antigravity_exe(preferred=running_exe)

    if not exe_path:
        logger.warning(
            "Antigravity IDE portu (%d) kapalı ve kurulum yolu otomatik bulunamadı. "
            "IDE'yi '--remote-debugging-port=%d' ile açabilir veya .env dosyasına ANTIGRAVITY_EXE ekleyebilirsin.",
            port,
            port,
        )
        return

    if not running:
        logger.info("Antigravity IDE açık değil; %d portuyla başlatılıyor: %s", port, exe_path)
        try:
            _launch_antigravity(exe_path, port)
        except Exception as e:
            logger.warning("Antigravity IDE başlatılamadı: %s", e)
            return
        if _wait_for_cdp(CDP_URL, timeout=25.0):
            logger.info("Antigravity IDE hazır (port %d açık).", port)
        else:
            logger.warning(
                "IDE başlatıldı ancak %d portu henüz yanıt vermedi; açıldıktan sonra bot bağlanacaktır.",
                port,
            )
        return

    # IDE zaten normal modda (port kapalı) çalışıyor
    logger.warning(
        "Antigravity IDE şu an normal modda açık, bu yüzden %d portu kapalı.",
        port,
    )
    if not (sys.stdin and sys.stdin.isatty()):
        logger.warning(
            "Uzaktan kontrol için açık Antigravity pencerelerini kapatıp "
            "'--remote-debugging-port=%d' ile yeniden aç.",
            port,
        )
        return

    print(
        f"\nAntigravity IDE şu an normal modda açık olduğu için uzaktan bağlantı portu ({port}) kapalı."
    )
    print("Açık dosyalarını kaydettiysen IDE'yi kapatıp doğru portla yeniden başlatabilirim.")
    answer = input(f"IDE'yi kapatıp {port} portuyla yeniden başlatayım mı? [E/h]: ").strip().lower()
    if answer not in ("", "e", "evet", "y", "yes"):
        print(
            f"Tamam, IDE'ye dokunmadım. Hazır olduğunda IDE'yi kapatıp bu betiği tekrar açabilirsin.\n"
        )
        return

    print("Antigravity IDE kapatılıyor...")
    _close_antigravity_windows([name for name, _ in running])
    print(f"Antigravity IDE {port} portuyla yeniden başlatılıyor...")
    try:
        _launch_antigravity(exe_path, port)
    except Exception as e:
        logger.warning("Antigravity IDE yeniden başlatılamadı: %s", e)
        return

    if _wait_for_cdp(CDP_URL, timeout=25.0):
        print(f"Antigravity IDE hazır (port {port} açık).\n")
    else:
        print(
            f"IDE açılıyor; {port} portu birkaç saniye içinde hazır olduğunda Telegram'dan kullanabilirsin.\n"
        )


def main():
    ensure_env_config()
    if _is_placeholder_token(BOT_TOKEN):
        raise SystemExit(
            "HATA: TELEGRAM_BOT_TOKEN tanımlı değil. "
            ".env dosyasını (.env.example kopyasından) oluşturup token'ını yaz."
        )
    if ALLOWED_USER_ID is None:
        raise SystemExit(
            "HATA: ALLOWED_USER_ID geçerli bir Telegram kullanıcı ID'si değil. "
            ".env dosyasına sayısal Telegram kullanıcı ID'ni yaz."
        )

    ensure_ide_cdp_ready()

    request = HTTPXRequest(
        connect_timeout=15.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=10.0,
    )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("yardim", cmd_yardim))
    app.add_handler(CommandHandler("durum", cmd_durum))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("ekran", cmd_ekran))
    app.add_handler(CommandHandler("asagi_kaydir", cmd_asagi_kaydir))
    app.add_handler(CommandHandler("yukari_kaydir", cmd_yukari_kaydir))
    app.add_handler(CommandHandler("eklenti", cmd_eklenti))
    app.add_handler(CommandHandler("onayla", cmd_onayla))
    app.add_handler(CommandHandler("reddet", cmd_reddet))
    app.add_handler(CommandHandler("sec", cmd_sec))
    app.add_handler(CommandHandler("atla", cmd_atla))
    app.add_handler(CommandHandler("devam", cmd_devam))
    app.add_handler(CommandHandler("iptal", cmd_iptal))
    app.add_handler(CommandHandler("restart", cmd_restart))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt))
    app.add_error_handler(error_handler)
    logger.info("Telegram - Antigravity köprüsü aktif. Telegram'dan mesaj gönderebilirsin...")
    app.run_polling(drop_pending_updates=True)
    if _exit_code != 0:
        sys.exit(_exit_code)


if __name__ == "__main__":
    main()
