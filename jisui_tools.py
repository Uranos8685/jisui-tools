"""本のスキャン画像用のツール。カバーを表・裏・表そで・裏そで（と背）に分割し、見開きの2ページを結合する。"""
import ctypes
import io
import json
import re
import sys
import tkinter as tk
from collections import deque
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np
from PIL import Image, ImageCms, ImageOps, ImageTk

Image.MAX_IMAGE_PIXELS = 1_000_000_000

EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp"}
# カバーの外側を上にして広げたときの、左からの並び
ORDER = {
    "右綴じ": ["表そで", "表", "背", "裏", "裏そで"],
    "左綴じ": ["裏そで", "裏", "背", "表", "表そで"],
}
COLORS = {"表": "#e8590c", "裏": "#1971c2", "背": "#868e96", "表そで": "#f08c00", "裏そで": "#0c8599"}
PARTS = ["表", "裏", "表そで", "裏そで", "背"]   # 設定欄に並べる順
STEM = "{元}"   # 名前の欄で、元のファイル名（拡張子なし）に置き換わる部分
DEFAULT_PARTS = {p: {"save": p != "背", "name": f"{STEM}_{p}"} for p in PARTS}
BOOK_MM = 180   # 解像度が分からないときに仮定するカバーの高さ
DEFAULT_OPTIONS = {"auto": True, "cut_mm": 2.0, "join_name": "{前}-{後}", "join_auto": True,   # {前}{後} は元の2ページの名前
                   "jpeg_quality": 100}
SETTINGS = Path(__file__).with_name("jisui_tools_settings.json")
# 縦線6本と横線2本の初期位置（画像の幅と高さに対する比率）
DEFAULT_X = [0.0, 0.205, 0.482, 0.518, 0.795, 1.0]
DEFAULT_Y = [0.0, 1.0]


# ---- 画像処理（画面とは独立） ----

def load_image(path):
    """画像を開き、EXIFの回転を反映する。戻り値は (画像, 保存用の情報)。"""
    # 圧縮TIFFをパスから直接読み書きするとPythonごと落ちる環境があるため、メモリーを経由する
    with Image.open(io.BytesIO(Path(path).read_bytes())) as src:
        src.load()
        meta = {
            "format": "JPEG" if src.format == "MPO" else src.format,
            "dpi": src.info.get("dpi"),
            "icc": src.info.get("icc_profile"),
            "compression": src.info.get("compression"),
        }
        swapped = src.getexif().get(0x0112) in (5, 6, 7, 8)
        img = ImageOps.exif_transpose(src)
    if swapped and meta["dpi"]:
        meta["dpi"] = meta["dpi"][::-1]
    return img, meta


