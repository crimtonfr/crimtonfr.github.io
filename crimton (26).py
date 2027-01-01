#!/usr/bin/env python3
"""CRIMTON : transforme les publications d'un canal Telegram en site web statique.

Commandes :
    python3 crimton.py fetch   récupère les nouvelles publications Telegram
    python3 crimton.py build   construit le site dans le dossier _site
    python3 crimton.py all     fetch puis build

Aucune dépendance externe : uniquement la bibliothèque standard de Python.
Secrets lus dans l'environnement : TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL.
"""
import datetime as dt
import hashlib
import html
import json
import os
import pathlib
import re
import shutil
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

WX_CITIES = [("douala", "Douala", 4.0511, 9.7679), ("yaounde", "Yaoundé", 3.8480, 11.5021), ("bafoussam", "Bafoussam", 5.4737, 10.4179),
             ("mbouda", "Mbouda", 5.6269, 10.2546), ("dschang", "Dschang", 5.4439, 10.0536), ("bamenda", "Bamenda", 5.9597, 10.1460),
             ("buea", "Buea", 4.1527, 9.2410), ("limbe", "Limbé", 4.0239, 9.2060), ("kribi", "Kribi", 2.9400, 9.9100),
             ("ebolowa", "Ebolowa", 2.9000, 11.1500), ("bertoua", "Bertoua", 4.5833, 13.6833), ("ngaoundere", "Ngaoundéré", 7.3167, 13.5833),
             ("garoua", "Garoua", 9.3014, 13.3977), ("maroua", "Maroua", 10.5910, 14.3159)]
LEGAL_UPDATED_FR = "25 décembre 2026"
LEGAL_UPDATED_EN = "December 25, 2026"
LEGAL_WHATSAPP = "237688675932"
ROOT = pathlib.Path(__file__).resolve().parent
DATA = ROOT / "data"
IMAGES = ROOT / "images"
OUT = ROOT / "_site"
PAIR_WINDOW = 3600  # une photo sans légende + le texte qui suit dans l'heure = une publication
TZ_FALLBACK = dt.timezone(dt.timedelta(hours=1))  # heure du Cameroun pour l'affichage sans JavaScript


# ----------------------------------------------------------------------------
# Outils
# ----------------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def esc(s):
    return html.escape(str(s), quote=True)


def norm(s):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def slugify(s, maxlen=60):
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if len(s) > maxlen:
        s = s[:maxlen].rsplit("-", 1)[0] or s[:maxlen]
    return s or "publication"


def log(*a):
    print(*a, flush=True)


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
class TelegramError(Exception):
    pass


def tg_call(token, method, params=None):
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    data = json.dumps(params or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            res = json.load(e)
        except Exception:
            raise TelegramError("%s : erreur HTTP %s" % (method, e.code))
    except Exception as e:  # le jeton ne doit jamais apparaître dans les journaux
        raise TelegramError("%s : %s" % (method, type(e).__name__))
    if not res.get("ok"):
        raise TelegramError("%s : %s" % (method, res.get("description", "erreur")))
    return res["result"]


def tg_download(token, file_id, dest):
    info = tg_call(token, "getFile", {"file_id": file_id})
    url = "https://api.telegram.org/file/bot%s/%s" % (token, info["file_path"])
    try:
        with urllib.request.urlopen(url, timeout=60) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    except Exception as e:
        if dest.exists():
            dest.unlink()
        raise TelegramError("téléchargement : %s" % type(e).__name__)


# ----------------------------------------------------------------------------
# Texte Telegram -> HTML (les positions des entités sont en UTF-16)
# ----------------------------------------------------------------------------
# --- langues : le site est écrit en français ; la version anglaise vient du post (ligne « EN »)
EN_CAT = {"general": "General", "actualite": "News", "faits-divers": "Incidents", "insolite": "Unusual",
          "touchant": "Heartwarming", "sport": "Sport", "economie": "Economy", "citation": "Quote"}
EN_TAGS = {"news": "actualite", "incident": "faits-divers", "incidents": "faits-divers", "crime": "faits-divers",
           "unusual": "insolite", "weird": "insolite", "heartwarming": "touchant", "touching": "touchant",
           "sports": "sport", "economy": "economie", "business": "economie", "quote": "citation", "quotes": "citation"}
EN_SEP = re.compile(r"^[ \t]*(?:\[\s*EN\s*\]|-{2,}\s*EN\s*-{2,}|EN|En|🇬🇧)[ \t]*$", re.M)


def L(fr, en):
    """Texte dans les deux langues (HTML déjà échappé) ; le CSS n'affiche que la langue choisie."""
    if fr == en:
        return fr
    return '<span data-l="fr">%s</span><span data-l="en">%s</span>' % (fr, en)


def Lb(fr, en):
    """Idem pour un bloc (paragraphes)."""
    if fr == en:
        return fr
    return '<div data-l="fr">%s</div><div data-l="en">%s</div>' % (fr, en)


def ea(fr, en):
    """Attribut aria-label dans les deux langues."""
    return ' aria-label="%s" data-ea="%s"' % (esc(fr), esc(en))


def u16(s):
    return s.encode("utf-16-le")


def u16slice(b, a, z):
    return b[a * 2:z * 2].decode("utf-16-le", "ignore")


def safe_url(u):
    u = (u or "").strip()
    return u if re.match(r"^https?://", u, re.I) else ""


def short_url(u):
    s = re.sub(r"^https?://(www\.)?", "", u).rstrip("/")
    return s if len(s) <= 48 else s[:45] + "…"


def render_range(text, entities, a, z, skip=(), mark_bold=False):
    """HTML de text[a:z] (positions UTF-16). skip = plages à supprimer."""
    b = u16(text)
    pts = {a, z}
    for e in entities:
        for p in (e["offset"], e["offset"] + e["length"]):
            if a < p < z:
                pts.add(p)
    for s0, s1 in skip:
        for p in (s0, s1):
            if a < p < z:
                pts.add(p)
    pts = sorted(pts)
    out = []
    for x, y in zip(pts, pts[1:]):
        if any(s0 <= x and y <= s1 for s0, s1 in skip):
            continue
        seg = u16slice(b, x, y)
        h = esc(seg)
        active = [e for e in entities if e["offset"] <= x and y <= e["offset"] + e["length"]]
        for e in active:
            t = e.get("type")
            if t == "text_link" and safe_url(e.get("url")):
                h = '<a href="%s" target="_blank" rel="noopener noreferrer nofollow">%s</a>' % (esc(safe_url(e["url"])), h)
            elif t == "url" and safe_url(seg):
                u = safe_url(seg)
                h = '<a href="%s" target="_blank" rel="noopener noreferrer nofollow">%s</a>' % (esc(u), esc(short_url(u)))
            elif t == "bold":
                h = "<mark>%s</mark>" % h if mark_bold else "<strong>%s</strong>" % h
            elif t == "italic":
                h = "<em>%s</em>" % h
            elif t == "underline":
                h = "<u>%s</u>" % h
            elif t == "strikethrough":
                h = "<s>%s</s>" % h
            elif t == "code":
                h = "<code>%s</code>" % h
        out.append(h)
    return "".join(out)


def split_title(text):
    """Renvoie (début_titre, fin_titre, début_corps) en positions UTF-16, hors espaces."""
    b = u16(text)
    n = len(b) // 2
    i = 0
    while i < n and u16slice(b, i, i + 1).isspace():
        i += 1
    j = i
    while j < n and u16slice(b, j, j + 1) != "\n":
        j += 1
    return i, j, min(j + 1, n)


def hashtag_ranges(text, entities, categories):
    """Renvoie (plages à masquer, slug de rubrique trouvé ou None)."""
    skip, found = [], None
    b = u16(text)
    for e in entities:
        if e.get("type") != "hashtag":
            continue
        tag = norm(u16slice(b, e["offset"], e["offset"] + e["length"]))
        for c in categories:
            if tag in (norm(c["name"]), norm(c["slug"])) or EN_TAGS.get(tag) == c["slug"]:
                skip.append((e["offset"], e["offset"] + e["length"]))
                found = found or c["slug"]
                break
    return skip, found


def clean_html_block(h):
    h = re.sub(r"(<br>\s*)+$", "", h.strip())
    return re.sub(r"^(<br>\s*)+", "", h)


def body_to_html(h):
    paras = [p for p in re.split(r"\n\s*\n", h) if p.strip()]
    out = []
    for p in paras:
        p = p.strip("\n ").replace("\n", "<br>")
        plain = norm(re.sub(r"<[^>]+>", "", p))
        cls = ' class="src"' if plain.startswith("source") else ""
        out.append("<p%s>%s</p>" % (cls, p))
    return "\n".join(out)


def parse_post(raw, categories, default_slug):
    """raw = {"text":…, "entities":[…]}. Renvoie les champs d'affichage."""
    text = raw.get("text") or ""
    ents = raw.get("entities") or []
    skip, cat = hashtag_ranges(text, ents, categories)
    n = len(u16(text)) // 2
    ts, te, bs = split_title(text)
    title_html = clean_html_block(render_range(text, ents, ts, te, skip, mark_bold=True))
    title_plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", title_html))).strip()
    marked = "".join(re.findall(r"<mark>(.*?)</mark>", title_html))
    marked_plain = re.sub(r"\s", "", html.unescape(re.sub(r"<[^>]+>", "", marked)))
    all_plain = re.sub(r"\s", "", title_plain)
    if all_plain and len(marked_plain) >= 0.9 * len(all_plain):  # tout le titre en gras : pas de blocs
        title_html = re.sub(r"</?mark>", "", title_html)
    body_raw = render_range(text, ents, bs, n, skip)
    body_html = body_to_html(body_raw)
    body_plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body_html))).strip()
    first_p = ""
    for m in re.finditer(r"<p( class=\"src\")?>(.*?)</p>", body_html, re.S):
        if not m.group(1):
            first_p = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", m.group(2)))).strip()
            break
    return {
        "title_html": title_html,
        "title": title_plain or "Publication",
        "body_html": body_html,
        "excerpt": first_p or body_plain,
        "category": cat or default_slug,
        "cat_found": cat,
    }


def sub_raw(text, ents, a, z):
    out = []
    for e in ents:
        o, l = e["offset"], e["length"]
        if a <= o and o + l <= z:
            e2 = dict(e)
            e2["offset"] = o - a
            out.append(e2)
    return {"text": u16slice(u16(text), a, z), "entities": out}


def split_raw(raw):
    """Sépare le texte français et la version anglaise (après une ligne « EN »)."""
    text = raw.get("text") or ""
    m = EN_SEP.search(text)
    if not m:
        return raw, None
    ents = raw.get("entities") or []
    a = len(u16(text[:m.start()])) // 2
    z = len(u16(text[:m.end()])) // 2
    n = len(u16(text)) // 2
    en = sub_raw(text, ents, z, n)
    if not en["text"].strip():
        return raw, None
    return sub_raw(text, ents, 0, a), en


def parse_bilingual(raw, categories, default_slug):
    fr_raw, en_raw = split_raw(raw)
    info = parse_post(fr_raw, categories, default_slug)
    cat = info.pop("cat_found")
    if en_raw is not None:
        e = parse_post(en_raw, categories, default_slug)
        ecat = e.pop("cat_found")
        info.update(title_en=e["title"], title_html_en=e["title_html"], body_html_en=e["body_html"],
                    excerpt_en=e["excerpt"], has_en=True)
        cat = cat or ecat
    else:
        info.update(title_en=info["title"], title_html_en=info["title_html"], body_html_en=info["body_html"],
                    excerpt_en=info["excerpt"], has_en=False)
    info["category"] = cat or default_slug
    return info


# ----------------------------------------------------------------------------
# Réception des publications
# ----------------------------------------------------------------------------
def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def find_post(posts, msg_id):
    for p in posts:
        if msg_id in p.get("msg_ids", []):
            return p
    return None


