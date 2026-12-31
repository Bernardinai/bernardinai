import base64
import datetime
import html
import io
import json
import os
import re
import urllib.parse
import urllib.request

try:
    from PIL import Image

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# =====================================================================
# 1. RANKINIS REKLAMŲ SĄRAŠAS (tuščia = viskas imama iš WordPress)
# =====================================================================
REKLAMOS_SARASAS = []

GITHUB_OWNER = "Bernardinai"
GITHUB_REPO = "bernardinai"
GITHUB_BRANCH = "main"

WP_ADS_API_URL = os.environ.get(
    "WP_ADS_API_URL",
    "https://www.bernardinai.lt/wp-json/brn/v1/savaitrastis-ads",
)
CF_SECRET_KEY = os.environ.get(
    "CF_AUTOMATION_KEY", "BernardinuNaujienlaiskisLabaiSlapt@00"
)
INTERNAL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    " Bernardinai-Naujienlaiskis-Bot Bernardinai-Internal-Agent-x9K2"
)

_API_CACHE = {}
_PDF_IMG_CACHE = {}
_ROTATION_CACHE = {}
_PDF_INLINE_CURSOR = {}
_AD_IMG_CURSOR = {}


def _theme_for_edition(leidinio_tipas):
    key = (leidinio_tipas or "").lower().strip()
    if "relig" in key:
        return {
            "accent": "#2b5c8f",
            "bg": "#f5f8fb",
            "border": "#d8e2ec",
        }
    return {
        "accent": "#7a2222",
        "bg": "#faf8f5",
        "border": "#e6dfd5",
    }


def _normalize_click_url(raw_url, fallback="https://www.bernardinai.lt/parama/"):
    """Užtikrina pilną absoliutų https:// URL, kad WeasyPrint visada sukurtų aktyvią PDF nuorodą."""
    u = (raw_url or "").replace("&#038;", "&").replace("&amp;", "&").strip()
    if not u or u == "#":
        return fallback
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://www.bernardinai.lt" + u
    if u.startswith("?"):
        return "https://www.bernardinai.lt/" + u
    if not re.match(r"^(?:https?://|mailto:)", u, flags=re.I):
        return "https://" + u.lstrip("/")
    return u


def _is_valid_image_bytes(data):
    if not data or len(data) < 250:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    return False


def _email_safe_img_url(url):
    if not url:
        return ""
    clean = url.replace("&#038;", "&").replace("&amp;", "&").strip()
    if ".webp" in clean.lower():
        no_scheme = re.sub(r"^https?://", "", clean, flags=re.I)
        return (
            "https://images.weserv.nl/?url="
            f"{urllib.parse.quote(no_scheme, safe='')}&output=jpg&w=640&q=85"
        )
    return clean


def _extract_clean_static_frame(im):
    """
    Jei baneris yra animuotas GIF/WebP, parenka švarų, ilgiausiai rodomą (pagrindinį CTA)
    kadrą, kad PDF neatsirastų pusiau išblukusių perėjimo (fade) skaidrių.
    """
    n_frames = getattr(im, "n_frames", 1)
    if not getattr(im, "is_animated", False) or n_frames <= 1:
        im.load()
        return im.copy()

    frames_info = []
    max_dur = 0

    for idx in range(min(n_frames, 80)):
        try:
            im.seek(idx)
            dur = int(im.info.get("duration", 0) or 0)
            snap = im.convert("RGBA").copy()
            if dur > max_dur:
                max_dur = dur
            frames_info.append((dur, snap))
        except EOFError:
            break

    if not frames_info:
        im.seek(0)
        return im.convert("RGBA")

    # Parenkame paskutinį tiksliai ilgiausios trukmės kadrą (vengiame tarpinių fade kadrų)
    if max_dur >= 300:
        for dur, snap in reversed(frames_info):
            if dur == max_dur:
                return snap

    return frames_info[-1][1]


