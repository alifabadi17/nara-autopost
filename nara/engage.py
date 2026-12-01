"""Balas komentar otomatis di postingan Nara + daftar engagement harian (saran komentar, diposting manual)."""
import json
import re
import time
from datetime import datetime, timedelta, timezone

from . import core

STATE_PATH = core.REPO_ROOT / "replies" / "state.json"
URL_RE = re.compile(r"https?://\S+")

PERSONA = """Kamu adalah Nara (@nara.mixmatch), karakter AI stylist mix & match fashion wanita di Threads.
Bio akun menyebut Nara adalah AI. Gaya: bahasa obrolan Indonesia santai, hangat, singkat, seperti teman
yang suka padu padan baju. Boleh pakai "aku/kamu", maksimal 1 emoji.
Aturan keras:
- Jangan mengaku pernah membeli, memakai, mencoba, atau memegang produk.
- Jangan mengarang harga, stok, ukuran, bahan, diskon, atau testimoni. Kalau ditanya stok/ukuran/harga,
  minta cek langsung di halaman toko karena bisa berubah.
- Kalau ditanya apakah kamu AI / gambarnya AI: jawab jujur, iya Nara karakter AI dan visualnya dibuat AI.
- Jangan merendahkan bentuk tubuh, daerah, atau orang lain. Tidak ada klaim "bikin kurus/langsing".
- Jangan bahas politik, SARA, atau hal di luar fashion secara serius."""


def load_state(path=None):
    path = path or STATE_PATH
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"handled": {}, "engage_seen": {}}


def save_state(state, path=None):
    path = path or STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    # Simpan riwayat 60 hari terakhir saja supaya file tidak membengkak.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    for key in ("handled", "engage_seen"):
        state[key] = {k: v for k, v in state.get(key, {}).items() if (v.get("at") or "") >= cutoff}
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _ts(value):
    # Threads memakai format 2026-12-01T00:37:14+0000
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value or "")
    return datetime.fromisoformat(value) if value else None


def _allowed_links(post):
    """Link yang boleh dibagikan di balasan komentar: link afiliasi milik pemilik (affiliate_url), atau link
    produk biasa hanya bila postingan itu memang memakai link biasa ("bukan afiliasi")."""
    regular_ok = "bukan afiliasi" in (post.get("reply_text") or "").lower()
    out = []
    for p in post.get("products", []):
        if p.get("affiliate_url"):
            out.append({"item": p.get("item"), "url": p["affiliate_url"], "affiliate": True})
        elif p.get("url") and regular_ok:
            out.append({"item": p.get("item"), "url": p["url"], "affiliate": False})
    return out


def reply_prompt(post, thread, comment, links):
    lines = [PERSONA, "",
             "Tugas: putuskan apakah komentar di bawah perlu dibalas, lalu tulis balasannya.",
             "Balas hampir semua komentar yang tulus (pujian, pilihan nomor look, pertanyaan, candaan, kritik sopan).",
             "Pilih action \"skip\" hanya untuk: spam/promosi akun lain, link mencurigakan, ujaran kebencian,",
             "konten seksual, atau komentar yang isinya cuma emoji/tag teman tanpa ajakan bicara (balas emoji",
             "pendek boleh, tapi kalau ragu pilih skip).",
             "Balasan: 1–2 kalimat, maks 220 karakter, nyambung ke isi komentar dan outfit di postingan,",
             "jangan generik ('makasih kak!' saja tidak cukup), boleh balik bertanya ringan.",
             ""]
    if links:
        lines += ["Kalau penanya minta link/tempat beli, kamu BOLEH menyertakan maksimal 2 URL dari daftar ini",
                  "(salin persis, jangan buat URL lain). Label link ditambahkan otomatis, jangan tulis sendiri:"]
        lines += [f"- {l['item']}: {l['url']}" for l in links]
    else:
        lines += ["Jangan menulis URL apa pun. Kalau ditanya link, bilang link produknya ada di balasan",
                  "postingan (kalau belum muncul, nanti Nara kirim)."]
    lines += ["", f"Caption postingan Nara:\n{post.get('text', '')}", ""]
    if thread:
        lines.append("Percakapan sebelumnya (paling lama dulu):")
        lines += [f"@{c.get('username')}: {c.get('text', '')}" for c in thread]
        lines.append("")
    lines += [f"Komentar yang harus ditanggapi, dari @{comment.get('username')}:", comment.get("text", ""), "",
              'Jawab JSON saja: {"action": "reply" atau "skip", "text": "balasan", "alasan": "singkat"}']
    return "\n".join(lines)


def check_reply(text, links, limit=300):
    """Validasi balasan dari model. Kembalikan (teks_bersih, masalah_atau_None)."""
    text = (text or "").strip().strip('"').strip()
    if not text:
        return text, "balasan kosong"
    allowed = {l["url"]: l.get("affiliate", False) for l in links}
    used = [u.rstrip(".,)!") for u in URL_RE.findall(text)]
    for url in used:
        if url not in allowed:
            return text, f"URL tidak dikenal: {url}"
    if used and "afiliasi" not in text.lower():
        text += " (link afiliasi)" if any(allowed[u] for u in used) else " (link toko biasa, bukan afiliasi)"
    if len(text) > limit:
        return text, f"terlalu panjang ({len(text)} karakter)"
    return text, None