def img_size(path):
    """(largeur, hauteur) d'une photo JPEG, ou None. Bibliothèque standard seulement."""
    try:
        with open(path, "rb") as f:
            d = f.read(131072)
    except OSError:
        return None
    if d[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(d):
        if d[i] != 0xFF:
            i += 1
            continue
        m = d[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        n = int.from_bytes(d[i + 2:i + 4], "big")
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(d[i + 7:i + 9], "big"), int.from_bytes(d[i + 5:i + 7], "big")
        i += 2 + n
    return None


def new_photo(mid, biggest):
    return {"id": mid, "file_id": biggest["file_id"], "uid": biggest.get("file_unique_id"), "image": None}


def finish_pending(pend, raw, posts, state, cats, default_slug, text_id=None):
    """Transforme la photo (ou l'album) en attente en publication."""
    post = {"id": pend["id"], "date": iso(pend["date"]),
            "msg_ids": [pend["id"]] + [m["id"] for m in pend.get("more", [])],
            "image": None, "file_id": pend["file_id"], "photo_uid": pend.get("uid"), "raw": raw}
    if pend.get("more"):
        post["more"] = list(pend["more"])
    if text_id:
        post["msg_ids"].append(text_id)
    if pend.get("group"):
        state["groups"][pend["group"]] = post["id"]
    state["pending"] = None
    fix_slug(post, cats, default_slug)
    posts.append(post)


def ingest(update, state, posts, config, downloader=None):
    """Applique une mise à jour Telegram. Renvoie True si les publications ont changé."""
    edited = "edited_channel_post" in update
    msg = update.get("channel_post") or update.get("edited_channel_post")
    if not msg:
        return False
    if msg.get("chat", {}).get("id") != state.get("chat_id"):
        return False  # seul le canal configuré compte
    base = state.get("id_base") or 0
    if base:  # canal changé : on décale les numéros pour ne jamais retomber sur ceux de l'ancien canal
        msg = dict(msg)
        msg["message_id"] = msg["message_id"] + base
        if msg.get("reply_to_message"):
            msg["reply_to_message"] = dict(msg["reply_to_message"], message_id=msg["reply_to_message"].get("message_id", 0) + base)
    mid = msg["message_id"]
    date = msg.get("date", 0)
    text = msg.get("text")
    caption = msg.get("caption")
    photo = msg.get("photo")
    default_slug = config.get("default_category", "actualite")
    cats = config.get("categories", [])

    # --- commande de suppression : répondre « supprimer » à une publication
    if text is not None and norm(text) == "supprimer":
        target = find_post(posts, (msg.get("reply_to_message") or {}).get("message_id"))
        if target:
            posts.remove(target)
            for im in [target.get("image")] + [m.get("image") for m in target.get("more", [])]:
                if im:
                    try:
                        (ROOT / im).unlink()
                    except OSError:
                        pass
            return True
        return False

    # --- photo
    if photo:
        biggest = photo[-1]
        group = msg.get("media_group_id")
        ph = new_photo(mid, biggest)
        cap_raw = {"text": caption, "entities": msg.get("caption_entities", [])} if caption else None
        groups = state.get("groups")
        if not isinstance(groups, dict):
            groups = {}
            state["groups"] = groups
        existing = find_post(posts, mid)
        if existing:  # modification d'une publication existante
            changed = False
            if caption is not None and existing["msg_ids"][0] == mid:
                existing["raw"] = {"text": caption, "entities": msg.get("caption_entities", [])}
                changed = True
            if existing.get("photo_uid") != biggest.get("file_unique_id") and existing["msg_ids"][0] == mid:
                existing["photo_uid"] = biggest.get("file_unique_id")
                existing["file_id"] = biggest["file_id"]
                existing["image"] = None
                changed = True
            for m in existing.get("more", []):
                if m["id"] == mid and m.get("uid") != biggest.get("file_unique_id"):
                    m["uid"] = biggest.get("file_unique_id")
                    m["file_id"] = biggest["file_id"]
                    m["image"] = None
                    changed = True
            return changed
        if group and group in groups:  # autre photo d'un album déjà commencé
            ref = groups[group]
            if ref == "pending":
                pend = state.get("pending")
                if not pend or pend.get("group") != group:
                    return False
                pend.setdefault("more", []).append(ph)
                if cap_raw:
                    finish_pending(pend, cap_raw, posts, state, cats, default_slug)
                    return True
                return False
            target = find_post(posts, ref)
            if not target:
                return False
            target.setdefault("more", []).append(ph)
            target["msg_ids"].append(mid)
            if cap_raw and not (target["raw"].get("text") or "").strip():
                target["raw"] = cap_raw
                fix_slug(target, cats, default_slug)
            return True
        if group:
            groups[group] = "pending"
            while len(groups) > 30:
                groups.pop(next(iter(groups)))
        pend = {"id": mid, "date": date, "file_id": biggest["file_id"], "uid": biggest.get("file_unique_id"),
                "group": group, "more": []}
        if cap_raw:
            finish_pending(pend, cap_raw, posts, state, cats, default_slug)
            return True
        state["pending"] = pend
        return False

    # --- texte
    if text is not None and text.strip():
        existing = find_post(posts, mid)
        if existing:
            existing["raw"] = {"text": text, "entities": msg.get("entities", [])}
            return True
        pend = state.get("pending")
        raw = {"text": text, "entities": msg.get("entities", [])}
        if pend and 0 <= date - pend["date"] <= PAIR_WINDOW and not edited:
            finish_pending(pend, raw, posts, state, cats, default_slug, text_id=mid)
            return True
        post = {"id": mid, "date": iso(date), "msg_ids": [mid], "image": None, "raw": raw}
        state["pending"] = None
        post["slug"] = "p-%d" % post["id"]
        fix_slug(post, cats, default_slug)
        posts.append(post)
        return True
    return False


def fix_slug(post, cats, default_slug):
    info = parse_post(split_raw(post["raw"])[0], cats, default_slug)
    post["slug"] = "%s-%d" % (slugify(info["title"]), post["id"])


YT_RE = re.compile(r"(?:(?:www\.|m\.)?youtube\.com/(?:watch\?(?:[^\s\"'<>]*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})")


def yt_id(raw):
    """Identifiant de la 1re vidéo YouTube trouvée dans un texte Telegram (texte ou lien caché)."""
    txt = (raw.get("text") or "") + " " + " ".join(e.get("url", "") for e in raw.get("entities") or [])
    m = YT_RE.search(txt)
    return m.group(1) if m else None


def fetch_yt_thumbs(posts, getter=None):
    """Télécharge la miniature des vidéos YouTube pour les publications sans photo."""
    def get(url, dest):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f)
    get = getter or get
    changed = False
    for p in posts:
        if p.get("image") or p.get("file_id"):
            continue
        vid = yt_id(split_raw(p["raw"])[0])
        if not vid:
            continue
        dest = IMAGES / ("yt-%s.jpg" % vid)
        dest.parent.mkdir(parents=True, exist_ok=True)
        for name in ("maxresdefault", "hqdefault"):
            try:
                get("https://i.ytimg.com/vi/%s/%s.jpg" % (vid, name), dest)
                if dest.stat().st_size > 3000:
                    p["image"] = "images/yt-%s.jpg" % vid
                    changed = True
                    break
            except Exception as e:
                log("Miniature YouTube %s (%s) indisponible : %s" % (vid, name, type(e).__name__))
        if not p.get("image") and dest.exists():
            dest.unlink()
    return changed


def fetch_images(token, posts, downloader=None):
    dl = downloader or (lambda fid, dest: tg_download(token, fid, dest))
    changed = False
    for p in posts:
        items = [(p, p["id"])] + [(m, m["id"]) for m in p.get("more", [])]
        for it, num in items:
            if not it.get("image") and it.get("file_id"):
                dest = IMAGES / ("%d.jpg" % num)
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    dl(it["file_id"], dest)
                    it["image"] = "images/%d.jpg" % num
                    changed = True
                except TelegramError as e:
                    log("Image non téléchargée (nouvel essai au prochain passage) :", e)
    return changed


def resolve_chat(token, channel, state, posts=()):
    try:
        chat = tg_call(token, "getChat", {"chat_id": channel})
        old = state.get("chat_id")
        if old and old != chat["id"]:  # nouveau canal : numéros décalés, rien en attente
            ids = [0]
            for p in posts:
                ids += list(p.get("msg_ids", [])) + [p.get("id", 0)] + [m.get("id", 0) for m in p.get("more", [])]
            state["id_base"] = (max(ids) // 1000 + 1) * 1000
            state["pending"] = None
            state["groups"] = {}
            log("Nouveau canal détecté : les anciennes publications sont conservées.")
        state["chat_id"] = chat["id"]
        state["channel_username"] = chat.get("username", "")
        return True
    except TelegramError as e:
        log("Canal introuvable avec TELEGRAM_CHANNEL :", e)
        return bool(state.get("chat_id"))  # on retombe sur l'identifiant mémorisé


def cmd_fetch():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    channel = os.environ.get("TELEGRAM_CHANNEL", "").strip()
    if not token or not channel:
        log("TELEGRAM_BOT_TOKEN ou TELEGRAM_CHANNEL manquant : récupération ignorée.")
        return False
    config = load_json(ROOT / "config.json", {})
    state = load_json(DATA / "state.json", {})
    posts = load_json(DATA / "posts.json", [])
    before = json.dumps([state, posts], sort_keys=True)
    if not resolve_chat(token, channel, state, posts):
        log("Impossible de trouver le canal. Vérifiez TELEGRAM_CHANNEL et que le bot est administrateur.")
        return False
    changed = False
    while True:
        params = {"limit": 100, "timeout": 0, "allowed_updates": ["channel_post", "edited_channel_post"]}
        if state.get("offset"):
            params["offset"] = state["offset"]
        try:
            updates = tg_call(token, "getUpdates", params)
        except TelegramError as e:
            log("Lecture de Telegram impossible :", e)
            break
        for u in updates:
            changed |= ingest(u, state, posts, config)
            state["offset"] = u["update_id"] + 1
        if len(updates) < 100:
            break
    changed |= fetch_images(token, posts)
    changed |= fetch_yt_thumbs(posts)
    month = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    state["heartbeat"] = month  # un commit par mois : GitHub n'arrête pas le planning
    posts.sort(key=lambda p: p["date"], reverse=True)
    if json.dumps([state, posts], sort_keys=True) != before:
        save_json(DATA / "state.json", state)
        save_json(DATA / "posts.json", posts)
        log("Données mises à jour. Publications :", len(posts))
        return True
    log("Rien de nouveau.")
    return False


# ----------------------------------------------------------------------------
# Icônes (SVG)
# ----------------------------------------------------------------------------
def svg(inner, cls=""):
    return '<svg viewBox="0 0 24 24" aria-hidden="true"%s>%s</svg>' % (' class="%s"' % cls if cls else "", inner)


IC = {
    "home": '<path d="M3 11.5 12 4l9 7.5"/><path d="M5.5 10v10h13V10"/><path d="M10 20v-6h4v6"/>',
    "sun": '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
    "moon": '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/>',
    "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
    "close": '<path d="M5 5l14 14M19 5L5 19"/>',
    "back": '<path d="M19 12H5M11 6l-6 6 6 6"/>',
    "share": '<path d="M12 15V3M7 8l5-5 5 5"/><path d="M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7"/>',
    "wa": '<path d="M3.5 20.5l1.3-4.4A8.5 8.5 0 1 1 8 19.3l-4.5 1.2z"/><path d="M9 8.5c0 3.5 3 6.5 6.5 6.5l1-1.7-2-1-1 .8c-.9-.4-1.7-1.2-2.1-2.1l.8-1-1-2L9 8.5z"/>',
    "fb": '<path d="M14 8.5V7c0-.8.4-1.2 1.2-1.2H17V3h-2.5C11.8 3 10.5 4.6 10.5 6.8v1.7H8V12h2.5v9H14v-9h2.7l.5-3.5H14z"/>',
    "link": '<path d="M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1.5 1.5"/><path d="M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1.5-1.5"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "mail": '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3.5 7l8.5 6 8.5-6"/>',
    "send": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "plane": '<path d="M21 4 3 11l6 2.2L11 20l3-4.5 4.5 3.3L21 4z"/><path d="M9 13.2 21 4"/>',
    "copy": '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h8"/>',
    "general": '<rect x="3" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5"/>',
    "actualite": '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M8 9h8M8 13h8M8 17h4"/>',
    "faits-divers": '<path d="M12 3 2.5 20h19L12 3z"/><path d="M12 10v4M12 17v.5"/>',
    "insolite": '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3z"/><path d="M19 17v4M17 19h4"/>',
    "touchant": '<path d="M12 20s-8-4.8-8-10.5A4.5 4.5 0 0 1 12 7a4.5 4.5 0 0 1 8 2.5C20 15.2 12 20 12 20z"/>',
    "sport": '<circle cx="12" cy="12" r="9"/><path d="M12 3v18M3 12h18M5.6 5.6c3.5 3 3.5 9.8 0 12.8M18.4 5.6c-3.5 3-3.5 9.8 0 12.8"/>',
    "economie": '<path d="M3 20h18"/><path d="M6 20v-6M12 20V9M18 20V5"/><path d="M4 9l5-4 4 3 6-4"/>',
    "citation": '<path d="M10 7H5v6h4c0 2-1 3-3 3.5M19 7h-5v6h4c0 2-1 3-3 3.5"/>',
    "culture": '<path d="M4 5h7a2 2 0 0 1 2 2v13a2 2 0 0 0-2-2H4V5zM20 5h-7"/><path d="M20 5v13h-7"/>',
    "people": '<path d="M12 3l2.6 5.6 6 .7-4.5 4.1 1.2 6L12 16.4 6.7 19.4l1.2-6L3.4 9.3l6-.7L12 3z"/>',
    "international": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
    "meteo": '<circle cx="8" cy="8" r="2.6"/><path d="M8 2.5v1M2.5 8h1M4.1 4.1l.7.7M11.9 4.1l-.7.7"/><path d="M8 20h9.5a3.8 3.8 0 0 0 .6-7.5A5.3 5.3 0 0 0 8 13.6 3.2 3.2 0 0 0 8 20z"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>',
    "heart": '<path d="M12 20.3s-8.3-4.9-8.3-10.9A4.7 4.7 0 0 1 12 6.4a4.7 4.7 0 0 1 8.3 3C20.3 15.4 12 20.3 12 20.3z"/>',
    "default": '<circle cx="12" cy="12" r="9"/><path d="M12 8v4l3 2"/>',
}


def icon(name, cls=""):
    return svg(IC.get(name, IC["default"]), cls)


# ----------------------------------------------------------------------------
# Feuille de style et script
# ----------------------------------------------------------------------------
CSS = r'''
@font-face{font-family:Anton;src:url(fonts/anton.woff) format("woff");font-weight:400;font-display:swap}
@font-face{font-family:Inter;src:url(fonts/inter400.woff) format("woff");font-weight:400;font-display:swap}
@font-face{font-family:Inter;src:url(fonts/inter500.woff) format("woff");font-weight:500;font-display:swap}
@font-face{font-family:Inter;src:url(fonts/inter700.woff) format("woff");font-weight:600 700;font-display:swap}
@font-face{font-family:Inter;src:url(fonts/inter800.woff) format("woff");font-weight:800;font-display:swap}
:root{--bg:#fff;--fg:#0A1230;--fg2:#34406A;--mut:#5E6A8D;--bd:#E4EAFB;--bd2:#C3CFF3;--sf:#F3F6FF;--ac:#0061FF;--acf:#0061FF;--like:#F91880;--dim:rgba(10,18,48,.5);--ease:cubic-bezier(.2,.7,.2,1);color-scheme:light;
--cw:min(640px,100vw);--cl:calc((100vw - var(--cw))/2);--sat:env(safe-area-inset-top,0px);--sab:env(safe-area-inset-bottom,0px);--tbh:calc(53px + var(--sat))}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#04060D;--fg:#EEF2FF;--fg2:#B3BEE0;--mut:#8894BC;--bd:#172046;--bd2:#2A3A7A;--sf:#0A1129;--ac:#4D8DFF;--dim:rgba(0,0,0,.65);color-scheme:dark}}
:root[data-theme=dark]{--bg:#04060D;--fg:#EEF2FF;--fg2:#B3BEE0;--mut:#8894BC;--bd:#172046;--bd2:#2A3A7A;--sf:#0A1129;--ac:#4D8DFF;--dim:rgba(0,0,0,.65);color-scheme:dark}
*{box-sizing:border-box;margin:0;padding:0;-webkit-tap-highlight-color:transparent}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{background:var(--bg);color:var(--fg);font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-size:16px;line-height:1.4;
padding-top:var(--tbh);padding-bottom:var(--sab);min-height:100vh;-webkit-font-smoothing:antialiased}
body.lock{overflow:hidden}
a{color:inherit}
img{display:block;max-width:100%}
img{opacity:0;transition:opacity .35s ease}
img.ok{opacity:1}
svg{stroke:currentColor;fill:none;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer}
:focus-visible{outline:2px solid var(--ac);outline-offset:2px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
@view-transition{navigation:auto}
::view-transition-old(root){animation:.15s ease both vtout}
::view-transition-new(root){animation:.25s ease both vtin}
@keyframes vtout{to{opacity:0}}
@keyframes vtin{from{opacity:0}}
.topbar{view-transition-name:tb}
.adz{view-transition-name:adz}
.topbar{position:fixed;top:0;left:var(--cl);width:var(--cw);height:var(--tbh);padding:var(--sat) 14px 0;display:flex;align-items:center;justify-content:space-between;
background:var(--bg);z-index:50;transition:transform .3s var(--ease);border-inline:1px solid var(--bd)}
.tbtn{width:36px;height:36px;border-radius:50%;border:1px solid var(--bd2);display:flex;align-items:center;justify-content:center;color:var(--fg);flex:0 0 auto;text-decoration:none;transition:background .2s,transform .15s,border-color .2s}
.tbtn:active{transform:scale(.92);background:var(--sf)}
.tbtn svg{width:19px;height:19px}
.btns{display:flex;gap:6px}
.word,.logo{display:block;background:var(--ac);-webkit-mask:url(logo.png) center/contain no-repeat;mask:url(logo.png) center/contain no-repeat;aspect-ratio:3.1/.72}
.word{margin:0 auto 0 10px;width:88px;height:21px;flex:0 0 auto}
.tbtn.lang{font:800 12px/1 inherit;font-family:inherit;letter-spacing:.2px;background:none}
html:not([lang=en]) [data-l=en],html[lang=en] [data-l=fr]{display:none!important}
.note{margin-top:16px;padding:10px 14px;border:1px solid var(--bd2);border-radius:12px;font-size:14px;color:var(--mut)}
.i-sun{display:none}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) .i-sun{display:block}:root:not([data-theme=light]) .i-moon{display:none}}
:root[data-theme=dark] .i-sun{display:block}:root[data-theme=dark] .i-moon{display:none}
:root[data-theme=light] .i-sun{display:none}:root[data-theme=light] .i-moon{display:block}
main,.tabs{max-width:var(--cw);margin-inline:auto;border-inline:1px solid var(--bd)}
main{min-height:60vh;animation:rise .35s var(--ease) both}
@keyframes rise{from{opacity:0;transform:translateY(8px)}}
.tabs{position:sticky;top:var(--tbh);height:50px;overflow-x:auto;border-bottom:1px solid var(--bd);background:var(--bg);z-index:40;scrollbar-width:none;transition:top .3s var(--ease)}
.tabs::-webkit-scrollbar{display:none}
.tin{position:relative;display:flex;height:100%;min-width:max-content}
.tab{padding:0 16px;display:flex;align-items:center;font-size:15px;font-weight:600;color:var(--mut);text-decoration:none;white-space:nowrap;transition:color .25s}
.tab.on{color:var(--fg);font-weight:700}
.ind{position:absolute;left:0;bottom:0;height:3px;width:0;border-radius:3px;background:var(--acf);will-change:transform,width}
html:not(.js) .tab.on{box-shadow:inset 0 -3px var(--acf)}
.pgr{display:flex;align-items:flex-start;overflow-x:auto;overflow-y:hidden;scroll-snap-type:x mandatory;scrollbar-width:none;overscroll-behavior-x:contain}
.pgr::-webkit-scrollbar{display:none}
.pgr.fit{transition:height .35s var(--ease)}
.pn{flex:0 0 100%;min-width:0;scroll-snap-align:start;scroll-snap-stop:always}
.meta{display:flex;align-items:center;flex-wrap:wrap;gap:6px 8px;font-size:13px;color:var(--mut)}
.meta .sp{flex:1}
.rub{font-size:12px;font-weight:800;letter-spacing:1.4px;color:var(--ac);text-transform:uppercase;text-decoration:none}
.ttl{font-family:Anton,Impact,"Arial Narrow",sans-serif;font-weight:400;text-transform:uppercase;letter-spacing:.3px;color:var(--fg);overflow-wrap:anywhere}
.ttl mark{background:none;color:var(--ac);padding:0}
.img{width:100%;aspect-ratio:1/1;border-radius:14px;border:1px solid var(--bd);position:relative;overflow:hidden;background:linear-gradient(135deg,#0B2C9E,#0061FF)}
.img img{width:100%;height:100%;object-fit:cover}
.noimg:after{content:"";position:absolute;inset:0;background:rgba(255,255,255,.7);-webkit-mask:url(logo.png) center/46% no-repeat;mask:url(logo.png) center/46% no-repeat}
.st{position:absolute;inset:0;z-index:1}
.hero{position:relative;display:block;padding:14px 16px 16px;border-bottom:1px solid var(--bd);transition:background .2s}
.hero:active,.row:active{background:var(--sf)}
.hero .meta{margin-top:14px}
.hero .ttl{margin-top:8px;font-size:31px;line-height:1.28}
.exc{margin-top:10px;font-size:16px;line-height:1.5;color:var(--fg2);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.row{position:relative;display:flex;gap:14px;align-items:flex-start;padding:14px 16px;border-bottom:1px solid var(--bd);transition:background .2s}
.row .t{flex:1;min-width:0}
.row .ttl{margin-top:6px;font-size:21px;line-height:1.3}
.pl{position:absolute;left:50%;top:50%;width:58px;height:58px;margin:-29px 0 0 -29px;border-radius:50%;background:rgba(0,97,255,.92);color:#fff;display:flex;align-items:center;justify-content:center;box-shadow:0 4px 18px rgba(0,0,0,.4);pointer-events:none;z-index:2}
.pl svg{width:26px;height:26px;margin-left:3px;fill:currentColor;stroke:none}
.thumb .pl{width:30px;height:30px;margin:-15px 0 0 -15px}.thumb .pl svg{width:14px;height:14px;margin-left:2px}
.vid{display:block;cursor:pointer;text-decoration:none}
.ytb{padding:12px 16px 0}.ytsub{display:flex;align-items:center;justify-content:center;gap:8px;height:44px;border-radius:999px;background:#E62117;color:#fff;font-weight:700;font-size:15px;text-decoration:none;transition:transform .15s}.ytsub:active{transform:scale(.97)}.ytsub svg{width:16px;height:16px;fill:currentColor;stroke:none}
.vid iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
.thumb{flex:0 0 112px;width:112px;height:84px;border-radius:10px;border:1px solid var(--bd);position:relative;overflow:hidden;background:linear-gradient(135deg,#0B2C9E,#0061FF)}
.thumb img{width:100%;height:100%;object-fit:cover}
.thumb.noimg:after{-webkit-mask-size:62%;mask-size:62%}
.cnt{position:absolute;right:8px;top:8px;background:rgba(0,0,0,.72);color:#fff;font-size:12px;font-weight:700;padding:2px 8px;border-radius:999px;line-height:1.5;z-index:2}
.lk{display:inline-flex;align-items:center;gap:5px;height:30px;padding:0 8px;margin:-4px -8px -4px 0;border-radius:999px;color:var(--mut);font-size:13px;font-weight:700;position:relative;z-index:2;transition:color .2s,background .2s}
.lk svg{width:19px;height:19px;fill:transparent;transition:fill .2s}
.lk:active{background:rgba(249,24,128,.12)}
.lk.on{color:var(--like)}
.lk.on svg{fill:var(--like);animation:pop .4s var(--ease)}
.lk .n:empty{display:none}
.lk.big{height:40px;padding:0 6px 0 0;margin:0;font-size:15px}
.lk.big:active{background:none}
.lk.big svg{width:24px;height:24px}
@keyframes pop{0%{transform:scale(.55)}55%{transform:scale(1.3)}100%{transform:scale(1)}}
.empty{padding:60px 24px;text-align:center;color:var(--fg2);font-size:17px}
.empty b{display:block;font-family:Anton,Impact,sans-serif;font-weight:400;text-transform:uppercase;font-size:28px;color:var(--ac);margin-bottom:8px}
.more-link{display:flex;justify-content:center;padding:18px 16px}
.pager{display:flex;justify-content:space-between;gap:12px;padding:18px 16px}
.pager a,.more-link a{height:40px;padding:0 18px;border-radius:999px;border:1px solid var(--bd2);display:flex;align-items:center;font-weight:700;font-size:15px;text-decoration:none;transition:background .2s}
.pager a:active,.more-link a:active{background:var(--sf)}
.spot{position:relative;padding:12px 16px 4px;border-bottom:0;overflow:hidden}
.spot .strk{border-radius:22px}
.strk{display:flex;will-change:scroll-position;overflow-x:auto;scroll-snap-type:x mandatory;scrollbar-width:none;overscroll-behavior-x:contain}
.strk::-webkit-scrollbar{display:none}
.sl2{flex:0 0 100%;padding:0;scroll-snap-align:center;scroll-snap-stop:always}
.sc{position:relative;display:block;height:clamp(300px,45svh,470px);border-radius:0;overflow:hidden;text-decoration:none;color:#fff;background:linear-gradient(135deg,#0B2C9E,#0061FF)}
.sc img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.sc.noimg:after{background:rgba(255,255,255,.35)}
.gr{position:absolute;left:0;right:0;bottom:0;height:62%;background:linear-gradient(to top,rgba(0,10,48,.96) 0%,rgba(0,22,90,.66) 48%,rgba(0,22,90,0) 100%)}
.gr:before{content:"";position:absolute;inset:0;-webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);-webkit-mask-image:linear-gradient(to top,#000 0%,#000 45%,transparent 100%);mask-image:linear-gradient(to top,#000 0%,#000 45%,transparent 100%)}
.inf{position:absolute;left:0;right:0;bottom:0;padding:0 18px 40px}
.chip{display:inline-block;background:var(--acf);color:#fff;font-size:11px;font-weight:800;letter-spacing:1.4px;text-transform:uppercase;padding:4px 10px;border-radius:999px}
.sc .t{display:-webkit-box;margin-top:9px;font-family:Anton,Impact,"Arial Narrow",sans-serif;font-size:28px;line-height:1.18;text-transform:uppercase;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.sdots{position:absolute;left:0;right:0;bottom:14px;display:flex;justify-content:center;gap:6px;pointer-events:none}
.sd{width:6px;height:6px;border-radius:3px;background:rgba(255,255,255,.45);transition:width .35s var(--ease),background .35s}
.sd.on{width:22px;background:#fff}
.post .img{border-radius:0;border-inline:0}
.pb{padding:14px 16px 0}
.post .ttl{margin-top:8px;font-size:31px;line-height:1.28}
.share{display:flex;align-items:center;gap:8px;margin-top:16px;padding:12px 0;border-top:1px solid var(--bd);border-bottom:1px solid var(--bd)}
.sb{height:40px;border-radius:999px;display:flex;align-items:center;justify-content:center;gap:8px;font-size:15px;font-weight:700;text-decoration:none;color:var(--fg);transition:transform .15s,background .2s}
.sb:active{transform:scale(.95)}
.sb.main{background:var(--acf);color:#fff;padding:0 18px}
.sb.main svg{width:18px;height:18px}
.sb.ic{width:40px;border:1px solid var(--bd2)}
.sb.ic svg{width:19px;height:19px}
.sp{flex:1}
.body{margin-top:16px;font-size:17px;line-height:1.6;color:var(--fg)}
.body p+p{margin-top:14px}
.body a{color:var(--ac);text-decoration:underline;text-underline-offset:3px;overflow-wrap:anywhere}
.body p.src{font-size:14px;color:var(--mut)}
.body p.src a{color:var(--fg2)}
.more{padding:16px 16px 0;font-size:20px;font-weight:800;margin-top:12px;border-top:1px solid var(--bd)}
.car{position:relative;width:100%;aspect-ratio:1/1;overflow:hidden;background:#0b0b0c;border-bottom:1px solid var(--bd)}
.trk{display:flex;height:100%;overflow-x:auto;scroll-snap-type:x mandatory;-webkit-overflow-scrolling:touch;overscroll-behavior-x:contain;scrollbar-width:none;outline-offset:-2px}
.trk::-webkit-scrollbar{display:none}
.sl{flex:0 0 100%;height:100%;scroll-snap-align:center;scroll-snap-stop:always}
.sl img{width:100%;height:100%;object-fit:contain;background:#0b0b0c}
.cnt2{position:absolute;right:10px;top:10px;background:rgba(0,0,0,.72);color:#fff;font-size:12px;font-weight:700;padding:2px 9px;border-radius:999px;line-height:1.5}
.dots{position:absolute;left:50%;bottom:10px;transform:translateX(-50%);display:flex;gap:2px;background:rgba(0,0,0,.45);padding:0 4px;border-radius:999px}
.dt{width:18px;height:18px;display:flex;align-items:center;justify-content:center}
.dt:after{content:"";width:6px;height:6px;border-radius:50%;background:rgba(255,255,255,.55);transition:transform .2s,background .2s}
.dt.on:after{background:#fff;transform:scale(1.3)}
.nv{display:none;position:absolute;top:50%;transform:translateY(-50%);width:36px;height:36px;border-radius:50%;background:rgba(0,0,0,.55);color:#fff;align-items:center;justify-content:center;transition:opacity .2s}
.nv svg{width:18px;height:18px;stroke:#fff}
.nv.pv{left:10px}.nv.nx{right:10px}
.nv.off{opacity:0;pointer-events:none}
@media (hover:hover) and (pointer:fine){.nv{display:flex}}
.page{padding:20px 16px 24px}
.page h1{font-size:26px;font-weight:800;line-height:1.2;margin-bottom:14px}
.page h2{font-size:18px;font-weight:800;margin:22px 0 6px}
.page p,.page li{font-size:16px;line-height:1.6;color:var(--fg2)}
.page p+p{margin-top:10px}
.page ul{padding-left:20px}
.page a{color:var(--ac);text-underline-offset:3px}
.adz{position:fixed;bottom:0;left:var(--cl);width:var(--cw);height:calc(76px + var(--sab));padding:10px 16px var(--sab);border-top:1px solid var(--bd2);background:var(--bg);display:flex;flex-direction:column;justify-content:space-between;z-index:40;border-inline:1px solid var(--bd)}
.adz .r1{display:flex;align-items:center;justify-content:space-between;font-size:13px;font-weight:700;height:16px}
.adz .r1 small{font-weight:500;color:var(--mut);margin-left:6px;font-size:13px}
.adz .pub{font-size:9px;letter-spacing:1.5px;font-weight:700;color:var(--mut);border:1px solid var(--bd2);border-radius:999px;padding:2px 7px}
.adz .soc{display:flex;justify-content:space-between;align-items:center;padding:0 6px}
.adz .s{display:flex;align-items:center;justify-content:center;height:34px;min-width:30px;transition:transform .15s}
.adz .s:active{transform:scale(.88)}
.adz .s img,.socs img{opacity:1;height:20px;width:auto}
.adz .s.yt img,.socs .yt img{height:16px}.adz .s.x img,.adz .s.bs img,.socs .x img,.socs .bs img{height:18px}
.dim{position:fixed;inset:0;background:var(--dim);z-index:60;opacity:0;visibility:hidden;transition:opacity .3s,visibility 0s .3s}
body.open .dim{opacity:1;visibility:visible;transition:opacity .3s}
.drawer{position:fixed;left:var(--cl);top:0;bottom:0;width:min(290px,86vw);background:var(--bg);border-right:1px solid var(--bd);z-index:70;
padding:calc(22px + var(--sat)) 0 0;display:flex;flex-direction:column;transform:translateX(-105%);visibility:hidden;transition:transform .32s var(--ease),visibility 0s .32s}
body.open .drawer{transform:none;visibility:visible;transition:transform .32s var(--ease)}
.dh{padding:0 18px;position:relative;height:36px;display:flex;align-items:center;flex:0 0 auto}
.dh .logo{width:116px;height:30px}
.dh .tbtn{position:absolute;right:14px;top:0}
.view{display:none;flex-direction:column;flex:1;min-height:0;overflow-y:auto}
.view.on{display:flex;animation:vin .25s var(--ease) both}
@keyframes vin{from{opacity:0;transform:translateX(10px)}}
.menu{margin-top:22px;display:flex;flex-direction:column}
.it{display:flex;align-items:center;gap:18px;height:48px;padding:0 18px;font-size:18px;font-weight:700;color:var(--fg);text-decoration:none;width:100%;text-align:left;transition:background .2s}
.it:active{background:var(--sf)}
.it svg{width:24px;height:24px;flex:0 0 24px}
.it[aria-current=page]{color:var(--ac);box-shadow:inset 3px 0 0 var(--acf)}
.foot{margin-top:auto;border-top:1px solid var(--bd);padding:14px 0 calc(12px + var(--sab))}
.cta{display:flex;align-items:center;justify-content:center;gap:8px;width:calc(100% - 36px);margin:0 18px;height:44px;border-radius:999px;background:var(--acf);color:#fff;font-weight:700;font-size:16px;transition:transform .15s}
.cta:active{transform:scale(.97)}
.cta svg{width:19px;height:19px}
.sfl{padding:14px 22px 0;font-size:13px;font-weight:700;color:var(--mut)}
.socs{display:flex;justify-content:space-between;align-items:center;gap:4px;padding:4px 18px 6px}.socs a{flex:0 0 auto}
.socs a{display:flex;align-items:center;height:34px}
.ctc{height:44px;font-size:17px}
.legal{display:flex;flex-wrap:wrap;gap:4px 14px;padding:6px 18px 0;font-size:12.5px;color:var(--mut)}
.legal a{color:var(--mut);text-decoration:none}
.ct{height:44px;font-size:22px;font-weight:800}
.ct svg{width:22px;height:22px;flex:0 0 22px}
.intro{padding:2px 18px 18px;font-size:15px;line-height:1.4;color:var(--fg2);border-bottom:1px solid var(--bd)}
.cb{padding:16px 18px;border-bottom:1px solid var(--bd)}
.cl{display:flex;align-items:center;gap:8px;font-size:12px;font-weight:700;letter-spacing:1.5px;color:var(--mut)}
.cl svg{width:16px;height:16px}
.cv{margin-top:8px;font-size:17px;font-weight:700;color:var(--fg);overflow-wrap:anywhere}
.cbtn{margin-top:14px;display:flex;gap:8px}
.b1{flex:1;height:38px;border-radius:999px;background:var(--acf);color:#fff;display:flex;align-items:center;justify-content:center;gap:8px;font-size:15px;font-weight:700;text-decoration:none}
.b1 svg,.b2 svg{width:18px;height:18px}
.b2{width:38px;height:38px;border-radius:50%;border:1px solid var(--bd2);display:flex;align-items:center;justify-content:center;color:var(--fg)}
.sx{position:fixed;inset:0;z-index:80;background:var(--bg);display:flex;flex-direction:column;opacity:0;visibility:hidden;transform:translateY(-14px);transition:opacity .25s ease,transform .3s var(--ease),visibility 0s .3s}
.sx.open{opacity:1;visibility:visible;transform:none;transition:opacity .25s ease,transform .3s var(--ease)}
.sxh{display:flex;align-items:center;gap:10px;padding:calc(10px + var(--sat)) max(14px,calc(var(--cl) + 14px)) 10px;border-bottom:1px solid var(--bd)}
.sxi{flex:1;display:flex;align-items:center;gap:8px;height:42px;padding:0 6px 0 14px;border-radius:999px;background:var(--sf);border:1px solid var(--bd2);transition:border-color .2s,box-shadow .2s}
.sxi:focus-within{border-color:var(--ac);box-shadow:0 0 0 3px rgba(0,97,255,.18)}
.sxi>svg{width:18px;height:18px;color:var(--mut);flex:0 0 18px}
.sxi input{flex:1;min-width:0;height:100%;border:0;background:none;outline:0;font:inherit;font-size:16px;color:var(--fg);-webkit-appearance:none;appearance:none}
.clr{width:32px;height:32px;border-radius:50%;display:flex;align-items:center;justify-content:center;color:var(--mut);opacity:0;pointer-events:none;transition:opacity .2s}
.clr.on{opacity:1;pointer-events:auto}
.clr svg{width:16px;height:16px}
.sxr{flex:1;overflow-y:auto;width:100%;max-width:var(--cw);margin-inline:auto;overscroll-behavior:contain}
.sxt{padding:16px 18px 6px;font-size:12px;font-weight:800;letter-spacing:1.4px;color:var(--mut);text-transform:uppercase}
.sr2{display:flex;gap:14px;align-items:center;padding:12px 18px;text-decoration:none;border-bottom:1px solid var(--bd);animation:rise .25s var(--ease) both}
.sr2:active{background:var(--sf)}
.sr2 .th{flex:0 0 64px;width:64px;height:64px;border-radius:10px;overflow:hidden;background:linear-gradient(135deg,#0B2C9E,#0061FF);border:1px solid var(--bd)}
.sr2 .th img{width:100%;height:100%;object-fit:cover}
.sr2 .tx{min-width:0}
.sr2 b{display:block;margin-top:3px;font-size:16px;line-height:1.3;font-weight:700;color:var(--fg)}
.sr2 b i{font-style:normal;color:var(--ac)}
.nores{padding:56px 28px;text-align:center;color:var(--fg2);font-size:17px;line-height:1.5;animation:rise .3s var(--ease) both}
.nores svg{width:44px;height:44px;color:var(--bd2);margin-bottom:12px}
.nores b{display:block;color:var(--fg);font-size:18px;margin-bottom:4px}
.sub{position:fixed;inset:0;z-index:90;display:flex;align-items:flex-end;justify-content:center;padding:16px 16px calc(16px + var(--sab));background:var(--dim);opacity:0;visibility:hidden;transition:opacity .3s,visibility 0s .3s}
.sub.open{opacity:1;visibility:visible;transition:opacity .3s}
.subb{position:relative;width:min(420px,100%);padding:26px 22px 22px;border-radius:22px;background:var(--bg);border:1px solid var(--bd2);box-shadow:0 24px 60px rgba(0,30,120,.35);transform:translateY(40px) scale(.97);transition:transform .4s var(--ease)}
.sub.open .subb{transform:none}
.subx{position:absolute;right:10px;top:10px;width:34px;height:34px;border-radius:50%;display:flex;align-items:center;justify-content:center;color:var(--mut);transition:background .2s}
.subx:active{background:var(--sf)}
.subx svg{width:18px;height:18px}
.subi{width:46px;height:46px;border-radius:14px;background:var(--acf);color:#fff;display:flex;align-items:center;justify-content:center}
.subi svg{width:24px;height:24px}
.subb h2{margin-top:14px;font-family:Anton,Impact,sans-serif;font-weight:400;font-size:26px;line-height:1.2;text-transform:uppercase;letter-spacing:.3px}
.subb p{margin-top:8px;font-size:15px;line-height:1.5;color:var(--fg2)}
.subb form{margin-top:16px;display:flex;flex-direction:column;gap:10px}
.subb input{height:46px;border-radius:12px;border:1px solid var(--bd2);background:var(--sf);padding:0 14px;font:inherit;font-size:16px;color:var(--fg);outline:0;transition:border-color .2s,box-shadow .2s}
.subb input:focus{border-color:var(--ac);box-shadow:0 0 0 3px rgba(0,97,255,.18)}
.subbtn{height:46px;border-radius:12px;background:var(--bd);color:var(--mut);font-weight:700;font-size:16px;transition:background .3s,color .3s,transform .15s}
.subbtn:not(:disabled){background:var(--acf);color:#fff}
.subbtn:not(:disabled):active{transform:scale(.98)}
.subbtn:disabled{cursor:not-allowed}
.subb .subm{min-height:0;margin-top:10px;font-size:14px}
.subb .ok2{color:var(--ac);font-weight:700}
.toast{position:fixed;left:50%;transform:translate(-50%,12px);bottom:calc(24px + var(--sab));z-index:95;background:var(--fg);color:var(--bg);font-weight:700;font-size:14px;padding:10px 18px;border-radius:999px;display:flex;gap:8px;align-items:center;opacity:0;visibility:hidden;transition:opacity .2s,transform .25s var(--ease)}
.toast.on{opacity:1;visibility:visible;transform:translate(-50%,0)}
.toast svg{width:16px;height:16px;stroke:var(--bg)}

:root{--up:#0E9F6E;--dn:#E11D48}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--up:#34D399;--dn:#FB7185}}
:root[data-theme=dark]{--up:#34D399;--dn:#FB7185}
.scm{background:linear-gradient(160deg,#04102E 0%,#0A2A8A 62%,#0061FF 100%)}
.scmb{position:absolute;left:0;right:0;top:0;bottom:0;padding:20px 16px 38px;display:flex;flex-direction:column;gap:10px}
.scmb .chip{align-self:flex-start}
.scmg{flex:1;min-height:0;display:grid;grid-template-columns:1fr 1fr;grid-auto-rows:1fr;gap:8px}
.scmc{position:relative;display:flex;flex-direction:column;justify-content:center;padding:6px 10px;border-radius:14px;background:rgba(255,255,255,.1);border:1px solid rgba(255,255,255,.14);overflow:hidden;min-width:0}
.scmc span{font-size:11px;font-weight:800;letter-spacing:1px;opacity:.75;text-transform:uppercase}
.scmc b{font-size:17px;font-weight:800;letter-spacing:-.3px;white-space:nowrap;line-height:1.2}
.scmc em{font-style:normal;font-size:12px;font-weight:700}
.scmc .u{color:#4ADE80}.scmc .dw{color:#FB7185}
.scmc .mkspk{position:absolute;right:6px;bottom:6px;left:auto;width:44px;height:26px;color:inherit}
.scmc.u .mkspk{color:#4ADE80}.scmc.dw .mkspk{color:#FB7185}
.wxs{display:flex;align-items:center;gap:12px;width:calc(100% - 32px);margin:12px 16px;height:68px;padding:0 16px;border-radius:18px;color:#fff;text-align:left;background:linear-gradient(120deg,#1F6FEB,#4FA3F5);box-shadow:0 6px 18px rgba(0,30,120,.18);transition:transform .15s}
.wxs:active{transform:scale(.98)}
.wxs[hidden]{display:none}
.wxs.ld{background:linear-gradient(100deg,var(--sf) 30%,var(--bd) 50%,var(--sf) 70%);background-size:220% 100%;animation:shim 1.3s linear infinite;box-shadow:none}
.wxs .wi{width:40px;height:40px;flex:0 0 auto}
.wxs1{flex:1;min-width:0;display:flex;flex-direction:column;font-size:17px}
.wxs1 b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wxs1 small,.wxs2 small{font-size:13px;opacity:.85;font-weight:500}
.wxs2{display:flex;flex-direction:column;align-items:flex-end}
.wxs2 b{font-size:28px;font-weight:300;line-height:1.05}
.sp{padding:18px 0 6px;border-bottom:1px solid var(--bd)}
.sp[hidden]{display:none}
.sph{padding:0 16px}
.sph h2{font-family:Anton,Impact,sans-serif;font-weight:400;font-size:27px;line-height:1.1;text-transform:uppercase;letter-spacing:.3px}
.spu{margin-top:3px;font-size:12.5px;color:var(--mut)}
.spc{display:flex;gap:8px;overflow-x:auto;scrollbar-width:none;padding:12px 16px 4px;overscroll-behavior-x:contain}
.spc::-webkit-scrollbar{display:none}
.spc button{flex:0 0 auto;height:34px;padding:0 14px;border-radius:999px;border:1px solid var(--bd2);font-size:14px;font-weight:700;color:var(--fg2);white-space:nowrap;transition:background .2s,color .2s}
.spc button.on{background:var(--ac);border-color:var(--ac);color:#fff}
.spt{display:flex;margin:10px 16px 0;padding:3px;border-radius:999px;background:var(--sf);border:1px solid var(--bd)}
.spt button{flex:1;height:34px;border-radius:999px;font-size:14px;font-weight:700;color:var(--mut);transition:background .25s,color .25s}
.spt button.on{background:var(--bg);color:var(--fg);box-shadow:0 1px 6px rgba(0,30,120,.18)}
.spb{padding:6px 16px 4px;min-height:120px}
.fbd{margin:16px 0 6px;font-size:12px;font-weight:800;letter-spacing:1.3px;text-transform:uppercase;color:var(--mut);display:flex;align-items:center;gap:8px}
.fbm{padding:11px 12px;margin-bottom:8px;border-radius:16px;background:var(--sf);border:1px solid var(--bd);animation:rise .4s var(--ease) both}
.fbm.lv{border-color:var(--dn)}
.fbc{font-size:11px;font-weight:800;letter-spacing:1px;text-transform:uppercase;color:var(--ac);margin-bottom:6px}
.fbrw{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:8px}
.fbt{display:flex;align-items:center;gap:8px;min-width:0;font-size:14.5px;font-weight:700}
.fbt span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.fbt.h{justify-content:flex-end;text-align:right}
.fbb{position:relative;overflow:hidden;flex:0 0 auto;width:30px;height:30px;border-radius:50%;display:flex;align-items:center;justify-content:center;background:var(--bg);border:1px solid var(--bd2);font:800 10px/1 Inter,sans-serif;font-style:normal;letter-spacing:.2px;color:var(--fg)}
.fbb b{font:inherit;color:inherit}
.fbb.cr{background:#fff;border-color:rgba(0,0,0,.1)}
.fbb.cr b{visibility:hidden}
.fbb img{position:absolute;inset:3px;width:calc(100% - 6px);height:calc(100% - 6px);object-fit:contain}
.fbs2 .fbb.cr{background:#fff}
.spk{margin:12px 16px;padding:14px;border-radius:20px;border:1px solid var(--bd);background:var(--sf)}
.spk[hidden]{display:none}
.spkh{display:flex;align-items:baseline;justify-content:space-between;gap:10px}
.spkh h2{font-family:Anton,Impact,sans-serif;font-weight:400;font-size:24px;line-height:1.1;text-transform:uppercase;letter-spacing:.3px}
.spkl{font-size:13px;font-weight:700;color:var(--ac);text-decoration:none}
.spkb{margin-top:10px;min-height:60px}
.spkb .fbm{margin-bottom:8px}
.spk .fbm{background:var(--bg)}
.spkbtn{display:flex;align-items:center;justify-content:center;height:44px;margin-top:2px;padding:0 16px;white-space:nowrap;border-radius:999px;background:var(--acf);color:#fff;font-weight:700;font-size:15px;text-decoration:none;transition:transform .15s}
.spkbtn:active{transform:scale(.97)}
.fbmid{display:flex;flex-direction:column;align-items:center;min-width:64px;gap:2px}
.fbs{font-size:19px;font-weight:800;letter-spacing:-.3px;white-space:nowrap}
.fbs.t{font-size:16px;color:var(--ac)}
.fbmid small{font-size:11px;color:var(--mut);font-weight:600}
.fbl{display:inline-flex;align-items:center;gap:5px;font-size:10.5px;font-weight:800;letter-spacing:.8px;color:#fff;background:var(--dn);padding:2px 8px;border-radius:999px;animation:fbp 1.6s ease-in-out infinite}
@keyframes fbp{50%{opacity:.6}}
.fbdot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#FB7185;margin-right:6px;animation:fbp 1.2s ease-in-out infinite}
.fbr{display:grid;grid-template-columns:26px 1fr 30px 38px 38px;align-items:center;gap:4px;padding:9px 10px 9px 8px;border-bottom:1px solid var(--bd);font-size:14px;border-left:3px solid transparent}
.fbr>span:not(.fbn):not(.fbp),.fbr>b{text-align:right}
.fbr b{font-weight:800}
.fbh{font-size:11.5px;font-weight:800;letter-spacing:.8px;text-transform:uppercase;color:var(--mut)}
.fbp{text-align:center;color:var(--mut);font-weight:700}
.fbn{display:flex;align-items:center;gap:9px;min-width:0}
.fbn em{font-style:normal;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.fbn em small{display:block;font-weight:500;font-size:12px;color:var(--mut)}
.fbr.z1{border-left-color:var(--ac)}.fbr.z2{border-left-color:var(--up)}.fbr.z3{border-left-color:var(--dn)}
.fbr.fbsc{grid-template-columns:26px 1fr 40px}
.scf .scmg.fbls{grid-template-columns:1fr;gap:6px}
.fbs2 .fbt span{text-transform:none;letter-spacing:0;font-size:13px;opacity:1;font-weight:700}
.scmc.fbs2{padding:5px 10px}
.scmc.fbs2.lv{border-color:rgba(251,113,133,.7)}
.fbs2 .fbrw{margin-top:2px}
.fbs2 .fbt{font-size:13px}
.fbs2 .fbb{width:24px;height:24px;font-size:8px;background:rgba(255,255,255,.14);border-color:rgba(255,255,255,.3);color:#fff}
.fbs2 .fbs{font-size:16px}
.mk{padding:18px 0 6px;border-bottom:1px solid var(--bd)}
.mkh{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;padding:0 16px}
.mkh h2{font-family:Anton,Impact,sans-serif;font-weight:400;font-size:27px;line-height:1.1;text-transform:uppercase;letter-spacing:.3px}
.mku{margin-top:3px;font-size:12.5px;color:var(--mut);min-height:16px}
.mkc{display:flex;gap:2px;padding:3px;border-radius:999px;background:var(--sf);border:1px solid var(--bd);flex:0 0 auto}
.mkc button{min-width:40px;height:28px;padding:0 10px;border-radius:999px;font-size:13px;font-weight:700;color:var(--mut);transition:background .25s,color .25s}
.mkc button.on{background:var(--ac);color:#fff}
.mkr{display:flex;gap:10px;overflow-x:auto;scroll-snap-type:x proximity;scrollbar-width:none;padding:14px 16px 8px;overscroll-behavior-x:contain;-webkit-overflow-scrolling:touch}
.mkr::-webkit-scrollbar{display:none}
.mksk{flex:0 0 156px;height:142px;border-radius:18px;background:linear-gradient(100deg,var(--sf) 30%,var(--bd) 50%,var(--sf) 70%);background-size:220% 100%;animation:shim 1.3s linear infinite}
@keyframes shim{to{background-position:-220% 0}}
.mkc2{flex:0 0 156px;scroll-snap-align:start;text-align:left;display:flex;flex-direction:column;gap:2px;padding:12px 12px 0;height:142px;border-radius:18px;border:1px solid var(--bd);background:var(--sf);position:relative;overflow:hidden;color:var(--fg);transition:transform .15s,border-color .2s;animation:rise .5s var(--ease) both}
.mkc2:active{transform:scale(.97);border-color:var(--bd2)}
.mkup{--k:var(--up)}.mkdn{--k:var(--dn)}
.mkt{display:flex;align-items:center;gap:7px;font-size:14px;font-weight:700;color:var(--fg2);min-width:0}
.mkt b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mkbdg{flex:0 0 auto;width:26px;height:26px;border-radius:50%;display:flex;align-items:center;justify-content:center;font:800 9px/1 Inter,sans-serif;font-style:normal;color:#fff;letter-spacing:.2px}
.mkp{margin-top:6px;font-size:21px;font-weight:800;letter-spacing:-.4px;line-height:1.15;white-space:nowrap}
.mkp.sm{font-size:17px}
.mkchg{font-size:13px;font-weight:700;color:var(--k)}
.mkspk{position:absolute;left:0;right:0;bottom:0;width:100%;height:48px;color:var(--k)}
.mkln{fill:none;stroke:currentColor;stroke-width:2;vector-effect:non-scaling-stroke;stroke-dasharray:1;stroke-dashoffset:1;animation:mkd 1.3s .15s var(--ease) forwards}
@keyframes mkd{to{stroke-dashoffset:0}}
.mkerr{padding:26px 16px;color:var(--mut);font-size:14px}
.mkx{padding:4px 16px 0}
.mkft{margin:8px 0 8px;font-size:12px;font-weight:800;letter-spacing:1.4px;text-transform:uppercase;color:var(--mut)}
.mkg{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.mkf{padding:10px;border-radius:14px;border:1px solid var(--bd);background:var(--sf);font-size:12px;color:var(--mut);animation:rise .5s var(--ease) both}
.mkf b{display:block;margin-top:2px;font-size:15px;color:var(--fg);white-space:nowrap}
.mkf small{font-size:10px;font-weight:700;color:var(--mut)}
.mkn{padding:10px 16px 12px;font-size:11.5px;line-height:1.5;color:var(--mut)}
.mkn a{color:var(--mut)}
.mks{position:fixed;inset:0;z-index:95;display:flex;align-items:flex-end;justify-content:center;background:var(--dim);opacity:0;visibility:hidden;transition:opacity .3s,visibility 0s .3s}
.mks.open{opacity:1;visibility:visible;transition:opacity .3s}
.mksb{position:relative;width:min(560px,100%);max-height:92vh;overflow-y:auto;padding:10px 18px calc(18px + var(--sab));border-radius:24px 24px 0 0;background:var(--bg);border:1px solid var(--bd2);border-bottom:0;transform:translateY(70px);transition:transform .42s var(--ease)}
.mks.open .mksb{transform:none}
.mkgrip{width:40px;height:4px;border-radius:4px;background:var(--bd2);margin:0 auto 12px}
.mkx2{position:absolute;right:12px;top:14px;width:34px;height:34px;border-radius:50%;font-size:24px;line-height:1;color:var(--mut)}
.mkst{display:flex;align-items:center;gap:10px;font-weight:800;font-size:18px}
.mkst .mkbdg{width:30px;height:30px;font-size:10px}
.mkbig{margin-top:8px;font-size:34px;font-weight:800;letter-spacing:-.6px}
.mkch{margin-top:2px;font-size:15px;font-weight:700;min-height:21px}
.mkgu{color:var(--up)}.mkgd{color:var(--dn)}
.mkpl{position:relative;margin-top:12px;height:180px;touch-action:pan-y;cursor:crosshair;color:var(--up)}
.mkpl svg{width:100%;height:100%;display:block;overflow:visible}
.mkpl.ld{border-radius:14px;background:linear-gradient(100deg,var(--sf) 30%,var(--bd) 50%,var(--sf) 70%);background-size:220% 100%;animation:shim 1.3s linear infinite}
.mkcur{position:absolute;top:0;bottom:0;width:1px;background:var(--bd2);display:none;pointer-events:none}
.mkdot{position:absolute;width:13px;height:13px;border-radius:50%;background:currentColor;border:2px solid var(--bg);transform:translate(-50%,-50%);display:none;pointer-events:none}
.mktip{position:absolute;top:-6px;transform:translate(-50%,-100%);padding:5px 9px;border-radius:9px;background:var(--fg);color:var(--bg);font-size:12px;white-space:nowrap;display:none;pointer-events:none}
.mkhl{display:flex;justify-content:space-between;gap:8px;margin-top:10px;font-size:13px;color:var(--mut)}
.mkhl b{color:var(--fg)}
.mkper{display:flex;gap:6px;margin-top:14px;justify-content:center}
.mkper button{min-width:56px;height:34px;padding:0 14px;border-radius:999px;border:1px solid var(--bd2);font-size:14px;font-weight:700;color:var(--fg2);transition:background .2s,color .2s}
.mkper button.on{background:var(--ac);border-color:var(--ac);color:#fff}
.wx{position:fixed;right:max(14px,calc(var(--cl) + 14px));bottom:calc(16px + var(--sab));z-index:45;display:flex;align-items:center;gap:6px;height:44px;padding:0 15px 0 10px;border-radius:999px;background:rgba(6,12,36,.9);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);border:1px solid rgba(255,255,255,.22);box-shadow:0 6px 22px rgba(0,20,80,.35);font-weight:800;font-size:16px;color:#fff;transition:transform .3s var(--ease),opacity .3s}
.wx[hidden]{display:none}
.wx{touch-action:none;-webkit-user-select:none;user-select:none;cursor:grab}
body.nb .wx.moved{transform:none}
.wx:active{transform:scale(.95)}
body.nb .wx{transform:translateY(calc(100% + 40px))}
.wi{stroke:none;fill:none;width:26px;height:26px;flex:0 0 auto}
.wxp{position:fixed;top:var(--tbh);left:0;right:0;bottom:0;z-index:48;overscroll-behavior:contain;overflow-y:auto;color:#fff;background:#0A1740;opacity:0;visibility:hidden;transform:translateY(24px);transition:opacity .3s,transform .35s var(--ease),visibility 0s .35s}
.wxp.open{opacity:1;visibility:visible;transform:none;transition:opacity .3s,transform .35s var(--ease)}
.wxp[data-k=cleard],.wxs[data-k=cleard]{background:linear-gradient(180deg,#1F6FEB 0%,#4FA3F5 55%,#9ED4FF 100%)}
.wxp[data-k=clearn],.wxs[data-k=clearn]{background:radial-gradient(1.5px 1.5px at 18% 9%,#fffa 50%,transparent),radial-gradient(1.5px 1.5px at 72% 16%,#fff9 50%,transparent),radial-gradient(1px 1px at 44% 6%,#fff9 50%,transparent),radial-gradient(1.5px 1.5px at 88% 34%,#fff8 50%,transparent),radial-gradient(1px 1px at 8% 38%,#fff8 50%,transparent),linear-gradient(180deg,#02040C 0%,#0A1740 65%,#10256B 100%)}
.wxp[data-k=partd],.wxs[data-k=partd]{background:linear-gradient(180deg,#2E6CC4 0%,#6C9FD8 60%,#A9C6E6 100%)}
.wxp[data-k=partn],.wxs[data-k=partn]{background:linear-gradient(180deg,#070C20 0%,#18265A 70%,#2A3B7A 100%)}
.wxp[data-k=cloudd],.wxs[data-k=cloudd]{background:linear-gradient(180deg,#566579 0%,#8996A8 60%,#B3BDCB 100%)}
.wxp[data-k=cloudn],.wxs[data-k=cloudn]{background:linear-gradient(180deg,#0E1420 0%,#232D40 70%,#38455D 100%)}
.wxp[data-k=fogd],.wxs[data-k=fogd]{background:linear-gradient(180deg,#707C89 0%,#A4AEB9 60%,#C8CFD6 100%)}
.wxp[data-k=fogn],.wxs[data-k=fogn]{background:linear-gradient(180deg,#141A22 0%,#2C3540 70%,#434E5B 100%)}
.wxp[data-k=raind],.wxs[data-k=raind]{background:linear-gradient(180deg,#2B3D52 0%,#52687E 60%,#7B91A6 100%)}
.wxp[data-k=rainn],.wxs[data-k=rainn]{background:linear-gradient(180deg,#070C14 0%,#18253A 70%,#2A3B55 100%)}
.wxp[data-k=stormd],.wxs[data-k=stormd]{background:linear-gradient(180deg,#232637 0%,#4B5069 65%,#6B7190 100%)}
.wxp[data-k=stormn],.wxs[data-k=stormn]{background:linear-gradient(180deg,#05060D 0%,#1A1D30 70%,#2E3350 100%)}
.wxin{max-width:var(--cw);margin:0 auto;padding:14px 16px 36px}
.wxpk .wxin{padding-top:calc(14px + var(--sat))}
.wxt{display:none;font-family:Anton,Impact,sans-serif;font-size:24px;letter-spacing:.5px;color:var(--fg);margin:0 auto 0 8px;white-space:nowrap}
body.wxo .wxt{display:block}
body.wxo .word{margin-right:0}
body.wxo #srchbtn,body.wxo .wx{display:none}
body.post-page .wx{display:none}
.qts{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:14px 20px 8px}
.qt{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;padding:14px 6px;border:1.5px solid var(--bd);border-radius:18px;background:var(--sf);color:var(--fg);font:inherit;font-weight:700;font-size:14px;text-decoration:none;cursor:pointer;-webkit-tap-highlight-color:transparent;transition:transform .15s,border-color .15s}
.qt:active{transform:scale(.96);border-color:var(--ac)}
.qt svg{width:26px;height:26px;color:var(--ac)}
.wxtop{display:flex;align-items:center;justify-content:space-between;gap:10px}
.wxsel{flex:1;min-width:0;height:40px;border-radius:999px;border:1px solid rgba(255,255,255,.35);background:rgba(0,0,0,.25);color:#fff;font:700 16px inherit;font-family:inherit;padding:0 14px;-webkit-appearance:none;appearance:none}
.wxsel option{color:#000}
.wxsel{text-align:left;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;cursor:pointer}
.wxsel:after{content:" \25BE";opacity:.8}
.wxpk{position:fixed;inset:0;z-index:90;overflow-y:auto;color:#fff;background:#0A1740;opacity:0;visibility:hidden;transform:translateY(24px);transition:opacity .25s,transform .3s var(--ease),visibility 0s .3s}
.wxpk.open{opacity:1;visibility:visible;transform:none;transition:opacity .25s,transform .3s var(--ease)}
.wxq{flex:1;min-width:0;height:40px;border-radius:999px;border:1px solid rgba(255,255,255,.35);background:rgba(255,255,255,.12);color:#fff;font:600 16px inherit;font-family:inherit;padding:0 14px;-webkit-appearance:none;appearance:none;outline:0}
.wxq::placeholder{color:rgba(255,255,255,.65)}
.wxlist{margin-top:12px;border-radius:18px;background:rgba(255,255,255,.08);overflow:hidden}
.wxli{min-height:0;height:auto;display:flex;align-items:center;gap:10px;width:100%;padding:13px 16px;text-align:left;color:#fff;font-size:16px;font-weight:600;border-bottom:1px solid rgba(255,255,255,.1)}
.wxli:last-child{border-bottom:0}
.wxli small{display:block;font-weight:400;opacity:.7;font-size:13px}
.wxli .wfl{font-size:22px;line-height:1;flex:0 0 auto}
.wxli .wct{margin-left:auto;opacity:.6;font-size:13px;font-weight:400}
.wxlh{padding:12px 16px 4px;font-size:12px;letter-spacing:.06em;text-transform:uppercase;opacity:.65}
.wxem{padding:18px 16px;opacity:.8}
.wxx{width:40px;height:40px;border-radius:50%;border:1px solid rgba(255,255,255,.35);background:rgba(0,0,0,.25);color:#fff;display:flex;align-items:center;justify-content:center;flex:0 0 auto}
.wxx svg{width:18px;height:18px}
.wxc{margin-top:14px;padding:18px;border-radius:22px;background:rgba(0,0,0,.26);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
.wxcity{font-size:26px;font-weight:700}
.wxdt{margin-top:2px;font-size:14px;opacity:.8}
.wxnow{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-top:10px}
.wxbig{display:flex;align-items:center;gap:8px}
.wxbig .wi{width:62px;height:62px}
.wxbig b{font-size:64px;font-weight:300;line-height:1}
.wxrt{text-align:right;font-size:15px;line-height:1.5;opacity:.9}
.wxh{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none;margin:16px -4px 0;padding:0 4px}
.wxh::-webkit-scrollbar{display:none}
.wh{flex:0 0 62px;text-align:center;font-size:13px}
.wh .wi{width:34px;height:34px;margin:6px auto}
.wh b{display:block;font-size:17px;font-weight:600}
.dr{opacity:.85}
.dr:before{content:"";display:inline-block;width:6px;height:9px;border:1.5px solid #A9D8FF;border-radius:50% 50% 50% 50%/65% 65% 35% 35%;margin-right:3px;vertical-align:-1px}
.wxmore{display:block;margin:14px auto 0;height:38px;padding:0 28px;border-radius:999px;background:rgba(255,255,255,.2);color:#fff;font-weight:700;font-size:15px}
.wxm{display:none;margin-top:14px;font-size:15px;line-height:1.9}
.wxm.on{display:block}
.wxm div{display:flex;justify-content:space-between;border-top:1px solid rgba(255,255,255,.18);padding:2px 0}
.wxd{display:grid;grid-template-columns:1fr 56px 34px 92px;align-items:center;gap:6px;padding:7px 0;font-size:16px}
.wxd:first-child{opacity:.75}
.wxd .wi{width:28px;height:28px}
.wxd span:last-child{text-align:right;font-weight:600}
.wxd span.dr{font-size:13px}
.wxsrc{margin-top:16px;text-align:center;font-size:12px;opacity:.75}
.wxsrc a{color:#fff}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
@media (max-width:640px){main,.tabs,.topbar,.adz{border-inline:0}}
'''

JS = r'''
(function(){
var d=document,r=d.documentElement,b=d.body;
function $(s,c){return (c||d).querySelector(s)}
function $$(s,c){return Array.prototype.slice.call((c||d).querySelectorAll(s))}
var CFG={};try{CFG=JSON.parse($('#cfg').textContent)}catch(e){}
var LK=CFG.likes&&CFG.likes.url?CFG.likes:null;
var reduce=matchMedia('(prefers-reduced-motion: reduce)').matches;
var LANG=r.getAttribute('lang')==='en'?'en':'fr';
var wxR=null,mkR=null,fbR=null,wplace=function(){};
var TX={
 fr:{now:"À l'instant",ago:'Il y a ',min:' min',h:' h',yest:'Hier',copied:'Lien copié',cfail:'Copie impossible',recent:'À lire en ce moment',nores:'Nous n’avons rien trouvé à ce sujet.',again:'Essayez autre chose.',soon:'Bientôt disponible.',soon2:' Les abonnements par e-mail ouvrent très prochainement.',thanks:'Merci !',thanks2:' Un e-mail de confirmation vient de vous être envoyé. Ouvrez-le et validez votre adresse pour recevoir nos prochains articles.',err:'Une erreur est survenue. Vérifiez votre connexion et réessayez.',sending:'Envoi…',sub:'S’abonner'},
 en:{now:'Just now',ago:'',min:' min ago',h:' h ago',yest:'Yesterday',copied:'Link copied',cfail:'Could not copy',recent:'Reading now',nores:'We found nothing on this topic.',again:'Try something else.',soon:'Coming soon.',soon2:' E-mail subscriptions open very soon.',thanks:'Thank you!',thanks2:' A confirmation e-mail has just been sent. Open it and confirm your address to receive our next articles.',err:'Something went wrong. Check your connection and try again.',sending:'Sending…',sub:'Subscribe'}
};
function tx(k){return TX[LANG][k]}
function atr(el,k){return el.getAttribute(LANG==='en'?k+'-en':k)||el.getAttribute(k)||''}
function eff(){return r.getAttribute('data-theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light')}
function meta(){var m=$('meta[name=theme-color]');if(m)m.setAttribute('content',eff()==='dark'?'#04060D':'#ffffff')}
var tb=$('#themebtn');
if(tb)tb.addEventListener('click',function(){var t=eff()==='dark'?'light':'dark';r.setAttribute('data-theme',t);try{localStorage.setItem('crimton-theme',t)}catch(e){}meta()});
meta();
$$('img').forEach(function(i){if(i.complete&&i.naturalWidth)i.classList.add('ok')});
// message flottant et copie
var tt=$('#toast'),tto;
function toast(msg){if(!tt)return;$('span',tt).textContent=msg;tt.classList.add('on');clearTimeout(tto);tto=setTimeout(function(){tt.classList.remove('on')},2000)}
function copy(text){
 if(navigator.clipboard&&navigator.clipboard.writeText)return navigator.clipboard.writeText(text).catch(fb);
 return fb();
 function fb(){return new Promise(function(ok,ko){var a=d.createElement('textarea');a.value=text;a.setAttribute('readonly','');a.style.cssText='position:fixed;opacity:0';d.body.appendChild(a);a.select();try{d.execCommand('copy')?ok():ko()}catch(e){ko()}a.remove()})}
}
// dates
var MO={fr:['janv.','févr.','mars','avr.','mai','juin','juil.','août','sept.','oct.','nov.','déc.'],en:['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']};
function two(n){return (n<10?'0':'')+n}
function dateStr(x){return LANG==='en'?MO.en[x.getMonth()]+' '+x.getDate()+', '+x.getFullYear():x.getDate()+' '+MO.fr[x.getMonth()]+' '+x.getFullYear()}
function lu(u){return LANG==='en'?u+(u.indexOf('?')<0?'?':'&')+'lang=en':u}
function shLinks(){
 $$('[data-lu-wa]').forEach(function(a){a.href='https://wa.me/?text='+encodeURIComponent(atr(a,'data-lu-t')+' '+lu(a.getAttribute('data-lu-wa')))});
 $$('[data-lu-fb]').forEach(function(a){a.href='https://www.facebook.com/sharer/sharer.php?u='+encodeURIComponent(lu(a.getAttribute('data-lu-fb')))});
}
function relTime(el){
 var x=new Date(el.getAttribute('datetime'));if(isNaN(x))return;
 if(el.hasAttribute('data-abs')){el.textContent=dateStr(x)+' · '+two(x.getHours())+':'+two(x.getMinutes());return}
 var m=Math.floor((Date.now()-x.getTime())/60000);
 if(m<1)el.textContent=tx('now');else if(m<60)el.textContent=tx('ago')+m+tx('min');
 else if(m<1440)el.textContent=tx('ago')+Math.floor(m/60)+tx('h');else if(m<2880)el.textContent=tx('yest');else el.textContent=dateStr(x);
}
$$('time[datetime]').forEach(relTime);
// barre du haut : disparaît en descendant, revient en remontant (les rubriques restent)
var last=window.pageYOffset||0,tick=false;
function onScroll(){
 var y=Math.max(0,window.pageYOffset||0),dy=y-last;
 if(b.classList.contains('open')||b.classList.contains('lock'))return;
 if(y<=60)b.classList.remove('nb');
 else if(dy>6)b.classList.add('nb');
 else if(dy<-6)b.classList.remove('nb');
 if(Math.abs(dy)>6||y<=60)last=y;
 tick=false;
}
window.addEventListener('scroll',function(){if(!tick){tick=true;requestAnimationFrame(onScroll)}},{passive:true});
// rubriques : défilement latéral entre panneaux
var pg=$('[data-pager]'),goTab=null;
if(pg){
 var panels=$$('.pn',pg),tabs=$$('.tab'),ind=$('.ind'),tabsEl=$('.tabs'),n=panels.length,cur=+(pg.getAttribute('data-start')||0),tk2=false;
 function setInd(p){
  if(!ind||!tabs.length)return;
  var i=Math.max(0,Math.min(n-1,Math.floor(p))),j=Math.min(n-1,i+1),f=p-i,a=tabs[i],c=tabs[j];
  var x=a.offsetLeft+(c.offsetLeft-a.offsetLeft)*f,w=a.offsetWidth+(c.offsetWidth-a.offsetWidth)*f;
  ind.style.transform='translateX('+(x+16)+'px)';ind.style.width=Math.max(8,w-32)+'px';
 }
 function fit(){var a=panels[cur];if(a)pg.style.height=a.offsetHeight+'px'}
 function center(i){var t=tabs[i];if(!t||!tabsEl)return;tabsEl.scrollTo({left:t.offsetLeft-(tabsEl.clientWidth-t.offsetWidth)/2,behavior:reduce?'auto':'smooth'})}
 function sel(i){
  cur=i;tabs.forEach(function(t,k){t.classList.toggle('on',k===i);if(k===i)t.setAttribute('aria-current','page');else t.removeAttribute('aria-current')});
  fit();center(i);
  $$('.menu a.it',dr).forEach(function(a,k){if(k===i)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')});
  try{history.replaceState(null,'',lu(tabs[i].getAttribute('href')));if(tabs[i].getAttribute('data-t'))d.title=tabs[i].getAttribute('data-t')}catch(e){}
  if((window.pageYOffset||0)>0){b.classList.remove('nb');window.scrollTo(0,0)}
 }
 goTab=function(i){pg.scrollTo({left:i*pg.clientWidth,behavior:reduce?'auto':'smooth'})};
 pg.addEventListener('scroll',function(){if(tk2)return;tk2=true;requestAnimationFrame(function(){tk2=false;var p=pg.scrollLeft/pg.clientWidth;setInd(p);var i=Math.round(p);if(i!==cur&&i>=0&&i<n)sel(i)})},{passive:true});
 tabs.forEach(function(t,i){t.addEventListener('click',function(e){if(e.ctrlKey||e.metaKey||e.shiftKey||e.button)return;e.preventDefault();if(i===cur){window.scrollTo({top:0,behavior:reduce?'auto':'smooth'})}else goTab(i)})});
 pg.scrollLeft=cur*pg.clientWidth;setInd(cur);fit();
 requestAnimationFrame(function(){requestAnimationFrame(function(){pg.classList.add('fit')})});
 if(window.ResizeObserver){var ro=new ResizeObserver(function(){fit()});panels.forEach(function(p){ro.observe(p)})}
 window.addEventListener('resize',function(){pg.scrollLeft=cur*pg.clientWidth;setInd(cur);fit()});
 window.addEventListener('load',function(){setInd(cur);fit()});
}
// langue FR / EN
function applyLang(l,save){
 LANG=l;r.setAttribute('lang',l);
 if(l==='en'||save){try{var uu=new URL(location.href);if(l==='en')uu.searchParams.set('lang','en');else uu.searchParams.delete('lang');history.replaceState(null,'',uu.pathname+uu.search+uu.hash)}catch(e){}}
 shLinks();
 if(save)try{localStorage.setItem('crimton-lang',l)}catch(e){}
 ['aria-label','placeholder'].forEach(function(a){var k=a==='placeholder'?'data-ep':'data-ea',f='data-f'+a.charAt(0);
  $$('['+k+']').forEach(function(x){if(!x.hasAttribute(f))x.setAttribute(f,x.getAttribute(a)||'');x.setAttribute(a,l==='en'?x.getAttribute(k):x.getAttribute(f))})});
 $$('time[datetime]').forEach(relTime);
 if(typeof render==='function'&&sx&&sx.classList.contains('open'))render();
 if(typeof setInd==='function'&&pg){setInd(cur);fit()}
 if(wxR)wxR();
 if(mkR)mkR();
 if(fbR)fbR();
}
shLinks();
var lb2=$('#langbtn');
if(lb2)lb2.addEventListener('click',function(){applyLang(LANG==='en'?'fr':'en',true)});
if(LANG==='en')applyLang('en',false);
// bouton d'accueil
$$('[data-home]').forEach(function(a){a.addEventListener('click',function(e){
 var p=location.pathname.replace(/index\.html$/,'');
 if(pg&&goTab&&(p==='/'||p.indexOf('/rubrique/')===0)){e.preventDefault();b.classList.remove('nb');window.scrollTo({top:0,behavior:reduce?'auto':'smooth'});if(cur!==0)goTab(0);return}
 if(p==='/'||p===''){e.preventDefault();b.classList.remove('nb');window.scrollTo({top:0,behavior:reduce?'auto':'smooth'})}})});
// menu
var dr=$('#drawer'),dim=$('#dim'),mb=$('#menubtn');
function view(v){$$('.view',dr).forEach(function(x){x.classList.toggle('on',x.getAttribute('data-view')===v)})}
function openD(v){view(v||'menu');b.classList.add('open','lock');dr.removeAttribute('aria-hidden');if(mb)mb.setAttribute('aria-expanded','true')}
function closeD(focus){b.classList.remove('open','lock');if(typeof wopen!=='undefined'&&wopen)b.classList.add('lock');dr.setAttribute('aria-hidden','true');if(mb){mb.setAttribute('aria-expanded','false');if(focus!==false)mb.focus()}}
if(dr){
 if(mb)mb.addEventListener('click',function(){openD('menu')});
 if(dim)dim.addEventListener('click',closeD);
 $$('[data-close]',dr).forEach(function(x){x.addEventListener('click',function(){closeD()})});
 $$('[data-view-go]',dr).forEach(function(x){x.addEventListener('click',function(){view(x.getAttribute('data-view-go'))})});
 $$('.menu a.it',dr).forEach(function(a,i){a.addEventListener('click',function(e){
  var h=a.getAttribute('href');
  if(pg&&goTab&&tabs[i]&&tabs[i].getAttribute('href')===h){e.preventDefault();closeD(false);goTab(i);window.scrollTo(0,0)}})});
 if(location.hash==='#contact')openD('contact');
}
// J'aime
var mine={},cid='',counts={};
try{mine=JSON.parse(localStorage.getItem('crimton-likes')||'{}')}catch(e){}
try{cid=localStorage.getItem('crimton-cid')||'';if(!cid){cid='c'+Math.random().toString(36).slice(2)+Date.now().toString(36)+Math.random().toString(36).slice(2);localStorage.setItem('crimton-cid',cid)}}catch(e){cid=cid||'c'+Math.random().toString(36).slice(2)+Date.now().toString(36)}
function fmt(x){return x>=1e6?(x/1e6).toFixed(1).replace('.',',')+' M':x>=1e4?Math.round(x/1e3)+' k':x>=1e3?(x/1e3).toFixed(1).replace('.',',')+' k':String(x)}
function paint(){$$('[data-like]').forEach(function(bt){var s=bt.getAttribute('data-like'),on=!!mine[s],c=counts[s]||0;bt.classList.toggle('on',on);bt.setAttribute('aria-pressed',on?'true':'false');var sp=$('.n',bt);if(sp)sp.textContent=LK&&c>0?fmt(c):''})}
function rh(){var h={apikey:LK.key,'Content-Type':'application/json'};if(String(LK.key).indexOf('eyJ')===0)h.Authorization='Bearer '+LK.key;return h}
function rpc(name,body){return fetch(LK.url+'/rest/v1/rpc/'+name,{method:'POST',headers:rh(),body:JSON.stringify(body)}).then(function(x){if(!x.ok)throw new Error('http');return x.json()})}
d.addEventListener('click',function(e){
 var c=e.target.closest('[data-copy]');
 if(c){e.preventDefault();copy(c.hasAttribute('data-lu')?lu(c.getAttribute('data-copy')):c.getAttribute('data-copy')).then(function(){toast(atr(c,'data-msg')||tx('copied'));
   var s=$('svg',c),old=c.getAttribute('data-ok');if(s&&old){var h=s.innerHTML;s.innerHTML=old;setTimeout(function(){s.innerHTML=h},2000)}},function(){toast(tx('cfail'))});return}
 var s=e.target.closest('[data-share]');
 if(s){e.preventDefault();var u=lu(s.getAttribute('data-url')),t=atr(s,'data-title');
  if(navigator.share){navigator.share({title:t,text:t,url:u}).catch(function(){})}
  else{copy(u).then(function(){toast(tx('copied'))},function(){})}return}
 var lb=e.target.closest('[data-like]');
 if(lb){e.preventDefault();e.stopPropagation();var sl=lb.getAttribute('data-like'),on=!mine[sl];
  if(on)mine[sl]=1;else delete mine[sl];
  try{localStorage.setItem('crimton-likes',JSON.stringify(mine))}catch(x){}
  counts[sl]=Math.max(0,(counts[sl]||0)+(on?1:-1));paint();
  if(LK)rpc('set_like',{p_slug:sl,p_client:cid,p_on:on}).then(function(v){counts[sl]=Number(v)||0;paint()}).catch(function(){})}
});
function esc2(s){return String(s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
// index des publications (recherche et à la une)
var idx=null,idxP=null;
function nz(s){return String(s).normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase()}
function words(s){return nz(s).split(/[^a-z0-9]+/).filter(Boolean)}
function loadIdx(){
 if(idx)return Promise.resolve(idx);
 if(!idxP)idxP=fetch('/search.json').then(function(x){return x.json()}).then(function(j){j.forEach(function(p){p.tw=words(p.t);p.xw=words(p.x||'');p.cw=words((CFG.cn&&CFG.cn[p.c])||'');p.tew=words(p.te||p.t);p.xew=words(p.xe||p.x||'');p.cew=words((CFG.ce&&CFG.ce[p.c])||'')});idx=j;return j}).catch(function(){idxP=null;return []});
 return idxP;
}
// à la une : le post le plus aimé de chaque rubrique, défilement automatique
var sp=$('[data-spot]');
var spBuild=null,spSet=null;
if(sp){
 var trk=$('.strk',sp),dots=$('.sdots',sp),nReal=0,hold=0,vis=true,jump=null;
 function slideHTML(it,eager){return '<div class="sl2"><a class="sc'+(it.i?'':' noimg')+'" href="'+it.h+'">'+(it.i?'<img src="/'+it.i+'" alt=""'+(eager?'':' loading="lazy"')+' decoding="async" onload="this.classList.add(\'ok\')">':'')+'<div class="gr"></div><div class="inf"><span class="chip">'+it.cn+'</span><span class="t">'+it.t+'</span></div></a></div>'}
 function setup(){
  $$('.sl2.cl',trk).forEach(function(x){x.remove()});
  var real=$$('.sl2',trk);nReal=real.length;
  dots.innerHTML='';for(var k=0;k<nReal;k++){var s=d.createElement('span');s.className='sd'+(k===0?' on':'');dots.appendChild(s)}
  if(nReal>1){var c=real[0].cloneNode(true);c.classList.add('cl');c.setAttribute('aria-hidden','true');$$('a',c).forEach(function(a){a.tabIndex=-1});trk.appendChild(c)}
  trk.scrollLeft=0;
 }
 var xs={};
 function xhtml(){return Object.keys(xs).map(function(k){return xs[k]}).join('')}
 spBuild=function(items){
  trk.innerHTML=items.map(function(it,k){return slideHTML(it,k===0)}).join('')+xhtml();setup();
 };
 spSet=function(key,html){
  xs[key]=html;var ex=$('.sl2[data-x="'+key+'"]:not(.cl)',trk);
  if(ex){ex.outerHTML=html;$$('.sl2.cl[data-x="'+key+'"]',trk).forEach(function(x){x.outerHTML=html.replace('class="sl2"','class="sl2 cl" aria-hidden="true"')});return}
  if(!$('.sl2',trk))return;
  var o=trk.scrollLeft;trk.insertAdjacentHTML('beforeend',html);setup();trk.scrollLeft=o;
 };
 function curIdx(){return Math.round(trk.scrollLeft/Math.max(1,trk.clientWidth))}
 function paintDots(){var i=curIdx()%Math.max(1,nReal);$$('.sd',dots).forEach(function(x,k){x.classList.toggle('on',k===i)})}
 var tkS=false;
 trk.addEventListener('scroll',function(){
  if(!tkS){tkS=true;requestAnimationFrame(function(){tkS=false;paintDots()})}
  clearTimeout(jump);jump=setTimeout(function(){
   if(nReal>1&&curIdx()>=nReal){trk.style.scrollSnapType='none';trk.scrollLeft=0;requestAnimationFrame(function(){trk.style.scrollSnapType=''});paintDots()}
  },140);
 },{passive:true});
 var gId=0;
 function glide(to,ms){var id=++gId,from=trk.scrollLeft,t0=null;trk.style.scrollSnapType='none';
  function step(t){if(id!==gId)return;if(t0===null)t0=t;var p=Math.min(1,(t-t0)/ms),e=p<.5?4*p*p*p:1-Math.pow(-2*p+2,3)/2;
   trk.scrollLeft=from+(to-from)*e;if(p<1)requestAnimationFrame(step);else trk.style.scrollSnapType=''}
  requestAnimationFrame(step)}
 ['touchstart','pointerdown','wheel','keydown'].forEach(function(ev){trk.addEventListener(ev,function(){hold=Date.now()+5000;if(gId){gId++;trk.style.scrollSnapType=''}},{passive:true})});
 if('IntersectionObserver' in window)new IntersectionObserver(function(en){vis=en[0].isIntersecting},{threshold:.4}).observe(sp);
 function loop(){setTimeout(function(){
  if(nReal>1&&vis&&!d.hidden&&Date.now()>hold&&!b.classList.contains('lock')&&!reduce){
   var w=trk.clientWidth,i=curIdx();glide((i+1)*w,750);
  }
  loop();
 },3600)}
 setup();loop();
}
function bi(f,e){return f===e?f:'<span data-l="fr">'+f+'</span><span data-l="en">'+e+'</span>'}
function applyCounts(){
 paint();
 if(!sp||!spBuild)return;
 loadIdx().then(function(list){
  if(!list.length)return;
  var best={},order=[];
  list.forEach(function(p){var c=counts[p.s]||0,o=best[p.c];if(!o||c>o.n||(c===o.n&&p.d>o.p.d))best[p.c]={n:c,p:p};if(order.indexOf(p.c)<0)order.push(p.c)});
  var cats=(CFG.co||order),items=[];
  cats.forEach(function(c){var o=best[c];if(o)items.push({h:'/p/'+o.p.s+'/',i:o.p.i,cn:bi(esc2((CFG.cn&&CFG.cn[c])||c),esc2((CFG.ce&&CFG.ce[c])||(CFG.cn&&CFG.cn[c])||c)),t:bi(esc2(o.p.t),esc2(o.p.te||o.p.t))})});
  var now=$$('.sl2:not(.cl):not([data-x]) a',trk).map(function(a){return a.getAttribute('href')}).join('|');
  var nxt=items.map(function(x){return x.h}).join('|');
  if(items.length&&now!==nxt)spBuild(items);
 });
}
if(LK){
 var cached=null;try{cached=JSON.parse(sessionStorage.getItem('crimton-lc')||'null')}catch(e){}
 if(cached&&Date.now()-cached.t<60000){counts=cached.c;applyCounts()}
 else rpc('like_counts',{}).then(function(rows){counts={};rows.forEach(function(x){counts[x.slug]=Number(x.n)||0});try{sessionStorage.setItem('crimton-lc',JSON.stringify({t:Date.now(),c:counts}))}catch(e){}applyCounts()}).catch(function(){paint()});
}else paint();
// recherche
var sx=$('#sx'),sin=$('#sxin'),sres=$('#sxr'),sbtn=$('#srchbtn'),clr=$('#sxclr');
function hl(title,toks){return title.replace(/[A-Za-zÀ-ÿ0-9]+/g,function(w){var z=nz(w);for(var k=0;k<toks.length;k++){if(z.indexOf(toks[k])===0)return '<i>'+esc2(w.slice(0,toks[k].length))+'</i>'+esc2(w.slice(toks[k].length))}return esc2(w)})}
function ptitle(p){return LANG==='en'&&p.te?p.te:p.t}
function item(p,toks,cn){var t=ptitle(p);return '<a class="sr2" href="/p/'+p.s+'/"><span class="th">'+(p.i?'<img src="/'+p.i+'" alt="" loading="lazy" onload="this.classList.add(\'ok\')">':'')+'</span><span class="tx"><span class="rub">'+esc2(cn)+'</span><b>'+(toks.length?hl(t,toks):esc2(t))+'</b></span></a>'}
function render(){
 if(!sres)return;
 var q=sin.value,toks=words(q);
 if(clr)clr.classList.toggle('on',q.length>0);
 if(!idx){sres.innerHTML='';return}
 var cn=function(c){return (LANG==='en'?CFG.ce&&CFG.ce[c]:CFG.cn&&CFG.cn[c])||(CFG.cn&&CFG.cn[c])||c},html='';
 if(!toks.length){
  var rec=idx.slice().sort(function(a,b){return a.d<b.d?1:-1}).slice(0,6);
  html=rec.length?'<div class="sxt">'+tx('recent')+'</div>'+rec.map(function(p){return item(p,[],cn(p.c))}).join(''):'';
 }else{
  var res=[];
  idx.forEach(function(p){var sc=0,ok=true;toks.forEach(function(t){
    var en=LANG==='en',tw=en?p.tew:p.tw,xw=en?p.xew:p.xw,cw=en?p.cew:p.cw;
    var inT=tw.some(function(w){return w.indexOf(t)===0}),inX=xw.some(function(w){return w.indexOf(t)===0})||cw.some(function(w){return w.indexOf(t)===0});
    if(inT)sc+=3;else if(inX)sc+=1;else ok=false});
   if(ok)res.push({p:p,s:sc})});
  res.sort(function(a,b){return b.s-a.s||(a.p.d<b.p.d?1:-1)});
  html=res.length?res.slice(0,40).map(function(o){return item(o.p,toks,cn(o.p.c))}).join(''):'<div class="nores">'+CFG.ns+'<b>'+tx('nores')+'</b>'+tx('again')+'</div>';
 }
 sres.innerHTML=html;sres.scrollTop=0;
}
function openS(){if(!sx)return;sx.classList.add('open');sx.setAttribute('aria-hidden','false');b.classList.add('lock');sin.focus({preventScroll:true});loadIdx().then(render)}
function closeS(){if(!sx)return;sx.classList.remove('open');sx.setAttribute('aria-hidden','true');sin.blur();b.classList.remove('lock');setTimeout(function(){sin.value='';if(sres)sres.innerHTML=''},320)}
if(sx){
 if(sbtn)sbtn.addEventListener('click',openS);
 $$('[data-sx-close]',sx).forEach(function(x){x.addEventListener('click',closeS)});
 sin.addEventListener('input',render);
 if(clr)clr.addEventListener('click',function(){sin.value='';render();sin.focus()});
 sin.addEventListener('keydown',function(e){if(e.key==='Enter')sin.blur()});
 d.addEventListener('keydown',function(e){if(e.key==='Escape'&&sx.classList.contains('open'))closeS()});
 sres.addEventListener('click',function(e){if(e.target.closest('a'))b.classList.remove('lock')});
}
// abonnement par e-mail
var sb=$('#sub');
if(sb){
 var sf=$('#subf'),se=$('#sube'),sg=$('#subgo'),sm=$('#subm'),done=false,xAt=0;
 try{done=localStorage.getItem('crimton-sub')==='1';xAt=+localStorage.getItem('crimton-sub-x')||0}catch(e){}
 var re=/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
 function openSub(){sb.classList.add('open');sb.setAttribute('aria-hidden','false')}
 function closeSub(save){sb.classList.remove('open');sb.setAttribute('aria-hidden','true');if(save!==false)try{localStorage.setItem('crimton-sub-x',String(Date.now()))}catch(e){}}
 se.addEventListener('input',function(){sg.disabled=!re.test(se.value.trim())});
 $$('[data-sub-close]',sb).forEach(function(x){x.addEventListener('click',function(){closeSub()})});
 sb.addEventListener('click',function(e){if(e.target===sb)closeSub()});
 d.addEventListener('keydown',function(e){if(e.key==='Escape'&&sb.classList.contains('open'))closeSub()});
 $$('[data-sub-open]').forEach(function(x){x.addEventListener('click',function(){closeD(false);setTimeout(openSub,250)})});
 sf.addEventListener('submit',function(e){
  e.preventDefault();var v=se.value.trim();if(!re.test(v)){sg.disabled=true;return}
  if(!CFG.sub){sf.style.display='none';sm.innerHTML='<span class="ok2">'+tx('soon')+'</span>'+tx('soon2');return}
  sg.disabled=true;sg.textContent=tx('sending');
  var fd=new FormData();fd.append('EMAIL',v);fd.append('email_address_check','');fd.append('locale',LANG);fd.append('html_type','simple');
  fetch(CFG.sub+(CFG.sub.indexOf('?')<0?'?isAjax=1':''),{method:'POST',mode:'no-cors',body:fd}).then(function(){
   try{localStorage.setItem('crimton-sub','1')}catch(x){}
   sf.style.display='none';sm.innerHTML='<span class="ok2">'+tx('thanks')+'</span>'+tx('thanks2');
   setTimeout(function(){closeSub(false)},5000);
  }).catch(function(){sg.disabled=false;sg.textContent=tx('sub');sm.textContent=tx('err')});
 });
 if(CFG.sub&&!done&&Date.now()-xAt>(CFG.subd||3)*864e5){
  var tryOpen=function(){if(b.classList.contains('lock')||(sx&&sx.classList.contains('open')))setTimeout(tryOpen,3000);else openSub()};
  setTimeout(tryOpen,10000);
 }
}
// vidéo YouTube : se lit sur place, au toucher (YouTube n'est contacté qu'à ce moment)
$$('[data-yt]').forEach(function(a){a.addEventListener('click',function(e){
 if(e.ctrlKey||e.metaKey||e.shiftKey||e.button)return;e.preventDefault();
 var id=a.getAttribute('data-yt');if(!/^[\w-]{11}$/.test(id))return;
 a.style.aspectRatio='16/9';
 a.innerHTML='<iframe src="https://www.youtube-nocookie.com/embed/'+id+'?autoplay=1&rel=0&playsinline=1" title="YouTube" allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe>';
 a.removeAttribute('href');a.style.cursor='default'})});

// météo (Open-Meteo) : bulle flottante + page détaillée
var wb=$('#wxbtn'),wp=$('#wxp');
if(wb&&wp&&CFG.wx){
 var wcb=$('#wxcb'),WC=CFG.wx.cities,wd=null,wbody=$('#wxbody'),wopen=false,wmore=false;
 var WL={fr:{clear:'Ensoleillé',clearn:'Dégagé',part:'Peu nuageux',cloud:'Nuageux',fog:'Brouillard',rain:'Pluie',storm:'Orage',feels:'Ressenti',more:'Plus',less:'Moins',hum:'Humidité',wind:'Vent',sun:'Lever / coucher',yest:'Hier',today:"Aujourd'hui",src:'Données météo :',load:'Chargement de la météo…',err:'Météo indisponible pour le moment.',loc:'fr-FR'},
  en:{clear:'Sunny',clearn:'Clear',part:'Partly cloudy',cloud:'Cloudy',fog:'Fog',rain:'Rain',storm:'Thunderstorm',feels:'Feels like',more:'More',less:'Less',hum:'Humidity',wind:'Wind',sun:'Sunrise / sunset',yest:'Yesterday',today:'Today',src:'Weather data:',load:'Loading weather…',err:'Weather unavailable right now.',loc:'en-GB'}};
 function wl(k){return WL[LANG][k]}
 function wkind(c){if(c===0||c===1)return 'clear';if(c===2)return 'part';if(c===3)return 'cloud';if(c===45||c===48)return 'fog';if(c>=95)return 'storm';if(c>=51&&c<=67||c>=80&&c<=82||c>=71&&c<=77||c>=85)return 'rain';return 'cloud'}
 var SUN='<circle cx="24" cy="24" r="8.5" fill="#FFD60A"/><g stroke="#FFD60A" stroke-width="3" stroke-linecap="round"><path d="M24 5v5M24 38v5M5 24h5M38 24h5M10.5 10.5l3.5 3.5M34 34l3.5 3.5M10.5 37.5l3.5-3.5M34 14l3.5-3.5"/></g>';
 var MOON='<path d="M31 7a17 17 0 1 0 10 30A14 14 0 0 1 31 7z" fill="#FFE9A0"/>';
 var CLD='<path d="M14 40h21a8.5 8.5 0 0 0 1.5-16.9A12 12 0 0 0 13.6 25 7.6 7.6 0 0 0 14 40z" fill="#F2F6FC"/>';
 var CLDG='<path d="M14 40h21a8.5 8.5 0 0 0 1.5-16.9A12 12 0 0 0 13.6 25 7.6 7.6 0 0 0 14 40z" fill="#AEB9CB"/>';
 function wicon(k,night,cls){
  var b='';
  if(k==='clear')b=night?MOON:SUN;
  else if(k==='part')b='<g transform="translate(-6 -8) scale(.78)">'+(night?MOON:SUN)+'</g><g transform="translate(5 4) scale(.85)">'+CLD+'</g>';
  else if(k==='cloud')b=CLD;
  else if(k==='fog')b='<g transform="translate(0 -5)">'+CLD+'</g><g stroke="#DDE5F0" stroke-width="3" stroke-linecap="round"><path d="M10 38h28M14 44h20"/></g>';
  else if(k==='rain')b='<g transform="translate(0 -6)">'+CLDG+'</g><g stroke="#5AB4FF" stroke-width="3" stroke-linecap="round"><path d="M16 37l-2 6M25 37l-2 6M34 37l-2 6"/></g>';
  else b='<g transform="translate(0 -6)">'+CLDG+'</g><path d="M26 28l-8 11h6l-3 8 10-12h-6z" fill="#FFD60A"/>';
  return '<svg class="wi'+(cls?' '+cls:'')+'" viewBox="0 0 48 48" aria-hidden="true">'+b+'</svg>';
 }
 function wtext(k,night){return k==='clear'&&night?wl('clearn'):wl(k)}
 function wcity(){var v='',i;try{v=localStorage.getItem('crimton-city')||''}catch(e){}
  if(v){if(v.charAt(0)==='{'){try{var o=JSON.parse(v);if(o&&o.la!=null&&o.lo!=null&&o.n)return o}catch(e){}}for(i=0;i<WC.length;i++)if(WC[i].id===v)return WC[i]}
  try{var ga=JSON.parse(localStorage.getItem('crimton-city-auto')||'null');if(ga&&ga.la!=null&&ga.lo!=null&&ga.n)return ga}catch(e){}
  for(i=0;i<WC.length;i++)if(WC[i].id===CFG.wx.def)return WC[i];return WC[0]}
 var dnm={};
 function cname(cc){var k=LANG+cc;if(dnm[k])return dnm[k];var n=cc;try{if(cc==='XK')n='Kosovo';else n=new Intl.DisplayNames([LANG],{type:'region'}).of(cc)||cc}catch(e){}return dnm[k]=n}
 function flag(cc){try{return String.fromCodePoint(127397+cc.charCodeAt(0),127397+cc.charCodeAt(1))}catch(e){return ''}}
 function wlab(){var c=wcity();wcb.textContent=c.n+(c.cc?', '+cname(c.cc):'')}
 function night(t){var D=wd.daily,k=D.time.indexOf(t.slice(0,10));if(k<0)return false;return t<D.sunrise[k]||t>=D.sunset[k]}
 function R(x){return Math.round(x)}
 wxR=function(){
  if(!wd)return;
  wlab();if(pk.classList.contains('open'))pRender();
  var c=wd.current,H=wd.hourly,D=wd.daily,city=wcity(),k=wkind(c.weather_code),nt=!c.is_day;
  wb.innerHTML=wicon(k,nt)+'<span>'+R(c.temperature_2m)+'°</span>';
  wb.setAttribute('aria-label',city.n+' '+R(c.temperature_2m)+'°, '+wtext(k,nt));
  wb.hidden=false;wplace();
  $$('[data-wxcard]').forEach(function(x){x.classList.remove('ld');x.hidden=false;x.setAttribute('data-k',k+(nt?'n':'d'));x.setAttribute('aria-label',city.n+' '+R(c.temperature_2m)+'°, '+wtext(k,nt));
   x.innerHTML=wicon(k,nt)+'<span class="wxs1"><b>'+esc2(city.n)+'</b><small>'+wtext(k,nt)+'</small></span><span class="wxs2"><b>'+R(c.temperature_2m)+'°</b><small>'+R(D.temperature_2m_max[1])+'° / '+R(D.temperature_2m_min[1])+'°</small></span>'});
  wp.setAttribute('data-k',k+(nt?'n':'d'));
  var now=new Date(Date.now()+(wd.utc_offset_seconds||0)*1000),dstr=now.toLocaleDateString(wl('loc'),{day:'numeric',month:'long',timeZone:'UTC'})+' '+two(now.getUTCHours())+':'+two(now.getUTCMinutes());
  var ti=0;var cur=c.time.slice(0,13)+':00';for(var i=0;i<H.time.length;i++){if(H.time[i]>=cur){ti=i;break}}
  var hh='';for(i=ti;i<ti+24&&i<H.time.length;i++){var hk=wkind(H.weather_code[i]),hn=night(H.time[i]);
   hh+='<div class="wh"><div>'+H.time[i].slice(11,16)+'</div>'+wicon(hk,hn)+'<b>'+R(H.temperature_2m[i])+'°</b><div class="dr">'+(H.precipitation_probability[i]==null?0:H.precipitation_probability[i])+' %</div></div>'}
  var dd='';for(i=0;i<D.time.length;i++){var lab=i===0?wl('yest'):i===1?wl('today'):(function(){var w=new Date(D.time[i]+'T12:00:00').toLocaleDateString(wl('loc'),{weekday:'long'});return w.charAt(0).toUpperCase()+w.slice(1)})();
   var pr=D.precipitation_probability_max[i];
   dd+='<div class="wxd"><span>'+lab+'</span><span class="dr">'+(pr==null?'':pr+' %')+'</span>'+wicon(wkind(D.weather_code[i]),false)+'<span>'+R(D.temperature_2m_max[i])+'° / '+R(D.temperature_2m_min[i])+'°</span></div>'}
  var sr=D.sunrise[1]||D.sunrise[0],ss=D.sunset[1]||D.sunset[0];
  wbody.innerHTML='<div class="wxc"><div class="wxcity">'+esc2(city.n)+'</div><div class="wxdt">'+(city.cc?esc2(cname(city.cc))+' · ':'')+dstr+'</div>'
   +'<div class="wxnow"><div class="wxbig">'+wicon(k,nt)+'<b>'+R(c.temperature_2m)+'°</b></div><div class="wxrt">'+wtext(k,nt)+'<br>'+R(D.temperature_2m_max[1])+'° / '+R(D.temperature_2m_min[1])+'°<br>'+wl('feels')+' '+R(c.apparent_temperature)+'°</div></div>'
   +'<div class="wxh">'+hh+'</div>'
   +'<button class="wxmore" id="wxmore" type="button">'+(wmore?wl('less'):wl('more'))+'</button>'
   +'<div class="wxm'+(wmore?' on':'')+'"><div><span>'+wl('hum')+'</span><span>'+R(c.relative_humidity_2m)+' %</span></div><div><span>'+wl('wind')+'</span><span>'+R(c.wind_speed_10m)+' km/h</span></div><div><span>'+wl('sun')+'</span><span>'+sr.slice(11,16)+' / '+ss.slice(11,16)+'</span></div></div></div>'
   +'<div class="wxc">'+dd+'</div><div class="wxsrc">'+wl('src')+' <a href="https://open-meteo.com/" target="_blank" rel="noopener">Open-Meteo</a></div>';
  var mb=$('#wxmore');if(mb)mb.addEventListener('click',function(){wmore=!wmore;wxR()});
 };
 function wload(){
  var city=wcity(),key='crimton-wx-'+(+city.la).toFixed(2)+','+(+city.lo).toFixed(2),hit=null;
  try{hit=JSON.parse(sessionStorage.getItem(key)||'null')}catch(e){}
  if(hit&&Date.now()-hit.t<9e5){wd=hit.d;wxR();return}
  var u='https://api.open-meteo.com/v1/forecast?latitude='+city.la+'&longitude='+city.lo+'&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,is_day&hourly=temperature_2m,precipitation_probability,weather_code&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset&timezone=auto&past_days=1&forecast_days=7&wind_speed_unit=kmh';
  fetch(u).then(function(x){if(!x.ok)throw 0;return x.json()}).then(function(j){wd=j;try{sessionStorage.setItem(key,JSON.stringify({t:Date.now(),d:j}))}catch(e){}wxR()}).catch(function(){if(!wd)$$('[data-wxcard]').forEach(function(x){x.hidden=true});if(!wd&&wopen)wbody.innerHTML='<div class="wxc">'+wl('err')+'</div>'});
 }
 // sélecteur pays → villes + recherche
 var pk=$('#wxpk'),pq=$('#wxq'),pl=$('#wxlist'),pcc=null,CJ=null,CJP=null,NC={},gt=null,gseq=0,GR=[];
 var WT={fr:{ph:'Rechercher un pays ou une ville',phc:'Rechercher une ville',ctr:'Pays',cit:'Villes',onl:'Autres résultats',none:'Aucun résultat.',nf:'Ville introuvable.',nc:' villes'},
  en:{ph:'Search a country or a city',phc:'Search a city',ctr:'Countries',cit:'Cities',onl:'More results',none:'No results.',nf:'City not found.',nc:' cities'}};
 function wt(k){return WT[LANG][k]}
 function nrm(t){return String(t).toLowerCase().replace(/đ/g,'d').replace(/ł/g,'l').replace(/ø/g,'o').replace(/ı/g,'i').replace(/ß/g,'ss').normalize('NFD').replace(/[\u0300-\u036f]/g,'').replace(/[^a-z0-9]+/g,' ').trim()}
 function cjLoad(){if(!CJP)CJP=fetch('/assets/cities.json').then(function(x){return x.json()}).then(function(j){CJ=j;return j}).catch(function(){CJP=null;CJ={};return CJ});return CJP}
 function ncs(cc){if(!NC[cc])NC[cc]=(CJ[cc]||[]).map(function(n){return {n:n,k:nrm(n)}});return NC[cc]}
 function it(t,a,main,sub,pre,post){return '<button type="button" class="wxli" data-t="'+t+'" '+a+'>'+(pre||'')+'<span>'+esc2(main)+(sub?'<small>'+esc2(sub)+'</small>':'')+'</span>'+(post||'')+'</button>'}
 function pRender(){
  if(!CJ){pl.innerHTML='<div class="wxem">'+wl('load')+'</div>';return}
  var q=nrm(pq.value),h='',i,L;
  pq.placeholder=pcc?wt('phc'):wt('ph');
  if(pcc){
   h+='<div class="wxlh">'+flag(pcc)+' '+esc2(cname(pcc))+'</div>';
   L=ncs(pcc).filter(function(c){return !q||c.k.indexOf(q)>=0}).sort(function(a,b){return a.n.localeCompare(b.n,LANG)});
   if(!L.length)h+='<div class="wxem">'+wt('none')+'</div>';
   L.forEach(function(c){h+=it('city','data-cc="'+pcc+'" data-n="'+esc2(c.n)+'"',c.n)});
  }else if(!q){
   L=Object.keys(CJ).map(function(cc){return {cc:cc,n:cname(cc)}}).sort(function(a,b){return a.n.localeCompare(b.n,LANG)});
   L.forEach(function(c){h+=it('cc','data-cc="'+c.cc+'"',c.n,'',"<span class='wfl'>"+flag(c.cc)+'</span>','<span class="wct">'+CJ[c.cc].length+'</span>')});
  }else{
   L=Object.keys(CJ).map(function(cc){return {cc:cc,n:cname(cc)}}).filter(function(c){return nrm(c.n).indexOf(q)>=0}).sort(function(a,b){return a.n.localeCompare(b.n,LANG)});
   if(L.length){h+='<div class="wxlh">'+wt('ctr')+'</div>';L.forEach(function(c){h+=it('cc','data-cc="'+c.cc+'"',c.n,'',"<span class='wfl'>"+flag(c.cc)+'</span>')})}
   var M=[];Object.keys(CJ).forEach(function(cc){ncs(cc).forEach(function(c){var p=c.k.indexOf(q);if(p>=0)M.push({n:c.n,cc:cc,s:p===0?0:1})})});
   M.sort(function(a,b){return a.s-b.s||a.n.localeCompare(b.n,LANG)});
   if(M.length){h+='<div class="wxlh">'+wt('cit')+'</div>';M.slice(0,80).forEach(function(c){h+=it('city','data-cc="'+c.cc+'" data-n="'+esc2(c.n)+'"',c.n,cname(c.cc),"<span class='wfl'>"+flag(c.cc)+'</span>')})}
   if(!L.length&&!M.length)h+='<div class="wxem" id="wxnone">'+wt('none')+'</div>';
  }
  h+='<div id="wxg"></div>';
  pl.innerHTML=h;
  if(pq.value.trim().length>=2)gGeo();
 }
 function gGeo(){
  clearTimeout(gt);var v=pq.value.trim(),my=++gseq;
  gt=setTimeout(function(){
   fetch('https://geocoding-api.open-meteo.com/v1/search?name='+encodeURIComponent(v)+'&count=8&language='+LANG+'&format=json'+(pcc?'&countryCode='+pcc:'')).then(function(x){return x.json()}).then(function(j){
    if(my!==gseq)return;var g=$('#wxg');if(!g)return;GR=(j.results||[]).filter(function(r){return r.latitude!=null&&r.country_code});
    if(!GR.length)return;var no=$('#wxnone');if(no)no.parentNode.removeChild(no);
    var h='<div class="wxlh">'+wt('onl')+'</div>';
    GR.forEach(function(r,i){h+=it('g','data-i="'+i+'"',r.name,[r.admin1,r.country].filter(Boolean).join(', '),"<span class='wfl'>"+flag(r.country_code)+'</span>')});
    g.innerHTML=h;
   }).catch(function(){});
  },380);
 }
 function pOpen(){pcc=null;pq.value='';pk.classList.add('open');pk.setAttribute('aria-hidden','false');pRender();cjLoad().then(function(){if(pk.classList.contains('open'))pRender()})}
 function pClose(){pk.classList.remove('open');pk.setAttribute('aria-hidden','true');clearTimeout(gt);gseq++}
 function setCity(c){
  try{localStorage.setItem('crimton-city',JSON.stringify({n:c.n,cc:c.cc||'',la:+c.la,lo:+c.lo}))}catch(e){}
  wd=null;pClose();wlab();wbody.innerHTML='<div class="wxc">'+wl('load')+'</div>';wload();
 }
 function pickStatic(cc,n){
  if(cc==='CM')for(var i=0;i<WC.length;i++)if(nrm(WC[i].n)===nrm(n)){setCity(WC[i]);return}
  var key=cc+'|'+n,gc={};try{gc=JSON.parse(localStorage.getItem('crimton-gc')||'{}')||{}}catch(e){}
  if(gc[key]){setCity({n:n,cc:cc,la:gc[key][0],lo:gc[key][1]});return}
  pl.innerHTML='<div class="wxem">'+wl('load')+'</div>';
  function ask(lang,next){fetch('https://geocoding-api.open-meteo.com/v1/search?name='+encodeURIComponent(n)+'&count=5&language='+lang+'&format=json&countryCode='+cc).then(function(x){return x.json()}).then(function(j){
   var r=(j.results||[])[0];if(!r){if(next)next();else{pRender();pl.insertAdjacentHTML('afterbegin','<div class="wxem">'+wt('nf')+'</div>')}return}
   gc[key]=[r.latitude,r.longitude];try{localStorage.setItem('crimton-gc',JSON.stringify(gc))}catch(e){}
   setCity({n:n,cc:cc,la:r.latitude,lo:r.longitude})}).catch(function(){pRender();pl.insertAdjacentHTML('afterbegin','<div class="wxem">'+wl('err')+'</div>')})}
  ask('fr',function(){ask('en')});
 }
 pl.addEventListener('click',function(e){
  var b=e.target.closest?e.target.closest('.wxli'):null;if(!b)return;var t=b.getAttribute('data-t');
  if(t==='cc'){pcc=b.getAttribute('data-cc');pq.value='';pRender();pk.scrollTop=0}
  else if(t==='city')pickStatic(b.getAttribute('data-cc'),b.getAttribute('data-n'));
  else if(t==='g'){var r=GR[+b.getAttribute('data-i')];if(r)setCity({n:r.name,cc:r.country_code,la:r.latitude,lo:r.longitude})}
 });
 var pqt=null;pq.addEventListener('input',function(){clearTimeout(pqt);pqt=setTimeout(pRender,120)});
 wcb.addEventListener('click',pOpen);
 $('#wxkx').addEventListener('click',pClose);
 $('#wxkb').addEventListener('click',function(){if(pcc){pcc=null;pq.value='';pRender();pk.scrollTop=0}else pClose()});
 wlab();
 function wOpen(){if(!wd){wbody.innerHTML='<div class="wxc">'+wl('load')+'</div>';wload()}wopen=true;wp.classList.add('open');wp.setAttribute('aria-hidden','false');b.classList.add('lock','wxo');b.classList.remove('nb')}
 function wClose(){pClose();wopen=false;wp.classList.remove('open');wp.setAttribute('aria-hidden','true');b.classList.remove('lock','wxo')}
 var wdrag=false,wpos=null;
 try{wpos=JSON.parse(localStorage.getItem('crimton-wxpos')||'null')}catch(e){}
 wplace=function(){
  if(!wpos)return;var W=window.innerWidth,Hh=window.innerHeight,bw=wb.offsetWidth,bh=wb.offsetHeight;
  var x=Math.min(1,Math.max(0,wpos.x))*Math.max(0,W-bw-16)+8,y=Math.min(1,Math.max(0,wpos.y))*Math.max(0,Hh-bh-16)+8;
  wb.style.left=x+'px';wb.style.top=y+'px';wb.style.right='auto';wb.style.bottom='auto';wb.classList.add('moved');
 };
 (function(){
  var sx,sy,ox,oy,id=null,moved=false;
  wb.addEventListener('pointerdown',function(e){id=e.pointerId;var r=wb.getBoundingClientRect();sx=e.clientX;sy=e.clientY;ox=r.left;oy=r.top;moved=false;try{wb.setPointerCapture(id)}catch(x){}});
  wb.addEventListener('pointermove',function(e){
   if(id!==e.pointerId)return;var dx=e.clientX-sx,dy=e.clientY-sy;
   if(!moved&&Math.abs(dx)+Math.abs(dy)<8)return;
   moved=true;wdrag=true;
   var W=window.innerWidth,Hh=window.innerHeight,bw=wb.offsetWidth,bh=wb.offsetHeight;
   var x=Math.max(8,Math.min(W-bw-8,ox+dx)),y=Math.max(8,Math.min(Hh-bh-8,oy+dy));
   wb.style.left=x+'px';wb.style.top=y+'px';wb.style.right='auto';wb.style.bottom='auto';wb.classList.add('moved');
   wpos={x:(x-8)/Math.max(1,W-bw-16),y:(y-8)/Math.max(1,Hh-bh-16)};
  });
  function end(e){if(id!==e.pointerId)return;id=null;if(moved){try{localStorage.setItem('crimton-wxpos',JSON.stringify(wpos))}catch(x){}setTimeout(function(){wdrag=false},80)}}
  wb.addEventListener('pointerup',end);wb.addEventListener('pointercancel',end);
 })();
 window.addEventListener('resize',function(){wplace()});
 wb.addEventListener('click',function(){if(!wdrag)wOpen()});
 $$('[data-wxcard]').forEach(function(x){x.addEventListener('click',wOpen)});
 $$('[data-wx-open]').forEach(function(x){x.addEventListener('click',function(){closeD(false);setTimeout(wOpen,250)})});
 $('#wxx').addEventListener('click',wClose);
 $$('.menu a.it',dr||d).forEach(function(x){x.addEventListener('click',function(){if(wopen)wClose()})});
 $$('[data-home]').forEach(function(x){x.addEventListener('click',function(){if(wopen)wClose()})});
 d.addEventListener('keydown',function(e){if(e.key==='Escape'){if(pk.classList.contains('open'))pClose();else if(wopen)wClose()}});
 function geoIp(){
  var ch='',au='';try{ch=localStorage.getItem('crimton-city')||'';au=localStorage.getItem('crimton-city-auto')||'';if(sessionStorage.getItem('crimton-geo-try'))return;sessionStorage.setItem('crimton-geo-try','1')}catch(e){}
  if(ch)return;
  function ok(c){if(!c||!c.n||isNaN(+c.la)||isNaN(+c.lo))return false;
   try{localStorage.setItem('crimton-city-auto',JSON.stringify({n:c.n,cc:(c.cc||'').toUpperCase(),la:+c.la,lo:+c.lo}))}catch(e){}
   wd=null;wlab();wload();return true}
  function a(){return fetch('https://ipwho.is/?fields=success,city,latitude,longitude,country_code').then(function(x){return x.json()}).then(function(j){if(!j||!j.success||!ok({n:j.city,cc:j.country_code,la:j.latitude,lo:j.longitude}))throw 0})}
  function bk(){return fetch('https://ipapi.co/json/').then(function(x){return x.json()}).then(function(j){if(!ok({n:j.city,cc:j.country_code,la:j.latitude,lo:j.longitude}))throw 0})}
  a().catch(function(){return bk()}).catch(function(){});
 }
 geoIp();
 setTimeout(wload,1200);
}
// marchés : cryptos et or (CoinGecko), taux de change (ExchangeRate-API) ; fiche détaillée au toucher
var mk=$('[data-mk]');
if(mk){
 var MC=[['bitcoin','BTC','Bitcoin','#F7931A'],['ethereum','ETH','Ethereum','#627EEA'],['solana','SOL','Solana','#8B5CF6'],['binancecoin','BNB','BNB','#D69E00'],['ripple','XRP','XRP','#3B82C4'],['pax-gold','XAU','','#C99A1B']];
 var MT={fr:{upd:'Mis à jour à ',h24:'24 h',d7:'7 j',d30:'30 j',d90:'90 j',err:'Données indisponibles pour le moment.',gold:'Or (once)',hi:'Plus haut',lo:'Plus bas',fx:'Taux de change',close:'Fermer',loc:'fr-FR'},
  en:{upd:'Updated at ',h24:'24 h',d7:'7 d',d30:'30 d',d90:'90 d',err:'Data unavailable right now.',gold:'Gold (ounce)',hi:'High',lo:'Low',fx:'Exchange rates',close:'Close',loc:'en-US'}};
 function mt(k){return MT[LANG][k]}
 var mcur='USD',fx=null,rows=null,tm=0,mkr=$('#mkr'),mkx=$('#mkx'),mku=$('#mku'),cbs=$$('[data-cur]',mk),cache={};
 try{var c0=localStorage.getItem('crimton-cur');if(c0==='EUR'||c0==='XAF'||c0==='USD')mcur=c0}catch(e){}
 function rate(){return mcur==='USD'?1:(fx&&fx[mcur])||1}
 function money(v,raw){v=raw?v:v*rate();var mx=mcur==='XAF'?0:(v>=1000?0:v>=1?2:4);
  try{return new Intl.NumberFormat(mt('loc'),{style:'currency',currencyDisplay:'narrowSymbol',currency:mcur,maximumFractionDigits:mx,minimumFractionDigits:0}).format(v)}catch(e){return v.toFixed(mx)+' '+mcur}}
 function pct(v){return (v>=0?'+':'−')+Math.abs(v).toFixed(2).replace('.',LANG==='en'?'.':',')+' %'}
 function mname(m){return m[2]||mt('gold')}
 function spark(a,id){
  var n=a.length,st=Math.max(1,Math.floor(n/56)),p=[],i;for(i=0;i<n;i+=st)p.push(a[i]);p.push(a[n-1]);
  var mn=Math.min.apply(null,p),mx=Math.max.apply(null,p),rg=(mx-mn)||1;
  var l=p.map(function(v,k){return (k?'L':'M')+(k/(p.length-1)*100).toFixed(1)+' '+(33-(v-mn)/rg*29).toFixed(1)}).join('');
  return '<svg class="mkspk" viewBox="0 0 100 38" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="mg'+id+'" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="currentColor" stop-opacity=".3"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs><path d="'+l+'L100 38L0 38Z" fill="url(#mg'+id+')" stroke="none"/><path class="mkln" d="'+l+'" pathLength="1"/></svg>';
 }
 function find(id){for(var i=0;i<(rows||[]).length;i++)if(rows[i].id===id)return rows[i]}
 function mkRender(){
  cbs.forEach(function(x){var c=x.getAttribute('data-cur');x.classList.toggle('on',c===mcur);x.hidden=c!=='USD'&&!(fx&&fx[c])});
  if(mku&&tm){var t=new Date(tm);mku.textContent=mt('upd')+two(t.getHours())+':'+two(t.getMinutes())}
  if(!rows){mkr.innerHTML='<div class="mkerr">'+mt('err')+'</div>';mkx.innerHTML='';return}
  var h='';
  MC.forEach(function(m,i){var r=find(m[0]);if(!r)return;var ch=r.price_change_percentage_24h||0,up=ch>=0,s=r.sparkline_in_7d&&r.sparkline_in_7d.price;var pr=money(r.current_price);
   h+='<button type="button" class="mkc2 '+(up?'mkup':'mkdn')+'" data-id="'+m[0]+'" style="animation-delay:'+(i*60)+'ms"><span class="mkt"><i class="mkbdg" style="background:'+m[3]+'">'+m[1].slice(0,3)+'</i><b>'+esc2(mname(m))+'</b></span>'
    +'<span class="mkp'+(pr.length>11?' sm':'')+'">'+pr+'</span><span class="mkchg">'+(up?'▲ ':'▼ ')+pct(ch).slice(1)+'</span>'+(s&&s.length>3?spark(s,i):'')+'</button>'});
  mkr.innerHTML=h||'<div class="mkerr">'+mt('err')+'</div>';
  if(fx&&fx.XAF){
   var u=fx.XAF,t2=[['EUR',u/fx.EUR],['USD',u],['GBP',u/fx.GBP]],g='';
   t2.forEach(function(q){if(isFinite(q[1]))g+='<div class="mkf"><span>1 '+q[0]+'</span><b>'+q[1].toFixed(2).replace('.',LANG==='en'?'.':',')+' <small>FCFA</small></b></div>'});
   mkx.innerHTML=g?'<div class="mkft">'+mt('fx')+' · FCFA</div><div class="mkg">'+g+'</div>':'';
  }else mkx.innerHTML='';
  if(spSet&&rows){
   var cs='',ids=[['bitcoin','BTC'],['ethereum','ETH'],['solana','SOL'],['pax-gold',LANG==='en'?'GOLD':'OR']];
   ids.forEach(function(q,i){var r=find(q[0]);if(!r)return;var ch=r.price_change_percentage_24h||0,up=ch>=0,sp7=r.sparkline_in_7d&&r.sparkline_in_7d.price;
    cs+='<div class="scmc '+(up?'u':'dw')+'"><span>'+q[1]+'</span><b>'+money(r.current_price)+'</b><em class="'+(up?'u':'dw')+'">'+(up?'▲ ':'▼ ')+pct(ch).slice(1)+'</em>'+(sp7&&sp7.length>3?spark(sp7,'s'+i):'')+'</div>'});
   if(fx&&fx.XAF){[['EUR',fx.XAF/fx.EUR],['USD',fx.XAF]].forEach(function(q){cs+='<div class="scmc"><span>1 '+q[0]+'</span><b>'+q[1].toFixed(2).replace('.',LANG==='en'?'.':',')+' <small style="font-size:11px">FCFA</small></b></div>'})}
   if(cs)spSet('mk','<div class="sl2" data-x="mk"><a class="sc scm" href="/rubrique/economie/"><div class="scmb"><span class="chip">'+(LANG==='en'?'Markets':'Marchés')+'</span><div class="scmg">'+cs+'</div></div></a></div>');
  }
  if(sh&&sh.classList.contains('open'))shDraw();
 }
 mkR=mkRender;
 function jget(u){return fetch(u).then(function(x){if(!x.ok)throw 0;return x.json()})}
 function mkLoad(){
  var c=null;try{c=JSON.parse(sessionStorage.getItem('crimton-mk')||'null')}catch(e){}
  if(c&&c.rows&&Date.now()-c.t<18e4){rows=c.rows;fx=c.fx;tm=c.t;mkRender();return}
  var ids=MC.map(function(m){return m[0]}).join(',');
  Promise.all([jget('https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&ids='+ids+'&order=market_cap_desc&sparkline=true&price_change_percentage=24h').catch(function(){return null}),
   jget('https://open.er-api.com/v6/latest/USD').catch(function(){return null})]).then(function(r){
   if(r[0]&&r[0].length)rows=r[0];
   if(r[1]&&r[1].rates&&r[1].rates.XAF)fx={EUR:r[1].rates.EUR,XAF:r[1].rates.XAF,GBP:r[1].rates.GBP};
   if(mcur!=='USD'&&!(fx&&fx[mcur]))mcur='USD';
   tm=Date.now();if(rows)try{sessionStorage.setItem('crimton-mk',JSON.stringify({t:tm,rows:rows,fx:fx}))}catch(e){}
   mkRender();
  });
 }
 cbs.forEach(function(x){x.addEventListener('click',function(){mcur=x.getAttribute('data-cur');try{localStorage.setItem('crimton-cur',mcur)}catch(e){}mkRender()})});
 // fiche détaillée
 var sh=null,shId=null,shDays=7,shS=null,ELs={};
 function shMake(){
  if(sh)return;sh=d.createElement('div');sh.className='mks';sh.setAttribute('role','dialog');sh.setAttribute('aria-modal','true');sh.setAttribute('aria-hidden','true');
  sh.innerHTML='<div class="mksb"><div class="mkgrip"></div><button type="button" class="mkx2">×</button><div class="mkst"></div><div class="mkbig"></div><div class="mkch"></div>'
   +'<div class="mkpl"><svg viewBox="0 0 320 180" preserveAspectRatio="none"></svg><div class="mkcur"></div><div class="mkdot"></div><div class="mktip"></div></div><div class="mkhl"></div><div class="mkper"></div></div>';
  b.appendChild(sh);
  ['mksb','mkst','mkbig','mkch','mkpl','mkcur','mkdot','mktip','mkhl','mkper','mkx2'].forEach(function(k){ELs[k]=$('.'+k,sh)});
  ELs.svg=$('svg',ELs.mkpl);
  sh.addEventListener('click',function(e){if(e.target===sh)shClose()});
  ELs.mkx2.addEventListener('click',shClose);
  d.addEventListener('keydown',function(e){if(e.key==='Escape'&&sh.classList.contains('open'))shClose()});
  var pl=ELs.mkpl;
  function scrub(e){if(!shS)return;var r=pl.getBoundingClientRect(),f=Math.max(0,Math.min(1,(e.clientX-r.left)/r.width)),i=Math.round(f*(shS.length-1)),p=shS[i];
   var yy=ELs.sc?(1-(p[1]-ELs.sc.mn)/ELs.sc.rg):0,y=ELs.sc.top+yy*(ELs.sc.h);
   ELs.mkcur.style.display=ELs.mkdot.style.display=ELs.mktip.style.display='block';
   var lx=i/(shS.length-1)*100;ELs.mkcur.style.left=lx+'%';ELs.mkdot.style.left=lx+'%';ELs.mkdot.style.top=(y/180*100)+'%';
   ELs.mktip.style.left=Math.max(20,Math.min(80,lx))+'%';
   var dt=new Date(p[0]),ds=shDays<=7?dt.toLocaleString(mt('loc'),{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):dt.toLocaleDateString(mt('loc'),{day:'numeric',month:'short',year:'numeric'});
   ELs.mktip.innerHTML='<b>'+money(p[1])+'</b> · '+ds}
  function off(){ELs.mkcur.style.display=ELs.mkdot.style.display=ELs.mktip.style.display='none'}
  pl.addEventListener('pointerdown',scrub);pl.addEventListener('pointermove',scrub);pl.addEventListener('pointerup',off);pl.addEventListener('pointerleave',off);pl.addEventListener('pointercancel',off);
 }
 function shOpen(id){shMake();shId=id;shDays=7;sh.classList.add('open');sh.setAttribute('aria-hidden','false');b.classList.add('lock');shLoad()}
 function shClose(){if(!sh)return;sh.classList.remove('open');sh.setAttribute('aria-hidden','true');if(!(typeof wopen!=='undefined'&&wopen)&&!b.classList.contains('open'))b.classList.remove('lock')}
 function shLoad(){
  var r=find(shId),m=MC.filter(function(x){return x[0]===shId})[0];if(!r||!m)return;
  var key=shId+':'+shDays;
  if(cache[key]){shS=cache[key];shDraw();return}
  if(shDays===7&&r.sparkline_in_7d&&r.sparkline_in_7d.price){var a=r.sparkline_in_7d.price,n=a.length,now=Date.now();cache[key]=a.map(function(v,i){return [now-(n-1-i)*36e5,v]});shS=cache[key];shDraw();return}
  shS=null;shDraw();
  jget('https://api.coingecko.com/api/v3/coins/'+shId+'/market_chart?vs_currency=usd&days='+shDays).then(function(j){
   var p=(j.prices||[]);if(p.length>3){cache[key]=p;if(key===shId+':'+shDays){shS=p;shDraw()}}else throw 0
  }).catch(function(){if(key===shId+':'+shDays){ELs.mkpl.innerHTML='<div class="mkerr">'+mt('err')+'</div>'}});
 }
 function shDraw(){
  var r=find(shId),m=MC.filter(function(x){return x[0]===shId})[0];if(!r||!m||!sh)return;
  ELs.mkst.innerHTML='<i class="mkbdg" style="background:'+m[3]+'">'+m[1].slice(0,3)+'</i><span>'+esc2(mname(m))+'</span>';
  ELs.mkbig.textContent=money(r.current_price);
  var per=[[1,'h24'],[7,'d7'],[30,'d30'],[90,'d90']];
  ELs.mkper.innerHTML=per.map(function(q){return '<button type="button" data-d="'+q[0]+'"'+(q[0]===shDays?' class="on"':'')+'>'+mt(q[1])+'</button>'}).join('');
  $$('button',ELs.mkper).forEach(function(x){x.addEventListener('click',function(){shDays=+x.getAttribute('data-d');shLoad()})});
  var pl=ELs.mkpl;
  if(!shS){ELs.mkch.textContent='';ELs.mkhl.innerHTML='';ELs.svg.innerHTML='';ELs.sc=null;pl.classList.add('ld');return}
  pl.classList.remove('ld');
  if(!pl.contains(ELs.svg)){pl.innerHTML='<svg viewBox="0 0 320 180" preserveAspectRatio="none"></svg><div class="mkcur"></div><div class="mkdot"></div><div class="mktip"></div>';ELs.svg=$('svg',pl);ELs.mkcur=$('.mkcur',pl);ELs.mkdot=$('.mkdot',pl);ELs.mktip=$('.mktip',pl)}
  var v=shS.map(function(p){return p[1]}),mn=Math.min.apply(null,v),mx=Math.max.apply(null,v),rg=(mx-mn)||1,top=12,hh=150;
  ELs.sc={mn:mn,rg:rg,top:top,h:hh};
  var up=v[v.length-1]>=v[0],chg=(v[v.length-1]-v[0])/v[0]*100;
  pl.style.color=up?'var(--up)':'var(--dn)';
  ELs.mkch.innerHTML='<span class="'+(up?'mkgu':'mkgd')+'">'+(up?'▲ ':'▼ ')+pct(chg).slice(1)+'</span>';
  var st=Math.max(1,Math.floor(v.length/160)),pts=[];for(var i=0;i<v.length;i+=st)pts.push([i,v[i]]);pts.push([v.length-1,v[v.length-1]]);
  var l=pts.map(function(q,k){return (k?'L':'M')+(q[0]/(v.length-1)*320).toFixed(1)+' '+(top+(1-(q[1]-mn)/rg)*hh).toFixed(1)}).join('');
  ELs.svg.innerHTML='<defs><linearGradient id="mgb" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="currentColor" stop-opacity=".3"/><stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs><path d="'+l+'L320 180L0 180Z" fill="url(#mgb)" stroke="none"/><path class="mkln" d="'+l+'" pathLength="1"/>';
  ELs.mkhl.innerHTML='<span>'+mt('lo')+' <b>'+money(mn)+'</b></span><span>'+mt('hi')+' <b>'+money(mx)+'</b></span>';
 }
 mkr.addEventListener('click',function(e){var c=e.target.closest?e.target.closest('.mkc2'):null;if(c)shOpen(c.getAttribute('data-id'))});
 mkLoad();
 setInterval(function(){if(!d.hidden&&(typeof wopen==='undefined'||!wopen)&&Date.now()-tm>18e4){try{sessionStorage.removeItem('crimton-mk')}catch(e){}mkLoad()}},60000);
}
// football : matchs, classements, buteurs (football-data.org, via /assets/sport.json) + diapo du carrousel
var fbBox=$('[data-sp]'),fbK=$('#spkb');
if(fbBox||fbK){(function(){
 var FD=null,comp='ALL',tab='m',body=fbBox&&$('#spb',fbBox),chips=fbBox&&$('#spc',fbBox),tbs=fbBox?$$('.spt button',fbBox):[];
 var FT={fr:{lv:'EN DIRECT',ht:'Mi-temps',ft:'Terminé',pp:'Reporté',today:"Aujourd'hui",tom:'Demain',yest:'Hier',all:'Tout',none:'Aucun match pour le moment.',pl:'J',gd:'+/-',pts:'Pts',ast:'passes',err:'Données indisponibles pour le moment.',loc:'fr-FR',fb:'Football'},
  en:{lv:'LIVE',ht:'Half-time',ft:'Full time',pp:'Postponed',today:'Today',tom:'Tomorrow',yest:'Yesterday',all:'All',none:'No matches right now.',pl:'P',gd:'GD',pts:'Pts',ast:'assists',err:'Data unavailable right now.',loc:'en-GB',fb:'Football'}};
 function ft(k){return FT[LANG][k]}
 function live(s){return s==='IN_PLAY'||s==='PAUSED'||s==='LIVE'}
 function done(s){return s==='FINISHED'||s==='AWARDED'}
 function cname(c){var a=(FD&&FD.comps)||[];for(var i=0;i<a.length;i++)if(a[i].c===c)return LANG==='en'&&a[i].e?a[i].e:a[i].n;return c}
 function bdg(t,c){var tl='<b>'+esc2((t||'?').slice(0,3))+'</b>';return c?'<i class="fbb cr">'+tl+'<img src="/'+esc2(c)+'" alt="" loading="lazy" onload="this.classList.add(\'ok\')" onerror="this.parentNode.classList.remove(\'cr\');this.remove()"></i>':'<i class="fbb">'+tl+'</i>'}
 function key(dt){return dt.getFullYear()+'-'+two(dt.getMonth()+1)+'-'+two(dt.getDate())}
 function dayLabel(k){
  var n=new Date(),t0=key(n),y=new Date(n.getTime()-864e5),t1=new Date(n.getTime()+864e5);
  if(k===t0)return ft('today');if(k===key(t1))return ft('tom');if(k===key(y))return ft('yest');
  var x=new Date(k+'T12:00:00').toLocaleDateString(ft('loc'),{weekday:'long',day:'numeric',month:'long'});return x.charAt(0).toUpperCase()+x.slice(1);
 }
 function row(m,showC){
  var dt=new Date(m.d),lv=live(m.s),fn=done(m.s),has=m.sh!=null&&m.sa!=null,st='';
  var mid=(lv||fn)&&has?'<b class="fbs">'+m.sh+' – '+m.sa+'</b>':'<b class="fbs t">'+two(dt.getHours())+':'+two(dt.getMinutes())+'</b>';
  if(lv)st='<span class="fbl">'+(m.s==='PAUSED'?ft('ht'):ft('lv'))+'</span>';else if(fn)st='<small>'+ft('ft')+'</small>';else if(m.s==='POSTPONED'||m.s==='CANCELLED'||m.s==='SUSPENDED')st='<small>'+ft('pp')+'</small>';
  return '<div class="fbm'+(lv?' lv':'')+'">'+(showC?'<div class="fbc">'+esc2(cname(m.c))+'</div>':'')+'<div class="fbrw"><div class="fbt h"><span>'+esc2(m.h[0])+'</span>'+bdg(m.h[1],m.h[2])+'</div><div class="fbmid">'+mid+st+'</div><div class="fbt a">'+bdg(m.a[1],m.a[2])+'<span>'+esc2(m.a[0])+'</span></div></div></div>';
 }
 function rMatches(){
  var L=((FD&&FD.matches)||[]).filter(function(m){return comp==='ALL'||m.c===comp});
  if(!L.length)return '<div class="mkerr">'+ft('none')+'</div>';
  var by={},ks=[],tk=key(new Date());
  L.forEach(function(m){var k=key(new Date(m.d));if(!by[k]){by[k]=[];ks.push(k)}by[k].push(m)});
  var fut=ks.filter(function(k){return k>tk}).sort(),past=ks.filter(function(k){return k<tk}).sort().reverse(),ord=[];
  if(by[tk])ord.push(tk);ord=ord.concat(fut,past);
  var h='';var lvAll=L.filter(function(m){return live(m.s)});
  if(lvAll.length){h+='<div class="fbd"><span class="fbl">'+ft('lv')+'</span></div>'+lvAll.map(function(m){return row(m,comp==='ALL')}).join('')}
  ord.forEach(function(k){var arr=by[k].filter(function(m){return !live(m.s)||false}).sort(function(a,b){return a.d<b.d?-1:1});
   if(!arr.length)return;h+='<div class="fbd">'+esc2(dayLabel(k))+'</div>'+arr.map(function(m){return row(m,comp==='ALL')}).join('')});
  return h;
 }
 function cur(){return comp==='ALL'?((FD.comps[0]||{}).c):comp}
 function rTable(){
  var c=cur(),T=(FD.tables||{})[c]||[];if(!T.length)return '<div class="mkerr">'+ft('none')+'</div>';
  var cl=c==='CL',n=T.length,h='<div class="fbr fbh"><span></span><span>'+esc2(cname(c))+'</span><span>'+ft('pl')+'</span><span>'+ft('gd')+'</span><span>'+ft('pts')+'</span></div>';
  T.forEach(function(r){var z=cl?(r.p<=8?' z1':r.p<=24?' z2':''):(r.p<=4?' z1':r.p>n-3?' z3':'');
   h+='<div class="fbr'+z+'"><span class="fbp">'+r.p+'</span><span class="fbn">'+bdg(r.t,r.c)+'<em>'+esc2(r.n)+'</em></span><span>'+r.pl+'</span><span>'+(r.gd>0?'+':'')+r.gd+'</span><b>'+r.pts+'</b></div>'});
  return h;
 }
 function rScorers(){
  var c=cur(),S=(FD.scorers||{})[c]||[];if(!S.length)return '<div class="mkerr">'+ft('none')+'</div>';
  return S.map(function(s,i){return '<div class="fbr fbsc"><span class="fbp">'+(i+1)+'</span><span class="fbn">'+bdg(s.t,s.c)+'<em>'+esc2(s.n)+'<small>'+esc2(s.tn||s.t)+(s.a?' · '+s.a+' '+ft('ast'):'')+'</small></em></span><b>'+s.g+'</b></div>'}).join('');
 }

 function pickM(nmax){
  var now=Date.now(),L=((FD&&FD.matches)||[]).slice(),tk=key(new Date()),pick=[];
  function add(a){a.forEach(function(m){if(pick.length<nmax&&pick.indexOf(m)<0)pick.push(m)})}
  add(L.filter(function(m){return live(m.s)}));
  add(L.filter(function(m){return !live(m.s)&&key(new Date(m.d))===tk}).sort(function(a,b){return a.d<b.d?-1:1}));
  add(L.filter(function(m){return !done(m.s)&&!live(m.s)&&new Date(m.d).getTime()>now}).sort(function(a,b){return a.d<b.d?-1:1}));
  add(L.filter(function(m){return done(m.s)}).sort(function(a,b){return a.d<b.d?1:-1}));
  return pick;
 }
 function rK(){if(!fbK||!FD)return;var p=pickM(2);fbK.innerHTML=p.length?p.map(function(m){return row(m,true)}).join(''):'<div class="mkerr">'+ft('none')+'</div>'}
 function render(){
  rK();if(!fbBox)return;
  if(!FD){body.innerHTML='<div class="mkerr">'+ft('err')+'</div>';return}
  chips.innerHTML=(tab==='m'?'<button type="button" data-c="ALL" class="'+(comp==='ALL'?'on':'')+'">'+ft('all')+'</button>':'')+FD.comps.map(function(x){var on=(tab==='m'?comp===x.c:cur()===x.c);return '<button type="button" data-c="'+x.c+'" class="'+(on?'on':'')+'">'+esc2(LANG==='en'&&x.e?x.e:x.n)+'</button>'}).join('');
  tbs.forEach(function(x){x.classList.toggle('on',x.getAttribute('data-t')===tab)});
  body.innerHTML=tab==='m'?rMatches():tab==='c'?rTable():rScorers();
  var a=$('button.on',chips);if(a&&chips.scrollTo)chips.scrollTo({left:a.offsetLeft-16,behavior:'auto'});
 }
 fbR=function(){render();slide()};
 if(fbBox)chips.addEventListener('click',function(e){var x=e.target.closest?e.target.closest('button'):null;if(!x)return;comp=x.getAttribute('data-c');render()});
 tbs.forEach(function(x){x.addEventListener('click',function(){tab=x.getAttribute('data-t');if(tab!=='m'&&comp==='ALL')comp=FD&&FD.comps[0]?FD.comps[0].c:'ALL';render()})});
 function slide(){
  if(!spSet||!FD)return;
  var pick=pickM(4);
  if(!pick.length)return;
  var anyLv=pick.some(function(m){return live(m.s)});
  var h=pick.map(function(m){var lv=live(m.s),has=m.sh!=null&&m.sa!=null,dt=new Date(m.d),sc=(lv||done(m.s))&&has?m.sh+' – '+m.sa:two(dt.getHours())+':'+two(dt.getMinutes());
   return '<div class="scmc fbs2'+(lv?' lv':'')+'"><span>'+esc2(cname(m.c))+(lv?' · '+ft('lv'):'')+'</span><div class="fbrw"><div class="fbt h"><span>'+esc2(m.h[0])+'</span>'+bdg(m.h[1],m.h[2])+'</div><b class="fbs">'+sc+'</b><div class="fbt a">'+bdg(m.a[1],m.a[2])+'<span>'+esc2(m.a[0])+'</span></div></div></div>'}).join('');
  spSet('fb','<div class="sl2" data-x="fb"><a class="sc scm scf" href="/football/"><div class="scmb"><span class="chip">'+(anyLv?'<i class="fbdot"></i>':'')+ft('fb')+'</span><div class="scmg fbls">'+h+'</div></div></a></div>');
 }
 function load(){
  fetch('/assets/sport.json?t='+Math.floor(Date.now()/3e5)).then(function(x){if(!x.ok)throw 0;return x.json()}).then(function(j){FD=j;render();slide()}).catch(function(){if(fbBox)fbBox.hidden=true;var k=$('[data-spk]');if(k)k.hidden=true});
 }
 load();
 setInterval(function(){if(!d.hidden)load()},3e5);
})()}
// albums : défilement de côté, points et compteur
$$('[data-car]').forEach(function(c){
 var t=$('.trk',c),ds=$$('.dt',c),n=ds.length,ct=$('.cnt2',c),pv=$('.pv',c),nx=$('.nx',c);
 function cur(){return Math.max(0,Math.min(n-1,Math.round(t.scrollLeft/t.clientWidth)))}
 function upd(){var i=cur();ds.forEach(function(x,k){x.classList.toggle('on',k===i)});if(ct)ct.textContent=(i+1)+'/'+n;
  if(pv)pv.classList.toggle('off',i===0);if(nx)nx.classList.toggle('off',i===n-1)}
 function go(i){t.scrollTo({left:Math.max(0,Math.min(n-1,i))*t.clientWidth,behavior:'smooth'})}
 var tk=false;t.addEventListener('scroll',function(){if(!tk){tk=true;requestAnimationFrame(function(){tk=false;upd()})}},{passive:true});
 ds.forEach(function(x,k){x.addEventListener('click',function(){go(k)})});
 if(pv)pv.addEventListener('click',function(){go(cur()-1)});if(nx)nx.addEventListener('click',function(){go(cur()+1)});
 t.addEventListener('keydown',function(e){if(e.key==='ArrowRight'){e.preventDefault();go(cur()+1)}else if(e.key==='ArrowLeft'){e.preventDefault();go(cur()-1)}});
 upd();
});
})();
'''

THEME_BOOT = "document.documentElement.classList.add('js');try{var t=localStorage.getItem('crimton-theme');if(t==='dark'||t==='light')document.documentElement.setAttribute('data-theme',t);if(localStorage.getItem('crimton-lang')==='en')document.documentElement.lang='en';var m=location.search.match(/[?&]lang=(en|fr)\\b/);if(m){document.documentElement.lang=m[1];localStorage.setItem('crimton-lang',m[1])}}catch(e){}"


# ----------------------------------------------------------------------------
# Construction des pages
# ----------------------------------------------------------------------------
class Site:
    def __init__(self, config, posts):
        self.c = config
        self.url = config["site_url"].rstrip("/")
        self.cats = config["categories"]
        self.cat_by_slug = {c["slug"]: c for c in self.cats}
        self.default = config.get("default_category", self.cats[0]["slug"])
        self.per = int(config.get("posts_per_page", 20))
        self.posts = []
        for p in sorted(posts, key=lambda p: p["date"], reverse=True):
            info = parse_bilingual(p["raw"], self.cats, self.default)
            if info["category"] not in self.cat_by_slug:
                info["category"] = self.default
            q = dict(p)
            q.update(info)
            q["yt"] = yt_id(split_raw(p["raw"])[0])
            if q["yt"]:
                pat = r'<p>\s*<a [^>]*href="[^"]*(?:youtube\.com|youtu\.be)[^"]*"[^>]*>[^<]*</a>\s*</p>\s*'
                q["body_html"] = re.sub(pat, "", q["body_html"])
                q["body_html_en"] = re.sub(pat, "", q["body_html_en"])
            self.posts.append(q)
        self.sport = load_json(DATA / "sport.json", None)
        self.version = hashlib.md5((CSS + JS).encode()).hexdigest()[:8]

    # -- briques HTML
    def cat_name(self, slug):
        return self.cat_by_slug.get(slug, {}).get("name", "")

    def cat_en(self, slug):
        c = self.cat_by_slug.get(slug, {})
        return c.get("name_en") or EN_CAT.get(slug) or c.get("name", "")

    def cat_L(self, slug):
        return L(esc(self.cat_name(slug)), esc(self.cat_en(slug)))

    def aa(self, p):
        return ea(p["title"], p["title_en"])

    def abs(self, path):
        return self.url + path

    def post_path(self, p):
        return "/p/%s/" % p["slug"]

    def time_tag(self, p, absolute=False):
        d = dt.datetime.strptime(p["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).astimezone(TZ_FALLBACK)
        mois = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
        txt = "%d %s %d" % (d.day, mois[d.month - 1], d.year)
        if absolute:
            txt += " · %02d:%02d" % (d.hour, d.minute)
        return '<time datetime="%s"%s>%s</time>' % (p["date"], " data-abs" if absolute else "", txt)

    def img_html(self, p, thumb=False, eager=False):
        if p.get("image"):
            return '<img src="/%s" alt="" width="%d" height="%d" decoding="async"%s onload="this.classList.add(\'ok\')">' % (
                esc(p["image"]), 112 if thumb else 800, 84 if thumb else 800, "" if eager else ' loading="lazy"')
        return ""

    def ratio(self, image):
        """Style de format d'une photo : son format d'origine (limité entre 9:16 et 1,91:1)."""
        sz = img_size(ROOT / image) if image else None
        if not sz or not sz[0] or not sz[1]:
            return ""
        r = min(1.91, max(0.5625, sz[0] / sz[1]))
        return ' style="aspect-ratio:%.4f"' % r

    def badge(self, p):
        n = len(p.get("more", []))
        play = '<span class="pl">%s</span>' % svg('<path d="M8 5v14l11-7z"/>') if p.get("yt") else ""
        return play + ('<span class="cnt">+%d</span>' % n if n else "")

    def like_btn(self, p, big=False):
        return ('<button type="button" class="lk%s" data-like="%s" aria-pressed="false"%s>%s<span class="n"></span></button>'
                % (" big" if big else "", esc(p["slug"]), ea("J'aime", "Like"), icon("heart")))

    def hero(self, p, eager=True):
        cls = "img" + ("" if p.get("image") else " noimg")
        return ('<article class="hero"><a class="st" href="%s"%s></a><div class="%s"%s>%s</div>'
                '<div class="meta"><span class="rub">%s</span><span>·</span>%s<span class="sp"></span>%s</div>'
                '<div class="ttl">%s</div><div class="exc">%s</div></article>') % (
            self.post_path(p), self.aa(p), cls, self.ratio(p.get("image")), self.img_html(p, eager=eager) + self.badge(p),
            self.cat_L(p["category"]), self.time_tag(p), self.like_btn(p), L(p["title_html"], p["title_html_en"]),
            L(esc(p["excerpt"]), esc(p["excerpt_en"])))

    def row(self, p):
        cls = "thumb" + ("" if p.get("image") else " noimg")
        return ('<article class="row"><a class="st" href="%s"%s></a><div class="t"><div class="meta"><span class="rub">%s</span><span>·</span>%s<span class="sp"></span>%s</div>'
                '<div class="ttl">%s</div></div><div class="%s">%s</div></article>') % (
            self.post_path(p), self.aa(p), self.cat_L(p["category"]), self.time_tag(p), self.like_btn(p), L(p["title_html"], p["title_html_en"]), cls,
            self.img_html(p, thumb=True) + self.badge(p))

    def name_en(self, slug):
        return "General" if slug == "general" else self.cat_en(slug)

    def tab_items(self):
        return [("/", "Général", "general")] + [("/rubrique/%s/" % c["slug"], c["name"], c["slug"]) for c in self.cats]

    def tabs(self, active):
        out = []
        for i, (path, name, slug) in enumerate(self.tab_items()):
            on = slug == active
            ttl = ("%s – %s" % (self.c["name"], self.c["tagline"])) if slug == "general" else "%s – %s" % (name, self.c["name"])
            out.append('<a class="tab%s" href="%s" data-i="%d" data-t="%s"%s>%s</a>' % (" on" if on else "", path, i, esc(ttl), ' aria-current="page"' if on else "", L(esc(name), esc(self.name_en(slug)))))
        return '<nav class="tabs"%s><div class="tin">%s<i class="ind"></i></div></nav>' % (ea("Rubriques", "Sections"), "".join(out))

    def contact_blocks(self):
        ct = self.c["contact"]
        mail, tgu = ct["email"], ct["telegram"].lstrip("@")
        ck = esc(IC["check"])
        b = lambda cp, msg, msg_en, fr, en, tgt: (
            '<button class="b2" type="button" data-copy="%s" data-msg="%s" data-msg-en="%s" data-ok=\'%s\'%s>%s</button>'
            % (esc(cp), msg, msg_en, ck, ea(fr, en), icon("copy")))
        return (
            '<div class="cb"><div class="cl">%s E-MAIL</div><div class="cv">%s</div><div class="cbtn">'
            '<a class="b1" href="mailto:%s">%s %s</a>%s</div></div>'
            '<div class="cb"><div class="cl">%s TELEGRAM</div><div class="cv">@%s</div><div class="cbtn">'
            '<a class="b1" href="https://t.me/%s" target="_blank" rel="noopener">%s %s</a>%s</div></div>'
        ) % (icon("mail"), esc(mail), esc(mail), icon("send"), L("Écrire", "Write"),
             b(mail, "Adresse copiée", "Address copied", "Copier l'adresse e-mail", "Copy the e-mail address", None),
             icon("plane"), esc(tgu), esc(tgu), icon("send"), L("Ouvrir", "Open"),
             b("@" + tgu, "Identifiant copié", "Username copied", "Copier l'identifiant Telegram", "Copy the Telegram username", None))

    def gc_code(self):
        c = str((self.c.get("services") or {}).get("goatcounter") or "").strip().lower()
        return c if re.fullmatch(r"[a-z0-9-]{2,40}", c) else ""

    def stats_tag(self):
        c = self.gc_code()
        return ('<script data-goatcounter="https://%s.goatcounter.com/count" async src="https://gc.zgo.at/count.js"></script>' % c) if c else ""

    def wx_on(self):
        return (self.c.get("services") or {}).get("weather") is not False

    def weather_box(self):
        if not self.wx_on():
            return ""
        return ('<button class="wx" id="wxbtn" type="button" hidden%s></button>'
                '<div class="wxp" id="wxp" role="dialog" aria-modal="true" aria-hidden="true"%s><div class="wxin">'
                '<div class="wxtop"><button id="wxcb" class="wxsel" type="button"%s></button><button class="wxx" id="wxx" type="button"%s>%s</button></div>'
                '<div id="wxbody"></div></div></div>'
                '<div class="wxpk" id="wxpk" role="dialog" aria-modal="true" aria-hidden="true"%s><div class="wxin">'
                '<div class="wxtop"><button class="wxx" id="wxkb" type="button"%s>&#8592;</button>'
                '<input id="wxq" class="wxq" type="search" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="%s">'
                '<button class="wxx" id="wxkx" type="button"%s>%s</button></div>'
                '<div id="wxlist" class="wxlist"></div></div></div>'
                ) % (ea("Météo", "Weather"), ea("Météo", "Weather"), ea("Choisir une ville", "Choose a city"),
                     ea("Fermer la météo", "Close weather"), icon("close"),
                     ea("Choisir une ville", "Choose a city"), ea("Retour", "Back"),
                     "Rechercher un pays ou une ville", ea("Fermer", "Close"), icon("close"))

    def mk_on(self):
        return (self.c.get("services") or {}).get("markets") is not False

    def market_box(self):
        if not self.mk_on():
            return ""
        return ('<section class="mk" data-mk><div class="mkh"><div><h2>%s</h2><p class="mku" id="mku"></p></div>'
                '<div class="mkc" role="group"%s><button type="button" data-cur="USD">$</button><button type="button" data-cur="EUR">&euro;</button>'
                '<button type="button" data-cur="XAF">FCFA</button></div></div>'
                '<div class="mkr" id="mkr">%s</div><div class="mkx" id="mkx"></div>'
                '<p class="mkn">%s</p></section>'
                ) % (L("Marchés", "Markets"), ea("Devise", "Currency"), '<div class="mksk"></div>' * 5,
                     L('Cryptos et or : <a href="https://www.coingecko.com/" target="_blank" rel="noopener">CoinGecko</a> · taux : <a href="https://www.exchangerate-api.com" target="_blank" rel="noopener">ExchangeRate-API</a>. Données indicatives, parfois différées. Ceci n\'est pas un conseil d\'investissement.',
                       'Crypto and gold: <a href="https://www.coingecko.com/" target="_blank" rel="noopener">CoinGecko</a> · rates: <a href="https://www.exchangerate-api.com" target="_blank" rel="noopener">ExchangeRate-API</a>. Indicative data, sometimes delayed. This is not investment advice.'))

    def weather_card(self):
        if not self.wx_on():
            return ""
        return '<button class="wxs ld" type="button" data-wxcard%s></button>' % ea("Météo", "Weather")

    def sport_on(self):
        sp = self.sport or {}
        return (self.c.get("services") or {}).get("sport") is not False and bool(sp.get("matches") or sp.get("tables"))

    def sport_box(self):
        if not self.sport_on():
            return ""
        return ('<section class="sp" data-sp><div class="sph"><h2>%s</h2><p class="spu">%s</p></div>'
                '<div class="spc" id="spc"></div>'
                '<div class="spt" role="tablist"><button type="button" data-t="m" class="on">%s</button><button type="button" data-t="c">%s</button><button type="button" data-t="b">%s</button></div>'
                '<div class="spb" id="spb">%s</div>'
                '<p class="mkn">%s</p></section>'
                ) % (L("Football", "Football"),
                     L("Scores et classements, mis à jour toutes les 10 minutes environ", "Scores and tables, refreshed about every 10 minutes"),
                     L("Matchs", "Matches"), L("Classement", "Table"), L("Buteurs", "Scorers"),
                     '<div class="mksk" style="flex:none;height:64px;margin-bottom:8px"></div>' * 4,
                     L('Données : <a href="https://www.football-data.org/" target="_blank" rel="noopener">football-data.org</a>. Scores indicatifs, parfois différés.',
                       'Data: <a href="https://www.football-data.org/" target="_blank" rel="noopener">football-data.org</a>. Indicative scores, sometimes delayed.'))

    def sport_card(self):
        if not self.sport_on():
            return ""
        return ('<section class="spk" data-spk><div class="spkh"><h2>%s</h2><a class="spkl" href="/football/">%s</a></div>'
                '<div class="spkb" id="spkb">%s</div><a class="spkbtn" href="/football/">%s</a></section>'
                ) % (L("Football", "Football"), L("Tout voir →", "See all →"),
                     '<div class="mksk" style="flex:none;height:64px;margin-bottom:8px"></div>' * 2,
                     L("Voir plus", "See more"))

    def sub_enabled(self):
        return bool((self.c.get("services") or {}).get("subscribe_action"))

    def socials(self, cls="soc"):
        socs = list(self.c["socials"])
        return "".join('<a class="s %s" href="%s" target="_blank" rel="noopener" aria-label="%s"><img src="/assets/ico-%s.png" alt="%s" height="22"></a>' % (
            x["id"], esc(x["url"]), esc(x["name"]), x["id"], esc(x["name"])) for x in socs)

    def drawer(self, active):
        nav = "".join('<a class="it" href="%s"%s>%s%s</a>' % (h, ' aria-current="page"' if sl == active else "", icon(sl), L(esc(n), esc(self.name_en(sl)))) for h, n, sl in self.tab_items())
        legal = ('<div class="legal"><a href="/a-propos/">%s</a><a href="/mentions-legales/">%s</a><a href="/confidentialite/">%s</a></div>'
                 % (L("À propos", "About"), L("Mentions légales", "Legal notice"), L("Confidentialité", "Privacy")))
        tl = []
        if self.wx_on():
            tl.append('<button class="qt" type="button" data-wx-open>%s<span>%s</span></button>' % (icon("meteo"), L("Météo", "Weather")))
        if self.sport_on():
            tl.append('<a class="qt" href="/football/">%s<span>%s</span></a>' % (icon("sport"), L("Football", "Football")))
        if self.mk_on():
            tl.append('<a class="qt" href="/rubrique/economie/">%s<span>%s</span></a>' % (icon("economie"), L("Marchés", "Markets")))
        wxi = ('<div class="qts">%s</div>' % "".join(tl)) if tl else ""
        cta = '<button class="cta" type="button" data-sub-open>%s %s</button>' % (icon("mail"), L("S'abonner", "Subscribe"))
        socs = '<div class="sfl">%s</div><div class="socs">%s</div>' % (L("Suivez-nous sur nos réseaux", "Follow us on social media"), self.socials())
        return (
            '<aside class="drawer" id="drawer" aria-hidden="true"%s>'
            '<div class="view on" data-view="menu"><div class="dh"><a class="logo" href="/"%s></a>'
            '<button class="tbtn" type="button" data-close%s>%s</button></div>'
            '<nav class="menu"%s>%s</nav>'
            '<div class="foot">%s%s%s<button class="it ctc" type="button" data-view-go="contact">%s %s</button>%s</div></div>'
            '<div class="view" data-view="contact"><div class="dh"><a class="logo" href="/"%s></a>'
            '<button class="tbtn" type="button" data-close%s>%s</button></div>'
            '<div class="menu" style="margin-top:26px"><button class="it ct" type="button" data-view-go="menu"%s>%s %s</button>'
            '<div class="intro">%s</div>%s</div></div>'
            '</aside>'
        ) % (ea("Menu", "Menu"), ea("CRIMTON, accueil", "CRIMTON, home"), ea("Fermer le menu", "Close menu"), icon("close"),
             ea("Rubriques", "Sections"), nav, cta, socs, wxi, icon("mail"), L("Contact", "Contact"), legal,
             ea("CRIMTON, accueil", "CRIMTON, home"), ea("Fermer le menu", "Close menu"), icon("close"),
             ea("Retour au menu", "Back to menu"), icon("back"), L("Contact", "Contact"),
             L("Une info, une question, une correction ? Écrivez-nous.", "A tip, a question, a correction? Write to us."), self.contact_blocks())

    def adz(self):
        # Aucune zone publicitaire tant qu'il n'y a pas de vraie annonce.
        return ""

    def search_box(self):
        return (
            '<div class="sx" id="sx" role="dialog" aria-modal="true" aria-hidden="true"%s>'
            '<div class="sxh"><button class="tbtn" type="button" data-sx-close%s>%s</button>'
            '<div class="sxi">%s<input id="sxin" type="text" inputmode="search" enterkeyhint="search" placeholder="Rechercher un sujet" data-ep="Search a topic" autocomplete="off" autocapitalize="off" spellcheck="false"%s>'
            '<button class="clr" id="sxclr" type="button"%s>%s</button></div></div>'
            '<div class="sxr" id="sxr" role="list"></div></div>'
        ) % (ea("Recherche", "Search"), ea("Fermer la recherche", "Close search"), icon("back"), icon("search"),
             ea("Rechercher un sujet", "Search a topic"), ea("Effacer", "Clear"), icon("close"))

    def sub_box(self):
        nm = esc(self.c["name"])
        return (
            '<div class="sub" id="sub" role="dialog" aria-modal="true" aria-labelledby="subt" aria-hidden="true"><div class="subb">'
            '<button class="subx" type="button" data-sub-close%s>%s</button>'
            '<div class="subi">%s</div><h2 id="subt">%s</h2>'
            '<p>%s</p>'
            '<form id="subf" novalidate><input id="sube" type="email" inputmode="email" autocomplete="email" autocapitalize="off" placeholder="Votre adresse e-mail" data-ep="Your e-mail address"%s>'
            '<button class="subbtn" id="subgo" type="submit" disabled>%s</button></form>'
            '<p class="subm" id="subm" role="status" aria-live="polite"></p></div></div>'
        ) % (ea("Fermer", "Close"), icon("close"), icon("mail"),
             L("Recevez nos prochains articles ?", "Get our next articles?"),
             L("Abonnez-vous et recevez chaque nouvel article de %s directement par e-mail. C'est gratuit, sans spam, et vous pouvez vous désabonner en un clic." % nm,
               "Subscribe and get every new %s article straight to your inbox. It's free, no spam, and you can unsubscribe in one click." % nm),
             ea("Votre adresse e-mail", "Your e-mail address"), L("S'abonner", "Subscribe"))

    def client_cfg(self):
        sv = self.c.get("services") or {}
        cfg = {"cn": {c["slug"]: c["name"] for c in self.cats}, "co": [c["slug"] for c in self.cats], "ns": svg(IC["search"]),
               "ce": {c["slug"]: self.cat_en(c["slug"]) for c in self.cats}}
        if sv.get("supabase_url") and sv.get("supabase_key"):
            cfg["likes"] = {"url": sv["supabase_url"].rstrip("/"), "key": sv["supabase_key"]}
        if self.wx_on():
            cfg["wx"] = {"cities": [{"id": i, "n": n, "la": la, "lo": lo, "cc": "CM"} for i, n, la, lo in WX_CITIES], "def": sv.get("weather_city") or "douala"}
        if sv.get("subscribe_action"):
            cfg["sub"] = sv["subscribe_action"]
            cfg["subd"] = float(sv.get("sub_every_days") or 3)
        return '<script id="cfg" type="application/json">%s</script>' % json.dumps(cfg, ensure_ascii=False).replace("</", "<\\/")

    def page(self, path, title, desc, body, active=None, tabs=False, og_image=None, og_type="website", extra_head="", noindex=False, post_class=""):
        full_title = "%s – %s" % (self.c["name"], self.c["tagline"]) if title == self.c["name"] else "%s – %s" % (title, self.c["name"])
        canon = self.abs(path)
        img = og_image or self.abs("/assets/og-default.png")
        head = (
            '<!doctype html><html lang="fr"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            '<title>%s</title><meta name="description" content="%s"><link rel="canonical" href="%s">'
            '<meta name="theme-color" content="#ffffff"><meta name="color-scheme" content="light dark">%s%s'
            '<meta property="og:site_name" content="%s"><meta property="og:locale" content="fr_FR"><meta property="og:type" content="%s">'
            '<meta property="og:title" content="%s"><meta property="og:description" content="%s"><meta property="og:url" content="%s"><meta property="og:image" content="%s">'
            '<meta name="twitter:card" content="summary_large_image"><meta name="twitter:title" content="%s"><meta name="twitter:description" content="%s"><meta name="twitter:image" content="%s">'
            '<link rel="icon" type="image/png" sizes="192x192" href="/assets/icon-192.png"><link rel="apple-touch-icon" href="/assets/apple-touch-icon.png">'
            '<link rel="manifest" href="/manifest.webmanifest"><link rel="alternate" type="application/rss+xml" title="%s" href="/rss.xml">'
            '<link rel="preload" href="/assets/fonts/anton.woff" as="font" type="font/woff" crossorigin>'
            '<link rel="stylesheet" href="/assets/site.css?v=%s"><script>%s</script><noscript><style>img{opacity:1!important}</style></noscript>%s%s</head>'
        ) % (esc(full_title), esc(desc), esc(canon), '<meta name="robots" content="noindex">' if noindex else "", ('<meta name="google-site-verification" content="%s">' % esc(self.c.get("services", {}).get("google_verification"))) if self.c.get("services", {}).get("google_verification") else "", esc(self.c["name"]), og_type,
             esc(full_title), esc(desc), esc(canon), esc(img), esc(full_title), esc(desc), esc(img), esc(self.c["name"]), self.version, THEME_BOOT, extra_head, self.stats_tag())
        top = (
            '<header class="topbar"><a class="tbtn" href="/" data-home%s>%s</a>'
            '<a class="word" href="/" data-home aria-label="CRIMTON"></a>%s'
            '<div class="btns"><button class="tbtn" id="srchbtn" type="button"%s>%s</button>'
            '<button class="tbtn" id="themebtn" type="button"%s>%s%s</button>'
            '<button class="tbtn lang" id="langbtn" type="button"%s>%s</button>'
            '<button class="tbtn" id="menubtn" type="button"%s aria-expanded="false" aria-controls="drawer">%s</button></div></header>'
        ) % (ea("Accueil", "Home"), icon("home"), ('<span class="wxt">%s</span>' % L("Météo", "Weather")) if self.wx_on() else "", ea("Rechercher", "Search"), icon("search"),
             ea("Changer de thème", "Toggle theme"), icon("sun", "i-sun"), icon("moon", "i-moon"),
             ea("Passer en anglais", "Switch to French"), L("EN", "FR"),
             ea("Ouvrir le menu", "Open menu"), icon("menu"))
        tail = (
            '<div class="dim" id="dim"></div>%s%s%s%s<div class="toast" id="toast" role="status" aria-live="polite">%s<span></span></div>%s'
            '<script src="/assets/app.js?v=%s" defer></script></body></html>'
        ) % (self.drawer(active), self.search_box(), self.sub_box(), self.weather_box(), icon("check"), self.client_cfg(), self.version)
        return head + '<body class="%s">' % post_class + top + (self.tabs(active) if tabs else "") + '<main id="contenu">' + body + "</main>" + self.adz() + tail

    # -- pages
    def spotlight(self):
        """À la une : le post le plus récent de chaque rubrique (le navigateur remplace par le plus aimé)."""
        items = []
        for c in self.cats:
            sub = [p for p in self.posts if p["category"] == c["slug"]]
            if sub:
                items.append((c, sub[0]))
        if not items:
            return ""
        slides = "".join(
            '<div class="sl2"><a class="sc%s" href="%s">%s<div class="gr"></div><div class="inf"><span class="chip">%s</span><span class="t">%s</span></div></a></div>' % (
                "" if p.get("image") else " noimg", self.post_path(p),
                ('<img src="/%s" alt="" width="800" height="720" decoding="async"%s onload="this.classList.add(\'ok\')">' % (esc(p["image"]), "" if i == 0 else ' loading="lazy"')) if p.get("image") else "",
                self.cat_L(c["slug"]), L(esc(p["title"]), esc(p["title_en"])))
            for i, (c, p) in enumerate(items))
        return '<section class="spot" data-spot%s><div class="strk">%s</div><div class="sdots"></div></section>' % (ea("À la une", "Featured"), slides)

    def panel_html(self, slug, posts, base, eager=False):
        if not posts:
            return '<div class="empty"><b>%s</b>%s</div>' % (L("Bientôt", "Coming soon"), L("De nouvelles publications arrivent très vite.", "New posts are on their way."))
        body = self.hero(posts[0], eager) + "".join(self.row(p) for p in posts[1:self.per])
        if len(posts) > self.per:
            body += '<div class="more-link"><a href="%spage/2/" rel="next">%s</a></div>' % (base, L("Voir les publications plus anciennes →", "See older posts →"))
        return body

    def listing_pages(self):
        """Pages d'accueil et de rubriques : tous les panneaux côte à côte, on glisse de l'un à l'autre."""
        items = self.tab_items()
        subs = {}
        for path, name, slug in items:
            subs[slug] = self.posts if slug == "general" else [p for p in self.posts if p["category"] == slug]
        # page 1 de chaque rubrique : tous les panneaux, rubrique de départ différente
        for start, (path, name, slug) in enumerate(items):
            panels = []
            for path2, name2, slug2 in items:
                inner = self.panel_html(slug2, subs[slug2], path2, slug2 == slug)
                if slug2 == "economie":
                    inner = self.market_box() + inner
                if slug2 == "sport":
                    inner = self.sport_card() + inner
                if slug2 == "general":
                    inner = self.spotlight() + self.weather_card() + inner
                panels.append('<section class="pn" data-slug="%s"%s>%s</section>' % (slug2, ea(name2, self.name_en(slug2)), inner))
            boot = ('<script>(function(p){p.scrollLeft=p.clientWidth*%d})(document.querySelector("[data-pager]"))</script>' % start) if start else ""
            body = '<div class="pgr" data-pager data-start="%d">%s</div>%s' % (start, "".join(panels), boot)
            t = self.c["name"] if slug == "general" else name
            desc = self.c["description"] if slug == "general" else "%s : les dernières publications de %s." % (name, self.c["name"])
            yield path, self.page(path, t, desc, body, active=slug, tabs=True)
            # pages suivantes (anciennes publications) : une seule liste, sans glissement
            posts = subs[slug]
            pages = max(1, -(-len(posts) // self.per))
            for n in range(2, pages + 1):
                chunk = posts[(n - 1) * self.per: n * self.per]
                pth = "%spage/%d/" % (path, n)
                prev = '<a href="%s" rel="prev">%s</a>' % (path if n == 2 else "%spage/%d/" % (path, n - 1), L("← Plus récents", "← Newer"))
                nxt = ('<a href="%spage/%d/" rel="next">%s</a>' % (path, n + 1, L("Plus anciens →", "Older →"))) if n < pages else ""
                body = "".join(self.row(p) for p in chunk) + '<div class="pager">%s%s</div>' % (prev, nxt)
                yield pth, self.page(pth, "%s, page %d" % (t, n), desc, body, active=slug, tabs=True)

    def search_index(self):
        out = []
        for p in self.posts[:600]:
            out.append({"s": p["slug"], "t": p["title"], "c": p["category"], "i": p.get("image") or "",
                        "d": p["date"], "x": (p.get("excerpt") or "")[:160]})
            if p.get("has_en"):
                out[-1]["te"] = p["title_en"]
                out[-1]["xe"] = (p.get("excerpt_en") or "")[:160]
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))

    def post_page(self, p, others):
        url = self.abs(self.post_path(p))
        cls = "img" + ("" if p.get("image") else " noimg")
        img_abs = self.abs("/" + p["image"]) if p.get("image") else None
        tq = urllib.parse.quote
        share = (
            '<div class="share">%s<div class="sp"></div><button class="sb main" type="button" data-share data-url="%s" data-title="%s" data-title-en="%s">%s %s</button>'
            '<a class="sb ic" href="https://wa.me/?text=%s" data-lu-wa="%s" data-lu-t="%s" data-lu-t-en="%s" target="_blank" rel="noopener"%s>%s</a>'
            '<a class="sb ic" href="https://www.facebook.com/sharer/sharer.php?u=%s" data-lu-fb="%s" target="_blank" rel="noopener"%s>%s</a>'
            '<button class="sb ic" type="button" data-copy="%s" data-lu data-msg="Lien copié" data-msg-en="Link copied" data-ok=\'%s\'%s>%s</button></div>'
        ) % (self.like_btn(p, big=True), esc(url), esc(p["title"]), esc(p["title_en"]), icon("share"), L("Partager", "Share"),
             tq(p["title"] + " " + url, safe=""), esc(url), esc(p["title"]), esc(p["title_en"]), ea("Partager sur WhatsApp", "Share on WhatsApp"), icon("wa"),
             tq(url, safe=""), esc(url), ea("Partager sur Facebook", "Share on Facebook"), icon("fb"),
             esc(url), esc(IC["check"]), ea("Copier le lien", "Copy link"), icon("link"))
        same = [q for q in others if q["category"] == p["category"] and q["id"] != p["id"]]
        rest = [q for q in others if q["category"] != p["category"] and q["id"] != p["id"]]
        more = (same + rest)[:3]
        more_html = ('<div class="more">%s</div>' % L("À lire aussi", "Read also") + "".join(self.row(q) for q in more)) if more else ""
        words = len(re.findall(r"\w+", p.get("body_html", "") and re.sub(r"<[^>]+>", " ", p["body_html"]) or ""))
        minutes = max(1, round(words / 200))
        wen = len(re.findall(r"\w+", re.sub(r"<[^>]+>", " ", p.get("body_html_en") or "")))
        minutes_en = max(1, round(wen / 200)) if p.get("has_en") else minutes
        ld = {
            "@context": "https://schema.org", "@type": "NewsArticle", "headline": p["title"][:110], "datePublished": p["date"],
            "dateModified": p["date"], "mainEntityOfPage": url, "inLanguage": "fr",
            "author": {"@type": "Organization", "name": self.c["name"]},
            "publisher": {"@type": "Organization", "name": self.c["name"], "logo": {"@type": "ImageObject", "url": self.abs("/assets/icon-512.png")}},
        }
        extras = [m for m in p.get("more", []) if m.get("image")]
        if img_abs:
            ld["image"] = [img_abs] + [self.abs("/" + m["image"]) for m in extras]
        if extras:
            allimg = [p["image"]] + [m["image"] for m in extras] if p.get("image") else [m["image"] for m in extras]
            n = len(allimg)
            slides = "".join('<div class="sl"><img src="/%s" alt="Photo %d / %d" width="800" height="800"%s decoding="async" onload="this.classList.add(\'ok\')"></div>' % (
                esc(im), i + 1, n, "" if i == 0 else ' loading="lazy"') for i, im in enumerate(allimg))
            dots = "".join('<button type="button" class="dt%s"%s></button>' % (" on" if i == 0 else "", ea("Photo %d" % (i + 1), "Photo %d" % (i + 1))) for i in range(n))
            hero_block = ('<div class="car"%s data-car><div class="trk" tabindex="0" role="group"%s>%s</div>'
                          '<span class="cnt2">1/%d</span><div class="dots">%s</div>'
                          '<button type="button" class="nv pv off"%s>%s</button>'
                          '<button type="button" class="nv nx"%s>%s</button></div>') % (
                self.ratio(allimg[0]), ea("Photos de la publication", "Photos of the post"), slides, n, dots,
                ea("Photo précédente", "Previous photo"), icon("back"), ea("Photo suivante", "Next photo"), icon("send"))
        else:
            if p.get("yt") and p.get("image"):
                hero_block = ('<a class="%s vid" href="https://youtu.be/%s" target="_blank" rel="noopener" data-yt="%s"%s%s>%s'
                              '<span class="pl">%s</span></a>') % (
                    cls, esc(p["yt"]), esc(p["yt"]), self.ratio(p.get("image")), ea("Lire la vidéo", "Play the video"),
                    self.img_html(p, eager=True), svg('<path d="M8 5v14l11-7z"/>'))
            else:
                hero_block = '<div class="%s"%s>%s</div>' % (cls, self.ratio(p.get("image")), self.img_html(p, eager=True))
        if p.get("yt"):
            ch = next((x["url"] for x in self.c.get("socials", []) if x.get("id") == "yt" and safe_url(x.get("url"))), "")
            if ch:
                hero_block += ('<div class="ytb"><a class="ytsub" href="%s" target="_blank" rel="noopener">%s %s</a></div>'
                               % (esc(ch), svg('<path d="M8 5v14l11-7z"/>'), L("S'abonner sur YouTube", "Subscribe on YouTube")))
        extra = '<script type="application/ld+json">%s</script>' % json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
        body = (
            '<article class="post">%s<div class="pb"><div class="meta"><a class="rub" href="/rubrique/%s/">%s</a><span>·</span>%s<span>·</span><span>%s</span></div>'
            '<h1 class="ttl">%s</h1>%s<div class="body">%s</div>%s</div></article>%s'
        ) % (hero_block, p["category"], self.cat_L(p["category"]), self.time_tag(p, True),
             L("%d min de lecture" % minutes, "%d min read" % minutes_en),
             L(p["title_html"], p["title_html_en"]), share, Lb(p["body_html"], p["body_html_en"]),
             "" if p.get("has_en") else '<div class="note" data-l="en">This article is only available in French.</div>', more_html)
        desc = (p["excerpt"] or p["title"])[:200]
        return self.page(self.post_path(p), p["title"], desc, body, active=p["category"], og_image=img_abs, og_type="article",
                         extra_head=extra, post_class="post-page")

    def static_pages(self):
        cfg, lg = self.c, self.c.get("legal", {})
        mail = esc(cfg["contact"]["email"])
        name = esc(cfg["name"])
        tag = esc(cfg["tagline"])
        tag_en = esc(cfg.get("tagline_en") or ("The media that touches you. Always sourced." if cfg["tagline"].startswith("Le média qui touche") else cfg["tagline"]))
        upd = esc(LEGAL_UPDATED_FR)
        upd_en = esc(LEGAL_UPDATED_EN)
        wa = esc(lg.get("whatsapp") or LEGAL_WHATSAPP)
        wa_txt = ("+%s %s" % (wa[:3], " ".join(wa[3:][i:i + 3] for i in range(0, len(wa[3:]), 3)))) if wa.startswith("237") else "+" + wa
        wa_html = '<a href="https://wa.me/%s" target="_blank" rel="noopener">%s</a>' % (wa, wa_txt)
        yield "/contact/", self.page("/contact/", "Contact", "Écrivez-nous : e-mail et Telegram.",
            '<div class="page"><h1>Contact</h1><p>%s</p></div>' % L("Une info, une question, une correction ? Écrivez-nous.", "A tip, a question, a correction? Write to us.") + self.contact_blocks())
        if self.sport_on():
            yield "/football/", self.page("/football/", "Football", "Scores, classements et buteurs : Premier League, LaLiga, Serie A, Bundesliga, Ligue 1, Ligue des champions.",
                                          self.sport_box(), active="sport")
        about_fr = ('<h1>À propos</h1><p><b>%s</b> est un média en ligne : actualité, faits divers, insolite, histoires qui touchent le cœur.</p>'
                    '<p>%s</p><p>Nous citons nos sources à la fin de chaque publication, avec des liens pour vérifier par vous-même. '
                    'Une erreur, une précision à apporter ? <a href="/contact/">Écrivez-nous</a> : nous corrigeons rapidement.</p>'
                    '<p>Retrouvez-nous aussi sur nos réseaux : Facebook, Instagram, YouTube, TikTok, X, Bluesky et Telegram (liens en bas de chaque page).</p>') % (name, tag)
        about_en = ('<h1>About</h1><p><b>%s</b> is an online media outlet: news, incidents, unusual stories and stories that touch the heart.</p>'
                    '<p>%s</p><p>We cite our sources at the end of each post, with links so you can check for yourself. '
                    'Spotted a mistake or have something to add? <a href="/contact/">Write to us</a>: we correct quickly.</p>'
                    '<p>You can also find us on social media: Facebook, Instagram, YouTube, TikTok, X, Bluesky and Telegram (links at the bottom of the menu).</p>') % (name, tag_en)
        yield "/a-propos/", self.page("/a-propos/", "À propos", cfg["description"], '<div class="page">%s</div>' % Lb(about_fr, about_en))
        resp_fr = ('<p><b>Responsable de la publication :</b> %s</p>' % esc(lg["responsable"])) if lg.get("responsable") else ""
        resp_en = ('<p><b>Publication director:</b> %s</p>' % esc(lg["responsable"])) if lg.get("responsable") else ""
        legal_fr = ('<h1>Mentions légales</h1><h2>Éditeur</h2><p>%s, média d\'information en ligne.</p>%s'
            '<p><b>Contact :</b> <a href="mailto:%s">%s</a> · WhatsApp : @@WA@@</p>'
            '<h2>Hébergement</h2><p>Le site est hébergé par GitHub, Inc. (GitHub Pages), 88 Colin P. Kelly Jr. Street, San Francisco, CA 94107, États-Unis.</p>'
            '<h2>Contenus</h2><p>Les textes et mises en forme de ce site sont la propriété de %s, sauf mention contraire. '
            'Les images et extraits d\'autres médias restent la propriété de leurs auteurs et sont accompagnés de leurs sources lorsque cela est possible.</p>'
            '<h2>Signaler un contenu</h2><p>Si vous pensez qu\'un contenu porte atteinte à vos droits ou contient une erreur, écrivez à <a href="mailto:%s">%s</a> en précisant la page concernée : nous vous répondons sous 72 heures et nous corrigeons ou retirons le contenu si nécessaire. Cela vaut aussi pour toute image dont vous êtes l\'auteur ou l\'ayant droit : indiquez-nous la page et nous la retirons ou ajoutons la source demandée.</p>'
            '<h2>Liens externes</h2><p>Ce site contient des liens vers d\'autres sites. %s n\'est pas responsable de leur contenu.</p>'
            '<p style="color:var(--mut);font-size:14px">Dernière mise à jour : %s</p>') % (name, resp_fr, mail, mail, name, mail, mail, name, upd)
        legal_en = ('<h1>Legal notice</h1><h2>Publisher</h2><p>%s, online news media.</p>%s'
            '<p><b>Contact:</b> <a href="mailto:%s">%s</a> · WhatsApp: @@WA@@</p>'
            '<h2>Hosting</h2><p>The site is hosted by GitHub, Inc. (GitHub Pages), 88 Colin P. Kelly Jr. Street, San Francisco, CA 94107, United States.</p>'
            '<h2>Content</h2><p>The texts and layout of this site are the property of %s unless stated otherwise. '
            'Images and excerpts from other media remain the property of their authors and are accompanied by their sources whenever possible.</p>'
            '<h2>Report content</h2><p>If you believe content infringes your rights or contains an error, write to <a href="mailto:%s">%s</a> stating the page concerned: we reply within 72 hours and correct or remove the content if necessary. This also applies to any image you created or own the rights to: tell us the page and we will remove it or add the credit you ask for.</p>'
            '<h2>External links</h2><p>This site contains links to other sites. %s is not responsible for their content.</p>'
            '<p style="color:var(--mut);font-size:14px">Last updated: %s</p>') % (name, resp_en, mail, mail, name, mail, mail, name, upd)
        legal_fr = legal_fr.replace("@@WA@@", wa_html)
        legal_en = legal_en.replace("@@WA@@", wa_html).replace("Last updated: " + upd, "Last updated: " + upd_en)
        yield "/mentions-legales/", self.page("/mentions-legales/", "Mentions légales", "Mentions légales du site CRIMTON.", '<div class="page">%s</div>' % Lb(legal_fr, legal_en))
        priv_fr = ('<h1>Confidentialité</h1><p>Le site de %s ne vous demande aucun compte et n\'utilise aucun traceur publicitaire.</p>'
            '<h2>Ce qui est enregistré sur votre appareil</h2><p>Quelques réglages sont mémorisés dans votre navigateur : <b>votre choix de thème clair ou sombre</b>, <b>votre langue</b>, vos <b>mentions « J\'aime »</b> et le fait d\'avoir fermé ou rempli la fenêtre d\'abonnement. Ils restent sur votre appareil.</p>'
            '<h2>J\'aime et abonnement</h2><p>Si ces services sont activés, un « J\'aime » envoie l\'identifiant de la publication et un identifiant aléatoire de votre navigateur à notre base de données (Supabase, hébergée à Paris, en France) pour compter les mentions. Si vous vous abonnez, votre adresse e-mail est enregistrée chez notre prestataire d\'envoi (Brevo, société européenne) uniquement pour vous envoyer nos articles, et nous la conservons tant que vous restez abonné(e) ; vous pouvez vous désabonner à tout moment via le lien présent dans chaque e-mail.</p>'
            '<h2>Hébergement</h2><p>Les pages sont servies par GitHub Pages. Comme tout hébergeur, GitHub peut enregistrer des données techniques de connexion (adresse IP, par exemple). Voir la <a href="https://docs.github.com/fr/site-policy/privacy-policies/github-general-privacy-statement" target="_blank" rel="noopener">politique de confidentialité de GitHub</a>.</p>'
            '<h2>Météo et localisation</h2><p>Pour afficher la météo de votre région, le site demande à un service gratuit (ipwho.is, ou ipapi.co en secours) la <b>ville approximative</b> associée à votre adresse IP. Rien n\'est enregistré sur nos serveurs : la ville trouvée reste sur votre appareil, et vous pouvez en choisir une autre à tout moment depuis le bouton météo.</p><h2>Partage et réseaux sociaux</h2><p>Les boutons de partage et les logos de réseaux sont de simples liens : rien n\'est chargé depuis ces plateformes tant que vous ne cliquez pas. Une fois sur leur site, leurs propres règles s\'appliquent.</p><h2>Vidéos YouTube</h2><p>Certaines publications présentent une vidéo YouTube. Elle ne se charge qu\'au moment où vous touchez la miniature, via le lecteur « sans cookies » de YouTube ; à ce moment-là, YouTube applique ses propres règles.</p>'
            '<h2>Nous contacter</h2><p>Si vous nous écrivez, nous utilisons votre message et votre adresse uniquement pour vous répondre. Pour toute demande : <a href="mailto:%s">%s</a>.</p>'
            '<p style="color:var(--mut);font-size:14px">Dernière mise à jour : %s</p>') % (name, mail, mail, upd)
        priv_en = ('<h1>Privacy</h1><p>The %s site does not ask you for an account and uses no advertising trackers.</p>'
            '<h2>What is stored on your device</h2><p>A few settings are remembered in your browser: <b>your light or dark theme</b>, <b>your language</b>, your <b>likes</b> and whether you closed or filled in the subscription window. They stay on your device.</p>'
            '<h2>Likes and subscription</h2><p>When these services are enabled, a like sends the post identifier and a random browser identifier to our database (Supabase, hosted in Paris, France) to count likes. If you subscribe, your e-mail address is stored with our sending provider (Brevo, a European company) only to send you our articles, and we keep it for as long as you stay subscribed; you can unsubscribe at any time using the link in every e-mail.</p>'
            '<h2>Hosting</h2><p>Pages are served by GitHub Pages. Like any host, GitHub may record technical connection data (an IP address, for example). See <a href="https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement" target="_blank" rel="noopener">GitHub\'s privacy statement</a>.</p>'
            '<h2>Weather and location</h2><p>To show the weather near you, the site asks a free service (ipwho.is, or ipapi.co as a backup) for the <b>approximate city</b> linked to your IP address. Nothing is stored on our servers: the city found stays on your device, and you can pick another one at any time from the weather button.</p><h2>Sharing and social networks</h2><p>Share buttons and network logos are plain links: nothing is loaded from those platforms until you click. Once on their site, their own rules apply.</p><h2>YouTube videos</h2><p>Some posts show a YouTube video. It only loads when you tap the thumbnail, through YouTube\'s "no cookies" player; at that point YouTube\'s own rules apply.</p>'
            '<h2>Contact us</h2><p>If you write to us, we use your message and address only to reply. For any request: <a href="mailto:%s">%s</a>.</p>'
            '<p style="color:var(--mut);font-size:14px">Last updated: %s</p>') % (name, mail, mail, upd)
        if self.gc_code():
            priv_fr = priv_fr.replace("<h2>Hébergement</h2>", "<h2>Statistiques de visites</h2><p>Nous mesurons le nombre de visites avec GoatCounter, un outil respectueux de la vie privée : il n\'utilise <b>aucun cookie</b>, ne vous suit pas d\'un site à l\'autre et ne conserve pas votre adresse IP. Nous voyons seulement les pages consultées, le pays approximatif, le type d\'appareil et la provenance de la visite, de façon agrégée.</p><h2>Hébergement</h2>", 1)
            priv_en = priv_en.replace("<h2>Hosting</h2>", "<h2>Visit statistics</h2><p>We count visits with GoatCounter, a privacy-friendly tool: it uses <b>no cookies</b>, does not follow you across sites and does not keep your IP address. We only see the pages viewed, the approximate country, the device type and where the visit came from, in aggregate.</p><h2>Hosting</h2>", 1)
        if self.wx_on():
            priv_fr = priv_fr.replace("<h2>Hébergement</h2>", "<h2>Météo</h2><p>La bulle météo interroge le service Open-Meteo depuis votre navigateur pour afficher les prévisions de la ville choisie. Le service reçoit donc, comme tout site consulté, votre adresse IP technique, mais aucune information sur vous. Lorsque vous cherchez une ville, le texte tapé est envoyé à ce même service pour trouver ses coordonnées. Votre ville est mémorisée sur votre appareil uniquement.</p><h2>Hébergement</h2>", 1)
            priv_en = priv_en.replace("<h2>Hosting</h2>", "<h2>Weather</h2><p>The weather bubble queries the Open-Meteo service from your browser to show the forecast for the chosen city. The service therefore receives, like any site you visit, your technical IP address, but no information about you. When you search for a city, the text you type is sent to the same service to find its coordinates. Your city is stored on your device only.</p><h2>Hosting</h2>", 1)
        if self.mk_on():
            priv_fr = priv_fr.replace("<h2>Hébergement</h2>", "<h2>Marchés</h2><p>Dans la rubrique Économie, votre navigateur interroge CoinGecko (cryptos et or) et ExchangeRate-API (taux de change) pour afficher les cours. Ces services reçoivent, comme tout site consulté, votre adresse IP technique, mais aucune information sur vous.</p><h2>Hébergement</h2>", 1)
            priv_en = priv_en.replace("<h2>Hosting</h2>", "<h2>Markets</h2><p>In the Economy section, your browser queries CoinGecko (crypto and gold) and ExchangeRate-API (exchange rates) to show prices. These services receive, like any site you visit, your technical IP address, but no information about you.</p><h2>Hosting</h2>", 1)
        priv_en = priv_en.replace("Last updated: " + upd, "Last updated: " + upd_en)
        yield "/confidentialite/", self.page("/confidentialite/", "Confidentialité", "Politique de confidentialité du site CRIMTON.", '<div class="page">%s</div>' % Lb(priv_fr, priv_en))

    def not_found(self):
        body = ('<div class="empty"><b>%s</b>%s<br><br><a class="b1" style="display:inline-flex;padding:0 22px" href="/">%s</a></div>'
                % (L("Page introuvable", "Page not found"), L("Cette page n'existe pas ou a été retirée.", "This page does not exist or has been removed."), L("Retour à l'accueil", "Back to home")))
        return self.page("/404.html", "Page introuvable", "Page introuvable.", body, noindex=True)

    def rss(self):
        items = []
        for p in self.posts[:30]:
            u = self.abs(self.post_path(p))
            d = dt.datetime.strptime(p["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            enc = ""
            body = p["body_html"]
            if p.get("image"):
                body = '<p><img src="%s" alt=""></p>' % esc(self.abs("/" + p["image"])) + body
            items.append("<item><title>%s</title><link>%s</link><guid isPermaLink=\"true\">%s</guid><pubDate>%s</pubDate><category>%s</category><description><![CDATA[%s]]></description>%s</item>" % (
                esc(p["title"]), esc(u), esc(u), d.strftime("%a, %d %b %Y %H:%M:%S +0000"), esc(self.cat_name(p["category"])), body.replace("]]>", "]]&gt;"), enc))
        return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>%s</title><link>%s/</link><description>%s</description><language>fr</language>%s</channel></rss>' % (
            esc(self.c["name"]), esc(self.url), esc(self.c["tagline"]), "".join(items)))

    def sitemap(self, extra_paths):
        urls = ["/"] + ["/rubrique/%s/" % c["slug"] for c in self.cats] + extra_paths
        out = ['<url><loc>%s</loc></url>' % esc(self.abs(u)) for u in urls]
        for p in self.posts:
            out.append('<url><loc>%s</loc><lastmod>%s</lastmod></url>' % (esc(self.abs(self.post_path(p))), p["date"][:10]))
        return '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % "".join(out)


def write(path, content):
    f = OUT / path.lstrip("/")
    if path.endswith("/") or path == "":
        f = f / "index.html"
    f.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        f.write_bytes(content)
    else:
        f.write_text(content, encoding="utf-8")


def ping_supabase(config):
    """Petit appel à Supabase à chaque passage : évite la mise en pause du projet gratuit."""
    sv = config.get("services") or {}
    url, key = (sv.get("supabase_url") or "").rstrip("/"), sv.get("supabase_key")
    if not url or not key:
        return
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    try:
        req = urllib.request.Request(url + "/rest/v1/rpc/like_counts", data=b"{}", headers=headers)
        urllib.request.urlopen(req, timeout=15).read()
        log("Supabase : ping ok.")
    except Exception as e:
        log("Supabase : ping impossible (%s)." % type(e).__name__)


def cmd_build():
    config = load_json(ROOT / "config.json", None)
    if not config:
        sys.exit("config.json introuvable ou invalide.")
    posts = load_json(DATA / "posts.json", [])
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir()
    site = Site(config, posts)
    # fichiers du site
    from assets_data import assets  # noqa: E402
    for name, data in assets().items():
        sub = "assets/fonts/" if name.endswith(".woff") else "assets/"
        write(sub + name, data)
    write("assets/site.css", CSS.replace("url(logo.png)", "url(/assets/logo.png)").replace("url(fonts/", "url(/assets/fonts/"))
    write("assets/app.js", JS)
    try:
        from assets_data import CITIES_TXT  # noqa: E402
        cj = {}
        for ln in CITIES_TXT.splitlines():
            if "|" in ln:
                k, v = ln.split("|", 1)
                cj[k] = sorted(set(x for x in v.split(",") if x), key=lambda t: t.lower())
        write("assets/cities.json", json.dumps(cj, ensure_ascii=False, separators=(",", ":")))
    except Exception as e:  # noqa: BLE001
        print("cities.json non généré :", e)
    if IMAGES.exists():
        shutil.copytree(IMAGES, OUT / "images")
    # pages
    count = 0
    for path, html_ in site.listing_pages():
        write(path, html_)
        count += 1
    write("/search.json", site.search_index())
    if site.sport_on():
        sp = site.sport
        comps = [{"c": c, "n": n, "e": e} for c, n, e in FB_COMPS if sp.get("tables", {}).get(c) or sp.get("scorers", {}).get(c) or any(m["c"] == c for m in sp.get("matches", []))]
        write("/assets/sport.json", json.dumps({"comps": comps, "matches": sp.get("matches", []), "tables": sp.get("tables", {}), "scorers": sp.get("scorers", {})}, ensure_ascii=False, separators=(",", ":")))
    for p in site.posts:
        write(site.post_path(p), site.post_page(p, site.posts))
        count += 1
    statics = []
    for path, html_ in site.static_pages():
        write(path, html_)
        statics.append(path)
        count += 1
    write("/404.html", site.not_found())
    write("/rss.xml", site.rss())
    write("/sitemap.xml", site.sitemap(statics))
    write("/robots.txt", "User-agent: *\nAllow: /\nSitemap: %s/sitemap.xml\n" % site.url)
    write("/manifest.webmanifest", json.dumps({
        "name": config["name"], "short_name": config["name"], "start_url": "/", "display": "standalone",
        "background_color": "#000000", "theme_color": "#000000", "lang": "fr",
        "icons": [{"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"}]}))
    write("/.nojekyll", "")
    log("Site construit : %d pages, %d publications." % (count, len(site.posts)))


# ----------------------------------------------------------------------------
# E-mail aux abonnés (Brevo) : un envoi par nouvelle publication, après la mise en ligne
# ----------------------------------------------------------------------------
def brevo_call(key, method, path, body=None):
    req = urllib.request.Request("https://api.brevo.com/v3" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"api-key": key, "Content-Type": "application/json", "accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("message", "")
        except Exception:
            msg = ""
        raise TelegramError("Brevo %s : HTTP %s %s" % (path, e.code, msg))
    except Exception as e:
        raise TelegramError("Brevo %s : %s" % (path, type(e).__name__))
    return json.loads(raw) if raw else {}


def mail_html(site, p):
    url = site.abs(site.post_path(p))
    img = site.abs("/" + p["image"]) if p.get("image") else ""
    cat = esc(site.cat_name(p["category"]))
    blue = "#0061FF"

    def block(title, exc, label, cat_name):
        return ('<p style="margin:18px 0 6px;font:800 12px Arial,sans-serif;letter-spacing:1.4px;color:%s;text-transform:uppercase">%s</p>'
                '<h1 style="margin:0 0 10px;font:900 26px/1.2 Impact,\'Arial Narrow\',Arial,sans-serif;text-transform:uppercase;color:#0A1230">%s</h1>'
                '<p style="margin:0 0 18px;font:16px/1.5 Arial,sans-serif;color:#34406A">%s</p>'
                '<p style="margin:0 0 8px"><a href="%s" style="display:inline-block;background:%s;color:#fff;text-decoration:none;font:700 16px Arial,sans-serif;padding:12px 24px;border-radius:999px">%s</a></p>'
                % (blue, esc(cat_name), esc(title), esc((exc or "")[:240]), esc(url), blue, label))
    parts = block(p["title"], p["excerpt"], "Lire l'article", site.cat_name(p["category"]))
    if p.get("has_en"):
        parts += '<hr style="border:0;border-top:1px solid #E4EAFB;margin:26px 0">' + block(p["title_en"], p["excerpt_en"], "Read the article", site.cat_en(p["category"]))
    return ('<!doctype html><html><body style="margin:0;background:#F3F6FF"><table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:16px">'
            '<table role="presentation" width="100%%" style="max-width:560px;background:#fff;border-radius:14px;overflow:hidden" cellpadding="0" cellspacing="0">'
            '<tr><td style="background:#04060D;padding:14px 22px;font:700 22px Impact,Arial,sans-serif;letter-spacing:2px;color:#4D8DFF">%s</td></tr>%s'
            '<tr><td style="padding:4px 22px 22px">%s</td></tr>'
            '<tr><td style="padding:14px 22px;background:#F3F6FF;font:12px Arial,sans-serif;color:#5E6A8D;text-align:center">%s &middot; <a href="{{ unsubscribe }}" style="color:#5E6A8D">Se d&eacute;sabonner / Unsubscribe</a></td></tr>'
            '</table></td></tr></table></body></html>'
            ) % (esc(site.c["name"]), ('<tr><td><a href="%s"><img src="%s" alt="" width="560" style="display:block;width:100%%;height:auto;border:0"></a></td></tr>' % (esc(url), esc(img))) if img else "",
                 parts, esc(site.c["tagline"]))


def cmd_notify(api=None):
    key = os.environ.get("BREVO_API_KEY", "").strip()
    config = load_json(ROOT / "config.json", {})
    sv = config.get("services") or {}
    list_id = sv.get("brevo_list_id")
    if not key or not list_id:
        log("E-mails : désactivés (BREVO_API_KEY ou services.brevo_list_id manquant).")
        return
    call = api or (lambda m, pth, b=None: brevo_call(key, m, pth, b))
    posts = load_json(DATA / "posts.json", [])
    path = DATA / "notified.json"
    done = load_json(path, None)
    if done is None:  # première activation : les publications existantes ne sont pas renvoyées
        save_json(path, {"ids": [p["id"] for p in posts]})
        log("E-mails : activés. %d publications existantes ignorées." % len(posts))
        return
    ids = set(done.get("ids", []))
    site = Site(config, posts)
    sender_mail = sv.get("brevo_sender_email") or config.get("contact", {}).get("email")
    sender_name = sv.get("brevo_sender_name") or config.get("name", "CRIMTON")
    now = dt.datetime.now(dt.timezone.utc)
    sent = 0
    for p in reversed(site.posts):  # du plus ancien au plus récent
        if p["id"] in ids:
            continue
        age = now - dt.datetime.strptime(p["date"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if age > dt.timedelta(days=3) or sent >= 3:
            ids.add(p["id"])  # trop ancien (ou trop de nouveautés d'un coup) : pas d'envoi
            continue
        try:
            res = call("POST", "/emailCampaigns", {
                "name": "Article %s" % p["slug"][:80],
                "subject": p["title"][:150] + ((" / " + p["title_en"][:80]) if p.get("has_en") and p["title_en"] != p["title"] else ""),
                "sender": {"name": sender_name, "email": sender_mail},
                "htmlContent": mail_html(site, p),
                "recipients": {"listIds": [int(list_id)]},
            })
            ids.add(p["id"])
            cid = res.get("id")
            call("POST", "/emailCampaigns/%s/sendNow" % cid)
            sent += 1
            log("E-mail envoyé aux abonnés : %s" % p["title"])
        except TelegramError as e:
            log("E-mail non envoyé :", e)
            if p["id"] in ids:
                log("(la campagne est restée en brouillon dans Brevo)")
    save_json(path, {"ids": sorted(ids)[-500:]})


FB_COMPS = [("PL", "Premier League", "Premier League"), ("PD", "LaLiga", "LaLiga"), ("SA", "Serie A", "Serie A"),
            ("BL1", "Bundesliga", "Bundesliga"), ("FL1", "Ligue 1", "Ligue 1"), ("CL", "Ligue des champions", "Champions League")]


def fb_call(key, path):
    req = urllib.request.Request("https://api.football-data.org/v4" + path, headers={"X-Auth-Token": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise TelegramError("football-data %s : HTTP %s" % (path.split("?")[0], e.code))
    except Exception as e:  # la clé ne doit jamais apparaître dans les journaux
        raise TelegramError("football-data %s : %s" % (path.split("?")[0], type(e).__name__))


def _team(t, cr=None):
    t = t or {}
    n = t.get("shortName") or t.get("name") or "?"
    return [n, (t.get("tla") or n[:3]).upper(), (cr(t.get("crest")) if cr else "")]


def fb_match(m, cr=None):
    sc = (m.get("score") or {}).get("fullTime") or {}
    return {"id": m.get("id"), "c": (m.get("competition") or {}).get("code", ""), "d": m.get("utcDate", ""), "s": m.get("status", ""),
            "h": _team(m.get("homeTeam"), cr), "a": _team(m.get("awayTeam"), cr), "sh": sc.get("home"), "sa": sc.get("away")}


def fb_crest_getter(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (CRIMTON site builder)"})
    with urllib.request.urlopen(req, timeout=20) as r, open(dest, "wb") as f:
        f.write(r.read(400001))


def cmd_sport(call=None, sleep=None, getter=None):
    import time
    key = os.environ.get("FOOTBALL_DATA_KEY", "").strip()
    if not key and call is None:
        log("Sport : désactivé (FOOTBALL_DATA_KEY manquant).")
        return False
    call = call or (lambda p: fb_call(key, p))
    sleep = sleep or time.sleep
    path = DATA / "sport.json"
    old = load_json(path, {})
    new = {"matches": old.get("matches", []), "tables": dict(old.get("tables", {})), "scorers": dict(old.get("scorers", {}))}

    budget = [80]

    def cr(url):
        """Télécharge l'écusson d'un club une seule fois et renvoie son chemin dans le site."""
        if not isinstance(url, str) or not re.match(r"^https://(crests\.football-data\.org|upload\.wikimedia\.org)/", url):
            return ""
        ext = ".svg" if ".svg" in url.lower() else ".png"
        name = hashlib.md5(url.encode()).hexdigest()[:12] + ext
        dest = IMAGES / "crests" / name
        if dest.exists() and dest.stat().st_size > 0:
            return "images/crests/" + name
        if budget[0] <= 0:
            return ""
        budget[0] -= 1
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            (getter or fb_crest_getter)(url, dest)
            if dest.stat().st_size == 0 or dest.stat().st_size > 400000:
                dest.unlink()
                return ""
            return "images/crests/" + name
        except Exception as e:  # noqa: BLE001
            log("Écusson non téléchargé :", type(e).__name__)
            if dest.exists():
                dest.unlink()
            return ""

    def safe(p):
        for attempt in (1, 2):
            try:
                return call(p)
            except TelegramError as e:
                log("Sport :", e)
                if "429" in str(e) and attempt == 1:
                    sleep(65)
                    continue
                return None
    codes = [c for c, _, _ in FB_COMPS]
    today = dt.datetime.now(dt.timezone.utc).date()
    res = safe("/matches?dateFrom=%s&dateTo=%s&competitions=%s" % (today - dt.timedelta(days=3), today + dt.timedelta(days=6), ",".join(codes)))
    if res and isinstance(res.get("matches"), list):
        ms = [fb_match(m, cr) for m in res["matches"] if (m.get("competition") or {}).get("code") in codes]
        new["matches"] = sorted(ms, key=lambda m: (m["d"], m["c"]))
    for c in codes:
        sleep(6.5)
        st = safe("/competitions/%s/standings" % c)
        if st and st.get("standings"):
            blk = next((b for b in st["standings"] if b.get("type") == "TOTAL"), st["standings"][0])
            new["tables"][c] = [{"p": r.get("position"), "n": _team(r.get("team"), cr)[0], "t": _team(r.get("team"), cr)[1], "c": _team(r.get("team"), cr)[2],
                                 "pl": r.get("playedGames"), "gd": r.get("goalDifference"), "pts": r.get("points")} for r in blk.get("table", [])]
        sleep(6.5)
        sc = safe("/competitions/%s/scorers?limit=10" % c)
        if sc and sc.get("scorers"):
            new["scorers"][c] = [{"n": (r.get("player") or {}).get("name", "?"), "t": _team(r.get("team"), cr)[1], "tn": _team(r.get("team"), cr)[0], "c": _team(r.get("team"), cr)[2],
                                  "g": r.get("goals") or 0, "a": r.get("assists") or 0} for r in sc["scorers"]]
    if json.dumps(new, sort_keys=True) != json.dumps(old, sort_keys=True):
        save_json(path, new)
        log("Sport : données mises à jour.")
        return True
    log("Sport : rien de nouveau.")
    return False


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd in ("fetch", "all"):
        changed = cmd_fetch()
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as f:
                f.write("changed=%s\n" % ("true" if changed else "false"))
    if cmd in ("build", "all"):
        ping_supabase(load_json(ROOT / "config.json", {}))
        cmd_build()
    if cmd == "notify":
        cmd_notify()
    if cmd == "sport":
        cmd_sport()
    if cmd not in ("fetch", "build", "all", "notify", "sport"):
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
