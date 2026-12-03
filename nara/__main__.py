"""Perintah: python -m nara [validate|sync|post|generate|watermark|gemini-test|insights|refresh-token|whoami|balas-komentar|engagement] [--uji]"""
import os
import sys

from . import core
from .threads_api import Threads, ThreadsError, refresh_or_exchange


def _threads():
    return Threads(os.environ.get("THREADS_TOKEN", "").strip())


def cmd_validate():
    cfg = core.load_config()
    bad = 0
    for post in core.load_posts():
        probs = core.validate(post, cfg)
        if probs:
            bad += 1
            print(f"{post['_path'].name}: " + "; ".join(probs))
    print("Semua antrean valid." if not bad else f"{bad} file bermasalah.")
    return 1 if bad else 0


def cmd_sync():
    from .github_api import GitHub
    cfg = core.load_config()
    number, approved = core.sync_issue(GitHub(), core.load_posts(), cfg)
    print(f"Issue #{number} diperbarui, {len(approved)} disetujui.")
    return 0


def cmd_post():
    from .github_api import GitHub
    cfg = core.load_config()
    gh = GitHub()
    posts = core.load_posts()
    number, approved = core.sync_issue(gh, posts, cfg)
    if not os.environ.get("THREADS_TOKEN", "").strip():
        print("THREADS_TOKEN belum diisi: antrean disinkronkan, posting dilewati.")
        return 0
    done, errors, notes = core.run_posting(_threads(), posts, approved, cfg)
    if done or errors or notes:
        core.sync_issue(gh, core.load_posts(), cfg)
        msg = []
        for p in done:
            msg.append(f"Terposting `{p['id']}`: {p.get('permalink') or p['threads_id']}")
        msg += notes
        for e in errors:
            msg.append(f"Gagal: {e}")
        gh.comment(number, "\n".join(msg))
    for e in errors:
        print("ERROR:", e, file=sys.stderr)
    return 1 if errors else 0


def cmd_insights():
    cfg = core.load_config()
    n = core.run_insights(_threads(), core.load_posts(), cfg)
    print(f"Insight diperbarui untuk {n} postingan.")
    return 0


def cmd_refresh_token(out_path):
    token = os.environ.get("THREADS_TOKEN", "").strip()
    secret = os.environ.get("THREADS_APP_SECRET", "").strip()
    new_token, expires_in, how = refresh_or_exchange(token, secret)
    me = Threads(new_token).me()
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(new_token)
    days = round((expires_in or 0) / 86400)
    print(f"Token diperbarui lewat {how} untuk @{me.get('username')}; berlaku ±{days} hari.")
    return 0


def cmd_watermark():
    from .watermark import process_dir
    cfg = core.load_config()
    text = cfg.get("watermark_text")
    if not text:
        print("watermark_text kosong di config.json, dilewati.")
        return 0
    n = sum(process_dir(core.REPO_ROOT / d, text) for d in ("images", "images/bank"))
    print(f"{n} gambar diberi watermark.")
    return 0


def _gemini_key():
    return os.environ.get("GEMINI_API_KEY", "").strip()


def _pick_model(key, cfg):
    from .gemini import image_models
    if cfg.get("gemini_model"):
        return cfg["gemini_model"]
    models = image_models(key)
    if not models:
        raise RuntimeError("Tidak ada model gambar yang tersedia untuk API key ini")
    return models[0]


def cmd_generate():
    from .gemini import generate_image, GeminiError
    key = _gemini_key()
    if not key:
        print("GEMINI_API_KEY belum diisi: gambar dibuat manual.")
        return 0
    cfg = core.load_config()
    if not cfg.get("gen_max_per_day"):
        print("Pembuat gambar otomatis dimatikan (gen_max_per_day = 0).")
        return 0
    posts = core.load_posts()
    if not any(p.get("image_prompt") for p in core.pending(posts)):
        return 0
    try:
        model = _pick_model(key, cfg)
    except (GeminiError, RuntimeError) as e:
        print(f"Gemini tidak bisa dipakai: {e}")
        return 0
    gen = lambda prompt, refs: generate_image(key, model, prompt, refs, cfg.get("image_aspect_ratio", "4:5"))
    n = core.run_generate(gen, posts, cfg)
    print(f"{n} gambar dibuat dengan {model}.")
    return 0