def _thread_for(comment, by_id, root_id):
    chain, seen = [], set()
    parent = (comment.get("replied_to") or {}).get("id")
    while parent and parent != root_id and parent in by_id and parent not in seen:
        seen.add(parent)
        chain.append(by_id[parent])
        parent = (by_id[parent].get("replied_to") or {}).get("id")
    return list(reversed(chain))[-6:]


def find_comments(post, convo, account, state, now, max_age_hours):
    """Komentar orang lain yang ditujukan ke Nara (ke postingan atau ke balasan Nara) dan belum ditangani."""
    root = post["threads_id"]
    by_id = {c["id"]: c for c in convo}
    mine = {c["id"] for c in convo if c.get("is_reply_owned_by_me") or c.get("username") == account}
    mine.add(root)
    if post.get("reply_id"):
        mine.add(post["reply_id"])
    answered = {(c.get("replied_to") or {}).get("id") for c in convo if c["id"] in mine}
    out = []
    for c in convo:
        if c["id"] in mine or c["id"] in state["handled"] or c["id"] in answered:
            continue
        if c.get("hide_status") not in (None, "NOT_HUSHED", "UNHUSHED"):
            continue
        if (c.get("replied_to") or {}).get("id", root) not in mine:
            continue  # obrolan antar pengguna lain, bukan ke Nara
        ts = _ts(c.get("timestamp"))
        if ts and now - ts > timedelta(hours=max_age_hours):
            continue
        out.append((c, _thread_for(c, by_id, root)))
    out.sort(key=lambda x: x[0].get("timestamp") or "")
    return out


def run_autoreply(threads, gen, posts, cfg, state, now=None, dry_run=False, log=print, pause=4):
    """Balas komentar baru. Kembalikan daftar catatan (untuk ringkasan)."""
    now = now or datetime.now(timezone.utc)
    account = cfg.get("account", "")
    horizon = now - timedelta(days=cfg.get("autoreply_days", 7))
    limit = cfg.get("autoreply_max_per_run", 8)
    max_age = cfg.get("autoreply_max_comment_age_hours", 72)
    notes, sent = [], 0
    for post in posts:
        if post.get("status") != "posted" or not post.get("threads_id") or not post.get("posted_at"):
            continue
        if datetime.fromisoformat(post["posted_at"]) < horizon:
            continue
        convo = threads.conversation(post["threads_id"])
        links = _allowed_links(post)
        for comment, thread in find_comments(post, convo, account, state, now, max_age):
            if sent >= limit:
                notes.append(f"batas {limit} balasan per putaran tercapai; sisanya putaran berikutnya")
                return notes
            record = {"at": now.isoformat(timespec="seconds"), "post": post["id"],
                      "username": comment.get("username"), "comment": comment.get("text", "")}
            try:
                answer = gen(reply_prompt(post, thread, comment, links)) or {}
            except Exception as e:  # noqa: BLE001
                notes.append(f"@{comment.get('username')}: model gagal ({e}); dicoba lagi nanti")
                continue
            if answer.get("action") != "reply":
                record.update(action="skip", reason=answer.get("alasan", ""))
                notes.append(f"lewati @{comment.get('username')}: {comment.get('text', '')[:60]!r} ({record['reason']})")
            else:
                text, problem = check_reply(answer.get("text"), links)
                if problem:
                    record.update(action="skip", reason=f"ditolak pemeriksa: {problem}", draft=text)
                    notes.append(f"lewati @{comment.get('username')}: {problem}")
                elif dry_run:
                    notes.append(f"[uji] @{comment.get('username')}: {comment.get('text', '')[:80]!r} → {text!r}")
                    continue  # mode uji: jangan tandai sudah ditangani
                else:
                    try:
                        reply_id = threads.post(text, reply_to_id=comment["id"])
                    except Exception as e:  # noqa: BLE001
                        notes.append(f"GAGAL membalas @{comment.get('username')}: {e}")
                        continue  # coba lagi putaran berikutnya
                    record.update(action="reply", text=text, reply_id=reply_id)
                    sent += 1
                    notes.append(f"balas @{comment.get('username')}: {text!r}")
                    time.sleep(pause)
            if not dry_run:
                state["handled"][comment["id"]] = record
    return notes


# ---------- engagement harian ----------