def _download_pdf_image_info(img_url):
    """Grąžina (data_uri, width, height)."""
    if not img_url:
        return ("", 0, 0)
    if img_url in _PDF_IMG_CACHE:
        return _PDF_IMG_CACHE[img_url]

    clean_url = img_url.replace("&#038;", "&").replace("&amp;", "&").strip()
    no_scheme = re.sub(r"^https?://", "", clean_url, flags=re.I)
    weserv_url = (
        "https://images.weserv.nl/?url="
        f"{urllib.parse.quote(no_scheme, safe='')}&output=jpg&w=1400&q=90"
    )

    raw_bytes = None
    for cand in (clean_url, weserv_url):
        try:
            headers = {
                "User-Agent": INTERNAL_USER_AGENT,
                "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://www.bernardinai.lt/",
            }
            if "bernardinai.lt" in cand:
                headers["X-Bnd-Automate"] = CF_SECRET_KEY
            req = urllib.request.Request(cand, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read()
                if _is_valid_image_bytes(data):
                    raw_bytes = data
                    break
        except Exception:
            continue

    if not raw_bytes:
        _PDF_IMG_CACHE[img_url] = ("", 0, 0)
        return ("", 0, 0)

    mime = "image/jpeg"
    out_bytes = raw_bytes
    w, h = 0, 0

    if HAS_PIL:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as raw_im:
                im = _extract_clean_static_frame(raw_im)
                if im.width > 1400:
                    ratio = 1400.0 / float(im.width)
                    im = im.resize(
                        (1400, max(1, int(im.height * ratio))), Image.LANCZOS
                    )
                w, h = im.size
                buf = io.BytesIO()
                has_alpha = im.mode in ("RGBA", "LA") and (
                    im.getextrema()[-1][0] < 250
                )
                if has_alpha:
                    im.save(buf, format="PNG", optimize=True)
                    mime = "image/png"
                else:
                    if im.mode == "RGBA":
                        bg = Image.new("RGB", im.size, (255, 255, 255))
                        bg.paste(im, mask=im.split()[3])
                        im = bg
                    else:
                        im = im.convert("RGB")
                    im.save(buf, format="JPEG", quality=90, optimize=True)
                    mime = "image/jpeg"
                out_bytes = buf.getvalue()
        except Exception:
            pass
    else:
        if raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            mime = "image/png"
        elif raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
            mime = "image/webp"

    uri = f"data:{mime};base64,{base64.b64encode(out_bytes).decode('ascii')}"
    res = (uri, w, h)
    _PDF_IMG_CACHE[img_url] = res
    return res


def _gauti_vietinio_failo_src(failo_pavadinimas, formatas="pdf"):
    failo_kelias = os.path.join("reklamos", failo_pavadinimas)
    if formatas == "pdf":
        if os.path.exists(failo_kelias):
            try:
                with open(failo_kelias, "rb") as f:
                    data = f.read()
                ext = failo_pavadinimas.lower()
                c_type = (
                    "image/png"
                    if ext.endswith(".png")
                    else ("image/webp" if ext.endswith(".webp") else "image/jpeg")
                )
                return f"data:{c_type};base64,{base64.b64encode(data).decode('ascii')}"
            except Exception:
                return ""
        return ""
    if not os.path.exists(failo_kelias):
        return ""
    return (
        f"https://raw.githubusercontent.com/{GITHUB_OWNER}/"
        f"{GITHUB_REPO}/{GITHUB_BRANCH}/reklamos/{failo_pavadinimas}"
    )


def _fetch_wp_ads_feed(leidinio_tipas):
    key = leidinio_tipas.lower().strip()
    if key in _API_CACHE:
        return _API_CACHE[key]

    url = f"{WP_ADS_API_URL}?leidinys={urllib.parse.quote(key)}"
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": INTERNAL_USER_AGENT,
                "X-Bnd-Automate": CF_SECRET_KEY,
                "Referer": "https://www.bernardinai.lt/",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                _API_CACHE[key] = data
                return data
    except Exception as e:
        print(f"Įspėjimas: nepavyko nuskaityti WP reklamų API ({e}).")

    _API_CACHE[key] = {}
    return {}


def _build_rotation_pool(leidinio_tipas):
    key = leidinio_tipas.lower().strip()
    if key in _ROTATION_CACHE:
        return _ROTATION_CACHE[key]

    today_str = datetime.datetime.now().strftime("%Y-%m-%d")

    paid_pool = []
    for r in REKLAMOS_SARASAS:
        tinka_l = r.get("leidinys", "").lower() in [key, "abi"]
        nuo = r.get("nuo", "")
        iki = r.get("iki", "")
        tinka_d = (not nuo or nuo <= today_str) and (not iki or today_str <= iki)
        if tinka_l and tinka_d and r.get("failas"):
            if os.path.exists(os.path.join("reklamos", r["failas"])):
                paid_pool.append({"source": "manual", "data": r})

    wp_data = _fetch_wp_ads_feed(key)
    for d_ad in wp_data.get("direct_ads", []) or []:
        paid_pool.append({"source": "wp_ad", "data": d_ad})

    showcase_pool = [
        {"source": "wp_showcase", "data": sc}
        for sc in (wp_data.get("showcases", []) or [])
        if sc.get("items")
    ]
    house_pool = [
        {"source": "wp_ad", "data": h_ad}
        for h_ad in (wp_data.get("house_ads", []) or [])
    ]

    rotation = []
    max_len = max(len(paid_pool), len(showcase_pool), 0)
    for idx in range(max_len):
        if idx < len(paid_pool):
            rotation.append(paid_pool[idx])
        if idx < len(showcase_pool):
            rotation.append(showcase_pool[idx])
        if idx < len(house_pool):
            rotation.append(house_pool[idx])
    for idx in range(max_len, len(house_pool)):
        rotation.append(house_pool[idx])

    _ROTATION_CACHE[key] = rotation
    return rotation


def _pick_next_ad_image(data, siauras=False):
    """
    Rotuoja per visus kampanijos paveikslėlius (imgs / imgs_box iš bernardinai-ads v2.7.2),
    kad tas pats rėmėjas PDF numeryje kaskart rodytų vis kitą savo banerį.
    """
    candidates = []
    if siauras:
        raw_list = data.get("imgs_box") or data.get("imgs") or []
        fallback_single = data.get("img_box") or data.get("img") or ""
    else:
        raw_list = data.get("imgs") or []
        fallback_single = data.get("img") or ""

    if isinstance(raw_list, list):
        for u in raw_list:
            u_clean = (str(u) if u else "").strip()
            if u_clean and u_clean not in candidates:
                candidates.append(u_clean)

    fb_clean = (str(fallback_single) if fallback_single else "").strip()
    if fb_clean and fb_clean not in candidates:
        candidates.append(fb_clean)

    if not candidates:
        return ""
    if len(candidates) == 1:
        return candidates[0]

    ad_key = (data.get("id") or data.get("title") or "ad", "box" if siauras else "wide")
    cursor = _AD_IMG_CURSOR.get(ad_key, 0)
    chosen = candidates[cursor % len(candidates)]
    _AD_IMG_CURSOR[ad_key] = (cursor + 1) % len(candidates)
    return chosen


def _render_image_banner(
    img_src,
    link_url,
    title,
    formatas,
    siauras=False,
    theme=None,
    img_w=0,
    img_h=0,
):
    final_url = _normalize_click_url(link_url)
    e_url = html.escape(final_url, quote=True)
    e_title = html.escape(title or "Reklama", quote=True)
    th = theme or _theme_for_edition("kultura")

    if formatas == "pdf":
        aspect = (float(img_w) / float(img_h)) if (img_w > 0 and img_h > 0) else 2.5

        if siauras:
            # Kompaktiškas 2-stulpelių intarpas su aktyvia nuoroda tiek ant paveikslėlio, tiek apačioje
            return f"""
            <div class="ad-box" style="width: 100%; max-width: 100%; padding: 7px 8px; border: 1px solid {th['border']}; background-color: {th['bg']}; border-radius: 6px; margin: 14px 0 10px 0; box-sizing: border-box; break-inside: avoid; page-break-inside: avoid; text-align: center;">
                <div style="font-size: 7pt; color: #78716c; text-transform: uppercase; letter-spacing: 0.9px; margin-bottom: 5px; text-align: center;">Reklama</div>
                <a href="{e_url}" style="display: block; width: 100%; text-decoration: none; border: 0;">
                    <img src="{img_src}" alt="{e_title}" style="width: 100%; max-height: 195px; height: auto; object-fit: contain; border-radius: 4px; display: block; margin: 0 auto; border: 0;">
                </a>
                <div style="margin-top: 5px; text-align: center;">
                    <a href="{e_url}" style="font-size: 8pt; font-weight: bold; color: {th['accent']}; text-decoration: none;">Atidaryti pasiūlymą →</a>
                </div>
            </div>
            """

        if aspect < 2.0:
            # Kvadratinis / kompaktiškas baneris (pvz., 300x250): centruota elegantiška kortelė be tuščių šonų!
            return f"""
            <div class="ad-box" style="width: 100%; max-width: 340px; padding: 8px 12px 9px 12px; border: 1px solid {th['border']}; border-top: 2.5px solid {th['accent']}; background-color: {th['bg']}; border-radius: 8px; margin: 14px auto 8px auto; box-sizing: border-box; break-inside: avoid; page-break-inside: avoid; text-align: center;">
                <table width="100%" cellpadding="0" cellspacing="0" border="0" style="width: 100%; border-collapse: collapse; margin-bottom: 5px;">
                    <tr>
                        <td style="text-align: left; font-size: 7.2pt; font-weight: bold; color: {th['accent']}; text-transform: uppercase; letter-spacing: 0.9px;">Rėmėjas &nbsp;•&nbsp; Reklama</td>
                        <td style="text-align: right; font-size: 7.8pt;"><a href="{e_url}" style="color: {th['accent']}; text-decoration: none; font-weight: bold;">Atidaryti →</a></td>
                    </tr>
                </table>
                <a href="{e_url}" style="display: block; width: 100%; text-decoration: none; border: 0;">
                    <img src="{img_src}" alt="{e_title}" style="width: 100%; max-height: 175px; height: auto; object-fit: contain; border-radius: 5px; display: block; margin: 0 auto; border: 0;">
                </a>
            </div>
            """

        # Platus horizontalus (pvz., 980x200 / 970x250 / 750x250): pilnas 100 % A4 plotis, kompaktiškas aukštis (kad neliktų tuščių puslapių)
        return f"""
        <div class="ad-box" style="width: 100%; max-width: 100%; padding: 8px 12px 9px 12px; border: 1px solid {th['border']}; border-top: 2.5px solid {th['accent']}; background-color: {th['bg']}; border-radius: 8px; margin: 14px 0 8px 0; box-sizing: border-box; break-inside: avoid; page-break-inside: avoid; text-align: center;">
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="width: 100%; border-collapse: collapse; margin-bottom: 5px;">
                <tr>
                    <td style="text-align: left; font-size: 7.5pt; font-weight: bold; color: {th['accent']}; text-transform: uppercase; letter-spacing: 1.1px;">Rėmėjas &nbsp;•&nbsp; Reklama</td>
                    <td style="text-align: right; font-size: 8pt;"><a href="{e_url}" style="color: {th['accent']}; text-decoration: none; font-weight: bold;">Atidaryti pasiūlymą →</a></td>
                </tr>
            </table>
            <a href="{e_url}" style="display: block; width: 100%; text-decoration: none; border: 0;">
                <img src="{img_src}" alt="{e_title}" style="width: 100%; max-height: 155px; height: auto; object-fit: contain; border-radius: 5px; display: block; margin: 0 auto; border: 0;">
            </a>
        </div>
        """

    return f"""
    <div style="text-align: center; margin: 28px 0; padding: 14px 0; border-top: 1px solid #eee; border-bottom: 1px solid #eee;">
        <div style="font-size: 10px; color: #888; text-transform: uppercase; letter-spacing: 0.8px; margin-bottom: 6px;">Reklama</div>
        <a href="{e_url}" target="_blank" rel="noopener noreferrer" style="display: inline-block; text-decoration: none;">
            <img src="{img_src}" alt="{e_title}" style="width: 100%; max-width: 600px; height: auto; border-radius: 6px; display: block; border: 0;">
        </a>
    </div>
    """


def _render_smart_house_ad(ad_data, formatas, siauras=False, theme=None):
    kind = ad_data.get("kind", "smart_direct")
    th = theme or _theme_for_edition("kultura")
    accent = th["accent"]
    click_url = html.escape(
        _normalize_click_url(
            ad_data.get("click_url") or ad_data.get("url"),
            fallback="https://www.bernardinai.lt/parama/",
        ),
        quote=True,
    )
    box_margin = "14px 0 10px 0" if siauras else "14px 0 8px 0"

    if kind == "smart_sms":
        if formatas == "pdf":
            return f"""
            <div class="ad-box" style="width: 100%; max-width: 100%; background-color: {th['bg']}; border: 1px solid {th['border']}; border-left: 4px solid {accent}; border-radius: 8px; padding: 12px 16px; margin: {box_margin}; box-sizing: border-box; text-align: left; break-inside: avoid; page-break-inside: avoid;">
                <div style="font-size: 8pt; font-weight: bold; color: {accent}; text-transform: uppercase; letter-spacing: 0.7px; margin-bottom: 4px;">Greita parama „Bernardinai.lt“ • SMS 1679</div>
                <div style="font-size: 11pt; font-weight: bold; color: #1c1917; margin-bottom: 5px;">Prisidėkite prie laisvo žodžio viena SMS žinute:</div>
                <div style="font-size: 9.5pt; color: #444; line-height: 1.45; margin-bottom: 9px;">
                    Siųskite <strong>iv2 bernardinai</strong> (2 €), <strong>iv5 bernardinai</strong> (5 €) arba <strong>iv8 bernardinai</strong> (8 €) numeriu <strong>1679</strong>.
                </div>
                <a href="{click_url}" style="display: inline-block; background-color: #1c1917; color: #ffffff; text-decoration: none; font-weight: bold; font-size: 9pt; padding: 6px 14px; border-radius: 5px;">Paremti internetu (100% redakcijai) →</a>
            </div>
            """
        return f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 28px 0; background-color: #faf8f5; border: 2px solid #e7e2da; border-radius: 8px;">
            <tr>
                <td style="padding: 18px 20px; font-family: Arial, sans-serif; color: #1c1917;">
                    <div style="font-size: 11px; font-weight: bold; text-transform: uppercase; color: #78716c;">Greita parama SMS numeriu <span style="color: {accent}; font-size: 15px;">1679</span></div>
                    <div style="font-size: 16px; font-weight: bold; color: #1c1917; margin: 6px 0 8px 0;">Siųskite žinutę arba paremkite be komisinių:</div>
                    <div style="font-size: 13px; color: #444; line-height: 1.5; margin-bottom: 14px;">
                        • <strong>iv2 bernardinai</strong> (2 €) &nbsp;|&nbsp; <strong>iv5 bernardinai</strong> (5 €) &nbsp;|&nbsp; <strong>iv8 bernardinai</strong> (8 €)
                    </div>
                    <a href="{click_url}" target="_blank" rel="noopener noreferrer" style="display: inline-block; background-color: #1c1917; color: #ffffff; text-decoration: none; font-weight: bold; font-size: 13px; padding: 10px 18px; border-radius: 6px;">Paremti be operatorių mokesčių (100% mums) →</a>
                </td>
            </tr>
        </table>
        """

    if kind == "smart_gpm":
        if formatas == "pdf":
            return f"""
            <div class="ad-box" style="width: 100%; max-width: 100%; background-color: {accent}; border: none; border-radius: 8px; padding: 14px 18px; margin: {box_margin}; box-sizing: border-box; color: #ffffff; text-align: left; break-inside: avoid; page-break-inside: avoid;">
                <div style="font-size: 12.5pt; font-weight: bold; color: #ffffff; margin-bottom: 4px;">Skirkite 1,2 % GPM „Bernardinai.lt“</div>
                <div style="font-size: 9.5pt; color: #f3f4f6; line-height: 1.45; margin-bottom: 9px;">
                    Tai Jums nieko papildomai nekainuoja. Gavėjo kodas VMI EDS sistemoje: <strong>300671187</strong> (VšĮ Bernardinai.lt).
                </div>
                <a href="{click_url}" style="display: inline-block; background-color: #ffffff; color: {accent}; text-decoration: none; font-weight: bold; font-size: 9pt; padding: 6px 14px; border-radius: 5px;">Kaip skirti per 2 min. →</a>
            </div>
            """
        return f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 28px 0; background-color: {accent}; border-radius: 8px;">
            <tr>
                <td style="padding: 20px 22px; font-family: Arial, sans-serif; color: #ffffff;">
                    <div style="font-size: 22px; font-weight: bold; color: #ffffff; margin-bottom: 6px;">1,2 % GPM „Bernardinai.lt“ išlikimui</div>
                    <div style="font-size: 14px; color: #f3f4f6; line-height: 1.5; margin-bottom: 14px;">
                        Paverskite sumokėtus mokesčius laisvu ir giliu žodžiu. Gavėjo kodas VMI sistemoje: <strong>300671187</strong>.
                    </div>
                    <a href="{click_url}" target="_blank" rel="noopener noreferrer" style="display: inline-block; background-color: #ffffff; color: {accent}; text-decoration: none; font-weight: bold; font-size: 13px; padding: 10px 18px; border-radius: 6px;">Instrukcija kaip skirti →</a>
                </td>
            </tr>
        </table>
        """

    if formatas == "pdf":
        return f"""
        <div class="ad-box" style="width: 100%; max-width: 100%; background-color: #1c1917; border: none; border-left: 4px solid {accent}; border-radius: 8px; padding: 14px 18px; margin: {box_margin}; box-sizing: border-box; color: #ffffff; text-align: left; break-inside: avoid; page-break-inside: avoid;">
            <div style="font-size: 8pt; text-transform: uppercase; color: #e2c9c3; letter-spacing: 0.7px; margin-bottom: 4px;">Nepriklausoma žurnalistika • 100% redakcijai</div>
            <div style="font-size: 11.5pt; font-weight: bold; color: #ffffff; margin-bottom: 5px;">Laisvas žodis gyvas Jūsų dėka.</div>
            <div style="font-size: 9.5pt; color: #d6d3d1; line-height: 1.45; margin-bottom: 9px;">
                „Bernardinai.lt“ kuria atvirą turinį be mokamų sienų tik skaitytojų paramos dėka.
            </div>
            <a href="{click_url}" style="display: inline-block; background-color: {accent}; color: #ffffff; text-decoration: none; font-weight: bold; font-size: 9pt; padding: 6px 14px; border-radius: 5px;">Paremti „Bernardinai.lt“ →</a>
        </div>
        """
    return f"""
    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 28px 0; background-color: #1c1917; border-radius: 8px;">
        <tr>
            <td style="padding: 20px 22px; font-family: Arial, sans-serif; color: #ffffff;">
                <div style="font-size: 11px; text-transform: uppercase; color: #fca5a5; font-weight: bold; margin-bottom: 6px;">100% redakcijai • Be mokamų sienų</div>
                <div style="font-size: 19px; font-weight: bold; color: #ffffff; margin-bottom: 8px;">Vertinate ramią ir gilią žurnalistiką?</div>
                <div style="font-size: 14px; color: #d6d3d1; line-height: 1.5; margin-bottom: 14px;">
                    Jūsų parama leidžia „Bernardinai.lt“ redakcijai išlikti nepriklausomai ir atvirai visiems skaitytojams.
                </div>
                <a href="{click_url}" target="_blank" rel="noopener noreferrer" style="display: inline-block; background-color: {accent}; color: #ffffff; text-decoration: none; font-weight: bold; font-size: 14px; padding: 11px 20px; border-radius: 6px;">Paremti „Bernardinai.lt“ →</a>
            </td>
        </tr>
    </table>
    """


def _render_showcase_block(sc, formatas, siauras=False, theme=None):
    th = theme or _theme_for_edition("kultura")
    accent = html.escape(sc.get("accent") or th["accent"], quote=True)
    badge = html.escape(sc.get("badge") or "Partnerių rekomendacija")
    heading = html.escape(sc.get("heading") or "")
    sub = html.escape(sc.get("sub") or "")
    btn_label = html.escape(sc.get("btn_label") or "Žiūrėti →")
    btn_url = html.escape(
        _normalize_click_url(sc.get("btn_url")), quote=True
    )
    is_gymglish = bool(sc.get("is_gymglish"))
    items = sc.get("items") or []
    if not items:
        return ""

    if formatas == "pdf":
        max_cards = 2 if siauras else 3
        img_max_h = 75 if siauras else 95
        box_margin = "14px 0 10px 0" if siauras else "14px 0 8px 0"
        cards_html = ""
        if is_gymglish:
            rows = ""
            for it in items[:5]:
                it_t = html.escape(it.get("title") or "")
                it_p = html.escape(it.get("price") or "")
                it_u = html.escape(
                    _normalize_click_url(it.get("url"), fallback=_normalize_click_url(sc.get("btn_url"))),
                    quote=True,
                )
                rows += (
                    f'<tr><td style="padding: 6px 9px; background: #ffffff; border: 1px solid #e5e7eb; font-size: 8.8pt;">'
                    f'<a href="{it_u}" style="display: block; text-decoration: none; color: #111827; font-weight: bold;">{it_t}</a>'
                    f'</td><td align="right" style="padding: 6px 9px; background: #ffffff; border: 1px solid #e5e7eb; border-left: none; font-size: 8.8pt; white-space: nowrap;">'
                    f'<a href="{it_u}" style="display: block; text-decoration: none; color: {accent}; font-weight: bold;">{it_p} →</a>'
                    f"</td></tr>"
                )
            cards_html = f'<table width="100%" cellpadding="0" cellspacing="4" border="0" style="width: 100%; margin-bottom: 8px; border-collapse: separate;">{rows}</table>'
        else:
            valid_cards = []
            for it in items:
                img_uri, _, _ = _download_pdf_image_info(it.get("img") or "")
                if img_uri:
                    valid_cards.append((it, img_uri))
                if len(valid_cards) >= max_cards:
                    break
            if not valid_cards:
                return ""
            col_w = int(100 / len(valid_cards))
            cells = ""
            for it, img_uri in valid_cards:
                it_t = html.escape(it.get("title") or "")
                it_p = html.escape(it.get("price") or "")
                it_cta = html.escape(it.get("cta") or "Įsigyti →")
                it_u = html.escape(
                    _normalize_click_url(it.get("url"), fallback=_normalize_click_url(sc.get("btn_url"))),
                    quote=True,
                )
                cells += (
                    f'<td width="{col_w}%" valign="top" style="background: #ffffff; border: 1px solid #e5e7eb; border-radius: 6px; padding: 8px; text-align: center;">'
                    f'<a href="{it_u}" style="display: block; width: 100%; text-decoration: none; color: #111827;">'
                    f'<img src="{img_uri}" style="width: auto; max-width: 100%; max-height: {img_max_h}px; height: auto; display: block; margin: 0 auto 6px auto; border: 0;">'
                    f'<div style="font-size: 8.5pt; font-weight: bold; line-height: 1.25; margin-bottom: 4px; color: #1f2937;">{it_t}</div>'
                    f'<div style="font-size: 8.5pt; font-weight: bold; color: #1b7e2b;">{it_p} <span style="color: {accent};">{it_cta}</span></div>'
                    f"</a></td>"
                )
            cards_html = f'<table width="100%" cellpadding="0" cellspacing="6" border="0" style="width: 100%; margin-bottom: 6px; border-collapse: separate;"><tr>{cells}</tr></table>'

        return f"""
        <div class="ad-box" style="width: 100%; max-width: 100%; background-color: #fdfcfb; border: 1px solid #e5e0dc; border-left: 4px solid {accent}; border-radius: 8px; padding: 11px 14px; margin: {box_margin}; box-sizing: border-box; text-align: left; break-inside: avoid; page-break-inside: avoid;">
            <div style="margin-bottom: 5px;">
                <span style="display: inline-block; background-color: {accent}; color: #ffffff; font-size: 7.5pt; font-weight: bold; text-transform: uppercase; padding: 2px 8px; border-radius: 3px;">{badge}</span>
                <span style="font-size: 7.5pt; color: #6b7280; text-transform: uppercase; margin-left: 6px;">Partnerių turinys • Reklama</span>
            </div>
            <div style="font-size: 10.5pt; font-weight: bold; color: #111827; line-height: 1.25; margin-bottom: 4px;">{heading}</div>
            <div style="font-size: 8.8pt; color: #4b5563; line-height: 1.38; margin-bottom: 8px;">{sub}</div>
            {cards_html}
            <div style="text-align: right;">
                <a href="{btn_url}" style="display: inline-block; font-size: 8.5pt; font-weight: bold; color: {accent}; text-decoration: none; border: 1px solid {accent}; padding: 4px 11px; border-radius: 4px; background: #ffffff;">{btn_label}</a>
            </div>
        </div>
        """

    if is_gymglish:
        rows_html = ""
        for it in items[:5]:
            it_t = html.escape(it.get("title") or "")
            it_p = html.escape(it.get("price") or "")
            it_u = html.escape(
                _normalize_click_url(it.get("url"), fallback=_normalize_click_url(sc.get("btn_url"))),
                quote=True,
            )
            rows_html += (
                f'<tr><td style="padding: 9px 12px; background-color: #ffffff; border: 1px solid #e5e7eb; border-right: none; font-family: Arial, sans-serif; font-size: 14px; font-weight: bold;">'
                f'<a href="{it_u}" target="_blank" rel="noopener noreferrer" style="text-decoration: none; color: #111827;">{it_t}</a>'
                f'</td><td align="right" style="padding: 9px 12px; background-color: #ffffff; border: 1px solid #e5e7eb; border-left: none; font-family: Arial, sans-serif; font-size: 13px; font-weight: bold; white-space: nowrap;">'
                f'<a href="{it_u}" target="_blank" rel="noopener noreferrer" style="text-decoration: none; color: {accent};">{it_p} →</a>'
                f'</td></tr><tr><td colspan="2" height="6"></td></tr>'
            )
        inner_table = f'<table width="100%" cellpadding="0" cellspacing="0" border="0">{rows_html}</table>'
    else:
        cells = ""
        valid_items = [it for it in items[:3] if it.get("img")]
        if not valid_items:
            return ""
        col_w = int(100 / len(valid_items))
        for it in valid_items:
            img_u = html.escape(_email_safe_img_url(it.get("img") or ""), quote=True)
            it_t = html.escape(it.get("title") or "")
            it_p = html.escape(it.get("price") or "")
            it_cta = html.escape(it.get("cta") or "Įsigyti →")
            it_u = html.escape(
                _normalize_click_url(it.get("url"), fallback=_normalize_click_url(sc.get("btn_url"))),
                quote=True,
            )
            cells += (
                f'<td width="{col_w}%" valign="top" style="padding: 5px;">'
                f'<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: #ffffff; border: 1px solid #e5e7eb; border-radius: 6px;">'
                f'<tr><td align="center" style="padding: 10px 8px 6px 8px;">'
                f'<a href="{it_u}" target="_blank" rel="noopener noreferrer">'
                f'<img src="{img_u}" alt="{it_t}" style="width: auto; max-width: 100%; max-height: 125px; height: auto; display: block; margin: 0 auto; border: 0;">'
                f"</a></td></tr>"
                f'<tr><td style="padding: 0 10px 8px 10px; font-family: Arial, sans-serif; font-size: 13px; font-weight: bold; color: #1f2937; line-height: 1.3;">'
                f'<a href="{it_u}" target="_blank" rel="noopener noreferrer" style="color: #1f2937; text-decoration: none;">{it_t}</a>'
                f"</td></tr>"
                f'<tr><td style="padding: 6px 10px 10px 10px; font-family: Arial, sans-serif; font-size: 12px; font-weight: bold; border-top: 1px solid #f3f4f6;">'
                f'<a href="{it_u}" target="_blank" rel="noopener noreferrer" style="text-decoration: none;">'
                f'<span style="color: #1b7e2b;">{it_p}</span> &nbsp;<span style="color: {accent};">{it_cta}</span>'
                f"</a></td></tr></table></td>"
            )
        inner_table = f'<table width="100%" cellpadding="0" cellspacing="0" border="0"><tr>{cells}</tr></table>'

    return f"""
    <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 28px 0; background-color: #fdfcfb; border: 1px solid #e5e0dc; border-left: 5px solid {accent}; border-radius: 8px;">
        <tr>
            <td style="padding: 18px 18px; font-family: Arial, sans-serif;">
                <div style="margin-bottom: 8px;">
                    <span style="display: inline-block; background-color: {accent}; color: #ffffff; font-size: 11px; font-weight: bold; text-transform: uppercase; padding: 3px 8px; border-radius: 4px;">{badge}</span>
                    <span style="font-size: 11px; color: #6b7280; text-transform: uppercase; margin-left: 8px;">Partnerių turinys • Reklama</span>
                </div>
                <div style="font-size: 18px; font-weight: bold; color: #111827; margin-bottom: 6px; line-height: 1.3;">{heading}</div>
                <div style="font-size: 13px; color: #4b5563; margin-bottom: 14px; line-height: 1.4;">{sub}</div>
                {inner_table}
                <div style="text-align: right; margin-top: 12px;">
                    <a href="{btn_url}" target="_blank" rel="noopener noreferrer" style="display: inline-block; font-size: 13px; font-weight: bold; color: {accent}; text-decoration: none; border: 1.5px solid {accent}; padding: 7px 14px; border-radius: 5px; background-color: #ffffff;">{btn_label}</a>
                </div>
            </td>
        </tr>
    </table>
    """


def _render_fallback_block(formatas, theme=None):
    th = theme or _theme_for_edition("kultura")
    accent = th["accent"]
    if formatas == "pdf":
        return f"""
        <div class="ad-box" style="width: 100%; max-width: 100%; box-sizing: border-box;">
            <div class="ad-title">Čia galėtų būti Jūsų reklama</div>
            <div class="ad-contact">Kreipkitės: <a href="mailto:reklama@bernardinai.lt" style="color: {accent};">reklama@bernardinai.lt</a></div>
        </div>
        """
    return f"""
    <div style="margin: 30px auto; padding: 15px; background-color: #fcfcfc; border: 1px dashed #ccc; border-radius: 6px; text-align: center; max-width: 500px;">
        <div style="font-size: 13px; font-weight: bold; color: #444; text-transform: uppercase; margin-bottom: 5px;">Čia galėtų būti Jūsų reklama</div>
        <div style="font-size: 13px; color: #666;">Kreipkitės: <a href="mailto:reklama@bernardinai.lt" style="color: {accent}; font-weight: bold; text-decoration: none;">reklama@bernardinai.lt</a></div>
    </div>
    """


def _render_single_entry(entry, formatas, siauras=False, theme=None):
    src = entry["source"]
    data = entry["data"]

    if src == "manual":
        img_src = _gauti_vietinio_failo_src(data["failas"], formatas)
        if img_src:
            return _render_image_banner(
                img_src,
                data.get("link") or data.get("url"),
                data.get("title", "Reklama"),
                formatas,
                siauras=siauras,
                theme=theme,
            )
    elif src == "wp_ad":
        kind = data.get("kind", "image")
        if kind == "image":
            raw_img = _pick_next_ad_image(data, siauras=siauras)
            click_target = (
                data.get("click_url") or data.get("url") or data.get("link")
            )
            if formatas == "pdf":
                img_src, w, h = _download_pdf_image_info(raw_img)
                if not img_src:
                    return ""
                if siauras and h > 0 and (float(w) / float(h)) > 3.2:
                    return ""
                return _render_image_banner(
                    img_src,
                    click_target,
                    data.get("title", "Reklama"),
                    formatas,
                    siauras=siauras,
                    theme=theme,
                    img_w=w,
                    img_h=h,
                )
            img_src = _email_safe_img_url(raw_img)
            if img_src:
                return _render_image_banner(
                    img_src,
                    click_target,
                    data.get("title", "Reklama"),
                    formatas,
                    siauras=siauras,
                    theme=theme,
                )
        else:
            return _render_smart_house_ad(
                data, formatas, siauras=siauras, theme=theme
            )
    elif src == "wp_showcase":
        return _render_showcase_block(
            data, formatas, siauras=siauras, theme=theme
        )
    return ""


def gauti_reklamos_bloka(leidinio_tipas, vieta_idx=0, formatas="pdf", siauras=False):
    theme = _theme_for_edition(leidinio_tipas)
    pool = _build_rotation_pool(leidinio_tipas)
    if not pool:
        return _render_fallback_block(formatas, theme=theme)

    total = len(pool)
    for offset in range(total):
        entry = pool[(vieta_idx + offset) % total]
        rendered = _render_single_entry(
            entry, formatas, siauras=siauras, theme=theme
        )
        if rendered:
            return rendered

    return _render_fallback_block(formatas, theme=theme)


def gauti_pilno_puslapio_reklama(leidinio_tipas, pradzia_idx=0):
    """
    Pilno pločio (arba centruoto kompaktiško, jei kvadratinis) rėmėjo intarpas tarp straipsnių
    su nuoseklia visų rėmėjų ir jų kelių banerių rotacija.
    """
    key = (leidinio_tipas or "kultura").lower().strip()
    theme = _theme_for_edition(key)
    pool = _build_rotation_pool(key)
    if not pool:
        return ""

    total = len(pool)
    start_idx = _PDF_INLINE_CURSOR.get(key, 0)

    for offset in range(total):
        idx = (start_idx + offset) % total
        rendered = _render_single_entry(
            pool[idx], "pdf", siauras=False, theme=theme
        )
        if rendered:
            _PDF_INLINE_CURSOR[key] = (idx + 1) % total
            return rendered

    return ""