def cmd_gemini_test():
    """Cek model gambar apa saja yang bisa dipakai API key ini dan coba buat 1 gambar."""
    from .gemini import image_models, generate_image, GeminiError
    out_dir = core.REPO_ROOT / "reports"
    out_dir.mkdir(exist_ok=True)
    lines = ["# Tes Gemini API", ""]
    key = _gemini_key()
    if not key:
        lines.append("GEMINI_API_KEY belum diisi di Secrets.")
    else:
        try:
            models = image_models(key)
            lines.append("Model gambar tersedia: " + (", ".join(models) or "(tidak ada)"))
        except GeminiError as e:
            models = []
            lines.append(f"Gagal membaca daftar model: {e}")
        prompt = ("Foto fashion realistis seorang perempuan muda Indonesia memakai kemeja putih oversized "
                  "dan celana kulot krem, berdiri di depan dinding polos, cahaya natural, potret 4:5.")
        for model in models[:4]:
            try:
                data, mime = generate_image(key, model, prompt)
                ext = ".png" if "png" in (mime or "") else ".jpg"
                (out_dir / f"gemini-test{ext}").write_bytes(data)
                lines.append(f"\nBERHASIL dengan `{model}` ({len(data) // 1024} KB). Gambar: reports/gemini-test{ext}")
                break
            except GeminiError as e:
                lines.append(f"\nGAGAL `{model}`: {e}")
    (out_dir / "gemini-test.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


def cmd_fetch_products():
    """Unduh foto produk (products/urls.json) menjadi JPG di products/ untuk dilampirkan ke Gem."""
    import io
    import json
    import urllib.request
    from PIL import Image
    folder = core.REPO_ROOT / "products"
    urls = json.loads((folder / "urls.json").read_text())
    n = 0
    for name, url in urls.items():
        out = folder / f"{name}.jpg"
        if out.exists():
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        Image.open(io.BytesIO(data)).convert("RGB").save(out, "JPEG", quality=92)
        n += 1
        print(f"foto produk: {out.name}")
    print(f"{n} foto produk diunduh.")
    return 0


def cmd_boards():
    from .board import run_boards
    n = run_boards(core.load_posts(), core.REPO_ROOT, core.save_post)
    print(f"{n} papan outfit dibuat.")
    return 0


def _summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path and lines:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(f"- {l}" if not l.startswith(("#", "-", " ", ">")) else l for l in lines) + "\n")


def cmd_balas_komentar(dry_run):
    from . import engage
    from .gemini import TextGen
    cfg = core.load_config()
    if not cfg.get("autoreply_enabled") and not dry_run:
        print("Balas komentar otomatis dimatikan (autoreply_enabled = false).")
        return 0
    gen = TextGen(_gemini_key(), cfg.get("text_model", ""))
    state = engage.load_state()
    notes = engage.run_autoreply(_threads(), gen, core.load_posts(), cfg, state, dry_run=dry_run)
    if not dry_run:
        engage.save_state(state)
    if dry_run:
        notes.append(engage.sample_reply(gen, core.load_posts()) or "tidak ada postingan untuk contoh")
    lines = [f"model: {gen.model or '-'}"] + (notes or ["tidak ada komentar baru"])
    print("\n".join(lines))
    _summary(["# Balas komentar" + (" (uji, tidak diposting)" if dry_run else "")] + lines)
    return 0


def cmd_engagement(dry_run):
    from . import engage
    from .gemini import TextGen
    from .github_api import GitHub
    cfg = core.load_config()
    gen = TextGen(_gemini_key(), cfg.get("text_model", ""))
    state = engage.load_state()
    logs = []
    log = lambda m: (print(m), logs.append(m))
    number = engage.run_engage(_threads(), gen, None if dry_run else GitHub(), cfg, state, dry_run=dry_run, log=log)
    if number:
        engage.save_state(state)
        log(f"Daftar engagement dibuat: issue #{number}")
    _summary(["# Engagement harian" + (" (uji)" if dry_run else "")] + logs)
    return 0


def cmd_optimize():
    from .watermark import optimize_pending
    n = optimize_pending(core.load_posts(), core.REPO_ROOT)
    print(f"{n} gambar dirapikan untuk Threads.")
    return 0


def cmd_whoami():
    me = _threads().me()
    print(f"Token valid untuk @{me.get('username')} (id {me.get('id')}).")
    return 0


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    try:
        if cmd == "validate":
            return cmd_validate()
        if cmd == "sync":
            return cmd_sync()
        if cmd == "post":
            return cmd_post()
        if cmd == "insights":
            return cmd_insights()
        if cmd == "refresh-token":
            return cmd_refresh_token(argv[1] if len(argv) > 1 else "new_token.txt")
        if cmd == "watermark":
            return cmd_watermark()
        if cmd == "generate":
            return cmd_generate()
        if cmd == "gemini-test":
            return cmd_gemini_test()
        if cmd == "fetch-products":
            return cmd_fetch_products()
        if cmd == "boards":
            return cmd_boards()
        dry = "--uji" in argv
        if cmd == "balas-komentar":
            return cmd_balas_komentar(dry)
        if cmd == "engagement":
            return cmd_engagement(dry)
        if cmd == "optimize":
            return cmd_optimize()
        if cmd == "whoami":
            return cmd_whoami()
    except ThreadsError as e:
        print(f"ERROR Threads: {e}", file=sys.stderr)
        return 1
    print(f"Perintah tidak dikenal: {cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