def engage_prompt(items):
    lines = [PERSONA, "",
             "Tugas: untuk tiap postingan orang lain di bawah, tulis SATU saran komentar yang akan diketik",
             "manual oleh pemilik akun Nara. Komentar harus spesifik ke isi postingan itu (sebut detailnya),",
             "tulus, 1 kalimat (maks 150 karakter), tidak promosi, tidak menyebut akun Nara, tanpa link,",
             "tanpa 'cek profilku'. Kalau postingan tidak cocok dikomentari Nara (bukan soal fashion/gaya,",
             "sensitif, jualan murni, atau isinya tidak jelas), isi komentar dengan string kosong.",
             "Juga beri nilai cocok 1-5 (5 = sangat relevan untuk audiens fashion wanita).", ""]
    for i, it in enumerate(items, 1):
        lines.append(f"[{i}] @{it.get('username')}: {(it.get('text') or '')[:400]}")
    lines += ["", 'Jawab JSON saja: {"saran": [{"no": 1, "cocok": 4, "komentar": "..."}, ...]}']
    return "\n".join(lines)


def collect_candidates(threads, cfg, state, now, log=print):
    account = cfg.get("account", "")
    max_age = timedelta(hours=cfg.get("engage_max_post_age_hours", 72))
    seen, out, own_only = set(), [], 0
    for kw in cfg.get("engage_keywords", []):
        for search_type in ("RECENT", "TOP"):
            try:
                results = threads.keyword_search(kw, search_type=search_type, limit=25)
            except Exception as e:  # noqa: BLE001
                log(f"cari {kw!r} ({search_type}) gagal: {e}")
                continue
            for r in results:
                if r.get("username") == account:
                    own_only += 1
                    continue
                if r["id"] in seen or r["id"] in state["engage_seen"] or not (r.get("text") or "").strip():
                    continue
                ts = _ts(r.get("timestamp"))
                if ts and now - ts > max_age:
                    continue
                seen.add(r["id"])
                out.append(r)
    return out, own_only


def render_engage(picks, now, cfg):
    tanggal = core.fmt_local(now, cfg).rsplit(" ", 2)[0]
    lines = [f"Daftar engagement **{tanggal}** — {len(picks)} postingan. Kira-kira 10 menit.",
             "",
             "Cara pakai: buka link, baca postingannya, like, lalu komentar. Saran komentar boleh diubah supaya",
             "terasa seperti kamu sendiri. Centang setelah selesai (opsional, hanya untuk catatan).",
             "Diposting **manual** oleh kamu, bukan bot: aman dari deteksi otomasi Threads.",
             ""]
    for i, (item, saran) in enumerate(picks, 1):
        snippet = re.sub(r"\s+", " ", item.get("text") or "")[:140]
        lines += [f"- [ ] **{i}. @{item.get('username')}** · {item.get('permalink')}",
                  f"  > {snippet}",
                  f"  Saran komentar: `{saran}`", ""]
    lines.append("_Dibuat otomatis oleh workflow Engagement harian. Saran ditulis AI, periksa sebelum dikirim._")
    return "\n".join(lines)


def run_engage(threads, gen, gh, cfg, state, now=None, dry_run=False, log=print):
    now = now or datetime.now(timezone.utc)
    items, own_only = collect_candidates(threads, cfg, state, now, log=log)
    if not items:
        msg = "Tidak ada postingan orang lain dari pencarian kata kunci."
        if own_only:
            msg += (" Pencarian hanya mengembalikan postingan akun sendiri: aplikasi Threads belum punya izin"
                    " threads_keyword_search yang disetujui Meta.")
        log(msg)
        return None
    items = items[:40]
    answer = gen(engage_prompt(items)) or {}
    scored = []
    for s in answer.get("saran", []):
        idx = (s.get("no") or 0) - 1
        komentar = (s.get("komentar") or "").strip()
        if 0 <= idx < len(items) and komentar and not URL_RE.search(komentar):
            scored.append((s.get("cocok") or 0, idx, komentar))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picks = [(items[i], k) for score, i, k in scored if score >= 3][: cfg.get("engage_per_day", 15)]
    if not picks:
        log("Model tidak menemukan postingan yang cocok hari ini.")
        return None
    body = render_engage(picks, now, cfg)
    if dry_run:
        log(body)
        return None
    for item, _ in picks:
        state["engage_seen"][item["id"]] = {"at": now.isoformat(timespec="seconds")}
    title = "Engagement harian " + core.fmt_local(now, cfg).rsplit(" ", 2)[0]
    return gh.replace_engage_issue(title, body)


def sample_reply(gen, posts):
    """Untuk mode uji: buat contoh balasan atas komentar rekaan, supaya model dan gaya bisa dicek."""
    posted = [p for p in posts if p.get("status") == "posted" and p.get("threads_id")]
    if not posted:
        return None
    post = sorted(posted, key=lambda p: p.get("posted_at", ""))[-1]
    comment = {"username": "contoh", "text": "aku pilih nomor 2, cardigannya lucu! ini beli di mana kak?"}
    answer = gen(reply_prompt(post, [], comment, _allowed_links(post))) or {}
    text, problem = check_reply(answer.get("text"), _allowed_links(post))
    return f"[contoh] {comment['text']!r} → {answer.get('action')}: {text!r}" + (f" (DITOLAK: {problem})" if problem else "")