def part_ranges(xs, cut=0):
    """左から5つの部分の横の範囲。折り目4本を中心に cut 画素の帯を除く（最低1画素は残す）。"""
    out = []
    for i in range(5):
        a = xs[i] + (cut - cut // 2 if i > 0 else 0)
        b = xs[i + 1] - (cut // 2 if i < 4 else 0)
        if b <= a:
            a = (xs[i] + xs[i + 1]) // 2
            b = a + 1
        out.append((a, b))
    return out


def cut_pixels(cut_mm, dpi, height):
    """切り落とす幅（mm）を画素数に直す。解像度が不明か不自然なら、カバーの高さから見積もる。"""
    if dpi and dpi[0] > 0 and dpi[1] > 0 and 90 <= height / float(dpi[1]) * 25.4 <= 450:
        return round(cut_mm * float(dpi[0]) / 25.4)
    return round(cut_mm * height / BOOK_MM)


def split_image(img, xs, ys, binding, names, cut=0):
    """{部位名: 画像} を返す。xs（6個）と ys（2個）は元画像の画素の境界。names は保存する部位。"""
    ranges = part_ranges(xs, cut)
    return {
        name: img.crop((ranges[i][0], ys[0], ranges[i][1], ys[1]))
        for i, name in enumerate(ORDER[binding])
        if name in names
    }


def file_stem(template, src_path):
    """名前の欄の内容を、拡張子なしのファイル名に直す。"""
    text = template.strip()
    if Path(text).suffix.lower() in EXTS:
        text = text[:-len(Path(text).suffix)]
    return text.replace(STEM, Path(src_path).stem)


def check_names(templates, src_path):
    """{部位名: 名前の欄} を調べ、問題があれば説明を返す。なければ None。"""
    if not templates:
        return "保存する部分が1つも選ばれていません。"
    seen = {}
    for part, template in templates.items():
        stem = file_stem(template, src_path)
        if not stem:
            return f"「{part}」の名前が空です。"
        if re.search(r'[<>:"/\\|?*\x00-\x1f]', stem):
            return f'「{part}」の名前に使えない文字があります。\n使えない文字：< > : " / \\ | ? *'
        if re.fullmatch(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", stem.split(".")[0].strip(), re.I):
            return f"「{part}」の名前「{stem}」は、Windowsでは使えません。"
        if stem.lower() in seen:
            return f"「{seen[stem.lower()]}」と「{part}」の名前が同じです。"
        seen[stem.lower()] = part
    return None


def output_paths(templates, src_path, out_dir):
    """{部位名: 保存先}。同名ファイルがあれば、全部の末尾に同じ番号を付ける。"""
    n = 1
    while True:
        tag = "" if n == 1 else f" ({n})"
        paths = {k: Path(out_dir) / f"{file_stem(t, src_path)}{tag}{Path(src_path).suffix}"
                 for k, t in templates.items()}
        if not any(p.exists() for p in paths.values()):
            return paths
        n += 1


def save_parts(parts, meta, paths, quality=100):
    """元の形式で paths（部位名: 保存先）に保存する。quality はJPEGの品質（1〜100）。"""
    fmt = meta["format"]
    opts = {}
    if meta["dpi"]:
        opts["dpi"] = tuple(float(v) for v in meta["dpi"])
    if meta["icc"]:
        opts["icc_profile"] = meta["icc"]
    if fmt == "JPEG":
        opts.update(quality=quality, subsampling=0)
    elif fmt == "WEBP":
        opts["quality"] = 95
    elif fmt == "TIFF":
        comp = meta["compression"]
        lossless = ("raw", "tiff_lzw", "tiff_adobe_deflate", "packbits", "group3", "group4")
        opts["compression"] = comp if comp in lossless else "tiff_lzw"
    encoded = {}
    for name, im in parts.items():
        buf = io.BytesIO()
        im.save(buf, format=fmt, **opts)
        encoded[name] = buf.getvalue()
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    for name, data in encoded.items():   # 全部の変換に成功してから書き出す
        with open(paths[name], "xb") as f:
            f.write(data)
    return list(paths.values())


def load_settings():
    """部位ごとの設定を読む。読めない項目は初期値にする。"""
    parts = {p: dict(v) for p, v in DEFAULT_PARTS.items()}
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))["parts"]
        for p in PARTS:
            if isinstance(saved[p]["save"], bool) and isinstance(saved[p]["name"], str):
                parts[p] = {"save": saved[p]["save"], "name": saved[p]["name"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return parts


def load_options():
    options = dict(DEFAULT_OPTIONS)
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
        for key in ("auto", "join_auto"):
            if isinstance(saved.get(key), bool):
                options[key] = saved[key]
        cut = saved.get("cut_mm")
        if isinstance(cut, (int, float)) and not isinstance(cut, bool) and 0 <= cut <= 20:
            options["cut_mm"] = float(cut)
        quality = saved.get("jpeg_quality")
        if type(quality) is int and 1 <= quality <= 100:
            options["jpeg_quality"] = quality
        if isinstance(saved.get("join_name"), str):
            options["join_name"] = saved["join_name"]
    except (OSError, ValueError, AttributeError):
        pass
    return options


def store_settings(parts, options):
    try:
        SETTINGS.write_text(json.dumps({"parts": parts, **options}, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass   # 設定を残せなくても、画像の保存は続ける


def to_pixels(ratios, size):
    """比率を画素の境界に直す。順序を保ち、各区間を1画素以上にする。"""
    n = len(ratios)
    out = []
    for i, r in enumerate(ratios):
        low = out[-1] + 1 if out else 0
        out.append(max(low, min(round(r * size), size - (n - 1 - i))))
    return out


def move_line(lines, i, pos, size):
    """線を動かす。隣の線と画像の端は越えない。"""
    low = lines[i - 1] + 1 if i > 0 else 0
    high = lines[i + 1] - 1 if i < len(lines) - 1 else size
    lines[i] = max(low, min(int(pos), high))


def natural_key(path):
    """「2」が「10」より前に来る並べ方。"""
    return str(path.parent).lower(), [int(t) if i % 2 else t for i, t in enumerate(re.split(r"(\d+)", path.name.lower()))]


def collect_images(names):
    """ファイルとフォルダーの一覧から、対応している画像を集める。"""
    files = []
    for p in map(Path, names):
        if p.is_dir():
            files += sorted(q for q in p.iterdir() if q.suffix.lower() in EXTS)
        elif p.suffix.lower() in EXTS:
            files.append(p)
    return files


# ---- 見開きの結合（画面とは独立） ----

def _to_rgb(img, icc):
    """sRGBのRGB画像に直す。透明な部分は白にする。"""
    if img.mode.startswith("I;16"):
        img = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8))
    if img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info:
        img = img.convert("RGBA")
        white = Image.new("RGBA", img.size, "white")
        img = Image.alpha_composite(white, img).convert("RGB")
    elif img.mode not in ("L", "RGB", "CMYK"):
        img = img.convert("L" if img.mode == "1" else "RGB")
    if icc:
        try:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            space = {"GRAY": "L"}.get(profile.profile.xcolor_space.strip(), profile.profile.xcolor_space.strip())
            if space == img.mode or (space == "L" and img.mode == "RGB"):
                return ImageCms.profileToProfile(img.convert(space), profile, ImageCms.createProfile("sRGB"),
                                                 outputMode="RGB")
        except (ImageCms.PyCMSError, OSError):
            pass   # 壊れたプロファイルは無いものとして扱う
    return img.convert("RGB")


def match_pages(a, b, icc_a, icc_b):
    """2ページの色の形式をそろえる。戻り値は (画像, 画像, ICCプロファイル)。"""
    if a.mode == b.mode and a.mode != "P" and icc_a == icc_b:
        return a, b, icc_a
    if {a.mode, b.mode} <= {"1", "L"}:
        return a.convert("L"), b.convert("L"), icc_a or icc_b
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes() if icc_a or icc_b else None
    return _to_rgb(a, icc_a), _to_rgb(b, icc_b), srgb


def common_rows(heights, tops):
    """上下にずらした2ページの両方がある範囲（上, 下）。"""
    return max(tops), min(tops[0] + heights[0], tops[1] + heights[1])


def join_pages(left, right, trim, tops, crop=(0, 0, 0, 0)):
    """左右のページをつなぐ。trim はのど側を切る幅、tops は上端の位置（どちらも左, 右の画素数）。

    crop は、つないだ画像の外側を切る幅（左, 上, 右, 下）。
    """
    y0, y1 = common_rows((left.height, right.height), tops)
    y0, y1 = y0 + crop[1], y1 - crop[3]
    a = left.crop((crop[0], y0 - tops[0], left.width - trim[0], y1 - tops[0]))
    b = right.crop((trim[1], y0 - tops[1], right.width - crop[2], y1 - tops[1]))
    out = Image.new(a.mode, (a.width + b.width, y1 - y0))
    out.paste(a, (0, 0))
    out.paste(b, (a.width, 0))
    return out


# ---- 見開きの自動位置合わせ（画面とは独立） ----

ALIGN_MM = 5      # 上下のずれを探す範囲
LOST_MM = 3.5     # のどで失われた絵の幅として考える上限


def _gutter_strip(img, mm, right):
    """のど側の約9mmを、のどの端が0列目になる向きで取り出す。縦横とも1mmあたり12画素以下に縮める。"""
    w = min(img.width, round(9 * mm))
    part = img.crop((0, 0, w, img.height) if right else (img.width - w, 0, img.width, img.height))
    if part.mode.startswith("I;16"):
        part = Image.fromarray((np.asarray(part) >> 8).astype(np.uint8))
    k = min(1.0, 12 / mm)
    part = part.convert("RGB").resize((max(1, round(w * k)), max(1, round(img.height * k))), Image.Resampling.BOX)
    a = np.asarray(part, np.float32)
    return a if right else a[:, ::-1]


def _gutter_edge(a, u):
    """のどの端に写り込んだ、色がそろった細い帯の幅を返す。なければ 0。u は1mmの画素数。"""
    # 白黒2値の粒や汚れに惑わされないよう、縦に約1mm（2値なら3mm）ならしてから調べる
    binary = ((a < 1) | (a > 254)).mean() > 0.98
    r = max(1, round((1.5 if binary else 0.5) * u))
    cum = np.cumsum(np.pad(a[:, : round(4 * u) + 1], ((r + 1, r), (0, 0), (0, 0)), mode="edge"), axis=0, dtype=np.float64)
    a = (cum[2 * r + 1:] - cum[:-2 * r - 1]) / (2 * r + 1)
    bg = np.median(a[:, :2].reshape(-1, 3), axis=0)
    mask = np.abs(a[:, : round(4 * u)] - bg).max(axis=2) > (48 if binary else 24)
    if mask[:, 0].mean() > 0.2:
        return 0
    run = mask[:, :-1] & mask[:, 1:]
    hit = run.any(axis=1)
    if hit.mean() < 0.12:
        return 0
    y, x = np.nonzero(hit)[0], run.argmax(axis=1)[hit].astype(float)
    # 白地に線の絵では一部の行にしか境目が出ないので、いちばん多くの行がそろう直線を探す
    best = (0, 0, 0)
    for slope in np.arange(-10, 11) / 1000:
        flat = np.sort(x - slope * (y - len(a) / 2))
        n = np.searchsorted(flat, flat + 0.3 * u) - np.arange(len(flat))
        i = int(n.argmax())
        if n[i] > best[0]:
            best = (int(n[i]), float(flat[i]) + 0.15 * u, slope)
    n, mid, slope = best
    if n < 0.45 * len(y) or not 1 <= mid <= 2.5 * u:
        return 0
    return int(np.ceil(mid + abs(slope) * len(a) / 2 + 0.2 * u))


def _paper_rows(a, u):
    """上下の背景と紙の端を除いた行の範囲。紙の端同士を合わせてしまわないようにする。"""
    n = len(a)
    ends = []
    for rows in (a, a[::-1]):
        bg = np.median(rows[: max(2, round(0.3 * u))].reshape(-1, 3), axis=0)
        plain = (np.abs(rows[: round(15 * u)] - bg).max(axis=2) < 24).mean(axis=1) > 0.9
        t = len(plain) if plain.all() else int(plain.argmin())
        ends.append(max(round(0.02 * n), t + round(1.2 * u)))
    return ends[0], n - ends[1]


def _profile(a, start, width, u):
    """のど際の縦の色の並び。細かい網点と、ゆるやかな明るさの差を除く。"""
    p = a[:, start:start + width].mean(axis=1)
    for size in (0.35 * u, 0.35 * u):
        r = max(1, round(size / 2))
        q = np.concatenate([np.repeat(p[:1], r, 0), p, np.repeat(p[-1:], r, 0)])
        cum = np.concatenate([np.zeros((1, 3)), np.cumsum(q, axis=0, dtype=np.float64)])
        p = (cum[2 * r + 1:] - cum[:-2 * r - 1]) / (2 * r + 1)
    # ゆるやかな濃淡だけでは位置が決まらないので、細かい変化を強めて加える
    r = round(1.5 * u)
    q = np.concatenate([np.repeat(p[:1], r, 0), p, np.repeat(p[-1:], r, 0)])
    cum = np.concatenate([np.zeros((1, 3)), np.cumsum(q, axis=0, dtype=np.float64)])
    fine = p - (cum[2 * r + 1:] - cum[:-2 * r - 1]) / (2 * r + 1)
    return fine + 0.15 * p


def _match(p, q, starts, size, reach, rows=None):
    """p の各区間を q の中で上下にずらして比べる。戻り値は (区間, ずれ) の一致度。q の rows の外は -1。"""
    lo, hi = rows or (0, len(q))
    lags = np.arange(-reach, reach + 1)
    out = np.full((len(starts), len(lags)), -1.0)
    for i, s in enumerate(starts):
        x = p[s:s + size]
        x = x - x.mean(axis=0)
        ok = (s + lags >= lo) & (s + lags + size <= hi)
        if not ok.any():
            continue
        y = q[(s + lags[ok])[:, None] + np.arange(size)[None]]
        y = y - y.mean(axis=1, keepdims=True)
        out[i, ok] = (x[None] * y).sum(axis=(1, 2)) / np.sqrt((x ** 2).sum() * (y ** 2).sum(axis=(1, 2)) + 9 * size)
    return out


def _fit_rows(a, b, u):
    """左の帯 a と右の帯 b の上下のずれを求める。戻り値は合い具合をまとめた辞書か None。

    のどで絵が欠けていると、斜めの線は欠けた幅だけずれて見える。区間ごとに絵柄の傾きを測り、
    「ずれ＋欠けた幅×傾き」がどの区間でも合う組を探すことで、斜めの線に引っぱられないようにする。
    """
    width, deep, skip = max(2, round(0.7 * u)), round(1.4 * u), max(1, round(0.1 * u))
    rows_a, rows_b = _paper_rows(a, u), _paper_rows(b, u)
    pa, pb = _profile(a, skip, width, u), _profile(b, skip, width, u)
    size = round(11 * u)
    starts = np.arange(rows_a[0], rows_a[1] - size, round(5.5 * u))
    if len(starts) < 6:
        return None
    reach = round((ALIGN_MM + LOST_MM * 1.3 + 1) * u)
    match = _match(pa, pb, starts, size, reach, rows_b)
    # 傾き：奥の帯からのどへ進むときの、1画素あたりの上下の動き
    r = round(2.2 * u)
    own = _match(pa, _profile(a, skip + deep, width, u), starts, size, r)
    slope = np.clip(-(own.argmax(axis=1) - r) / deep, -1.3, 1.3)
    # 模様がはっきりしていて、傾きも測れた区間だけを使う
    weight = np.clip((np.array([pa[s:s + size].std(axis=0).max() for s in starts]) - 1.5) / 6, 0, 1)
    weight = weight * (own.max(axis=1) > 0.5)
    used = weight > 0.3
    if used.sum() < 3:
        return None
    index = np.arange(len(starts))
    lag = np.arange(-round(ALIGN_MM * u), round(ALIGN_MM * u) + 1)
    totals = []
    for gap in np.arange(0, LOST_MM * u + 1, max(1, 0.25 * u)):
        move = np.round((gap + width) * slope).astype(int)
        score = match[index[:, None], np.clip(lag[None] + reach + move[:, None], 0, 2 * reach)]
        w = weight[:, None] * (score > -1)
        total = (w * np.clip(score, -0.2, 1)).sum(axis=0) / np.maximum(w.sum(axis=0), 1e-6)
        totals.append((np.where(w.sum(axis=0) > 0.6 * weight.sum(), total, -9), score))
    best = np.max([t for t, _ in totals], axis=0)
    j = int(best.argmax())
    at = totals[int(np.argmax([t[j] for t, _ in totals]))][1][:, j]
    away = np.abs(lag - lag[j])
    hits = np.nonzero((at > 0.75) & used)[0]
    apart = 0   # 隣の区間は半分重なるので、重ならない区間だけでも数える
    last = -2
    for i in hits:
        if i - last >= 2:
            apart, last = apart + 1, i
    return {"lag": int(lag[j]), "mm": abs(int(lag[j])) / u, "score": float(best[j]),
            "margin": float(best[j] - best[away > 0.8 * u].max()),   # 離れた位置の候補との差
            "spread": float(away[best > best[j] - 0.03].max() / u),   # 同じくらい合う位置の広がり（mm）
            "support": len(hits), "apart": apart, "used": int(used.sum())}


def align_pages(left, right, meta_left, meta_right, fixed=(None, None)):
    """左右の絵がつながる位置を探す。見つからなければ None。

    戻り値は {"trim": のど側を切る幅（左, 右）, "shift": 左ページを下げる画素数, "sure": 確かか}。
    fixed は手で決めた切る幅で、その側は変えない。
    """
    scales = [cut_pixels(100, m["dpi"], img.height) / 100 for img, m in ((left, meta_left), (right, meta_right))]
    mm = scales[0]
    if meta_left["dpi"] and meta_right["dpi"] and abs(scales[0] - scales[1]) > 0.03 * mm:
        return None   # 解像度が違うと絵の大きさが合わない
    if mm < 2 or min(left.width, right.width) < 30 * mm or min(left.height, right.height) < 90 * mm:
        return None
    strips = _gutter_strip(left, mm, False), _gutter_strip(right, mm, True)
    u = min(mm, 12.0)
    choices = [dict.fromkeys([0, _gutter_edge(a, u)] if f is None else [min(round(f * u / mm), round(5 * u))])
               for a, f in zip(strips, fixed)]
    best, trim, top, fits = None, (0, 0), -9, {}
    for x in choices[0]:
        for y in choices[1]:
            fit = fits[x, y] = _fit_rows(strips[0][:, x:], strips[1][:, y:], u)
            value = fit["score"] * min(1, fit["support"] / 4) if fit else -9
            if fit and value > top + (0.02 if best else 0):
                best, trim, top = fit, (x, y), value
    if not best or best["mm"] > ALIGN_MM - 0.3 or best["spread"] > 0.5 \
            or best["score"] < 0.45 or best["margin"] < 0.15 or best["support"] < 2:
        return None
    # ずれが大きいほど偶然の一致を疑い、高い一致度を求める
    sure = best["score"] >= 0.58 + 0.06 * best["mm"] and best["margin"] >= 0.22 and best["spread"] <= 0.2 \
        and best["apart"] >= 5 and best["support"] >= 0.4 * best["used"]
    # 写り込んだ背景は、切っても同じ位置で絵がつながるときだけ切る。コマ枠までの余白などは残す
    for (x, y), fit in fits.items():
        if fit and x >= trim[0] and y >= trim[1] and abs(fit["lag"] - best["lag"]) <= 0.4 * u \
                and fit["score"] >= 0.6 * best["score"]:
            trim = x, y
    return {"trim": [int(np.ceil(t * mm / u)) if f is None else f for t, f in zip(trim, fixed)],
            "shift": round(best["lag"] * mm / u), "sure": bool(sure)}


# ---- 境目の自動認識（画面とは独立） ----

def find_margins(img):
    """背景に囲まれたカバーの外周を探す。戻り値は (左, 上, 右, 下)。見つからない辺は None。

    白い表紙や無地のそでを余白と間違えて切らないよう、まっすぐな境目が3辺以上で
    見つかったときだけ採用する。
    """
    k = min(1.0, 2400 / img.width)
    a = np.asarray((img if img.mode == "RGB" else img.convert("RGB")).resize(
        (max(1, round(img.width * k)), max(1, round(img.height * k))), Image.Resampling.BOX), np.int16)
    h, w = a.shape[:2]
    c = max(2, round(h * 0.004))
    corners = np.array([np.median(a[ys, xs].reshape(-1, 3), axis=0)
                        for ys in (slice(0, c), slice(-c, None)) for xs in (slice(0, c), slice(-c, None))])
    bg = np.median(corners, axis=0)
    if (np.abs(corners - bg).max(axis=1) > 20).sum() > 1:
        return (None,) * 4
    mask = np.abs(a - bg).max(axis=2) > 24
    tol = max(1.5, h * 0.004)

    def edge(m):
        """各列で最初に背景でなくなる行を調べ、直線に並んでいればその中央の位置を返す。"""
        n = m.shape[1]
        cols = np.arange(int(n * 0.08), int(n * 0.92))
        sub = m[: m.shape[0] // 3, cols]
        # 小さなごみを無視するため、3画素続けて背景でない所を探す
        run = sub[:-2] & sub[1:-1] & sub[2:]
        hit = run.any(axis=0)
        if hit.mean() < 0.85:
            return None
        pos, x = run.argmax(axis=0)[hit].astype(float), cols[hit]
        third = len(x) // 3
        slope = (np.median(pos[-third:]) - np.median(pos[:third])) / (np.median(x[-third:]) - np.median(x[:third]))
        if abs(slope) > 0.03:
            return None
        flat = pos - slope * (x - n / 2)
        mid = np.median(flat)
        if (np.abs(flat - mid) <= tol).sum() < 0.85 * len(cols) or mid < 2:
            return None
        return float(mid) + 1   # 背景とにじんだ縁を残さないよう、わずかに内側へ

    top, bottom = edge(mask), edge(mask[::-1])
    left, right = edge(mask.T), edge(mask.T[::-1])
    if sum(v is not None for v in (left, top, right, bottom)) < 3:
        return (None,) * 4
    return (None if left is None else round(left / k), None if top is None else round(top / k),
            None if right is None else round(float(img.width - right / k)),
            None if bottom is None else round(img.height - bottom / k))


def _fold_strength(a, mm):
    """各列が「上下に長く続く境目」である度合い（0〜1）と、位置決め用の強さを返す。

    a は (段, 横, RGB)。段ごとに、左右の色の段差と、両隣と違う細い筋を測り、
    周りより目立つ段の割合を度合いとする。
    """
    n = a.shape[1]
    cum = np.concatenate([np.zeros((a.shape[0], 1, 3)), np.cumsum(a, axis=1, dtype=np.float64)], axis=1)
    x = np.arange(n)

    def mean(lo, hi):
        i, j = np.clip(x + lo, 0, n - 1), np.clip(x + hi, 1, n)
        j = np.maximum(j, i + 1)
        return (cum[:, j] - cum[:, i]) / (j - i)[None, :, None]

    gap, side, half = max(1, round(mm * 0.3)), max(2, round(mm * 0.9)), max(0, round(mm * 0.12))
    lhs, rhs = mean(-gap - side, -gap), mean(gap + 1, gap + 1 + side)
    out = np.zeros(n)
    power = np.zeros(n)
    block = max(8, round(mm * 12))
    for d, unsigned, share in ((rhs - lhs, 0.85, 0.6), (mean(-half, half + 1) - (lhs + rhs) / 2, 0.0, 1.0)):
        size = np.abs(d).max(axis=2)
        # 絵柄の細かさに合わせて、目立つとみなす基準を場所ごとに変える
        level = np.empty_like(size)
        for b in range(0, n, block):
            lo, hi = max(0, b - block // 2), min(n, b + block + block // 2)
            level[:, b:b + block] = np.median(size[:, lo:hi], axis=1)[:, None]
        limit = np.maximum(3.0, 3 * level)
        avg = d.mean(axis=0)
        along = (d * (avg / (np.linalg.norm(avg, axis=1, keepdims=True) + 1e-6))[None]).sum(axis=2)
        score = np.maximum((along > limit).mean(axis=0), unsigned * (size > limit).mean(axis=0))
        out = np.maximum(out, score)
        power += share * size.mean(axis=0)
    out[: gap + side] = out[n - gap - side:] = 0
    return out, power


def _peaks(score, power, mm):
    """度合いの高い列を、近いもの同士をまとめて選ぶ。戻り値は (位置, 度合い) の配列。"""
    rank = score.copy()
    pos, val = [], []
    reach = max(2, round(mm * 1.2))
    for _ in range(28):
        top = rank.max()
        if top < 0.3:
            break
        # 同じくらいの度合いが並ぶときは、変化がいちばん大きい所を中心にする
        i = int(np.where(rank > top - 0.03, power, -1).argmax())
        for _ in range(3):
            lo, hi = max(0, i - reach), min(len(rank), i + reach + 1)
            j = lo + int(np.where(rank[lo:hi] >= 0, power[lo:hi], -1).argmax())
            if j == i:
                break
            i = j
        lo, hi = max(0, i - reach), min(len(rank), i + reach + 1)
        w = np.where(power[lo:hi] > 0.85 * power[i], power[lo:hi], 0)
        pos.append(float((np.arange(lo, hi) * w).sum() / w.sum()))
        val.append(float(score[lo:hi].max()))
        rank[lo:hi] = -1
    order = np.argsort(pos)
    return np.array(pos)[order], np.array(val)[order]


def _choose_folds(pos, val, n, height, mm, prior=None):
    """境目の候補から折り目4本の組を選ぶ。戻り値は (点数, 4本の位置, 線ごとの2番目との差) か None。

    表と裏の幅が同じことを主な条件とし、縦横比とそで幅は弱い目安にとどめる。
    """
    if len(pos) < 3:
        return None
    i, j = np.triu_indices(len(pos), 1)
    width = pos[j] - pos[i]
    ok = (width > 0.5 * height) & (width < 0.95 * height)
    covers = np.stack([pos[i[ok]], pos[j[ok]], val[i[ok]], val[j[ok]]], axis=1)
    if not len(covers):
        return None
    sets = []
    a, b = (g.ravel() for g in np.meshgrid(np.arange(len(covers)), np.arange(len(covers)), indexing="ij"))
    sets.append(np.concatenate([covers[a], covers[b]], axis=1)[:, [0, 1, 4, 5, 2, 3, 6, 7]])
    # 1本だけ見つからない場合は、もう一方の表紙の幅から補う
    c, q = (g.ravel() for g in np.meshgrid(np.arange(len(covers)), np.arange(len(pos)), indexing="ij"))
    f, g, vf, vg = covers[c].T
    p, v, zero, wide = pos[q], val[q], np.zeros(len(c)), covers[c][:, 1] - covers[c][:, 0]
    sets.append(np.stack([f, g, p, p + wide, vf, vg, v, zero], axis=1))
    sets.append(np.stack([f, g, p - wide, p, vf, vg, zero, v], axis=1))
    sets.append(np.stack([p, p + wide, f, g, v, zero, vf, vg], axis=1))
    sets.append(np.stack([p - wide, p, f, g, zero, v, vf, vg], axis=1))
    s = np.concatenate(sets)
    w1, w2, spine = s[:, 1] - s[:, 0], s[:, 3] - s[:, 2], s[:, 2] - s[:, 1]
    flap1, flap2 = s[:, 0], n - 1 - s[:, 3]
    keep = (spine > 2.5 * mm) & (spine < 0.4 * height) & (np.minimum(flap1, flap2) > 25 * mm) \
        & (np.abs(w1 - w2) < 2.5 * mm)
    s, w1, w2, flap1, flap2 = s[keep], w1[keep], w2[keep], flap1[keep], flap2[keep]
    if not len(s):
        return None
    aspect = (w1 + w2) / 2 / height
    total = s[:, 4:].sum(axis=1) - 0.12 * np.abs(w1 - w2) / mm \
        - 0.15 * np.clip(np.maximum(0.62 - aspect, aspect - 0.78) / 0.05, 0, 2) \
        - 0.1 * np.clip(np.abs(flap1 - flap2) / (20 * mm), 0, 1)
    total += aspect   # 同点なら、表紙の内側の飾り枠より外側の線を選ぶ
    if prior:
        total += 0.1 * (np.abs(aspect - prior) < 0.012)
    best = int(total.argmax())
    lines = s[best, :4]
    gaps = []
    for t in range(4):
        other = total[np.abs(s[:, t] - lines[t]) > 2.6 * mm]   # 近い候補は _refine がまとめる
        gaps.append(float(total[best] - other.max()) if len(other) else 9.0)
    return float(total[best]), lines, s[best, 4:], gaps


def _refine(img, box, xs):
    """4本の近くだけを細かく見て、共通の傾きと、高さ中央での位置を決め直す。"""
    left, top, right, bottom = box
    mm = (bottom - top) / BOOK_MM
    k = min(1.0, 14 / mm)
    reach, rows = 5 * mm, 120
    offset = ((np.arange(rows) + 0.5) / rows - 0.5) * (bottom - top) * k
    strips = []
    for x in xs:
        lo, hi = max(left, round(x - reach)), min(right, round(x + reach))
        part = img.crop((lo, top, hi, bottom)).resize((max(8, round((hi - lo) * k)), rows), Image.Resampling.BOX)
        strips.append((lo, np.asarray(part, np.float32)))
    u = mm * k
    gap, side = max(1, round(u * 0.15)), max(2, round(u * 0.5))
    # 細い筋と、すれて太くなった筋の2通りで測る（両隣までの距離, 筋の半分の幅）
    shapes = [(gap, max(0, round(u * 0.1))), (max(2, round(u * 0.6)), max(1, round(u * 0.35)))]
    far = shapes[1][0]
    near = round(2.2 * u)

    def measure(deg):
        shift = np.round(offset * np.tan(np.radians(deg))).astype(int)
        spots, peaks = [], []
        for x, (lo, a) in zip(xs, strips):
            n = a.shape[1]
            index = np.clip(np.arange(n)[None] + shift[:, None], 0, n - 1)
            cum = np.concatenate([np.zeros((rows, 1, 3)),
                                  np.cumsum(a[np.arange(rows)[:, None], index], axis=1, dtype=np.float64)], axis=1)
            mid = round((x - lo) * k)
            t = np.arange(max(far + side, mid - near), min(n - far - side - 1, mid + near + 1))
            if len(t) < 3:
                return None
            ridge = np.zeros(len(t))
            for g, half in shapes[::-1]:   # 段差は最後の細い方の間隔で測る
                lhs = (cum[:, t - g] - cum[:, t - g - side]) / side
                rhs = (cum[:, t + g + 1 + side] - cum[:, t + g + 1]) / side
                line = (cum[:, t + half + 1] - cum[:, t - half]) / (2 * half + 1)
                r = np.abs(line - (lhs + rhs) / 2).max(axis=2).mean(axis=0)
                ridge = np.maximum(ridge, r - np.median(r))
            step = np.abs(rhs - lhs).max(axis=2).mean(axis=0)
            # 筋の両脇は段差にも見えるので、筋がはっきりしていれば筋だけで位置を決める
            # （絵柄の細かさで底上げされた分は、中央値を引いて除く）
            step = step - np.median(step)
            e = ridge if ridge.max() > 0.57 * step.max() else step
            w = np.where(e > 0.85 * e.max(), np.maximum(e, 0), 0) + 1e-9
            i = int(e.argmax())
            w[np.abs(np.arange(len(t)) - i) > gap + 2] = 0
            spots.append(lo + ((t * w).sum() / w.sum() + 0.5) / k)
            peaks.append(step.max() + ridge.max())
        return np.array(peaks), spots

    results = [(d, measure(d)) for d in np.arange(-12, 13) / 10]
    if any(m is None for _, m in results):
        return xs, 0.0
    peaks = np.array([m[0] for _, m in results])
    total = (peaks / (peaks.max(axis=0) + 1e-6)).sum(axis=1)
    best = int(total.argmax())
    return [round(x) for x in results[best][1][1]], float(results[best][0])


def find_folds(img, box, prior=None):
    """box（左, 上, 右, 下）の中から折り目4本を探す。

    戻り値は {"xs": 位置4つ, "sure": 確かか4つ, "skew": 傾き（度）,
    "weak": 手がかりが弱いか}。手がかりが足りなければ None。
    """
    left, top, right, bottom = box
    height = bottom - top
    inset = round(height * 0.03)
    k = min(1.0, 2400 / (right - left))
    n = round((right - left) * k)
    rows = 100
    if img.mode != "RGB":
        img = img.convert("RGB")
    a = np.asarray(img.resize((n, rows), Image.Resampling.BOX,
                                             box=(left, top + inset, right, bottom - inset)), np.float32)
    h = height * k
    mm = h / BOOK_MM
    offset = (np.arange(rows) + 0.5) / rows - 0.5
    best = None
    # 傾きは粗く探してから、良かった角度の周りを細かく調べる
    angles = [0.0, -0.3, 0.3, -0.6, 0.6, -0.9, 0.9, None]
    for deg in angles:
        if deg is None:
            if best is None:
                break
            angles += [best[1] + d for d in (-0.2, -0.1, 0.1, 0.2)]
            continue
        shift = np.round(offset * (h - 2 * inset * k) * np.tan(np.radians(deg))).astype(int)
        index = np.clip(np.arange(n)[None] + shift[:, None], 0, n - 1)
        pos, val = _peaks(*_fold_strength(a[np.arange(rows)[:, None], index], mm), mm)
        found = _choose_folds(pos, val, n, h, mm, prior)
        if found and (best is None or found[0] - 0.02 * abs(deg) > best[0][0] - 0.02 * abs(best[1])):
            best = (found, float(deg))
    if best is None or best[0][0] < 1.5:
        return None
    (_, lines, val, gaps), deg = best
    whole = val.min() >= 0.55
    xs, deg = _refine(img, box, [left + (x + 0.5) / k for x in lines])
    whole = whole and abs((xs[1] - xs[0]) - (xs[3] - xs[2])) < 2.5 * mm / k
    return {"xs": xs,
            "sure": [bool(whole and g >= 0.3) for g in gaps], "skew": deg, "weak": not whole}


# ---- ドラッグ＆ドロップ（Windowsの標準機能） ----

class FileDrop:
    """ウィンドウに落とされたファイルのパスを queue に積む。

    受け取り中にTkを呼ぶと落ちることがあるため、ここではTkに触れない。
    """
    WM_DROPFILES, WM_NCDESTROY, GWLP_WNDPROC = 0x0233, 0x0082, -4

    def __init__(self, hwnd):
        self.queue = deque()
        ptr, lres = ctypes.c_void_p, ctypes.c_ssize_t
        msg = (wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t)
        user, shell = ctypes.WinDLL("user32"), ctypes.WinDLL("shell32")

        def bind(func, res, *args):
            func.restype, func.argtypes = res, args
            return func

        self._set = bind(user.SetWindowLongPtrW, ptr, wintypes.HWND, ctypes.c_int, ptr)
        self._call = bind(user.CallWindowProcW, lres, ptr, *msg)
        self._query = bind(shell.DragQueryFileW, wintypes.UINT, ptr, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)
        self._finish = bind(shell.DragFinish, None, ptr)
        accept = bind(shell.DragAcceptFiles, None, wintypes.HWND, wintypes.BOOL)
        self._proc = ctypes.WINFUNCTYPE(lres, *msg)(self._on_message)   # 解放されないよう保持する
        self._old = self._set(hwnd, self.GWLP_WNDPROC, ctypes.cast(self._proc, ptr))
        accept(hwnd, True)

    def _on_message(self, hwnd, message, wparam, lparam):
        if message == self.WM_DROPFILES:
            try:
                paths = []
                for i in range(self._query(wparam, 0xFFFFFFFF, None, 0)):
                    size = self._query(wparam, i, None, 0) + 1
                    buf = ctypes.create_unicode_buffer(size)
                    self._query(wparam, i, buf, size)
                    paths.append(buf.value)
                self.queue.append(paths)
            except Exception:
                pass
            finally:
                self._finish(wparam)
            return 0
        if message == self.WM_NCDESTROY:
            self._set(hwnd, self.GWLP_WNDPROC, self._old)
        return self._call(self._old, hwnd, message, wparam, lparam)


# ---- 画面 ----

class App:
    PAD = 24
    LOUPE = 200   # 拡大表示の一辺
    ZOOM = 4      # 拡大率の上限。切り落とす帯が広いときは下げる

    def __init__(self, root, files=()):
        self.root = root
        self.files, self.index = [], -1
        self.img = self.meta = None
        self.xs, self.ys = [], []
        self.unsure = set()       # 自動で決められず、確認が必要な線
        self.note_text = ""       # 自動認識の結果
        self.last_aspect = None   # 直前の画像の「表紙の幅÷高さ」
        self.ratio_x, self.ratio_y = DEFAULT_X[:], DEFAULT_Y[:]
        self.states = {}          # 画像ごとの線の位置と回転
        self.turns = 0            # 右90度回転の回数
        self.last_turns, self.last_portrait = 0, None   # 次の画像へ回転を引き継ぐための記録
        self.sel = ("x", 1)
        self.cross = None         # 拡大表示の中心（線に沿った方向の位置）
        self.dragging = False
        self.scale, self.ox, self.oy = 1.0, 0, 0

        root.title("jisui-tools")
        root.geometry("1280x800")
        root.minsize(900, 560)
        self.binding = tk.StringVar(value="右綴じ")
        saved = load_settings()
        self.part_on = {p: tk.BooleanVar(value=saved[p]["save"]) for p in PARTS}
        self.part_name = {p: tk.StringVar(value=saved[p]["name"]) for p in PARTS}
        self.part_info = {p: tk.StringVar() for p in PARTS}
        self.out_dir = None       # None なら元画像の横の「分割」フォルダー

        options = load_options()
        self.quality = options["jpeg_quality"]   # JPEGの保存品質。2つのタブで共通
        self.quality_text = tk.StringVar(value=str(self.quality))
        self.quality_text.trace_add("write", self.on_quality)
        self.book = ttk.Notebook(root, takefocus=False)
        self.book.pack(fill="both", expand=True)
        page = ttk.Frame(self.book)
        self.book.add(page, text="  カバー分割  ")
        self.join = JoinPane(self, options["join_name"], options["join_auto"])
        self.book.add(self.join.frame, text="  見開き結合  ")
        self.book.bind("<<NotebookTabChanged>>", lambda e: self.current().cv.focus_set())
        self.book.bind("<FocusIn>", self.on_book_focus)

        bar = ttk.Frame(page, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="画像を開く", command=self.open_dialog).pack(side="left")
        ttk.Button(bar, text="保存先…", command=self.choose_out).pack(side="left", padx=(6, 16))
        for b, label in (("右綴じ", "右綴じ（縦書き）"), ("左綴じ", "左綴じ（横書き）")):
            ttk.Radiobutton(bar, text=label, value=b, variable=self.binding,
                            command=self.redraw).pack(side="left", padx=4)
        ttk.Button(bar, text="右に90°回転", command=self.rotate).pack(side="left", padx=(16, 0))
        ttk.Button(bar, text="線を初期位置に", command=self.reset).pack(side="left", padx=6)
        ttk.Button(bar, text="保存して次へ (Enter)", command=self.save).pack(side="right")
        ttk.Button(bar, text="次へ", command=lambda: self.go(1)).pack(side="right", padx=6)
        ttk.Button(bar, text="前へ", command=lambda: self.go(-1)).pack(side="right")

        for w in bar.winfo_children():   # ボタンを押した後も矢印キーとEnterを画像側で受ける
            w.configure(takefocus=False)

        self.auto = tk.BooleanVar(value=options["auto"])
        self.cut_mm = options["cut_mm"]
        self.cut_text = tk.StringVar(value=f"{self.cut_mm:g}")
        self.note = tk.StringVar()
        bar2 = ttk.Frame(page, padding=(8, 0, 8, 8))
        bar2.pack(fill="x")
        ttk.Button(bar2, text="境目を自動で合わせる", takefocus=False, command=self.detect).pack(side="left")
        ttk.Checkbutton(bar2, text="開いたときに自動で合わせる", variable=self.auto,
                        takefocus=False).pack(side="left", padx=(8, 20))
        ttk.Label(bar2, text="折り目で切り落とす幅").pack(side="left")
        spin = ttk.Spinbox(bar2, textvariable=self.cut_text, from_=0, to=20, increment=0.5, width=5)
        spin.pack(side="left", padx=4)
        spin.bind("<Return>", lambda e: self.cv.focus_set())   # 保存はせず、画像側に戻るだけ
        spin.bind("<FocusOut>", lambda e: self.cut_text.set(f"{self.cut_mm:g}"))
        ttk.Label(bar2, text="mm").pack(side="left")
        ttk.Label(bar2, textvariable=self.note, foreground="#b35900").pack(side="left", padx=(20, 0))
        self.cut_text.trace_add("write", self.on_cut)

        self.status = tk.StringVar(value="カバーの画像をウィンドウにドロップするか、「画像を開く」から選んでください（複数可）")
        self.add_status(page, self)

        side = ttk.Frame(page, padding=(8, 0))
        side.pack(side="right", fill="y")
        self.loupe_title = tk.StringVar(value="選択中の線の拡大")
        ttk.Label(side, textvariable=self.loupe_title).pack(anchor="w")
        self.loupe = tk.Canvas(side, width=self.LOUPE, height=self.LOUPE, bg="#222", highlightthickness=0)
        self.loupe.pack()
        box = ttk.Frame(side, padding=(0, 10, 0, 0))
        box.pack(fill="x")
        ttk.Label(box, text="保存する部分と名前").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(box, text=f"{STEM} は元のファイル名に置き換わります", foreground="#666").grid(
            row=1, column=0, columnspan=2, sticky="w")
        for k, p in enumerate(PARTS):
            ttk.Checkbutton(box, text=p, variable=self.part_on[p], takefocus=False,
                            command=self.on_parts).grid(row=2 + k * 2, column=0, sticky="w", pady=(5, 0))
            entry = ttk.Entry(box, textvariable=self.part_name[p], width=26)
            entry.grid(row=2 + k * 2, column=1, sticky="ew", padx=(6, 0), pady=(5, 0))
            entry.bind("<Return>", lambda e: self.cv.focus_set())   # 保存はせず、画像側に戻るだけ
            ttk.Label(box, textvariable=self.part_info[p], foreground="#666", width=36).grid(
                row=3 + k * 2, column=0, columnspan=2, sticky="w")
            self.part_name[p].trace_add("write", lambda *_: self.update_parts())
        ttk.Button(box, text="名前を初期値に戻す", takefocus=False, command=self.reset_names).grid(
            row=20, column=0, columnspan=2, sticky="w", pady=(6, 10))
        ttk.Label(side, justify="left", text=(
            "矢印キー：線を1画素ずつ移動（Shiftで10）\n"
            "Tab：次の線を選ぶ\n外側の線で余白を切り落とせます")).pack(anchor="w")

        self.cv = tk.Canvas(page, bg="#333", highlightthickness=0, takefocus=True)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Configure>", lambda e: self.fit())
        self.cv.bind("<Motion>", self.on_hover)
        self.cv.bind("<ButtonPress-1>", self.on_press)
        self.cv.bind("<B1-Motion>", self.on_drag)
        self.cv.bind("<ButtonRelease-1>", lambda e: setattr(self, "dragging", False))
        for key, d in (("Left", ("x", -1)), ("Right", ("x", 1)), ("Up", ("y", -1)), ("Down", ("y", 1))):
            self.cv.bind(f"<{key}>", lambda e, d=d: self.nudge(*d, 1))
            self.cv.bind(f"<Shift-{key}>", lambda e, d=d: self.nudge(*d, 10))
        self.cv.bind("<Tab>", self.next_line)
        self.cv.bind("<Return>", lambda e: self.save())
        self.update_parts()
        root.update_idletasks()
        root.minsize(980, root.winfo_reqheight())
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.drop = FileDrop(root.winfo_id())
        self.poll_id = root.after(100, self.poll_drop)
        if files:
            self.set_files(files)

    def add_status(self, parent, tab):
        """タブの一番下に、状態の表示とJPEGの品質の欄を置く。"""
        row = ttk.Frame(parent, padding=(10, 4))
        row.pack(side="bottom", fill="x")
        ttk.Label(row, text="%").pack(side="right")
        spin = ttk.Spinbox(row, textvariable=self.quality_text, from_=1, to=100, increment=1, width=4)
        spin.pack(side="right", padx=4)
        spin.bind("<Return>", lambda e: tab.cv.focus_set())   # 保存はせず、画像側に戻るだけ
        spin.bind("<FocusOut>", lambda e: self.quality_text.set(str(self.quality)))
        ttk.Label(row, text="JPEGの保存品質").pack(side="right", padx=(16, 0))
        ttk.Label(row, textvariable=tab.status).pack(side="left")

    def on_quality(self, *_):
        """品質の入力を読む。1〜100の整数でない間は直前の値を使う。"""
        text = self.quality_text.get()
        if text.isascii() and text.isdigit() and 1 <= int(text) <= 100:
            self.quality = int(text)

    def on_book_focus(self, _):
        """タブを押した後も、矢印キーとEnterを画像側で受ける。"""
        if self.root.focus_get() is self.book:   # 中の入力欄が選ばれたときもここに来るので、除く
            self.current().cv.focus_set()

    def current(self):
        """開いているタブ。"""
        return self.join if self.book.index("current") == 1 else self

    def poll_drop(self):
        """ドロップされたファイルがあれば、開いているタブで開く。"""
        try:
            if self.drop.queue:
                paths = self.drop.queue.popleft()
                self.root.lift()
                self.root.focus_force()
                self.current().set_files(sorted(paths, key=str.lower))
        finally:
            self.poll_id = self.root.after(100, self.poll_drop)

    # -- 保存する部分と名前 --
    def templates(self):
        return {p: self.part_name[p].get() for p in PARTS if self.part_on[p].get()}

    def on_parts(self):
        self.update_parts()
        self.redraw()

    def reset_names(self):
        for p in PARTS:
            self.part_name[p].set(DEFAULT_PARTS[p]["name"])

    def update_parts(self):
        """実際に付くファイル名を、名前の欄の下に表示する。"""
        chosen = self.templates()
        for p in PARTS:
            self.part_info[p].set("" if p in chosen else "保存しません")
        if self.img is None or not chosen:
            return
        src = self.files[self.index]
        problem = check_names(chosen, src)
        paths = {} if problem else output_paths(chosen, src, self.target_dir())
        for p in chosen:
            own = check_names({p: chosen[p]}, src)
            if own:
                text = "使えない名前です"
            elif problem:
                text = "→ " + file_stem(chosen[p], src) + src.suffix
            else:
                text = "→ " + paths[p].name
            self.part_info[p].set(text if len(text) <= 34 else text[:14] + "…" + text[-19:])

    def store(self):
        store_settings({p: {"save": self.part_on[p].get(), "name": self.part_name[p].get()} for p in PARTS},
                       {"auto": self.auto.get(), "cut_mm": self.cut_mm, "join_name": self.join.name.get(),
                        "join_auto": self.join.auto.get(), "jpeg_quality": self.quality})

    def close(self):
        self.store()
        self.root.after_cancel(self.poll_id)
        self.root.destroy()

    # -- ファイル --
    def open_dialog(self):
        names = filedialog.askopenfilenames(title="カバーの画像を選ぶ", filetypes=[
            ("画像", " ".join("*" + e for e in sorted(EXTS))), ("すべて", "*.*")])
        if names:
            self.set_files(names)

    def set_files(self, names):
        files = collect_images(names)
        if not files:
            messagebox.showwarning("カバー分割", "対応している画像がありません。\n対応形式：JPEG、PNG、TIFF、BMP、WebP")
            return
        self.remember()
        self.files, self.states, self.img = files, {}, None
        any(self.show(i) for i in range(len(files)))   # 最初に開けた画像を表示する

    def choose_out(self):
        d = filedialog.askdirectory(title="保存先のフォルダー")
        if d:
            self.out_dir = Path(d)
            self.update_status()

    def target_dir(self):
        return self.out_dir or self.files[self.index].parent / "分割"

    def show(self, index):
        self.remember()
        path = self.files[index]
        try:
            img, meta = load_image(path)
        except Exception as e:
            messagebox.showerror("カバー分割", f"{path.name} を開けませんでした。\n{e}")
            return False
        self.index, self.img, self.meta, self.turns = index, img, meta, 0
        state = self.states.get(path)
        if state:
            for _ in range(state["turns"]):
                self.turn_image()
            self.xs, self.ys = state["xs"][:], state["ys"][:]
            self.unsure, self.note_text = set(state["unsure"]), state["note"]
        else:
            self.unsure, self.note_text = set(), ""
            if (img.height > img.width) == self.last_portrait:   # 元の向きが同じときだけ
                for _ in range(self.last_turns):
                    self.turn_image()
            self.xs = to_pixels(self.ratio_x, self.img.width)
            self.ys = to_pixels(self.ratio_y, self.img.height)
            if self.auto.get():
                self.find_lines()
        self.cross = None
        self.fit()
        self.update_status()
        self.cv.focus_set()
        return True

    def remember(self):
        """線の位置を覚え、次の画像の初期位置にも使う。"""
        if self.img is None:
            return
        self.states[self.files[self.index]] = {
            "xs": self.xs[:], "ys": self.ys[:], "turns": self.turns,
            "unsure": set(self.unsure), "note": self.note_text}
        self.last_turns = self.turns
        self.last_aspect = (self.xs[2] - self.xs[1] + self.xs[4] - self.xs[3]) / 2 / (self.ys[1] - self.ys[0])
        self.last_portrait = (self.img.height > self.img.width) != bool(self.turns % 2)
        self.ratio_x = [x / self.img.width for x in self.xs]
        self.ratio_y = [y / self.img.height for y in self.ys]

    def go(self, step):
        if self.img is None:
            return
        i = self.index + step
        while 0 <= i < len(self.files) and not self.show(i):   # 開けない画像は飛ばす
            i += step

    def save(self):
        if self.img is None:
            return
        chosen, src = self.templates(), self.files[self.index]
        problem = check_names(chosen, src)
        if problem:
            messagebox.showwarning("カバー分割", problem)
            return
        self.store()
        try:
            parts = split_image(self.img, self.xs, self.ys, self.binding.get(), chosen, self.cut())
            paths = save_parts(parts, self.meta, output_paths(chosen, src, self.target_dir()), self.quality)
        except Exception as e:
            messagebox.showerror("カバー分割", f"保存できませんでした。\n{e}")
            return
        done = f"{len(paths)}枚を保存しました：{paths[0].parent}"
        if self.index + 1 < len(self.files):
            self.go(1)
        else:
            done += "（最後の画像です）"
        self.update_status(done)

    def update_status(self, extra=""):
        self.update_parts()
        if self.img is None:
            return
        text = f"[{self.index + 1}/{len(self.files)}] {self.files[self.index].name}　{self.img.width}×{self.img.height}"
        self.status.set(f"{text}　　{extra or '保存先：' + str(self.target_dir())}")

    # -- 画像の操作 --
    def turn_image(self):
        self.img = self.img.transpose(Image.Transpose.ROTATE_270)
        if self.meta["dpi"]:
            self.meta["dpi"] = self.meta["dpi"][::-1]
        self.turns = (self.turns + 1) % 4

    def rotate(self):
        if self.img is not None:
            self.turn_image()
            self.reset()
            if self.auto.get():
                self.detect()
            self.update_status()

    def detect(self):
        """線を全部、自動で合わせ直す。"""
        if self.img is not None:
            self.find_lines()
            self.cross = None
            self.redraw()
            self.cv.focus_set()

    def find_lines(self):
        """余白と折り目を探して線を置く。決められない線は今の位置を残し、要確認にする。"""
        W, H = self.img.size
        if H >= W:
            self.unsure, self.note_text = set(), "縦長の画像です。「右に90°回転」で横向きにすると、自動で合わせます"
            return
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            img = self.img if self.img.mode == "RGB" else self.img.convert("RGB")
            old, unsure = self.xs[:], set()
            left, top, right, bottom = find_margins(img)
            box = [left, top, right, bottom]
            now, ends = [self.xs[0], self.ys[0], self.xs[5], self.ys[1]], [0, 0, W, H]
            for i, key in enumerate((("x", 0), ("y", 0), ("x", 5), ("y", 1))):
                if box[i] is None:   # 見つからない辺は今の線を使う。端でなければ確認してもらう
                    box[i] = now[i]
                    if now[i] != ends[i]:
                        unsure.add(key)
            # 今の線の位置で探すと中身を見落とすことがあるので、見つからない左右は画像の端から探す
            area = [left or 0, box[1], right or W, box[3]]
            folds = find_folds(img, area, self.last_aspect)
            if folds and folds["weak"] and self.last_aspect:
                folds = None   # 弱い候補より、前の画像から引き継いだ位置を優先する
            if folds:
                xs = folds["xs"]
                if box[0] >= xs[0]:
                    box[0] = area[0]
                    unsure.discard(("x", 0))
                if box[2] <= xs[3]:
                    box[2] = area[2]
                    unsure.discard(("x", 5))
                lean = abs(np.tan(np.radians(folds["skew"]))) * (box[3] - box[1])
                limit = cut_pixels(max(self.cut_mm, 1.0), self.meta["dpi"], box[3] - box[1])
                unsure |= {("x", i + 1) for i in range(4) if not folds["sure"][i] or lean > limit}
                note = "折り目を4本見つけました" if all(folds["sure"]) else "折り目の候補を見つけました"
                if lean > limit:
                    note = f"画像が約{abs(folds['skew']):.1f}°傾いています"
            else:
                xs = old[1:5]
                if left is not None and right is not None:   # 外周に合わせて、今の割合で置く
                    k = (right - left) / (old[5] - old[0])
                    xs = [left + (x - old[0]) * k for x in xs]
                unsure |= {("x", i) for i in range(1, 5)}
                note = "折り目を見つけられませんでした"
            self.xs = to_pixels([x / W for x in [box[0], *xs, box[2]]], W)
            self.ys = to_pixels([box[1] / H, box[3] / H], H)
            self.unsure, self.note_text = unsure, note
        finally:
            self.root.config(cursor="")

    def on_cut(self, *_):
        """切り落とす幅の入力を読む。数値でない間は直前の値を使う。"""
        try:
            value = float(self.cut_text.get())
        except ValueError:
            return
        if 0 <= value <= 20:
            self.cut_mm = value
            self.redraw()

    def cut(self):
        return cut_pixels(self.cut_mm, self.meta["dpi"], self.ys[1] - self.ys[0])

    def reset(self):
        if self.img is not None:
            self.unsure, self.note_text = set(), ""
            self.xs = to_pixels(DEFAULT_X, self.img.width)
            self.ys = to_pixels(DEFAULT_Y, self.img.height)
            self.cross = None
            self.fit()
            self.cv.focus_set()

    # -- 線の操作 --
    def lines(self, axis):
        return (self.xs, self.img.width) if axis == "x" else (self.ys, self.img.height)

    def hit(self, e):
        """マウスに最も近い線を返す。"""
        if self.img is None:
            return None
        near = [(abs(e.x - (self.ox + x * self.scale)), ("x", i)) for i, x in enumerate(self.xs)]
        near += [(abs(e.y - (self.oy + y * self.scale)), ("y", i)) for i, y in enumerate(self.ys)]
        dist, line = min(near)
        return line if dist <= 10 else None

    def on_hover(self, e):
        line = self.hit(e)
        self.cv.config(cursor="" if not line else "sb_h_double_arrow" if line[0] == "x" else "sb_v_double_arrow")

    def on_press(self, e):
        self.cv.focus_set()
        line = self.hit(e)
        if line:
            self.sel, self.dragging = line, True
            self.set_cross(e)
            self.redraw()

    def set_cross(self, e):
        self.cross = (e.y - self.oy if self.sel[0] == "x" else e.x - self.ox) / self.scale

    def on_drag(self, e):
        if not self.dragging:
            return
        lines, size = self.lines(self.sel[0])
        pos = e.x - self.ox if self.sel[0] == "x" else e.y - self.oy
        move_line(lines, self.sel[1], round(pos / self.scale), size)
        self.unsure.discard(self.sel)
        self.set_cross(e)
        self.redraw()

    def nudge(self, axis, sign, amount):
        if self.img is not None and self.sel[0] == axis:
            lines, size = self.lines(axis)
            move_line(lines, self.sel[1], lines[self.sel[1]] + sign * amount, size)
            self.unsure.discard(self.sel)
            self.redraw()
        return "break"

    def next_line(self, _):
        if self.img is not None:
            order = [("x", i) for i in range(6)] + [("y", 0), ("y", 1)]
            self.sel = order[(order.index(self.sel) + 1) % len(order)]
            self.cross = None
            self.redraw()
        return "break"

    # -- 描画 --
    def fit(self):
        if self.img is None:
            self.redraw()
            return
        w, h = self.cv.winfo_width(), self.cv.winfo_height()
        self.scale = max(min((w - 2 * self.PAD) / self.img.width, (h - 2 * self.PAD) / self.img.height), 0.001)
        size = (max(1, round(self.img.width * self.scale)), max(1, round(self.img.height * self.scale)))
        self.ox, self.oy = (w - size[0]) // 2, (h - size[1]) // 2
        self.photo = ImageTk.PhotoImage(self.img.convert("RGB").resize(size, Image.Resampling.BOX))
        self.redraw()

    def redraw(self):
        self.cv.delete("all")
        if self.img is None:
            self.cv.create_text(self.cv.winfo_width() / 2, self.cv.winfo_height() / 2, fill="#ccc",
                                text="ここに画像をドロップ", font=("Yu Gothic UI", 20))
            return
        self.cv.create_image(self.ox, self.oy, image=self.photo, anchor="nw")
        X = [self.ox + x * self.scale for x in self.xs]
        Y = [self.oy + y * self.scale for y in self.ys]
        L, T = self.ox, self.oy
        R, B = L + self.img.width * self.scale, T + self.img.height * self.scale
        cut = [(L, T, X[0], B), (X[5], T, R, B), (X[0], T, X[5], Y[0]), (X[0], Y[1], X[5], B)]
        for i, name in enumerate(ORDER[self.binding.get()]):
            if not self.part_on[name].get():
                cut.append((X[i], Y[0], X[i + 1], Y[1]))
        ranges = part_ranges(self.xs, self.cut())
        for (_, a), (b, _) in zip(ranges, ranges[1:]):   # 折り目で切り落とす帯
            if b > a:
                self.cv.create_rectangle(L + a * self.scale, Y[0], L + b * self.scale, Y[1],
                                         fill="black", stipple="gray75", outline="")
        for box in cut:   # 保存しない部分を暗くする
            if box[2] - box[0] >= 1 and box[3] - box[1] >= 1:
                self.cv.create_rectangle(*box, fill="black", stipple="gray50", outline="")
        for i, name in enumerate(ORDER[self.binding.get()]):
            cx = (X[i] + X[i + 1]) / 2
            t = self.cv.create_text(cx, Y[0] + 28, text=name, fill="white", font=("Yu Gothic UI", 13, "bold"))
            x0, y0, x1, y1 = self.cv.bbox(t)
            self.cv.create_rectangle(x0 - 6, y0 - 2, x1 + 6, y1 + 2, fill=COLORS[name], outline="")
            self.cv.tag_raise(t)
        for axis, pts in (("x", X), ("y", Y)):
            for i, p in enumerate(pts):
                on = self.sel == (axis, i)
                box = (p, T - 14, p, B + 14) if axis == "x" else (L - 14, p, R + 14, p)
                self.cv.create_line(*box, fill="#ff2d55" if on else "#ffa500" if (axis, i) in self.unsure else "#00e5ff",
                                    width=3 if on else 2)
                if (axis, i) in self.unsure:
                    at = (p + 8, T - 10) if axis == "x" else (L - 12, p - 10)
                    self.cv.create_text(*at, text="?", fill="#ffa500", font=("Yu Gothic UI", 12, "bold"))
        more = f"。オレンジの「?」の線（{len(self.unsure)}本）を確かめてください" if self.unsure else ""
        self.note.set(self.note_text + more)
        self.draw_loupe()

    def draw_loupe(self):
        axis, i = self.sel
        cut = self.cut() if axis == "x" and 1 <= i <= 4 else 0
        zoom = max(1, min(self.ZOOM, int(self.LOUPE / (cut * 1.5 + 1))))
        self.loupe_title.set(f"選択中の線の拡大（{zoom}倍）")
        n = self.LOUPE // zoom
        if axis == "x":
            cx, cy = self.xs[i], self.img.height / 2 if self.cross is None else self.cross
        else:
            cx, cy = self.img.width / 2 if self.cross is None else self.cross, self.ys[i]
        x0, y0 = int(cx) - n // 2, int(cy) - n // 2
        x0c, y0c = max(0, x0), max(0, y0)
        x1c, y1c = min(self.img.width, x0 + n), min(self.img.height, y0 + n)
        self.loupe.delete("all")
        if x1c > x0c and y1c > y0c:
            part = self.img.crop((x0c, y0c, x1c, y1c)).convert("RGB")
            part = part.resize((part.width * zoom, part.height * zoom), Image.Resampling.NEAREST)
            self.loupe_photo = ImageTk.PhotoImage(part)
            self.loupe.create_image((x0c - x0) * zoom, (y0c - y0) * zoom,
                                    image=self.loupe_photo, anchor="nw")
        m = (n // 2) * zoom
        if cut:   # 切り落とす帯の両端
            a, b = m - (cut // 2) * zoom, m + (cut - cut // 2) * zoom
            self.loupe.create_rectangle(a, -2, b, self.LOUPE + 2, fill="black", stipple="gray50", outline="#ffffff")
        box = (m, 0, m, self.LOUPE) if axis == "x" else (0, m, self.LOUPE, m)
        self.loupe.create_line(*box, fill="#ff2d55")


class JoinPane:
    """見開き結合のタブ。ページごとの画像を2枚選び、のど側でつなぐ。"""
    PAD = 44
    LOUPE = 260

    def __init__(self, app, name, auto):
        self.app, self.root = app, app.root
        self.files, self.index = [], -1
        self.cache = {}           # 読み込んだページ
        self.bad = set()          # 開けなかったページ（知らせるのは1回だけ）
        self.pages = []           # 表示中の (画像, 情報)。左, 右の順
        self.key = None           # 表示中の組
        self.states = {}          # 組ごとの切る幅と上下の位置
        self.trim, self.tops = [0, 0], [0, 0]   # 左, 右
        self.hand = [None, None]  # 手で決めた、のど側を切る幅。次の組へ引き継ぐ
        self.unsure = False       # 自動で決めきれず、つなぎ目の確認が必要か
        self.auto = tk.BooleanVar(value=auto)
        self.note = tk.StringVar()   # 自動位置合わせの結果
        self.crop = [0, 0, 0, 0]  # つないだ画像の外側を切る幅（左, 上, 右, 下）
        self.sel = 0              # 矢印キーで動かすページ（0が左）
        self.edge = None          # 選択中の外側の線（crop の番号）。None ならページを動かす
        self.cross = None         # 拡大表示の高さ
        self.cross_x = 0          # 上下の線を拡大するときの横位置（つなぎ目が0）
        self.zoom = 2
        self.grab = None
        self.scale, self.ox, self.oy = 1.0, 0, 0
        self.busy = False         # 数値欄をこちらから書き換えている間

        self.frame = ttk.Frame(app.book)
        bar = ttk.Frame(self.frame, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="ページを開く", command=self.open_dialog).pack(side="left")
        ttk.Button(bar, text="保存先…", command=self.choose_out).pack(side="left", padx=(6, 16))
        self.out_dir = None       # None なら元画像の横の「結合」フォルダー
        for b, label in (("右綴じ", "右綴じ（先のページが右）"), ("左綴じ", "左綴じ（先のページが左）")):
            ttk.Radiobutton(bar, text=label, value=b, variable=app.binding, command=app.redraw).pack(side="left", padx=4)
        app.binding.trace_add("write", lambda *_: self.on_binding())
        ttk.Button(bar, text="結合して保存 (Enter)", command=self.save).pack(side="right")
        ttk.Button(bar, text="1枚進む", command=lambda: self.go(1)).pack(side="right", padx=6)
        ttk.Button(bar, text="1枚戻る", command=lambda: self.go(-1)).pack(side="right")
        for w in bar.winfo_children():
            w.configure(takefocus=False)

        self.fields = {}
        bar2 = ttk.Frame(self.frame, padding=(8, 0, 8, 8))
        bar2.pack(fill="x")
        ttk.Label(bar2, text="全体のトリミング").pack(side="left", padx=(0, 6))
        for i, label in ((1, "上"), (3, "下"), (0, "左"), (2, "右")):
            ttk.Label(bar2, text=label).pack(side="left", padx=(8, 0))
            self.add_field(bar2, f"crop{i}").pack(side="left", padx=4)
        ttk.Label(bar2, text="画素").pack(side="left")
        ttk.Button(bar2, text="トリミングを0に戻す", takefocus=False, command=self.reset_crop).pack(side="left", padx=12)
        ttk.Label(bar2, textvariable=self.note, foreground="#b35900").pack(side="left")

        self.status = tk.StringVar(value="ページの画像かフォルダーをウィンドウにドロップするか、「ページを開く」から2枚以上選んでください")
        app.add_status(self.frame, self)

        side = ttk.Frame(self.frame, padding=(8, 0))
        side.pack(side="right", fill="y")
        self.loupe_title = tk.StringVar(value="つなぎ目の拡大")
        ttk.Label(side, textvariable=self.loupe_title).pack(anchor="w")
        self.loupe = tk.Canvas(side, width=self.LOUPE, height=self.LOUPE, bg="#222", highlightthickness=0, cursor="fleur")
        self.loupe.pack()
        box = ttk.Frame(side, padding=(0, 8, 0, 0))
        box.pack(fill="x")
        for row, (key, label) in enumerate((("trim0", "左ページののど側を切る"), ("trim1", "右ページののど側を切る"),
                                            ("shift", "左ページを下げる"))):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky="w", pady=2)
            self.add_field(box, key).grid(row=row, column=1, padx=4)
            ttk.Label(box, text="画素").grid(row=row, column=2, sticky="w")
        row = ttk.Frame(box)
        row.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 8))
        ttk.Button(row, text="位置を自動で合わせる", takefocus=False, command=self.align).grid(row=0, column=0)
        ttk.Button(row, text="位置を元に戻す", takefocus=False, command=self.reset).grid(row=0, column=1, padx=6)
        ttk.Checkbutton(row, text="開いたときに自動で合わせる", variable=self.auto, takefocus=False).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(box, text="名前（{前}{後} は元の2ページの名前）").grid(row=4, column=0, columnspan=3, sticky="w")
        self.name = tk.StringVar(value=name)
        entry = ttk.Entry(box, textvariable=self.name)
        entry.grid(row=5, column=0, columnspan=3, sticky="ew")
        entry.bind("<Return>", lambda e: self.cv.focus_set())
        self.name.trace_add("write", lambda *_: self.update_name())
        self.name_info = tk.StringVar()
        ttk.Label(box, textvariable=self.name_info, foreground="#666", width=36).grid(
            row=6, column=0, columnspan=3, sticky="w")
        ttk.Label(side, justify="left", text=(
            "ドラッグか矢印キー（1画素、Shiftで10）：\nページか外周の線を動かす。Tabで切り替え\n"
            "拡大の上でもドラッグ可、ホイールで倍率")).pack(anchor="w", pady=(2, 6))
        rows = ttk.Frame(side)
        rows.pack(fill="both", expand=True, pady=(0, 4))
        scroll = ttk.Scrollbar(rows)
        scroll.pack(side="right", fill="y")
        self.list = tk.Listbox(rows, height=2, selectmode="extended", exportselection=False, takefocus=False,
                               activestyle="none", yscrollcommand=scroll.set)
        self.list.pack(side="left", fill="both", expand=True)
        scroll.config(command=self.list.yview)
        self.list.bind("<<ListboxSelect>>", self.on_list)
        self.list.bind("<Configure>", lambda e: self.root.after_idle(self.mark_list))

        self.cv = tk.Canvas(self.frame, bg="#333", highlightthickness=0, takefocus=True)
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Configure>", lambda e: self.fit())
        for cv, loupe in ((self.cv, False), (self.loupe, True)):
            cv.bind("<ButtonPress-1>", lambda e, z=loupe: self.on_press(e, z))
            cv.bind("<B1-Motion>", self.on_drag)
            cv.bind("<ButtonRelease-1>", lambda e: setattr(self, "grab", None))
        self.cv.bind("<Motion>", self.on_hover)
        self.loupe.bind("<MouseWheel>", self.on_wheel)
        for key, d in (("Left", (-1, 0)), ("Right", (1, 0)), ("Up", (0, -1)), ("Down", (0, 1))):
            self.cv.bind(f"<{key}>", lambda e, d=d: self.nudge(*d))
            self.cv.bind(f"<Shift-{key}>", lambda e, d=d: self.nudge(d[0] * 10, d[1] * 10))
        self.cv.bind("<Tab>", self.next_page)
        self.cv.bind("<Return>", lambda e: self.save())

    def add_field(self, parent, key):
        """画素数の入力欄を作る。"""
        var = self.fields[key] = tk.StringVar(value="0")
        spin = ttk.Spinbox(parent, textvariable=var, from_=-9999 if key == "shift" else 0, to=9999, width=6)
        spin.bind("<Return>", lambda e: self.cv.focus_set())   # 保存はせず、画像側に戻るだけ
        spin.bind("<FocusOut>", lambda e: self.show_fields())
        var.trace_add("write", lambda *_: self.on_field(key))
        return spin

    # -- ファイル --
    def open_dialog(self):
        names = filedialog.askopenfilenames(title="ページの画像を選ぶ（2枚以上）", filetypes=[
            ("画像", " ".join("*" + e for e in sorted(EXTS))), ("すべて", "*.*")])
        if names:
            self.set_files(names)

    def set_files(self, names):
        files = sorted(collect_images(names), key=natural_key)
        if len(files) < 2:
            messagebox.showwarning("見開き結合", "つなぐページの画像を、2枚以上まとめて入れてください。\n"
                                   "対応形式：JPEG、PNG、TIFF、BMP、WebP")
            return
        self.files, self.index = files, -1
        self.cache, self.bad, self.states, self.pages, self.key = {}, set(), {}, [], None
        self.trim, self.tops, self.crop, self.edge = [0, 0], [0, 0], [0, 0, 0, 0], None
        self.hand, self.unsure = [None, None], False
        self.note.set("")
        self.list.delete(0, "end")
        self.list.insert("end", *[p.name for p in files])
        if not any(self.show(i) for i in range(len(files) - 1)):
            self.fit()

    def choose_out(self):
        d = filedialog.askdirectory(title="保存先のフォルダー")
        if d:
            self.out_dir = Path(d)
            self.update_status()

    def target_dir(self):
        return self.out_dir or self.files[self.index].parent / "結合"

    def load(self, path):
        if path not in self.cache:
            while len(self.cache) >= 3:   # 大きな画像をためこまない
                self.cache.pop(next(iter(self.cache)))
            self.cache[path] = load_image(path)
        return self.cache[path]

    def show(self, index):
        """index 枚目とその次のページを、綴じ方に合わせて左右に並べる。"""
        pair = self.files[index:index + 2]
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            pages = []
            for path in pair:
                try:
                    pages.append(self.load(path))
                except Exception as e:
                    if path not in self.bad:
                        self.bad.add(path)
                        messagebox.showerror("見開き結合", f"{path.name} を開けませんでした。\n{e}")
                    self.mark_list()
                    return False
        finally:
            self.root.config(cursor="")
        self.remember()
        binding = self.app.binding.get()
        self.index, self.key = index, (index, binding)
        self.pages = pages[::-1] if binding == "右綴じ" else pages
        # 手で決めた切る幅は前の組から引き継ぎ、上下の位置は組ごとに合わせる
        new = self.key not in self.states
        trim, tops, crop, self.unsure, note = self.states.get(
            self.key, ([v or 0 for v in self.hand], [0, 0], self.crop, False, ""))
        self.trim, self.tops, self.crop = trim[:], tops[:], crop[:]
        self.note.set(note)
        self.clamp()
        if new and self.auto.get():
            self.find_position()
        self.cross, self.cross_x, self.edge = None, 0, None
        self.mark_list()
        self.fit()
        self.show_fields()
        self.update_status()
        self.cv.focus_set()
        return True

    def remember(self):
        if self.key:
            self.states[self.key] = (self.trim[:], self.tops[:], self.crop[:], self.unsure, self.note.get())

    def mark_list(self):
        self.list.selection_clear(0, "end")
        if self.index >= 0:
            self.list.selection_set(self.index, self.index + 1)
            self.list.see(self.index + 1)
            self.list.see(self.index)

    def on_list(self, _):
        chosen = self.list.curselection()
        if chosen:
            self.show(min(chosen[0], len(self.files) - 2))

    def on_binding(self):
        if self.pages:
            self.show(self.index)

    def go(self, step):
        i = self.index + step
        while self.pages and 0 <= i < len(self.files) - 1:
            if self.show(i):   # 開けないページは飛ばす
                return True
            i += 1 if step > 0 else -1
        return False

    # -- 保存 --
    def template(self):
        a, b = self.files[self.index:self.index + 2]
        return {"見開き": self.name.get().replace("{前}", a.stem).replace("{後}", b.stem)}

    def update_name(self):
        if not self.pages:
            return
        src, template = self.files[self.index], self.template()
        text = "使えない名前です" if check_names(template, src) else \
            "→ " + output_paths(template, src, self.target_dir())["見開き"].name
        self.name_info.set(text if len(text) <= 34 else text[:14] + "…" + text[-19:])

    def save(self):
        if not self.pages:
            return
        src, template = self.files[self.index], self.template()
        problem = check_names(template, src)
        if problem:
            messagebox.showwarning("見開き結合", problem)
            return
        self.app.store()
        try:
            (left, ml), (right, mr) = self.pages
            left, right, icc = match_pages(left, right, ml["icc"], mr["icc"])
            meta = dict(self.load(src)[1], icc=icc)   # 形式と解像度は先のページに合わせる
            if meta["compression"] in ("group3", "group4") and left.mode != "1":
                meta["compression"] = "tiff_lzw"
            joined = join_pages(left, right, self.trim, self.tops, self.crop)
            path = save_parts({"見開き": joined}, meta, output_paths(template, src, self.target_dir()),
                              self.app.quality)[0]
        except Exception as e:
            messagebox.showerror("見開き結合", f"保存できませんでした。\n{e}")
            return
        done = f"保存しました：{path}"
        if not self.go(2):
            done += "（最後の見開きです）"
        self.update_status(done)

    def update_status(self, extra=""):
        self.update_name()
        if not self.pages:
            return
        (left, ml), (right, mr) = self.pages
        x0, y0, x1, y1 = self.area()
        size = f"{x1 - x0}×{y1 - y0}"
        text = f"[{self.index + 1}・{self.index + 2}/{len(self.files)}] 結合後 {size}"
        dpi = [round(float(m["dpi"][1])) if m["dpi"] else None for m in (ml, mr)]
        if None not in dpi and abs(dpi[0] - dpi[1]) > 1:
            text += f"　【注意】左右の解像度が違います（{dpi[0]}と{dpi[1]}dpi）"
        elif abs(left.height - right.height) > 0.02 * max(left.height, right.height):
            text += "　【注意】左右の高さが違うため、はみ出す部分は切り落とします"
        self.status.set(f"{text}　　{extra or '保存先：' + str(self.target_dir())}")

    # -- 位置合わせ --
    def clamp(self):
        """切る幅はページの半分まで、上下のずれは低い方の高さの4分の1までにする。必ず1画素以上残る。"""
        for i, (img, _) in enumerate(self.pages):
            self.trim[i] = max(0, min(self.trim[i], img.width // 2))
        limit = min(img.height for img, _ in self.pages) // 4
        other = 1 - self.sel
        self.tops[self.sel] = max(self.tops[other] - limit, min(self.tops[self.sel], self.tops[other] + limit))
        low = min(self.tops)   # 表示がずれていかないよう、高い方を0にそろえる
        self.tops = [t - low for t in self.tops]
        y0, y1 = common_rows([img.height for img, _ in self.pages], self.tops)
        tall = max(0, (y1 - y0 - 1) // 2)
        wide = [max(0, img.width // 2 - 1) for img, _ in self.pages]
        self.crop = [max(0, min(v, m)) for v, m in zip(self.crop, (wide[0], tall, wide[1], tall))]

    def area(self, crop=True):
        """保存する範囲（左, 上, 右, 下）。横はつなぎ目を、縦は高い方のページの上端を0とする。"""
        (left, _), (right, _) = self.pages
        y0, y1 = common_rows((left.height, right.height), self.tops)
        c = self.crop if crop else (0, 0, 0, 0)
        return self.trim[0] - left.width + c[0], y0 + c[1], right.width - self.trim[1] - c[2], y1 - c[3]

    def move_edge(self, value):
        """選択中の外側の線について、切る幅を変える。"""
        self.crop[self.edge] = value
        self.clamp()
        self.show_fields()
        self.redraw()
        self.update_status()

    def reset_crop(self):
        if self.pages:
            self.crop = [0, 0, 0, 0]
            self.show_fields()
            self.redraw()
            self.update_status()
            self.cv.focus_set()

    def hit(self, e):
        """マウスに近い外側の線を返す。なければ None。"""
        if not self.pages:
            return None
        x0, y0, x1, y1 = (v * self.scale + o for v, o in zip(self.area(), (self.ox, self.oy) * 2))
        if not (x0 - 14 <= e.x <= x1 + 14 and y0 - 14 <= e.y <= y1 + 14):
            return None
        dist, i = min((abs(d), i) for i, d in enumerate((e.x - x0, e.y - y0, e.x - x1, e.y - y1)))
        return i if dist <= 8 else None

    def on_hover(self, e):
        if not self.grab:
            i = self.hit(e)
            self.cv.config(cursor="" if i is None else "sb_v_double_arrow" if i % 2 else "sb_h_double_arrow")

    def find_position(self):
        """左右の絵がつながる位置に合わせる。見つからなければ動かさない。"""
        (left, ml), (right, mr) = self.pages
        found = align_pages(left, right, ml, mr, self.hand)
        if found:
            self.trim, self.tops = found["trim"], [found["shift"], 0]
            self.clamp()
        self.unsure = not (found and found["sure"])
        self.note.set("絵のつながりが見つかりません。手で合わせてください" if not found else
                      "左右の位置を合わせました" if found["sure"] else "位置の候補に合わせました。つなぎ目を確かめてください")
        return found

    def align(self):
        """ボタンから、手で決めた幅も含めて合わせ直す。見つからなければ今の位置を残す。"""
        if self.pages:
            hand, self.hand = self.hand, [None, None]
            if not self.find_position():
                self.hand = hand
            self.edge = None
            self.show_fields()
            self.redraw()
            self.update_status()
            self.cv.focus_set()

    def checked(self):
        """手で位置を決めたので、要確認の印を消す。"""
        self.unsure = False
        self.note.set("")

    def move(self, trim, top):
        """選択中のページの切る幅と上端の位置を変える。"""
        old = self.trim[self.sel], self.tops[0] - self.tops[1]
        self.trim[self.sel], self.tops[self.sel] = trim, top
        self.clamp()
        if self.trim[self.sel] != old[0]:
            self.hand[self.sel] = self.trim[self.sel]
        if (self.trim[self.sel], self.tops[0] - self.tops[1]) != old:
            self.checked()
        self.show_fields()
        self.redraw()
        self.update_status()

    def nudge(self, dx, dy):
        if self.pages and self.edge is not None:
            step = dy if self.edge % 2 else dx
            if step:
                self.move_edge(self.crop[self.edge] + (step if self.edge < 2 else -step))
        elif self.pages:
            self.move(self.trim[self.sel] + (dx if self.sel == 0 else -dx), self.tops[self.sel] + dy)
        return "break"

    def next_page(self, _):
        """左ページ、右ページ、左・上・右・下の線の順に選ぶ。"""
        if self.pages:
            i = (self.sel if self.edge is None else self.edge + 2) + 1
            self.sel, self.edge = (i % 6, None) if i % 6 < 2 else (self.sel, i - 2)
            self.redraw()
        return "break"

    def on_press(self, e, loupe):
        self.cv.focus_set()
        if not self.pages:
            return
        scale = self.zoom if loupe else self.scale
        if not loupe:
            self.edge = self.hit(e)
            self.cross = (e.y - self.oy) / self.scale
            self.cross_x = (e.x - self.ox) / self.scale
        if self.edge is None:
            self.sel = int(e.x >= (self.LOUPE / 2 if loupe else self.ox))
        self.still = not loupe    # 高さを選ぶだけのクリックで、ページが動かないようにする
        self.grab = (e.x, e.y, scale, self.trim[self.sel] if self.edge is None else self.crop[self.edge],
                     self.tops[self.sel] - self.tops[1 - self.sel])
        self.redraw()

    def on_drag(self, e):
        if self.grab:
            x, y, scale, trim, shift = self.grab
            if self.still and max(abs(e.x - x), abs(e.y - y)) < 4:
                return
            self.still = False
            dx, dy = round((e.x - x) / scale), round((e.y - y) / scale)
            if self.edge is not None:
                step = dy if self.edge % 2 else dx
                self.move_edge(trim + (step if self.edge < 2 else -step))
                return
            self.move(trim + (dx if self.sel == 0 else -dx), self.tops[1 - self.sel] + shift + dy)

    def on_wheel(self, e):
        self.zoom = max(1, min(8, self.zoom * 2 if e.delta > 0 else self.zoom // 2))
        self.redraw()

    def reset(self):
        if self.pages:
            self.trim, self.tops, self.edge = [0, 0], [0, 0], None
            self.move(0, 0)
            self.hand = [None, None]
            self.checked()
            self.redraw()
            self.cv.focus_set()

    def show_fields(self):
        self.busy = True
        for key, value in (("trim0", self.trim[0]), ("trim1", self.trim[1]), ("shift", self.tops[0] - self.tops[1]),
                           *((f"crop{i}", v) for i, v in enumerate(self.crop))):
            self.fields[key].set(str(value))
        self.busy = False

    def on_field(self, key):
        """数値欄の入力を反映する。数値でない間と範囲外の値は、欄を離れたときに今の値へ戻す。"""
        if self.busy or not self.pages:
            return
        try:
            value = int(self.fields[key].get())
        except ValueError:
            return
        self.edge = None
        if key == "shift":
            self.sel = 0
            self.tops[0] = self.tops[1] + value
        elif key.startswith("crop"):
            self.edge = int(key[-1])   # 動いた線の周りを拡大する
            self.crop[self.edge] = value
        else:
            self.trim[int(key[-1])] = value
        self.clamp()
        if key.startswith("trim"):
            self.hand[int(key[-1])] = self.trim[int(key[-1])]
        if not key.startswith("crop"):
            self.checked()
        self.redraw()
        self.update_status()

    # -- 描画 --
    def fit(self):
        self.small = []
        if self.pages:
            w, h = self.cv.winfo_width(), self.cv.winfo_height()
            tall = max(img.height for img, _ in self.pages)
            wide = max(img.width for img, _ in self.pages)
            self.scale = max(min((w - 2 * self.PAD) / (2 * wide), (h - 2 * self.PAD) / tall), 0.001)
            self.ox, self.oy = w // 2, round((h - tall * self.scale) / 2)   # つなぎ目の横位置と、上端
            self.small = [img.convert("RGB").resize((max(1, round(img.width * self.scale)),
                                                     max(1, round(img.height * self.scale))), Image.Resampling.BOX)
                          for img, _ in self.pages]
        self.redraw()

    def redraw(self):
        self.cv.delete("all")
        self.loupe.delete("all")
        if not self.pages or not self.small:
            self.cv.create_text(self.cv.winfo_width() / 2, self.cv.winfo_height() / 2, fill="#ccc", justify="center",
                                text="ここにページの画像かフォルダーをドロップ", font=("Yu Gothic UI", 20))
            return
        k, heights = self.scale, [img.height for img, _ in self.pages]
        self.photos, spans = [], []
        for i, small in enumerate(self.small):
            cut = min(int(np.ceil(self.trim[i] * k)), small.width - 1)   # 切る部分と混ざった画素を見せない
            part = small.crop((0, 0, small.width - cut, small.height) if i == 0 else (cut, 0, small.width, small.height))
            self.photos.append(ImageTk.PhotoImage(part))
            y = self.oy + self.tops[i] * k
            self.cv.create_image(self.ox, y, image=self.photos[i], anchor="ne" if i == 0 else "nw")
            spans.append((self.ox - part.width, self.ox) if i == 0 else (self.ox, self.ox + part.width))
        X0, Y0, X1, Y1 = (v * k + o for v, o in zip(self.area(), (self.ox, self.oy) * 2))
        low = max(self.oy + (t + h) * k for t, h in zip(self.tops, heights))
        first = 1 if self.key[1] == "右綴じ" else 0
        for i, (x0, x1) in enumerate(spans):   # 保存しない部分を暗くする
            top = self.oy + self.tops[i] * k
            bottom = top + heights[i] * k
            a, b = max(x0, X0), min(x1, X1)
            for box in ((x0, top, x1, Y0), (x0, Y1, x1, bottom), (x0, Y0, a, Y1), (b, Y0, x1, Y1)):
                if box[2] - box[0] >= 1 and box[3] - box[1] >= 1:
                    self.cv.create_rectangle(*box, fill="black", stipple="gray75", outline="")
            path = self.files[self.index + (0 if i == first else 1)]
            self.cv.create_text((x0 + x1) / 2, low + 8, anchor="n", fill="#ddd", text=path.name, font=("Yu Gothic UI", 10))
        for i, box in enumerate(((X0, Y0 - 10, X0, Y1 + 10), (X0 - 10, Y0, X1 + 10, Y0),
                                 (X1, Y0 - 10, X1, Y1 + 10), (X0 - 10, Y1, X1 + 10, Y1))):
            if i != self.edge:
                self.cv.create_line(*box, fill="#00e5ff", width=2)
            else:
                chosen = box
        for y in (Y0 - 16, Y1 + 4):   # つなぎ目の目印は、絵に重ねず上下に出す
            self.cv.create_line(self.ox, y, self.ox, y + 12, fill="#ffa500" if self.unsure else "#00e5ff", width=2)
        if self.unsure:
            self.cv.create_text(self.ox + 10, Y0 - 14, text="?", fill="#ffa500", font=("Yu Gothic UI", 12, "bold"))
        if self.edge is None:
            chosen = (max(spans[self.sel][0], X0), Y0 - 5, min(spans[self.sel][1], X1), Y0 - 5)
        self.cv.create_line(*chosen, fill="#ff2d55", width=3)
        self.draw_loupe()

    def draw_loupe(self):
        """つなぎ目か、選択中の外側の線の周りを拡大する。"""
        z, n = self.zoom, self.LOUPE // self.zoom
        half = n // 2
        area = self.area()
        x0, y0, x1, y1 = self.area(crop=False)
        cx = 0
        cy = (area[1] + area[3]) // 2 if self.cross is None else max(y0, min(int(self.cross), y1))
        if self.edge is not None:
            if self.edge % 2:
                cx, cy = max(x0, min(int(self.cross_x), x1)), area[self.edge]
            else:
                cx = area[self.edge]
        view = Image.new("RGB", (half * 2, half * 2), "#222")
        for i, (img, _) in enumerate(self.pages):
            # 拡大する範囲のうち、このページが見える部分をページの座標で切り出す
            ox = self.trim[0] - img.width if i == 0 else -self.trim[1]   # ページの左上の位置
            x, y = cx - half - ox, cy - half - self.tops[i]
            box = (max(self.trim[1] if i else 0, x), max(0, y),
                   min(img.width - (0 if i else self.trim[0]), x + 2 * half), min(img.height, y + 2 * half))
            if box[2] > box[0] and box[3] > box[1]:
                view.paste(img.crop(box).convert("RGB"), (box[0] - x, box[1] - y))
        self.loupe_photo = ImageTk.PhotoImage(view.resize((view.width * z, view.height * z), Image.Resampling.NEAREST))
        self.loupe.create_image(0, 0, image=self.loupe_photo, anchor="nw")
        m, end = half * z, 2 * half * z
        k = self.scale
        X, Y = self.ox + cx * k, self.oy + cy * k
        if self.edge is None:
            for y in (0, self.LOUPE - 10):
                self.loupe.create_line(m, y, m, y + 10, fill="#00e5ff", width=2)
            self.loupe_title.set(f"つなぎ目の拡大（{z}倍。画像をクリックした高さ）")
        else:
            dark = ((0, 0, m, end), (0, 0, end, m), (m, 0, end, end), (0, m, end, end))[self.edge]
            self.loupe.create_rectangle(*dark, fill="black", stipple="gray50", outline="")
            self.loupe.create_line(*((0, m, end, m) if self.edge % 2 else (m, 0, m, end)), fill="#ff2d55")
            self.loupe_title.set(f"{'左上右下'[self.edge]}の線の拡大（{z}倍）")
        if self.edge is not None and self.edge % 2:   # 拡大している場所の目印
            self.cv.create_polygon(X, Y - 6, X - 5, Y - 14, X + 5, Y - 14, fill="#ff2d55")
        else:
            self.cv.create_polygon(X - 6, Y, X - 14, Y - 5, X - 14, Y + 5,
                                   fill="#00e5ff" if self.edge is None else "#ff2d55")


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    root.report_callback_exception = lambda t, v, tb: messagebox.showerror("jisui-tools", f"エラー：{v}")
    root.update()
    App(root, sys.argv[1:])
    root.mainloop()


if __name__ == "__main__":
    main()
