"""本のスキャン画像用のツール。カバーを表・裏・表そで・裏そで（と背）に分割し、見開きを左右に分け、別々の2ページを結合し、ページの傾き、しわの影、のどのぼけを直し、余白を切り落とす。"""
import ctypes
import io
import json
import os
import re
import sys
import threading
import time
import tkinter as tk
from collections import deque
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont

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
                   "jpeg_quality": 100, "skew_min": 0.3,
                   "split_names": [f"{STEM}_1", f"{STEM}_2"], "split_cut_mm": 0.0, "split_paper": True,   # 見開き分割。先と後のページの名前
                   "skew_trim": True,   # 傾きを直してできるすき間を、切り落とすか（False なら端を引き延ばして埋める）
                   "shade_min": 6, "shade_depth": 20,   # しわの影。一覧に出す濃さと、消す濃さの上限（256段階のうち）
                   "blur_min": 20, "blur_power": 130,   # のどの近くのぼけ。一覧に出す鈍り方と、輪郭を強調する強さ（%）
                   "trim_min": 2.0, "trim_same": True, "trim_keep": 3.0,   # 余白。一覧に出す幅、全ページでそろえるか、残す幅（mm）
                   "place": "move"}   # 保存方法。PLACES のどれか。読み込むと、タブごとの辞書になる
# 保存方法を選ぶ欄の文字。{} は、変換前の画像を移すフォルダー（KEEP）の名前
PLACES = {"move": "元の画像と入れ替え（元は「{}」へ）", "stay": "元の画像と同じ場所に保存（元も残す）",
          "separate": "別のフォルダーに保存（元も残す）"}
KEEP = {"カバー分割": "分割前", "見開き分割": "見開き分割前", "見開き結合": "結合前", "傾き補正": "傾き補正前", "しわ補正": "しわ補正前",
        "ぼけ補正": "ぼけ補正前", "余白トリミング": "余白トリミング前"}
SAME_NAME = ("傾き補正", "しわ補正", "ぼけ補正", "余白トリミング")   # 直した画像が必ず元と同じ名前になるタブ。元の画像を同じ場所には残せない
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


def output_paths(templates, src_path, out_dir, leaving=()):
    """{部位名: 保存先}。同名ファイルがあれば、全部の末尾に同じ番号を付ける。leaving はこれから移すファイル。"""
    n = 1
    while True:
        tag = "" if n == 1 else f" ({n})"
        paths = {k: Path(out_dir) / f"{file_stem(t, src_path)}{tag}{Path(src_path).suffix}"
                 for k, t in templates.items()}
        if not any(p.exists() and p not in leaving for p in paths.values()):
            return paths
        n += 1


def encode_parts(parts, meta, quality=100):
    """{部位名: 元の形式に変換したデータ} を返す。quality はJPEGの品質（1〜100）。"""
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
    return encoded


def save_parts(parts, meta, paths, quality=100):
    """元の形式で paths（部位名: 保存先）に保存する。"""
    encoded = encode_parts(parts, meta, quality)
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    for name, data in encoded.items():   # 全部の変換に成功してから書き出す
        with open(paths[name], "xb") as f:
            f.write(data)
    return list(paths.values())


def is_kept(path):
    """変換前の画像を移したフォルダーに、すでに入っているか。"""
    return Path(path).parent.name in KEEP.values()


def home_dir(path):
    """元の画像があったフォルダー。すでに「分割前」などへ移してあれば、その1つ上。"""
    folder = Path(path).parent
    return folder.parent if is_kept(path) else folder


def save_in_place(parts, meta, templates, sources, keep, quality=100, stay=False):
    """成果物を元のフォルダーに保存し、変換前の画像 sources を、その中の keep フォルダーへ移す。

    stay なら、成果物と同じ名前になる画像だけを移し、ほかは元の場所に残す。
    戻り値は (保存したパスの一覧, {元のパス: 移した先})。途中で失敗したら、全部を元に戻す。
    """
    encoded = encode_parts(parts, meta, quality)
    home = home_dir(sources[0])
    temps, moved, done, made = {}, {}, [], []
    try:
        for i, (name, data) in enumerate(encoded.items()):   # 容量不足などは、元の画像を動かす前に分かるようにする
            temp = home / f"~jisui_{os.getpid()}_{threading.get_ident()}_{i}.tmp"
            with open(temp, "xb") as f:
                temps[name] = temp
                f.write(data)
        names = output_paths(templates, sources[0], home, sources).values()
        for src in dict.fromkeys(sources):
            if is_kept(src) or (stay and src not in names):   # 移してある画像からの保存し直しか、残す画像
                continue
            folder = src.parent / keep
            if not folder.exists():
                folder.mkdir()
                made.append(folder)
            dst = output_paths({"": STEM}, src, folder)[""]
            src.rename(dst)
            moved[src] = dst
        paths = output_paths(templates, sources[0], home)
        for name, temp in temps.items():
            temp.rename(paths[name])   # Windowsでは、同じ名前のファイルがあれば上書きせずに失敗する
            done.append(paths[name])
    except BaseException:
        for p in [*done, *temps.values()]:
            p.unlink(missing_ok=True)
        for src, dst in moved.items():
            dst.rename(src)
        for folder in made:
            folder.rmdir()
        raise
    return done, moved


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
    options = dict(DEFAULT_OPTIONS, place=dict.fromkeys(KEEP, DEFAULT_OPTIONS["place"]))
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
        for key in ("auto", "join_auto", "skew_trim", "split_paper", "trim_same"):
            if isinstance(saved.get(key), bool):
                options[key] = saved[key]
        places = saved.get("place")
        if isinstance(saved.get("in_place"), bool) and places is None:   # 以前の、全部のタブで共通だったときの設定
            places = "move" if saved["in_place"] else "separate"
        for tab in KEEP:
            place = places.get(tab) if isinstance(places, dict) else places
            if isinstance(place, str) and place in PLACES:
                options["place"][tab] = place
        for tab in SAME_NAME:
            if options["place"][tab] == "stay":
                options["place"][tab] = "move"
        cut = saved.get("cut_mm")
        if isinstance(cut, (int, float)) and not isinstance(cut, bool) and 0 <= cut <= 20:
            options["cut_mm"] = float(cut)
        cut = saved.get("split_cut_mm")
        if isinstance(cut, (int, float)) and not isinstance(cut, bool) and 0 <= cut <= 20:
            options["split_cut_mm"] = float(cut)
        names = saved.get("split_names")
        if isinstance(names, list) and len(names) == 2 and all(isinstance(v, str) for v in names):
            options["split_names"] = names
        skew = saved.get("skew_min")
        if isinstance(skew, (int, float)) and not isinstance(skew, bool) and 0.1 <= skew <= 5:
            options["skew_min"] = float(skew)
        for key, low, high in (("shade_min", 1, 60), ("shade_depth", 5, 60), ("blur_min", 5, 90), ("blur_power", 10, 300)):
            if type(saved.get(key)) is int and low <= saved[key] <= high:
                options[key] = saved[key]
        for key, low in (("trim_min", 0.5), ("trim_keep", 0)):
            width = saved.get(key)
            if isinstance(width, (int, float)) and not isinstance(width, bool) and low <= width <= 50:
                options[key] = float(width)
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


SURE, MAYBE, UNKNOWN = "確か", "候補", "判定できない"


# ---- 見開きの分割（画面とは独立） ----

def _long_mark(hit):
    """各列の印 hit（段, 横）が上下に続く割合。紙の上下の端まで届いていない列は 0。

    コマ枠や文字の行は上下の余白で途切れるので、端まで届くことで、のどと見分ける。
    """
    n = max(1, len(hit) // 10)
    share = hit.mean(axis=0)
    ends = np.minimum(hit[:n].mean(axis=0), hit[-n:].mean(axis=0))
    return np.where(ends >= 0.6, share, 0)


def find_gutter(img):
    """見開きの、左右のページの境目を探す。戻り値は (左からの画素数, 判定)。縦長の画像は UNKNOWN。

    のどの影、上下に通る細い筋や段差、中央の余白の順に手がかりを探す。どれもなければ中央を候補とする。
    """
    w, h = img.size
    if w <= h:
        return w // 2, UNKNOWN
    if img.mode.startswith("I"):
        img = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8))
    elif img.mode in ("P", "PA", "RGBA", "LA"):
        img = _to_rgb(img, None)
    k = min(1.0, 1000 / h)
    grey = img.convert("L").resize((max(1, round(w * k)), max(1, round(h * k))), Image.Resampling.BOX)
    a = np.asarray(grey, np.float32)
    n, mm = a.shape[1], a.shape[0] / BOOK_MM
    rows = np.linspace(0, len(a), 81).astype(int)
    if len(a) < 200:
        return w // 2, MAYBE
    bands = np.stack([a[p:q].mean(axis=0) for p, q in zip(rows, rows[1:])])
    cum = np.concatenate([np.zeros((len(bands), 1)), np.cumsum(bands, axis=1, dtype=np.float64)], axis=1)
    x = np.arange(round(n * 0.4), round(n * 0.6))   # のどは中央の近くにある

    def mean(lo, hi):
        """各列から lo〜hi mm の範囲の明るさ。"""
        i, j = x + round(lo * mm), x + round(hi * mm)
        return (cum[:, j + (i == j)] - cum[:, i]) / (j - i + (i == j))

    mid = mean(-0.5, 0.7)
    near, far = (mean(-2.2, -0.8), mean(0.8, 2.2)), (mean(-9, -5), mean(5, 9))
    slope = [f - m for f, m in zip(far, near)]   # 影なら、のどへ近づくほど暗い
    shade = (np.minimum(*far) - mid > 6) & (np.maximum(*slope) > 3) & (np.minimum(*slope) > -3)
    left, right = mean(-1.4, -0.4), mean(0.5, 1.5)
    line = (np.abs(mid - left) > 5) & (np.abs(mid - right) > 5) & ((mid > left) == (mid > right))
    edge = right - left
    step = (np.abs(edge) > 8) & (np.sign(edge) == np.sign(edge.mean(axis=0)))
    away = np.abs(x - n / 2) / (n * 0.1)   # 中央から、探す範囲の端までを 0〜1 とする
    best, place = 0.0, None
    for hit, depth, need, handicap in ((shade, np.minimum(*far) - mid, 0.6, 0), (line, np.abs(mid - (left + right) / 2), 0.75, 0),
                                       (step, np.abs(edge), 0.75, 0.2)):   # 筋の両脇は段差にも見えるので、筋を優先する
        score, depth = _long_mark(hit), depth.mean(axis=0)
        if score.max() < need:
            continue
        # 紙のしわより、はっきりしていて中央に近いものを選ぶ
        value = np.where(score >= need, score + 0.5 * np.clip(depth / 40, 0, 1) - 0.4 * away - handicap, -9)
        i = int(np.where(value >= value.max() - 0.1, depth, -999).argmax())
        if value[i] > best:
            around = np.abs(x - x[i]) <= 1.2 * mm   # 同じくらい目立つ列が並ぶときは、その真ん中
            around &= depth >= depth[i] - 0.15 * abs(depth[i])
            best, place = float(value[i]), x[around].mean()
    if place is not None:
        return _to_width(place, n, w), SURE if best >= 0.7 else MAYBE

    # 影のない見開き。両側の文字や絵にはさまれた余白を探す
    r = max(2, round(1.5 * mm))
    wide = np.pad(a, ((0, 0), (r + 1, r)), "edge").cumsum(axis=1, dtype=np.float64)
    ink = np.abs(a - (wide[:, 2 * r + 1:] - wide[:, :-2 * r - 1]) / (2 * r + 1)) > 20
    blank = ink.mean(axis=0) < 0.003
    c = n // 2
    if blank[c]:
        used = np.nonzero(~blank)[0]
        lo, hi = used[used < c], used[used > c]
        lo, hi = (lo.max() if len(lo) else 0), (hi.min() if len(hi) else n)
        # 片側の文字が少ないと、余白の真ん中は当てにならない。中央で文字や絵を切らないなら、中央で分ける
        if min(c - lo, hi - c) >= 1.5 * mm:
            return w // 2, SURE
        if hi - lo >= 4 * mm:
            return _to_width((lo + hi) / 2 - 0.5, n, w), MAYBE
    return w // 2, MAYBE


def _to_width(x, n, w):
    """幅 n に縮めた画像の列 x を、幅 w の画像での境目の位置に直す。"""
    return max(1, min(round((float(x) + 0.5) * w / n), w - 1))


LINE_PX = 8.0     # 紙の端を探すときの、1mmの画素数
LINE_SLOPES = np.tan(np.radians(np.arange(-15, 16) / 5))   # 調べる傾き。左右3度まで


def _find_lines(a, low, high, ends, every=1):
    """a の中を端から端まで通る、縦に近い直線を探す。low〜high は、中央の行での横位置の範囲。

    ends は、上下の端の近くで境目が見えているべき割合。コマ枠のように途中で切れる線を除く。
    画像の外へはみ出した部分は、見えていなくてもよいことにする。戻り値は、よい順の [(点数, 横位置, 傾き)]。
    """
    h, n = a.shape
    x = np.arange(max(0, round(low)), min(n, round(high)), every)
    if h < 120 or len(x) < 3:
        return []
    m, pad = 60, 90
    rows = np.linspace(0, h, m + 1).astype(int)
    bands = np.pad(np.stack([a[p:q].mean(axis=0) for p, q in zip(rows, rows[1:])]), ((0, 0), (pad, pad)), "edge")
    cum = np.concatenate([np.zeros((m, 1)), np.cumsum(bands, axis=1, dtype=np.float64)], axis=1)

    def usual(size, gap):
        """絵柄の細かさ。細かい所では、目立つものだけを境目とみなす。"""
        mean = (cum[:, size:] - cum[:, :-size]) / size
        return 1.5 * np.median(np.abs(mean[:, gap:] - mean[:, :-gap]), axis=1)[:, None]

    step_min, thin_min = np.maximum(4, usual(8, 12)), np.maximum(3.5, usual(2, 3))
    y, line = (rows[:-1] + rows[1:]) / 2 - h / 2, np.arange(m)[:, None]
    value = np.zeros((len(LINE_SLOPES), len(x)))
    for k, slope in enumerate(LINE_SLOPES):
        at = x + np.round(y * slope).astype(int)[:, None]
        seen = (at >= 3) & (at < n - 3)
        i = np.clip(at + pad, 12, n + 2 * pad - 13)

        def mean(p, q):
            return (cum[line, i + q] - cum[line, i + p]) / (q - p)

        step = mean(2, 10) - mean(-9, -1)
        step = step * np.sign((step * seen).sum(axis=0))   # 紙と背景の明るさの差
        thin = np.minimum(mean(-5, -2), mean(3, 6)) - np.minimum(mean(-1, 1), mean(0, 2))   # 紙の縁にできる細い影
        hit = (step > step_min) | (thin > thin_min)
        count = seen.sum(axis=0).clip(1)
        share = (hit & seen).sum(axis=0) / count
        edge = hit | ~seen
        ok = (share >= 0.65) & (seen.mean(axis=0) > 0.4) \
            & (np.minimum(edge[:6].mean(axis=0), edge[-6:].mean(axis=0)) >= ends)
        power = (np.clip(np.maximum(step, 2 * thin), 0, 60) * seen).sum(axis=0) / count
        value[k] = np.where(ok, share + power / 80 - abs(slope), 0)
    found, near = [], 5 // every
    while len(found) < 10:
        k, j = np.unravel_index(value.argmax(), value.shape)
        if value[k, j] < 0.65:
            break
        found.append((float(value[k, j]), float(x[j]), float(LINE_SLOPES[k])))
        value[:, max(0, j - near):j + near + 1] = 0
    return found


def _along(a, line, low, high):
    """線に沿った240行について、線からの距離 low〜high の明るさを取り出す。画像の外は nan。

    戻り値は (距離, 明るさ（行, 距離）, 中央から測った行の位置)。
    """
    x, slope = line
    h, n = a.shape
    y, away = np.linspace(0, h - 1, 240).astype(int), np.arange(round(low), round(high) + 1)
    at = np.round(x + slope * (y - h / 2))[:, None].astype(int) + away
    return away, np.where((at >= 0) & (at < n), a[y[:, None], np.clip(at, 0, n - 1)], np.nan), y - h / 2


def _middle(rows):
    """行ごとの明るさの中央値。文字や汚れの影響を除く。画像の外を含む列は nan。"""
    out = np.median(rows, axis=0)
    some = np.isnan(out) & (np.isfinite(rows).sum(axis=0) >= len(rows) * 0.4)   # 一部だけ画像の外にはみ出した列
    if some.any():
        out[some] = np.nanmedian(rows[:, some], axis=0)
    return out


def _fit_line(y, x):
    """外れた点に引っぱられないように、直線を当てる。戻り値は (y が0の所の x, 傾き)。"""
    best = None
    for slope in np.linspace(-0.024, 0.024, 49):
        flat = np.sort(x - slope * y)
        k = max(3, int(len(flat) * 0.6))   # 6割の点がいちばん狭く集まる所を中心とする
        i = int((flat[k - 1:] - flat[:len(flat) - k + 1]).argmin())
        mid = float(np.median(flat[i:i + k]))
        cost = np.minimum(np.abs(flat - mid), LINE_PX / 2).sum() + abs(slope) * 20
        if best is None or cost < best[0]:
            best = cost, mid, float(slope)
    return best[1:]


def _settle_edge(a, line, side):
    """見つけた線を、紙の端にぴったり合わせる。side は、紙が線の右にあれば -1、左にあれば 1。

    外から内へ見て、平らな紙が2.5mm以上続き始める所を端とする。下に重なったページの線は、
    間が狭いので飛ばされる。戻り値は ((横位置, 傾き), 合わせられたか)。
    """
    n = a.shape[1]
    if side > 0:   # 左右を裏返して、紙が右にある場合にそろえる
        (x, slope), ok = _settle_edge(a[:, ::-1], (n - 1 - line[0], -line[1]), -1)
        return (n - 1 - x, -slope), ok
    x, slope = line
    away, rows, y = _along(a, line, -1.5 * LINE_PX, 8 * LINE_PX)
    curve, run = _middle(rows), round(2.5 * LINE_PX)
    near = curve[:round(3 * LINE_PX)]
    if not np.isnan(near).any() and np.nanmedian(curve[round(1.5 * LINE_PX):round(4 * LINE_PX)]) < 200:
        jump = np.abs(near[4:] - near[:-4])   # 暗いページは平らとは限らないので、明暗の境目そのものに合わせる
        i = int(jump.argmax())
        return ((x + away[i + 2] + 2, slope), True) if jump[i] > 30 else (line, False)
    for i in range(len(away) - run):
        part = curve[i:i + run]
        if np.isnan(part).any():
            continue
        paper = np.median(part)
        if np.abs(part - paper).max() > 2.2 or i and abs(curve[i - 1] - paper) <= 2.2:
            continue
        if i == 0:
            break   # 線の外まで紙が続いている
        start, points = max(0, i - round(1.2 * LINE_PX)), []
        for t in range(0, 240, 10):   # 区間ごとの位置から、傾きも合わせ直す
            flat = np.abs(_middle(rows[t:t + 10])[start:i + round(1.2 * LINE_PX)] - paper) <= 3
            rough = np.nonzero(~flat)[0]
            if len(rough) and rough[-1] + 1 < len(flat):
                points.append((y[t + 5], away[start + rough[-1] + 1]))
        if len(points) < 10:
            return (x + away[i], slope), True
        move, turn = _fit_line(*np.array(points, float).T)
        return (x + move, slope + turn), True
    return line, False


def _bright_start(curve, away, flip=None):
    """のどの近くの明るさの並びから、影が終わって明るいページが始まる位置を求める。なければ None。

    flip は、明るいページが左にあるか。None なら調べる。戻り値は (位置, flip)。
    """
    k = round(LINE_PX)
    left, right = curve[:k].mean(), curve[-k:].mean()
    if curve[k:-k].min() < min(left, right) - 12:   # 両側から暗くなる影は、いちばん暗い所
        return away[k + int(curve[k:-k].argmin())], flip
    if flip is None:
        flip = right < left
    if flip:
        curve, away = curve[::-1], away[::-1]
    low, high = curve[:k].mean(), curve[-k:].mean()
    if high - low < 4:
        return None, flip
    # 段差がはっきりしていれば真ん中、ぼけた影なら明るくなりきる手前を境目とする
    dark = np.nonzero(curve < low + (high - low) * (0.5 if high - low > 25 else 0.85))[0]
    return (away[dark[-1] + 1] if len(dark) and dark[-1] + 1 < len(curve) else None), flip


def _settle_gutter(a, line):
    """見つけた線を、のどの境目に合わせる。戻り値は (横位置, 傾き)。"""
    x, slope = line
    for reach in (3.5, 2.5):
        away, rows, y = _along(a, (x, slope), -reach * LINE_PX, reach * LINE_PX)
        curve = _middle(rows)
        if np.isnan(curve).any():
            break
        at, flip = _bright_start(curve, away)
        points = []
        for t in range(0, 240, 10):
            part = _middle(rows[t:t + 10])
            spot = None if np.isnan(part).any() else _bright_start(part, away, flip)[0]
            if spot is not None:
                points.append((y[t + 5], spot))
        if len(points) < 10:
            return x + (at or 0), slope
        move, turn = _fit_line(*np.array(points, float).T)
        x, slope = x + move, slope + turn
    return x, slope


def _paper_ends(a, x0, xg, x1, ends=0.8, settle=True):
    """左右のページの、上下の紙の端を探す。x0, xg, x1 は左端、のど、右端の横位置。

    のどで左右がつながり、左右の高さが同じで、上と下が平行に近い組を選ぶ。戻り値は
    (上の左, 上の右, 下の左, 下の右) で、どれも (縦位置, 傾き, 中央の横位置, 見つけ方)。
    見つけ方は、線を見つけたら "line"、ほかの端から補ったら "guess"、画像の端なら ""。
    """
    h = len(a)
    choices = {}   # (左右, 上下) ごとの候補。(点数, 縦位置, 傾き, 中央の横位置, 見つけ方)
    for v, (p, q) in enumerate(((x0 + 2 * LINE_PX, xg - 3 * LINE_PX), (xg + 3 * LINE_PX, x1 - 2 * LINE_PX))):
        p, q = int(max(p, 0)), int(min(q, a.shape[1]))
        part, mid = a[:, p:q].T, (p + q) / 2
        for u, (low, high, border) in enumerate(((0, 0.16 * h, 0.0), (0.84 * h, h, float(h)))):
            found = []
            for value, at, slope in _find_lines(part, low, high, ends):
                if not 5 < at < h - 6:
                    continue
                if settle:
                    (at, slope), ok = _settle_edge(part, (at, slope), 1 if u else -1)
                    value += 0.25 * ok
                found.append((value, at, slope, mid, "line"))
            choices[v, u] = found + [(0.45, border, 0.0, mid, "")]

    def at_gutter(e):
        return e[1] + e[2] * (xg - e[3])

    guesses = []
    for v, u in choices:   # 反対のページとのどでつながり、向かい側の端と平行な線
        beside, facing = choices[1 - v, u][0], choices[v, 1 - u][0]
        if beside[4] and facing[4]:
            mid = facing[3]
            guesses.append(((v, u), (0.95, at_gutter(beside) - facing[2] * (xg - mid), facing[2], mid, "guess")))
    for key, guess in guesses:
        choices[key].append(guess)

    def differ(p, q, free, rate):
        return rate * max(0, abs(p - q) / LINE_PX - free)

    best, pick = -99.0, None
    for a1 in choices[0, 0]:
        for a2 in choices[1, 0]:
            top = a1[0] + a2[0] - differ(at_gutter(a1), at_gutter(a2), 0.7, 0.25)
            for b1 in choices[0, 1]:
                for b2 in choices[1, 1]:
                    value = top + b1[0] + b2[0] - differ(at_gutter(b1), at_gutter(b2), 0.7, 0.25) \
                        - differ(b1[1] - a1[1], b2[1] - a2[1], 0.7, 0.15) \
                        - sum(0.6 * max(0, np.degrees(abs(p[2] - q[2])) - 0.35) for p, q in ((a1, b1), (a2, b2)))
                    if value > best:
                        best, pick = value, (a1, a2, b1, b2)
    return tuple(e[1:] for e in pick)


def _cross(upright, level):
    """縦に近い線（横位置, 傾き, 基準の縦位置）と横に近い線（縦位置, 傾き, 基準の横位置, …）の交点。"""
    (x, s, yc), (y, t, xc) = upright, level[:3]
    v = (y + t * (x - s * yc - xc)) / (1 - t * s)
    return x + s * (v - yc), v


def straight_quads(size, x):
    """画像の端までを使い、左から x 画素の所で垂直に分けるときの、左右のページの四隅。"""
    w, h = size
    return ((0, 0), (x, 0), (x, h), (0, h)), ((x, 0), (w, 0), (w, h), (x, h))


def find_spread(img, dpi=None):
    """見開きの、左右のページの四隅を探す。戻り値は ((左ページ, 右ページ), 判定)。

    四隅は、左上、右上、右下、左下の順の (横, 縦) の画素の位置。紙の外の背景が写っていなければ、
    画像の端までを使って垂直に分ける。
    """
    w, h = img.size
    if w <= h:
        return straight_quads(img.size, w // 2), UNKNOWN
    if img.mode.startswith("I"):
        img = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8))
    elif img.mode in ("P", "PA", "RGBA", "LA"):
        img = _to_rgb(img, None)
    plain = find_gutter(img)
    flat = straight_quads(img.size, plain[0]), plain[1]
    k = LINE_PX / (cut_pixels(100, dpi, h) / 100)
    if h * k < 400 or k > 3:
        return flat
    levels = np.asarray(img.convert("L"))[::7, ::7]
    if ((levels > 5) & (levels < 250)).mean() < 0.02:
        return flat   # 白黒2値の画像。紙と背景の明るさの差が残っていない
    a = np.asarray(img.convert("L").resize((round(w * k), round(h * k)), Image.Resampling.BOX), np.float32)
    H, W = a.shape
    # のどの位置が決まる前に、紙のある高さをおおまかに調べる
    rough = _paper_ends(a, 0.25 * W, 0.52 * W, 0.92 * W, 0.6, settle=False)
    y0, y1 = int(max(rough[0][0], rough[1][0])) + 12, int(min(rough[2][0], rough[3][0])) - 12
    part, yc = a[y0:y1], (y0 + y1) / 2
    sides = []
    for low, high, side, border in ((4, 0.3 * W, -1, 0.0), (0.7 * W, W - 4, 1, float(W))):
        found = []
        for value, x, slope in _find_lines(part, low, high, 0.8):
            (x, slope), ok = _settle_edge(part, (x, slope), side)
            found.append((value + 0.25 * ok, x, slope))
        sides.append(found + [(0.35, border, 0.0)])
    best, pick = -99.0, None
    for g in _find_lines(part, 0.34 * W, 0.68 * W, 0.4, every=2):
        for p in sides[0]:
            for q in sides[1]:
                value = 1.5 * g[0] + 0.7 * p[0] + 0.7 * q[0] \
                    - 0.12 * max(0, abs(2 * g[1] - p[1] - q[1]) / LINE_PX - 1)   # 左右のページは同じ幅
                if value > best:
                    best, pick = value, (p, g, q)
    if pick is None:
        # のどの線が見えない。両側の紙の端が分かれば、その間で分ける
        p, q = sides[0][0], sides[1][0]
        if p[1] == 0 and q[1] == W:
            return flat
        pick, clear = (p, (0, (p[1] + q[1]) / 2, (p[2] + q[2]) / 2), q), False
    else:
        clear = pick[1][0] > 0.9
        pick = pick[0], (0, *_settle_gutter(part, pick[1][1:])), pick[2]
    left, gutter, right = ((x, slope, yc) for _, x, slope in pick)
    ends = _paper_ends(a, left[0], gutter[0], right[0])
    # コマ枠を紙の端と取り違えないよう、上の角から下の角まで続いているかを確かめ直す
    for side, (top, bottom) in enumerate((ends[0::2], ends[1::2])):
        x, slope, _ = edge = (left, right)[side]
        if x in (0, W):
            continue
        y0, y1 = int(_cross(edge, top)[1]) + 8, int(_cross(edge, bottom)[1]) - 8
        x += slope * ((y0 + y1) / 2 - yc)
        if not _find_lines(a[max(0, y0):y1], x - 20, x + 20, 0.8):
            left, right = ((0.0, 0.0, yc), right) if side == 0 else (left, (float(W), 0.0, yc))
            clear = False
            ends = _paper_ends(a, left[0], gutter[0], right[0])
    if left[0] == 0 and right[0] == W and not any(e[3] for e in ends):
        return flat   # 背景が写っていない
    middle = [_cross(gutter, e) for e in ends]   # のどの角。上の左, 上の右, 下の左, 下の右
    for i in (0, 2):   # 左右のページの角がほとんど同じ所なら、1つにまとめる
        if abs(middle[i][1] - middle[i + 1][1]) < LINE_PX:
            middle[i] = middle[i + 1] = tuple((p + q) / 2 for p, q in zip(middle[i], middle[i + 1]))
    quads = ((_cross(left, ends[0]), middle[0], middle[2], _cross(left, ends[2])),
             (middle[1], _cross(right, ends[1]), _cross(right, ends[3]), middle[3]))
    quads = tuple(tuple((round(float(max(0, min(x / k, w))), 1), round(float(max(0, min(y / k, h))), 1))
                        for x, y in quad) for quad in quads)
    (w1, h1), (w2, h2) = map(quad_size, quads)
    if min(w1, h1, w2, h2) < 0.25 * h:
        return flat
    same = abs(w1 - w2) < 0.04 * (w1 + w2) / 2 and abs(h1 - h2) < 0.015 * (h1 + h2) / 2
    return quads, SURE if clear and same and all(e[3] != "guess" for e in ends) else MAYBE


def quad_size(quad):
    """四隅で囲まれたページを長方形に直したときの (幅, 高さ)。向かい合う辺の長さの平均。"""
    a, b, c, d = np.asarray(quad, float)
    return (max(1, round(float(np.hypot(*(b - a)) + np.hypot(*(c - d))) / 2)),
            max(1, round(float(np.hypot(*(d - a)) + np.hypot(*(c - b))) / 2)))


def flatten_page(img, quad):
    """四隅 quad で囲まれたページを、まっすぐな長方形に直す。もともと水平と垂直なら、そのまま切り出す。"""
    (ax, ay), (bx, by), (cx, cy), (dx, dy) = quad
    if (ax, by, cx, dy) == (dx, ay, bx, cy) and all(float(v).is_integer() for p in quad for v in p):
        x, y = min(int(ax), img.width - 1), min(int(ay), img.height - 1)
        return img.crop((x, y, max(x + 1, int(cx)), max(y + 1, int(cy))))
    w, h = quad_size(quad)
    # 直した後の (u, v) から元の位置 (x, y) を求める式の、8つの係数
    rows, values = [], []
    for (u, v), (x, y) in zip(((0, 0), (w, 0), (w, h), (0, h)), quad):
        rows += [[u, v, 1, 0, 0, 0, -x * u, -x * v], [0, 0, 0, u, v, 1, -y * u, -y * v]]
        values += [x, y]
    how = (w, h), Image.Transform.PERSPECTIVE, np.linalg.solve(np.array(rows, float), values).tolist(), \
        Image.Resampling.BICUBIC
    mode = img.mode
    if mode.startswith("I"):   # 16ビットのグレー
        out = Image.fromarray(_edge_pad(np.asarray(img).astype(np.float32))).transform(*_padded(how))
        return Image.fromarray(np.clip(np.rint(np.asarray(out)), 0, 65535).astype(np.uint16))
    if mode == "1":
        img = img.convert("L")
    elif mode in ("P", "PA", "LA"):
        img = img.convert("RGBA" if mode != "P" or "transparency" in img.info else "RGB")
    out = Image.fromarray(_edge_pad(np.asarray(img)), img.mode if img.mode == "CMYK" else None).transform(*_padded(how))
    if mode == "1":
        return out.point(lambda v: 255 if v >= 128 else 0).convert("1", dither=Image.Dither.NONE)
    return out


def _edge_pad(a):
    """端の画素のすぐ外まで補間で参照しても黒くならないよう、周りを4画素広げる。"""
    return np.pad(a, ((4, 4), (4, 4)) + ((0, 0),) * (a.ndim - 2), mode="edge")


def _padded(how):
    """変換の式を、_edge_pad で広げた画像に合わせる。"""
    size, kind, (a, b, c, d, e, f, g, h), sampling = how
    return size, kind, (a + 4 * g, b + 4 * h, c + 4, d + 4 * g, e + 4 * h, f + 4, g, h), sampling


def trim_gutter(quads, cut):
    """のどの線を中心に、cut 画素の帯を左右のページから除いた四隅。"""
    if not cut:
        return quads

    def toward(p, q, step):
        """p から q へ step 画素進んだ位置。"""
        far = float(np.hypot(q[0] - p[0], q[1] - p[1]))
        t = min(step, far - 1) / far if far > 1 else 0
        return p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t

    (a, b, c, d), (e, f, g, h) = quads
    near, rest = cut // 2, cut - cut // 2
    return (a, toward(b, a, near), toward(c, d, near), d), (toward(e, f, rest), f, g, toward(h, g, rest))


def split_spread(img, quads, binding, cut=0):
    """見開きを、左右のページの四隅 quads で分ける。戻り値は (先のページ, 後のページ)。"""
    left, right = (flatten_page(img, quad) for quad in trim_gutter(quads, cut))
    return (right, left) if binding == "右綴じ" else (left, right)


# ---- 傾きの検知と補正（画面とは独立） ----

SKEW_MAX = 5.0    # 自動で調べる傾きの範囲（度）


def _skew_curves(a, angles):
    """a を縦に3つ、横に2つに分け、各区画で「縦の線がそろう度合い」を角度ごとに求める。

    戻り値は (区画, 角度) の配列。小さすぎる区画は0のまま。
    """
    h, w = a.shape
    out = np.zeros((6, len(angles)))
    slopes = -np.tan(np.radians(angles))
    for b in range(6):
        i, j = divmod(b, 2)
        part = a[h * i // 3: h * (i + 1) // 3, w * j // 2: w * (j + 1) // 2]
        n, m = part.shape[0] // 12, part.shape[1]
        if n < 8 or m < 60:
            continue
        # 12行ずつの平均を、角度に応じて横へずらしながら足す。そろっているほど濃淡の差が大きい。
        # 補間でぼける量が角度によって変わると偽の山ができるため、フーリエ変換で正確にずらす
        rows = part[: n * 12].reshape(n, 12, m).mean(axis=1)
        ramp = np.clip(np.minimum(np.arange(m) + 1, np.arange(m)[::-1] + 1) / 30, 0, 1)
        spec = np.fft.rfft((rows - rows.mean()) * ramp, axis=1)
        freq = np.fft.rfftfreq(m)
        gain = (2 * np.sin(2 * np.pi * freq) * np.cos(np.pi * freq) ** 2) ** 2   # 2画素離れた所との差と、軽いぼかし
        gain *= np.exp(-(freq / 0.06) ** 4)   # トーンの網点は紙とずれて貼られていることがあるので、細かい周期は見ない
        y = (np.arange(n) + 0.5 - n / 2) * 12
        for k, s in enumerate(slopes):
            line = (spec * np.exp(2j * np.pi * s * y[:, None] * freq)).sum(axis=0) / n
            out[b, k] = 2 * (np.abs(line) ** 2 * gain).sum() / m ** 2
    return out


def _peak(angles, curve):
    """山の頂上の角度を、両隣を通る放物線で細かく求める。"""
    i = int(curve.argmax())
    if 0 < i < len(curve) - 1:
        a, b, c = curve[i - 1: i + 2]
        if a - 2 * b + c < 0:
            return float(angles[i] + (a - c) / 2 / (a - 2 * b + c) * (angles[1] - angles[0]))
    return float(angles[i])


def find_skew(img):
    """ページの傾きを調べる。戻り値は (角度, 判定)。角度は時計回り（右への傾き）が正で、判定できなければ 0。

    縦の並び（縦書きの行、コマの縦枠）と横の並びを、それぞれ6区画で調べる。
    斜めのコマや集中線につられないよう、多くの区画で同じ角度になったものを採用する。
    """
    if img.mode.startswith("I;16"):
        img = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8))
    elif img.mode in ("P", "PA", "RGBA", "LA"):
        img = img.convert("RGBA")
        img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)
    k = min(1.0, 1500 / max(img.size))
    gray = img.convert("L").resize((max(1, round(img.width * k)), max(1, round(img.height * k))),
                                   Image.Resampling.BICUBIC)
    a = 255 - np.asarray(gray, np.float32)
    my, mx = round(a.shape[0] * 0.05), round(a.shape[1] * 0.06)   # 紙の端や、写り込んだ縁は見ない
    a = a[my: a.shape[0] - my, mx: a.shape[1] - mx]

    # 0.25度おきに大まかに探し、見つけた角度の周りを0.05度おきに調べ直す
    wide = np.arange(-SKEW_MAX - 0.5, SKEW_MAX + 0.51, 0.25)
    curves = np.concatenate([_skew_curves(a, wide), _skew_curves(a.T, -wide)])
    base, top = np.median(curves, axis=1), curves.max(axis=1)
    sharp = np.where(top > 0.3, top / np.maximum(base, 0.045) - 1, 0)   # 山の鋭さ。無地なら0
    use = sharp > 0.35
    if use.sum() < 2:
        return 0.0, UNKNOWN
    weight = np.where(use, np.minimum(sharp, 2.0), 0)[:, None]
    first = _peak(wide, (((curves - base[:, None]) / (top - base).clip(1e-9)[:, None]).clip(0) * weight).sum(axis=0))
    good = use & (np.abs(wide[curves.argmax(axis=1)] - first) <= 0.4)
    if not good.any():
        return 0.0, UNKNOWN
    fine = np.arange(first - 0.5, first + 0.51, 0.05)
    curves = np.concatenate([_skew_curves(a, fine), _skew_curves(a.T, -fine)])
    low = curves.min(axis=1, keepdims=True)
    curves = (curves - low) / (curves.max(axis=1, keepdims=True) - low).clip(1e-9)
    angle = _peak(fine, (curves * weight * good[:, None]).sum(axis=0))
    agree = good & (np.abs(np.array([_peak(fine, c) for c in curves]) - angle) <= 0.2)
    share = agree.sum() / use.sum()
    if abs(angle) <= SKEW_MAX and agree.sum() >= 4 and share >= 0.6:
        return round(angle, 2), SURE
    if abs(angle) <= SKEW_MAX and agree.sum() >= 2 and share >= 0.35:
        return round(angle, 2), MAYBE
    return 0.0, UNKNOWN


def upright_size(w, h, angle):
    """w×h の画像を angle 度回したとき、画素のない部分を含まない、いちばん大きな長方形の (幅, 高さ)。"""
    sin, cos = abs(np.sin(np.radians(angle))), abs(np.cos(np.radians(angle)))
    if min(w, h) <= 2 * sin * cos * max(w, h):   # 細長い画像。長い辺の2本だけに接する
        half = min(w, h) / 2
        return (half / sin, half / cos) if w >= h else (half / cos, half / sin)
    return (w * cos - h * sin) / (cos * cos - sin * sin), (h * cos - w * sin) / (cos * cos - sin * sin)


def auto_crop(w, h, angle):
    """傾きを直した画像から、画素のない部分をなくすために切り落とす幅（左, 上, 右, 下）。"""
    if not angle:
        return 0, 0, 0, 0
    keep_w, keep_h = upright_size(w, h, angle)
    x, y = int(np.ceil((w - keep_w) / 2)) + 1, int(np.ceil((h - keep_h) / 2)) + 1   # 縁のにじみを避けて1画素内側
    x, y = max(0, min(x, (w - 1) // 2)), max(0, min(y, (h - 1) // 2))
    return x, y, x, y


def straighten(img, angle, crop=None):
    """時計回りに angle 度傾いた画像を直し、crop（左, 上, 右, 下）の幅を切り落とす。

    crop が None なら、回してできる画素のない部分が入らないように切り落とす。
    切り落とさずに残った画素のない部分は、端の色を引き延ばして埋める。
    """
    mode, (w, h) = img.mode, img.size
    left, top, right, bottom = auto_crop(w, h, angle) if crop is None else crop
    if not angle:
        return img.crop((left, top, w - right, h - bottom))
    if mode == "1":
        img = img.convert("L")
    elif mode in ("P", "PA", "LA"):
        img = img.convert("RGBA" if mode != "P" or "transparency" in img.info else "RGB")
    a = np.asarray(img)
    if mode.startswith("I"):   # 16ビットのグレー
        a = a.astype(np.float32)
    pad = int(np.ceil(np.sin(np.radians(abs(angle))) * max(w, h) / 2)) + 3
    a = np.pad(a, ((pad, pad), (pad, pad)) + ((0, 0),) * (a.ndim - 2), mode="edge")
    out = Image.fromarray(a, img.mode if a.ndim == 3 else None).rotate(angle, Image.Resampling.BICUBIC)
    out = out.crop((pad + left, pad + top, pad + w - right, pad + h - bottom))
    if mode == "1":
        return out.point(lambda v: 255 if v >= 128 else 0).convert("1", dither=Image.Dither.NONE)
    if mode.startswith("I"):
        return Image.fromarray(np.clip(np.rint(np.asarray(out)), 0, 65535).astype(np.uint16))
    return out


SHADE_SIDE = 1500   # 影を調べるときに縮める、長い辺の画素数


def _box(a, r):
    """縦と横に、半径 r 画素の平均を2回ずつかける。"""
    r = max(1, round(r))
    for _ in range(4):   # 1回ごとに縦と横を入れ替える
        p = np.pad(a, ((r + 1, r), (0, 0)), "edge").cumsum(0, dtype=np.float64)
        a = ((p[2 * r + 1:] - p[:-2 * r - 1]) / (2 * r + 1)).astype(np.float32).T
    return a


def _wide_box(a, r):
    """大きな半径の _box。縮めてから平均し、元の大きさに戻す。"""
    k = int(max(1, min(r // 4, 16)))
    if k == 1:
        return _box(a, r)
    h, w = a.shape
    a = np.pad(a, ((0, -h % k), (0, -w % k)), "edge")
    small = _box(a.reshape(a.shape[0] // k, k, a.shape[1] // k, k).mean((1, 3)), r / k)
    size = (small.shape[1] * k, small.shape[0] * k)
    return np.asarray(Image.fromarray(small).resize(size, Image.Resampling.BILINEAR))[:h, :w]


def _grey(img):
    """影を調べるための、縮めた明るさ（0〜255）。"""
    if img.mode in ("1", "CMYK"):
        raise ValueError("白黒2値とCMYKの画像は、しわの補正に対応していません")
    if img.mode.startswith("I"):   # 16ビットのグレー
        img = Image.fromarray(np.asarray(img).astype(np.float32) / 257)
    elif img.mode != "L":
        img = img.convert("RGB").convert("L")
    k = min(1, SHADE_SIDE / max(img.size))
    size = [max(1, round(v * k)) for v in img.size]
    return np.asarray(img.resize(size, Image.Resampling.BOX), dtype=np.float32)


def find_shade(img, depth, keep=()):
    """しわや折れでできた、紙の明るさのむらを調べる。

    いちばん広い明るさを紙の色とみなし、そこから depth 段階以内で、きめが細かく平らな所だけを紙とする。
    文字や絵の下は、周りの紙から補う。keep（左, 上, 右, 下の比率）の中は、絵として扱う。
    戻り値は (縮めた画像での紙の明るさ, そろえる明るさ, むらの大きさ, 紙の割合)。
    """
    a = _grey(img)
    mm = max(a.shape) / BOOK_MM
    count = np.convolve(np.bincount(np.clip(a, 0, 255).astype(np.uint8).ravel(), minlength=256), np.ones(7), "same")
    paper = float(count[:253].argmax())   # 白飛びした255には、影の手がかりがない
    near = np.abs(_box(a, 0.1 * mm) - paper) < depth
    fine = np.where(near, (a - _box(a, 0.1 * mm)) ** 2, 0)
    rough = np.sqrt(np.maximum(_box(fine, 0.4 * mm), 0) / np.maximum(_box(near.astype(np.float32), 0.4 * mm), 0.05))
    usual = float(np.median(rough[near])) if near.any() else 0.0
    flat = near & (rough < usual * 2.5 + 0.3)   # 印刷の網点は、影よりきめが粗い
    flat = _box(flat.astype(np.float32), 0.2 * mm) > 0.85
    h, w = a.shape
    for left, top, right, bottom in keep:
        flat[int(top * h):int(np.ceil(bottom * h)), int(left * w):int(np.ceil(right * w))] = False
    share = float(flat.mean())
    if share < 0.02:
        return np.full_like(a, paper), paper, 0.0, share
    flat = flat.astype(np.float32)
    base = float((a * flat).sum() / flat.sum())
    level, rest = np.zeros_like(a), np.ones_like(a)
    for r in (0.35, 0.9, 2.5, 7, 20):   # 近くの紙を優先し、足りない所だけ遠くの紙で補う
        weight = _wide_box(flat, r * mm)
        value = _wide_box((a - base) * flat, r * mm) / np.maximum(weight, 1e-4)
        use = rest * np.clip((weight - 0.15) / 0.35, 0, 1)
        level += use * value
        rest -= use
    level += base
    on_paper = level[flat > 0]
    goal = float(np.percentile(on_paper, 70 if paper > 128 else 50))   # 白い紙では、影のない明るい側にそろえる
    low, high = np.percentile(on_paper, (1, 99))
    return level, goal, float(high - low), share


def remove_shade(img, depth, keep=()):
    """しわの影を消す。紙の明るさだけをそろえ、真っ黒と真っ白は変えない。"""
    level, goal, _, share = find_shade(img, depth, keep)
    if share < 0.02:
        return img.copy()
    mode = img.mode
    if mode in ("P", "PA", "LA"):
        img = img.convert("RGBA" if mode != "P" or "transparency" in img.info else "RGB")
    src = np.asarray(img)
    top = 65535.0 if mode.startswith("I") else 255.0
    out = src.copy()
    h, w = src.shape[:2]
    colors = min(3, src.shape[2]) if src.ndim == 3 else 1   # 透明度は変えない
    level = Image.fromarray(np.clip(level, 1, 254).astype(np.float32))
    k = level.height / h
    for y in range(0, h, 512):   # 大きな画像でもメモリーを使いすぎないよう、横長に区切る
        end = min(y + 512, h)
        paper = np.asarray(level.resize((w, end - y), Image.Resampling.BILINEAR, box=(0, y * k, level.width, end * k)))
        part = src[y:end].reshape(end - y, w, -1)[..., :colors].astype(np.float32) * (255 / top)
        paper = paper[..., None]
        fixed = np.where(part <= paper, part * (goal / paper), 255 - (255 - part) * ((255 - goal) / (255 - paper)))
        out[y:end].reshape(end - y, w, -1)[..., :colors] = np.rint(np.clip(fixed, 0, 255) * (top / 255))
    if mode.startswith("I"):
        return Image.fromarray(out.astype(np.uint16))
    return Image.fromarray(out)


BLUR_STEP = 4     # ぼけを測る帯の幅（mm）


def _window_max(a, size, axis):
    """axis の向きに、前後あわせて size 画素の中の最大値を取る。"""
    a = np.moveaxis(a, axis, 0)
    a = np.pad(a, ((size // 2, size - 1 - size // 2), (0, 0)), "edge")
    done = 1
    while done < size:   # 幅を倍にしながら重ねる
        step = min(done, size - done)
        a = np.maximum(a[:-step], a[step:])
        done += step
    return np.moveaxis(a, 0, axis)


def find_blur(img, dpi=None):
    """紙が浮いてできた、左右の端の近くのぼけを調べる。

    縦長の帯ごとに、上下の輪郭の鋭さを、周りの濃淡の差に対する割合で測る。薄いだけの字は、ぼけとみなさない。
    ページのふつうの鋭さと比べて、端から続けて鈍くなっている所を探す。
    戻り値は ((鋭さが落ちた割合（%）, 左の範囲, 右の範囲), 判定)。範囲は幅に対する比率で、広く鈍い側だけに入る。
    """
    nothing = (0, 0.0, 0.0), UNKNOWN
    if img.mode in ("1", "CMYK"):
        return nothing
    mm = cut_pixels(100, dpi, img.height) / 100
    if img.mode.startswith("I"):   # 16ビットのグレー
        img = Image.fromarray((np.asarray(img) >> 8).astype(np.uint8))
    elif img.mode != "L":
        img = img.convert("RGB").convert("L")
    k = min(1, 300 / 25.4 / mm)   # 細かすぎる画像は、300dpiにそろえて測る
    if k < 1:
        img, mm = img.resize((round(img.width * k), round(img.height * k)), Image.Resampling.BOX), mm * k
    a = np.asarray(img, np.float32)
    a = a[round(3 * mm):len(a) - round(3 * mm)]
    n, step = max(3, round(1.2 * mm)), BLUR_STEP * mm
    if len(a) < 50 * mm or a.shape[1] < 10 * step:
        return nothing
    contrast = _window_max(_window_max(a, n, 0), n, 1) + _window_max(_window_max(-a, n, 0), n, 1)
    contrast = contrast[1:-1]
    slope = np.abs(a[2:] - a[:-2])
    edge = (contrast > 50) & (slope > 0.15 * contrast) & (slope == _window_max(slope, max(3, round(0.6 * mm)), 0))
    sharp = []
    for i in range(int(a.shape[1] / step)):
        x = slice(round(i * step), round((i + 1) * step))
        on = edge[:, x]
        sharp.append(float(np.percentile(slope[:, x][on] / contrast[:, x][on], 75)) if on.sum() > mm * mm else None)
    known = [v for v in sharp if v is not None]
    if len(known) < 5:
        return nothing   # 文字や絵が少なすぎる
    usual = float(np.median(known))

    def side(values):
        """端から続けて鈍い帯の、(落ち方の合計, いちばん落ちた割合, 帯の数)。"""
        drops, end = [], 0
        for i, v in enumerate(values[:len(values) // 2]):
            if v is None:   # 余白
                continue
            if v > usual * 0.9:
                break
            drops.append(1 - v / usual)
            end = i + 1
        if end <= 1:   # 端の帯だけなら、紙の縁の影や切り残しで、ぼけではない
            return 0.0, 0.0, 0
        return sum(drops), max(drops, default=0.0), end

    left, right = side(sharp), side(sharp[::-1])
    rest = a.shape[1] / step - len(sharp)   # 右端の、帯に足りない残り
    if left[0] > right[0]:
        return (round(left[1] * 100), left[2] * step / a.shape[1], 0.0), MAYBE
    return (round(right[1] * 100), 0.0, (right[2] + rest) * step / a.shape[1] if right[2] else 0.0), MAYBE


def sharpen(img, band, power, dpi=None):
    """左右の端の近くだけ、輪郭を強調する。band は (左の範囲, 右の範囲)（幅に対する比率）、power は強さ（%）。

    範囲の内側の境目では、5mmかけて少しずつ効かせる。明るさだけを変え、色はずらさない。
    """
    if img.mode in ("1", "CMYK"):
        raise ValueError("白黒2値とCMYKの画像は、ぼけの補正に対応していません")
    mode, dots = img.mode, cut_pixels(100, dpi, img.height) / 100
    if mode in ("P", "PA", "LA"):
        img = img.convert("RGBA" if mode != "P" or "transparency" in img.info else "RGB")
    out = np.array(img)
    top = 65535.0 if mode.startswith("I") else 255.0
    h, w = out.shape[:2]
    x, fade = np.arange(w) + 0.5, 5 * dots
    weight = np.maximum(*(np.clip((size * w - away) / fade, 0, 1) if size > 0 else np.zeros(w)
                          for size, away in zip(band, (x, w - x))))
    r = 2 * dots / (300 / 25.4)   # 300dpiで2画素
    pad = int(4 * r) + 4
    used = np.nonzero(weight)[0]
    groups = np.split(used, np.nonzero(np.diff(used) > 1)[0] + 1) if len(used) else []
    for group in groups:
        x0, x1 = int(group[0]), int(group[-1]) + 1
        p, q = max(0, x0 - pad), min(w, x1 + pad)
        part = out[:, p:q].reshape(h, q - p, -1)
        colors = min(3, part.shape[2])   # 透明度は変えない
        value = part[..., :colors].astype(np.float32) * (255 / top)
        grey = value[..., 0] if colors == 1 else value @ np.array([0.299, 0.587, 0.114], np.float32)
        diff = grey - _box(grey, r)
        diff *= np.clip((np.abs(diff) - 2) / 3, 0, 1)   # 紙のざらつきは強めない
        diff = (diff * (power / 100))[:, x0 - p:x1 - p, None] * weight[None, x0:x1, None].astype(np.float32)
        fixed = np.clip(value[:, x0 - p:x1 - p] + diff, 0, 255) * (top / 255)
        out[:, x0:x1].reshape(h, x1 - x0, -1)[..., :colors] = np.rint(fixed)
    return Image.fromarray(out.astype(np.uint16) if mode.startswith("I") else out)


TRIM_PX = 6       # 余白を調べるときの、1mmの画素数
TRIM_EDGE = 1.5   # 画像の端からこの幅（mm）だけにあるものは、写り込んだ紙の縁とみなす


def _spread(a, n):
    """各点の周り n×n 画素の、明るさの最大と最小の差。"""
    return _window_max(_window_max(a, n, 0), n, 1) + _window_max(_window_max(-a, n, 0), n, 1)


def _long_runs(mask, n):
    """縦か横に n 画素以上続いている所だけを残す。小さなごみを除くため。"""
    out = np.zeros_like(mask)
    for m, o in ((mask, out), (mask.T, out.T)):
        if m.shape[0] < n:
            continue
        total = np.cumsum(np.pad(m, ((1, 0), (0, 0))), axis=0, dtype=np.int32)
        full = total[n:] - total[:-n] == n
        for i in range(n):
            o[i: i + len(full)] |= full
    return out


def find_content(img, dpi=None):
    """文字と絵の外側にある、余白の幅を調べる。戻り値は ((左, 上, 右, 下), 判定)。幅は画素数。

    明るさが細かく変わる所を文字や絵とみなす。のどの影のようになだらかな所は余白に入る。
    端まで絵がある辺と、白い紙でない辺は0。文字も絵もなければ、幅の代わりに None を返す。
    """
    w, h = img.size
    if img.mode.startswith("I"):   # 16ビットのグレー
        img = Image.fromarray(np.asarray(img).astype(np.float32) / 257)
    elif img.mode in ("P", "PA", "RGBA", "LA"):
        img = img.convert("RGBA")
        img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img).convert("RGB")
    elif img.mode not in ("L", "RGB"):
        img = img.convert("L" if img.mode == "1" else "RGB")
    k = min(1.0, TRIM_PX * 100 / max(1, cut_pixels(100, dpi, h)))
    a = np.asarray(img.resize((max(1, round(w * k)), max(1, round(h * k))), Image.Resampling.BOX), np.float32)
    if a.ndim == 3:   # 白い紙の上の、淡い色の絵を見落とさないように
        a = a.min(axis=2)
    edge = round(TRIM_EDGE * TRIM_PX)
    if min(a.shape) < edge * 8:
        return None, UNKNOWN
    paper = float(np.percentile(a, 95))
    change = _spread(a, 5)
    inner = slice(edge, -edge), slice(edge, -edge)

    def views(m):
        """左, 上, 右, 下を、それぞれ先頭の行にした配列。"""
        return m.T, m, m.T[::-1], m[::-1]

    found = []
    for level, run in ((24, 10), (12, 18)):   # 2つ目は、淡い絵を見落としていないかの確認用。淡いしみで迷わないよう、長いものだけを見る
        mask = _long_runs(change > level, run)[inner]
        small = _long_runs(change > level, 8)[inner] if not found else mask.copy()
        for m, dots in zip(views(mask), views(small)):   # 端の汚れや縁のすぐ内側に何もなければ、その先の余白を調べる
            rows = m[:edge].any(axis=1)
            start = int(rows.argmax())
            if rows[start] and start <= 2 and not rows[start:].all():
                end = start + int(rows[start:].argmin())
                m[:end] = dots[:end] = False
        if not mask.any():
            return None, UNKNOWN
        sides = []
        for m, dots, p in zip(views(mask), views(small), views(a[inner])):
            depth = int(m.any(axis=1).argmax())
            if depth > 1:   # すぐ外側にある小さなものは、ごみではなく、句点や濁点とみなす
                near = max(0, depth - 2 * TRIM_PX)
                depth = near + int(dots[near: depth + 1].any(axis=1).argmax())
            empty = depth > 1 and paper >= 150 and np.median(p[:depth]) >= paper - 60
            sides.append(edge + depth if empty else 0)
        found.append(sides)
    sure = all(a - b <= 2 * TRIM_PX for a, b in zip(*found))
    margins = tuple(int(v / k) for v in found[0])
    return margins, SURE if sure else MAYBE


def boost(img):
    """淡い影が見えるように、いちばん広い明るさの周りだけ明暗を強める。"""
    grey = img.convert("L")
    paper = int(np.convolve(grey.histogram(), np.ones(7), "same")[:253].argmax())
    return grey.point([max(0, min(255, round((v - paper) * 5 + 170))) for v in range(256)]).convert("RGB")


def shrink(img, size):
    """画面に出すため、size に収まるRGB画像にする。"""
    if img.mode not in ("L", "RGB", "CMYK"):   # そのまま縮めると粗くなる形式
        img = _to_rgb(img, None)
    img.thumbnail(size)
    return _to_rgb(img, None)


def clip_line(ax, ay, bx, by, box):
    """線分のうち、長方形 box（左, 上, 右, 下）の中にある部分。なければ None。"""
    t0, t1 = 0.0, 1.0
    for p, q in ((ax - bx, ax - box[0]), (bx - ax, box[2] - ax), (ay - by, ay - box[1]), (by - ay, box[3] - ay)):
        if abs(p) < 1e-9:
            if q < 0:
                return None
        elif p < 0:
            t0 = max(t0, q / p)
        else:
            t1 = min(t1, q / p)
    if t0 >= t1:
        return None
    return ax + t0 * (bx - ax), ay + t0 * (by - ay), ax + t1 * (bx - ax), ay + t1 * (by - ay)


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
        self.quality = options["jpeg_quality"]   # JPEGの保存品質。どのタブでも共通
        self.quality_text = tk.StringVar(value=str(self.quality))
        self.quality_text.trace_add("write", self.on_quality)
        self.place = {tab: tk.StringVar(value=v) for tab, v in options["place"].items()}   # タブごとの保存方法
        self.out_buttons = {}     # タブごとの「保存先…」のボタン。別のフォルダーに保存するときだけ使える
        self.book = ttk.Notebook(root, takefocus=False)
        self.book.pack(fill="both", expand=True)
        page = ttk.Frame(self.book)
        self.book.add(page, text="  カバー分割  ")
        self.split = SplitPane(self, options["split_names"], options["split_cut_mm"], options["split_paper"])
        self.book.add(self.split.frame, text="  見開き分割  ")
        self.join = JoinPane(self, options["join_name"], options["join_auto"])
        self.book.add(self.join.frame, text="  見開き結合  ")
        self.skew = SkewPane(self, options["skew_min"], options["skew_trim"])
        self.book.add(self.skew.frame, text="  傾き補正  ")
        self.shade = ShadePane(self, options["shade_min"], options["shade_depth"])
        self.book.add(self.shade.frame, text="  しわ補正  ")
        self.blur = BlurPane(self, options["blur_min"], options["blur_power"])
        self.book.add(self.blur.frame, text="  ぼけ補正  ")
        self.trim = TrimPane(self, options["trim_min"], options["trim_same"], options["trim_keep"])
        self.book.add(self.trim.frame, text="  余白トリミング  ")
        self.book.bind("<<NotebookTabChanged>>", lambda e: self.current().cv.focus_set())
        self.book.bind("<FocusIn>", self.on_book_focus)

        bar = ttk.Frame(page, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="画像を開く", command=self.open_dialog).pack(side="left")
        self.add_out_button(bar, self.choose_out, "カバー分割")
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
        self.add_status(page, self, "カバー分割")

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

    def add_out_button(self, bar, command, tab_name):
        button = ttk.Button(bar, text="保存先…", command=command,
                            state="disabled" if self.in_place(tab_name) else "normal")
        button.pack(side="left", padx=(6, 16))
        self.out_buttons[tab_name] = button

    def in_place(self, tab_name):
        """成果物を元のフォルダーに置く設定か。"""
        return self.place[tab_name].get() != "separate"

    def stay(self, tab_name):
        """名前が重ならない限り、変換前の画像を移さない設定か。"""
        return self.place[tab_name].get() == "stay"

    def place_note(self, tab_name, src, folder):
        """保存先の説明。folder は、別のフォルダーに保存するときの保存先。"""
        if self.in_place(tab_name):
            note = f"（名前が同じ元の画像は「{KEEP[tab_name]}」へ）" if self.stay(tab_name) else ""
            return f"保存先：{home_dir(src)}{note}"
        return f"保存先：{folder}"

    def moved(self, paths):
        """変換前の画像を移したことを、すべてのタブに伝える。paths は {元のパス: 移した先}。"""
        for tab in (self, self.split, self.join, self.skew, self.shade, self.blur, self.trim):
            tab.follow(paths)

    def follow(self, paths):
        self.files = [paths.get(p, p) for p in self.files]
        self.states = {paths.get(p, p): v for p, v in self.states.items()}

    def add_status(self, parent, tab, tab_name):
        """タブの一番下に、状態の表示、保存方法、JPEGの品質の欄を置く。"""
        row = ttk.Frame(parent, padding=(10, 4))
        row.pack(side="bottom", fill="x")
        ttk.Label(row, text="%").pack(side="right")
        spin = ttk.Spinbox(row, textvariable=self.quality_text, from_=1, to=100, increment=1, width=4)
        spin.pack(side="right", padx=4)
        spin.bind("<Return>", lambda e: tab.cv.focus_set())   # 保存はせず、画像側に戻るだけ
        spin.bind("<FocusOut>", lambda e: self.quality_text.set(str(self.quality)))
        ttk.Label(row, text="JPEGの保存品質").pack(side="right", padx=(12, 0))
        texts = {k: v.format(KEEP[tab_name]) for k, v in PLACES.items()}
        if tab_name in SAME_NAME:
            del texts["stay"]
        box = ttk.Combobox(row, values=list(texts.values()), state="readonly", width=36, takefocus=False)
        box.pack(side="right", padx=(4, 0))
        ttk.Label(row, text="保存方法").pack(side="right", padx=(12, 0))

        place = self.place[tab_name]
        box.set(texts[place.get()])

        def show(*_):
            box.set(texts[place.get()])
            self.out_buttons[tab_name].config(state="disabled" if self.in_place(tab_name) else "normal")
            tab.update_status()

        def choose(_):
            place.set(list(texts)[box.current()])
            box.selection_clear()
            tab.cv.focus_set()

        place.trace_add("write", show)
        box.bind("<<ComboboxSelected>>", choose)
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
        return (self, self.split, self.join, self.skew, self.shade, self.blur, self.trim)[self.book.index("current")]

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
        paths = {} if problem else output_paths(chosen, src, self.target_dir(), [src] if self.in_place("カバー分割") else ())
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
                        "join_auto": self.join.auto.get(), "jpeg_quality": self.quality,
                        "split_names": [v.get() for v in self.split.names], "split_cut_mm": self.split.cut_mm,
                        "split_paper": self.split.paper.get(),
                        "skew_min": self.skew.limit, "skew_trim": self.skew.trim.get(),
                        "shade_min": self.shade.limit, "shade_depth": self.shade.depth,
                        "blur_min": self.blur.limit, "blur_power": self.blur.power,
                        "trim_min": self.trim.limit, "trim_same": self.trim.same.get(), "trim_keep": self.trim.keep,
                        "place": {tab: v.get() for tab, v in self.place.items()}})

    def close(self):
        panes = self.split, self.skew, self.shade, self.blur, self.trim
        if not all(pane.may_close() for pane in panes):
            return
        for pane in panes:
            pane.close()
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
        src = self.files[self.index]
        return home_dir(src) if self.in_place("カバー分割") else self.out_dir or src.parent / "分割"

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
            if self.in_place("カバー分割"):
                paths, moved = save_in_place(parts, self.meta, chosen, [src], KEEP["カバー分割"], self.quality,
                                             self.stay("カバー分割"))
                self.moved(moved)
            else:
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
        self.status.set(f"{text}　　{extra or self.place_note('カバー分割', self.files[self.index], self.target_dir())}")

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
        app.add_out_button(bar, self.choose_out, "見開き結合")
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
        app.add_status(self.frame, self, "見開き結合")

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
        src = self.files[self.index]
        return home_dir(src) if self.app.in_place("見開き結合") else self.out_dir or src.parent / "結合"

    def follow(self, paths):
        """移された画像を追う。同じ場所に直した画像が置かれていれば、そちらを読み直す。"""
        for old, new in paths.items():
            page = self.cache.pop(old, None)
            if not old.exists():
                self.files = [new if p == old else p for p in self.files]
                if page:
                    self.cache[new] = page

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
            "→ " + output_paths(template, src, self.target_dir(),
                                self.files[self.index:self.index + 2] if self.app.in_place("見開き結合") else ())["見開き"].name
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
            if self.app.in_place("見開き結合"):
                paths, moved = save_in_place({"見開き": joined}, meta, template, self.files[self.index:self.index + 2],
                                             KEEP["見開き結合"], self.app.quality, self.app.stay("見開き結合"))
                self.app.moved(moved)
            else:
                paths = save_parts({"見開き": joined}, meta, output_paths(template, src, self.target_dir()),
                                   self.app.quality)
        except Exception as e:
            messagebox.showerror("見開き結合", f"保存できませんでした。\n{e}")
            return
        done = f"保存しました：{paths[0]}"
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
        self.status.set(f"{text}　　{extra or self.app.place_note('見開き結合', self.files[self.index], self.target_dir())}")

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


class SkewPane:
    """傾き補正のタブ。ページの傾きを調べて一覧にし、選んだページだけを直して保存する。

    調べる処理と保存は別のスレッドで行う。スレッドからはTkに触れず、結果を queue に積む。
    """
    CELL_W, THUMB_W, THUMB_H = 148, 128, 166
    COLUMNS = 3
    DETAIL = 2400   # 大きな表示に使う画像の、長い辺の画素数
    NAME, FOUND = "傾き補正", "傾きあり"   # タブの名前と、直す候補の一覧の名前
    OTHER = UNKNOWN   # もう1つの一覧の名前
    NOTHING = "傾きが0度のページです。角度か、切り落とす幅を変えると選べます"   # 直す内容がないページを選ぼうとしたとき
    VERB, VIEWS = ("直して", "直す"), ("補正前", "補正後")
    HELP = ("矢印：ページを移る　Space：選ぶ・外す　Tab：補正前と後の切り替え\n"
            "Shift＋←→：0.05度ずつ　画像をクリック：拡大　水色の線をドラッグ：切り落とす位置")

    def __init__(self, app, limit, trim):
        self.app, self.root = app, app.root
        self.pages = []           # ページごとの状態
        self.shown = []           # 一覧に出しているページの番号
        self.index = None         # 大きく表示しているページの番号
        self.cache = {}           # 大きな表示用に縮めた画像
        self.queue = deque()      # スレッドからの結果
        self.job = None           # 動いている処理。中止するときは job["stop"] を立てる
        self.limit = limit        # この値以上のページを、直す候補とする
        self.trim_first = trim
        self.zoom = None          # 拡大表示の中心（画像に対する比率）。None なら全体
        self.turned = (None, None)   # 直した後の、大きな表示用の画像。線を動かす間は作り直さない
        self.photo_key = None
        self.grab = None          # ドラッグ中の線（左, 上, 右, 下の番号）
        self.busy = False         # 数値欄をこちらから書き換えている間
        self.out_dir = None       # 別のフォルダーに保存するときの保存先。None なら元画像の横の、タブと同じ名前のフォルダー

        self.frame = ttk.Frame(app.book)
        bar = ttk.Frame(self.frame, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="ページを開く", command=self.open_dialog).pack(side="left")
        app.add_out_button(bar, self.choose_out, self.NAME)
        ttk.Button(bar, text="表示中を全部選ぶ", command=lambda: self.check_all(True)).pack(side="left")
        ttk.Button(bar, text="全部外す", command=lambda: self.check_all(False)).pack(side="left", padx=6)
        self.save_text = tk.StringVar(value=f"選んだページを{self.VERB[0]}保存 (Enter)")
        self.save_button = ttk.Button(bar, textvariable=self.save_text, command=self.save)
        self.save_button.pack(side="right")
        self.stop_button = ttk.Button(bar, text="中止", command=self.stop, state="disabled")
        self.stop_button.pack(side="right", padx=6)
        self.progress = ttk.Progressbar(bar, length=150)
        self.progress.pack(side="right", padx=6)

        bar2 = ttk.Frame(self.frame, padding=(8, 0, 8, 8))
        bar2.pack(fill="x")
        self.kind = tk.StringVar(value=self.FOUND)
        self.kind_text = {}
        for kind in (self.FOUND, self.OTHER, "全ページ"):
            self.kind_text[kind] = tk.StringVar(value=kind)
            ttk.Radiobutton(bar2, textvariable=self.kind_text[kind], value=kind, variable=self.kind,
                            command=self.on_kind).pack(side="left", padx=(0, 10))
        for w in bar.winfo_children() + bar2.winfo_children():
            w.configure(takefocus=False)
        self.add_options(bar2)

        self.status = tk.StringVar(value="ページの画像かフォルダーをウィンドウにドロップするか、「ページを開く」から選んでください")
        app.add_status(self.frame, self, self.NAME)

        left = ttk.Frame(self.frame)
        left.pack(side="left", fill="y")
        scroll = ttk.Scrollbar(left, command=lambda *a: self.cv.yview(*a))
        scroll.pack(side="right", fill="y")
        self.scroll, self.top_row = scroll, 0
        self.cv = tk.Canvas(left, bg="#2b2b2b", highlightthickness=0, takefocus=True, yscrollcommand=self.on_scroll,
                            width=self.CELL_W * self.COLUMNS + 8, yscrollincrement=20)
        self.cv.pack(side="left", fill="y", expand=True)
        self.line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        self.cell_h = self.THUMB_H + self.line * 2 + 22

        right = ttk.Frame(self.frame, padding=(8, 0))
        right.pack(side="left", fill="both", expand=True)
        row = ttk.Frame(right, padding=(0, 0, 0, 6))
        row.pack(fill="x")
        self.after = tk.IntVar(value=1)
        for value, label in enumerate(self.VIEWS):
            ttk.Radiobutton(row, text=label, value=value, variable=self.after, takefocus=False,
                            command=self.draw_view).pack(side="left", padx=(0, 8))
        self.add_detail(right, row)
        ttk.Label(right, foreground="#666", text=self.HELP).pack(side="bottom", anchor="w", pady=(4, 0))
        self.view = tk.Canvas(right, bg="#333", highlightthickness=0, width=200, height=200)
        self.view.pack(fill="both", expand=True)

        self.cv.bind("<Configure>", lambda e: self.draw_list())
        self.cv.bind("<ButtonPress-1>", self.on_click)
        self.cv.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(-3 if e.delta > 0 else 3, "units"))
        self.view.bind("<Configure>", lambda e: self.draw_view())
        self.view.bind("<ButtonPress-1>", self.on_press)
        self.view.bind("<B1-Motion>", self.on_drag)
        self.view.bind("<ButtonRelease-1>", self.on_release)
        self.view.bind("<Motion>", self.on_hover)
        for key, step in (("Left", -1), ("Right", 1), ("Up", -self.COLUMNS), ("Down", self.COLUMNS)):
            self.cv.bind(f"<{key}>", lambda e, s=step: self.go(s))
        self.cv.bind("<space>", lambda e: self.toggle(self.index))
        self.cv.bind("<Tab>", self.on_tab)
        self.cv.bind("<Return>", lambda e: self.save())
        self.poll_id = self.root.after(120, self.poll)

    # -- タブごとに違う部分。ほかの補正のタブで置き換える --
    def add_options(self, bar2):
        """上の欄に、調べ方と直し方の設定を置く。"""
        limit, trim = self.limit, self.trim_first
        self.limit_text = tk.StringVar(value=f"{limit:g}")
        spin = ttk.Spinbox(bar2, textvariable=self.limit_text, from_=0.1, to=5, increment=0.1, width=5)
        spin.pack(side="left", padx=(10, 4))
        spin.bind("<Return>", lambda e: self.cv.focus_set())
        spin.bind("<FocusOut>", lambda e: self.limit_text.set(f"{self.limit:g}"))
        ttk.Label(bar2, text="度以上を傾きありとする").pack(side="left")
        self.limit_text.trace_add("write", self.on_limit)
        self.trim = tk.BooleanVar(value=trim)
        ttk.Label(bar2, text="四隅のすき間").pack(side="left", padx=(24, 4))
        for value, label in ((True, "トリミング"), (False, "引き延ばし")):
            ttk.Radiobutton(bar2, text=label, value=value, variable=self.trim, takefocus=False,
                            command=self.on_trim).pack(side="left", padx=(4, 0))

    def add_detail(self, right, row):
        """大きな画像の上に、表示中のページだけの設定を置く。"""
        ttk.Label(row, text="傾き").pack(side="left", padx=(12, 0))
        self.angle_text = tk.StringVar(value="0")
        self.angle_spin = ttk.Spinbox(row, textvariable=self.angle_text, from_=-15, to=15, increment=0.05, width=7,
                                      format="%.2f")
        self.angle_spin.pack(side="left", padx=4)
        self.angle_spin.bind("<Return>", lambda e: self.cv.focus_set())
        self.angle_spin.bind("<FocusOut>", lambda e: self.show_angle())
        self.angle_text.trace_add("write", self.on_angle)
        ttk.Label(row, text="度（右への傾きが＋）").pack(side="left")
        ttk.Button(row, text="検知した値に戻す", takefocus=False, command=self.reset).pack(side="left", padx=10)
        self.add_crop(right)
        self.cv.bind("<Shift-Left>", lambda e: self.turn(-0.05))
        self.cv.bind("<Shift-Right>", lambda e: self.turn(0.05))

    def add_crop(self, right):
        """表示中のページの、切り落とす幅の欄を置く。"""
        row = ttk.Frame(right, padding=(0, 0, 0, 6))
        row.pack(fill="x")
        ttk.Label(row, text="切り落とす幅").pack(side="left")
        self.crop_text = {}
        for i, label in ((1, "上"), (3, "下"), (0, "左"), (2, "右")):
            ttk.Label(row, text=label).pack(side="left", padx=(8, 0))
            var = self.crop_text[i] = tk.StringVar(value="0")
            spin = ttk.Spinbox(row, textvariable=var, from_=0, to=9999, width=5)
            spin.pack(side="left", padx=(3, 0))
            spin.bind("<Return>", lambda e: self.cv.focus_set())
            spin.bind("<FocusOut>", lambda e: self.show_crop())
            var.trace_add("write", lambda *_, i=i: self.on_crop(i))
        ttk.Label(row, text="画素").pack(side="left", padx=(4, 0))
        ttk.Button(row, text="自動に戻す", takefocus=False, command=self.reset_crop).pack(side="left", padx=(10, 0))

    def arrived(self, page):
        """調べた結果が届いたときに、ページの状態を整える。"""

    def examine(self, img, dpi):
        """ページを調べる（別スレッド）。戻り値は (見つけた値, 判定)。"""
        return find_skew(img)

    def templates(self):
        """{部分: 名前の欄}。fixer が返す画像の部分と対応する。"""
        return {"ページ": STEM}

    def listed(self, page):
        """OTHER の一覧に出すページか。"""
        return page["level"] in (UNKNOWN, "開けない")

    def fixer(self, page):
        """画像を受け取って、{部分: 直した画像} を返す関数。"""
        angle, crop = page["angle"], self.crop(page)
        return lambda img: {"ページ": straighten(img, angle, crop)}

    def preview(self, page, img):
        """大きな表示に使う画像の (同じ画像かを見分ける値, 作る関数)。"""
        angle = page["angle"] if self.after.get() else 0
        return angle, lambda: straighten(img, angle, (0, 0, 0, 0))

    def draw_marks(self, page, area):
        """大きな画像に重ねる線を描く。area は画像の範囲（左, 上, 右, 下）。"""
        x0, y0, x1, y1 = area
        for gx in range(x0 + 40, x1, 60):   # 傾きを見比べるための、水平と垂直の線
            self.view.create_line(gx, y0, gx, y1, fill="#00a8c0", stipple="gray50")
        for gy in range(y0 + 40, y1, 60):
            self.view.create_line(x0, gy, x1, gy, fill="#00a8c0", stipple="gray50")
        if self.after.get() and page["size"]:
            self.draw_crop(page, area)

    def show_values(self):
        """表示中のページの値を、入力欄に出す。"""
        self.show_angle()
        self.show_crop()

    # -- ファイル --
    def open_dialog(self):
        names = filedialog.askopenfilenames(title="ページの画像を選ぶ（複数可）", filetypes=[
            ("画像", " ".join("*" + e for e in sorted(EXTS))), ("すべて", "*.*")])
        if names:
            self.set_files(names)

    def set_files(self, names):
        if self.saving():
            messagebox.showwarning(self.NAME, "保存が終わるか、「中止」を押してから、次のページを入れてください。")
            return
        files = sorted(dict.fromkeys(collect_images(names)), key=natural_key)
        if not files:
            messagebox.showwarning(self.NAME, "対応している画像がありません。\n対応形式：JPEG、PNG、TIFF、BMP、WebP")
            return
        self.stop()
        self.pages = [{"path": p, "level": None, "found": 0.0, "angle": 0.0, "on": False, "touched": False,
                       "saved": False, "photo": None, "size": None, "dpi": None, "crop": None, "keep": []} for p in files]
        self.index, self.cache, self.zoom = None, {}, None
        self.kind.set(self.FOUND)
        self.cv.yview_moveto(0)
        tasks = deque(enumerate(files))
        self.start("調べています", len(files), [lambda job: self.scan(job, tasks)] * 3)
        self.refresh()
        self.show(None)
        self.cv.focus_set()

    def choose_out(self):
        d = filedialog.askdirectory(title="保存先のフォルダー")
        if d:
            self.out_dir = Path(d)
            self.update_status()

    # -- 別スレッドの処理 --
    def start(self, label, total, works, **extra):
        job = self.job = {"stop": False, "label": label, "total": total, "done": 0, "left": len(works),
                          "threads": [], **extra}

        def run(work):
            try:
                work(job)
            finally:
                self.queue.append((job, "end", None))

        self.progress.config(maximum=total, value=0)
        self.stop_button.config(state="normal")
        self.save_button.config(state="disabled")
        for work in works:
            t = threading.Thread(target=run, args=(work,), daemon=True)
            job["threads"].append(t)
            t.start()

    def scan(self, job, tasks):
        """ページを順に調べる（別スレッド）。"""
        while not job["stop"]:
            try:
                i, path = tasks.popleft()
            except IndexError:
                return
            try:
                img, meta = load_image(path)
                angle, level = self.examine(img, meta["dpi"])
                size = img.size   # shrink は画像そのものを縮めることがある
                self.queue.append((job, i, (angle, level, size, meta["dpi"], shrink(img, (self.THUMB_W, self.THUMB_H)))))
            except Exception as e:
                self.queue.append((job, i, e))

    def write(self, job, tasks, template, stay, quality):
        """選んだページを順に直して保存する（別スレッド）。"""
        for i, path, fix, folder in tasks:   # folder が None なら、元のフォルダーに保存する
            if job["stop"]:
                return
            try:
                img, meta = load_image(path)
                fixed = fix(img)
                if folder is None:
                    paths, moved = save_in_place(fixed, meta, template, [path], KEEP[self.NAME], quality, stay)
                else:
                    paths, moved = save_parts(fixed, meta, output_paths(template, path, folder), quality), {}
                self.queue.append((job, i, (paths[0].parent, moved)))
            except Exception as e:
                self.queue.append((job, i, e))

    def poll(self):
        """スレッドの結果を画面に反映する。"""
        try:
            changed = False
            until = time.monotonic() + 0.05   # 操作が重くならないよう、少しずつ受け取る
            while self.queue and time.monotonic() < until:
                job, i, result = self.queue.popleft()
                if job is not self.job:   # 中止した処理の残り
                    continue
                changed = True
                if i == "end":
                    job["left"] -= 1
                    if not job["left"]:
                        self.finish(job)
                    continue
                job["done"] += 1
                self.progress.config(value=job["done"])
                page = self.pages[i]
                if "failed" in job:
                    if isinstance(result, Exception):
                        job["failed"].append(f"{page['path'].name}：{result}")
                    else:
                        page["on"], page["touched"], page["saved"] = False, True, True
                        job["folder"], moved = result
                        self.app.moved(moved)
                elif isinstance(result, Exception):
                    page["level"] = "開けない"
                else:
                    page["found"], page["level"], page["size"], page["dpi"], thumb = result
                    page["angle"], page["photo"] = page["found"], ImageTk.PhotoImage(thumb)
                    self.arrived(page)
                    self.choose(page)
            if changed:
                self.refresh()
                if self.index is None and self.shown:
                    self.show(self.shown[0])
        finally:
            self.poll_id = self.root.after(120, self.poll)

    def finish(self, job):
        self.job = None
        self.progress.config(value=0)
        self.stop_button.config(state="disabled")
        self.save_button.config(state="normal")
        if "failed" not in job:
            self.update_status()
            return
        n = job["done"] - len(job["failed"])
        self.update_status(f"{n}枚を保存しました：{job['folder']}" if n else "保存したページはありません")
        if job["failed"]:
            more = f"\nほか{len(job['failed']) - 8}枚" if len(job["failed"]) > 8 else ""
            messagebox.showerror(self.NAME, "保存できなかったページがあります。\n" + "\n".join(job["failed"][:8]) + more)

    def stop(self):
        """動いている処理を止める。保存中なら、書きかけの1枚を終えてから止まる。"""
        if self.job is None:
            return
        self.job["stop"] = True
        if not self.saving():
            self.finish(self.job)

    def saving(self):
        return self.job is not None and "failed" in self.job

    def may_close(self):
        """保存を続けるために、閉じるのをやめるなら False を返す。"""
        return not self.saving() or messagebox.askokcancel(self.NAME, "保存の途中です。中止して閉じますか？")

    def close(self):
        """閉じる前に処理を止める。"""
        self.root.after_cancel(self.poll_id)
        if self.job:
            self.job["stop"] = True
            for t in self.job["threads"]:   # 書きかけのファイルを残さない
                t.join()

    # -- 一覧 --
    def follow(self, paths):
        for page in self.pages:
            page["path"] = paths.get(page["path"], page["path"])
        self.cache = {paths.get(p, p): v for p, v in self.cache.items()}

    def tilted(self, page):
        return page["level"] in (SURE, MAYBE) and abs(page["found"]) >= self.limit

    def choose(self, page):
        """確かなページだけを、最初から選んでおく。手で選び直したページは変えない。"""
        if not page["touched"]:
            page["on"] = page["level"] == SURE and self.tilted(page)

    def refresh(self):
        """一覧に出すページを決め直して描く。"""
        lists = {
            self.FOUND: [i for i, p in enumerate(self.pages) if self.tilted(p) or p["on"] or p["saved"]],
            self.OTHER: [i for i, p in enumerate(self.pages) if self.listed(p)],
            "全ページ": list(range(len(self.pages))),
        }
        for kind, rows in lists.items():
            self.kind_text[kind].set(f"{kind}（{len(rows)}）" if self.pages else kind)
        self.shown = lists[self.kind.get()]
        n = sum(p["on"] for p in self.pages)
        self.save_text.set(f"選んだ{n}枚を{self.VERB[0]}保存 (Enter)" if self.pages else f"選んだページを{self.VERB[0]}保存 (Enter)")
        self.draw_list()
        if self.job:
            self.status.set(f"{self.job['label']}… {self.job['done']}/{self.job['total']}枚")

    def update_status(self, extra=""):
        if not self.pages or self.job:
            return
        left = sum(p["level"] is None for p in self.pages)
        text = f"{len(self.pages)}枚のうち、{self.FOUND} {sum(map(self.tilted, self.pages))}枚"
        text += f"、まだ調べていないページ {left}枚" if left else ""
        src = self.pages[self.index or 0]["path"]
        self.status.set(f"{text}　　{extra or self.app.place_note(self.NAME, src, self.out_dir or src.parent / self.NAME)}")

    def on_kind(self):
        self.cv.yview_moveto(0)
        self.refresh()
        if self.index not in self.shown:
            self.show(self.shown[0] if self.shown else None)
        self.cv.focus_set()

    def on_trim(self):
        self.show_crop()
        self.draw_view()
        self.cv.focus_set()

    def on_limit(self, *_):
        try:
            value = float(self.limit_text.get())
        except ValueError:
            return
        if 0.1 <= value <= 5:
            self.limit = value
            for page in self.pages:
                self.choose(page)
            self.refresh()
            self.update_status()

    def check_all(self, on):
        """「全部選ぶ」は表示中のページだけ、「全部外す」は全ページが対象。"""
        for i in (self.shown if on else range(len(self.pages))):
            page = self.pages[i]
            page["on"] = on and self.changed(page) and page["level"] != "開けない"
            page["touched"] = True
        self.refresh()

    def toggle(self, i):
        if i is None:
            return
        page = self.pages[i]
        if page["level"] in (None, "開けない"):
            return
        if not page["on"] and not self.changed(page):
            self.update_status(self.NOTHING)
            return
        page["on"], page["touched"] = not page["on"], True
        self.refresh()

    def cell(self, k):
        """一覧の k 番目の左上の位置。"""
        return 4 + k % self.COLUMNS * self.CELL_W, 4 + k // self.COLUMNS * self.cell_h

    def on_scroll(self, first, last):
        self.scroll.set(first, last)
        if int(self.cv.canvasy(0)) // self.cell_h != self.top_row:
            self.draw_list()

    def draw_list(self):
        """一覧を描く。枚数が多くても重くならないよう、見えている行だけを描く。"""
        cv, m = self.cv, (self.CELL_W - self.THUMB_W) // 2
        cv.delete("all")
        rows = -(-len(self.shown) // self.COLUMNS)
        height = max(rows * self.cell_h + 8, cv.winfo_height())
        self.top_row = int(min(cv.canvasy(0), height - cv.winfo_height())) // self.cell_h
        cv.config(scrollregion=(0, 0, self.CELL_W * self.COLUMNS + 8, height))
        start = self.top_row * self.COLUMNS
        end = start + (cv.winfo_height() // self.cell_h + 2) * self.COLUMNS
        for k, i in list(enumerate(self.shown))[start:end]:
            page = self.pages[i]
            x, y = self.cell(k)
            if i == self.index:
                cv.create_rectangle(x + 1, y + 1, x + self.CELL_W - 2, y + self.cell_h - 3, fill="#46505a", outline="#00e5ff")
            cx, top = x + self.CELL_W // 2, y + m - 2
            if page["photo"]:
                cv.create_image(cx, top + self.THUMB_H // 2, image=page["photo"])
            else:
                cv.create_rectangle(x + m, top, x + m + self.THUMB_W, top + self.THUMB_H, outline="#666")
            if page["level"] not in (None, "開けない"):   # チェックの印
                bx, by = x + m + 2, top + 2
                cv.create_rectangle(bx, by, bx + 22, by + 22, fill="#1971c2" if page["on"] else "white", outline="#555")
                if page["on"]:
                    cv.create_line(bx + 5, by + 11, bx + 9, by + 16, bx + 17, by + 6, fill="white", width=3)
            text, color = self.describe(page)
            name = page["path"].name
            cv.create_text(cx, top + self.THUMB_H + 4, anchor="n", fill="#ddd",
                           text=name if len(name) <= 18 else name[:7] + "…" + name[-10:])
            cv.create_text(cx, top + self.THUMB_H + 6 + self.line, anchor="n", fill=color, text=text)
        if self.pages and not self.shown and not self.job:
            cv.create_text(self.CELL_W * self.COLUMNS // 2, 60, fill="#aaa", text="該当するページはありません")

    def describe(self, page):
        """一覧の2行目の文字と色。"""
        if page["level"] is None:
            return "未確認", "#888"
        if page["level"] == "開けない":
            return "開けません", "#ff8787"
        text = f"{'右' if page['angle'] > 0 else '左'}に{abs(page['angle']):.2f}°" if page["angle"] else "0°"
        if page["saved"]:
            return text + " 保存済み", "#8ce99a"
        if page["angle"] != page["found"]:
            return text + "（手動）", "#74c0fc"
        if page["level"] == UNKNOWN:
            return UNKNOWN, "#aaa"
        return (text, "#ddd") if page["level"] == SURE else (text + " ?", "#ffa94d")

    def on_click(self, e):
        """縮小画像の印を押すと選択を切り替え、ほかの所を押すと大きく表示する。"""
        self.cv.focus_set()
        x, y = e.x - 4, int(self.cv.canvasy(e.y)) - 4
        col, row = x // self.CELL_W, y // self.cell_h
        k = row * self.COLUMNS + col
        if not (0 <= col < self.COLUMNS and 0 <= row and k < len(self.shown)):
            return
        i = self.shown[k]
        self.show(i)
        if x % self.CELL_W < 38 and y % self.cell_h < 36:
            self.toggle(i)

    def go(self, step):
        if not self.shown:
            return
        k = self.shown.index(self.index) + step if self.index in self.shown else 0
        if 0 <= k < len(self.shown):
            self.show(self.shown[k])
            y0, y1 = self.cell(k)[1], self.cell(k)[1] + self.cell_h   # 見える所までスクロールする
            top, height = self.cv.canvasy(0), self.cv.winfo_height()
            total = float(self.cv.cget("scrollregion").split()[3])
            if y0 < top:
                self.cv.yview_moveto((y0 - 4) / total)
            elif y1 > top + height:
                self.cv.yview_moveto((y1 - height + 20) / total)

    # -- 大きな表示 --
    def show(self, i):
        self.index, self.zoom, self.grab = i, None, None
        self.show_values()
        self.draw_list()
        self.draw_view()
        self.update_status()

    def detail(self):
        """表示中のページを、大きな表示用に縮めて返す。開けなければ None。"""
        path = self.pages[self.index]["path"]
        if path not in self.cache:
            while len(self.cache) >= 8:
                self.cache.pop(next(iter(self.cache)))
            try:
                self.cache[path] = shrink(load_image(path)[0], (self.DETAIL, self.DETAIL))
            except Exception:
                self.cache[path] = None
        return self.cache[path]

    def draw_view(self):
        self.view.delete("all")
        w, h = self.view.winfo_width(), self.view.winfo_height()
        if not self.pages:
            self.view.create_text(w / 2, h / 2, fill="#ccc", justify="center", font=("Yu Gothic UI", 20),
                                  text="ここにページの画像か\nフォルダーをドロップ")
            return
        if self.index is None or w < 50 or h < 50:
            return
        page, img = self.pages[self.index], self.detail()
        if img is None:
            self.view.create_text(w // 2, h // 2, text="開けません", fill="#aaa")
            return
        key, make = self.preview(page, img)
        key = (page["path"], key)
        if self.turned[0] != key:
            self.turned = (key, make())
        img = self.turned[1]
        k = min((w - 24) / img.width, (h - 24) / img.height)
        x = y = 0
        pw, ph = img.size
        if self.zoom:   # クリックした所の周りを拡大する
            k = max(1.0, k * 2.5)
            pw, ph = min(img.width, int((w - 24) / k)), min(img.height, int((h - 24) / k))
            x = round(max(0, min(self.zoom[0] * img.width - pw / 2, img.width - pw)))
            y = round(max(0, min(self.zoom[1] * img.height - ph / 2, img.height - ph)))
        vw, vh = max(1, round(pw * k)), max(1, round(ph * k))
        key = (key, w, h, self.zoom)
        if self.photo_key != key:
            self.photo = ImageTk.PhotoImage(img.crop((x, y, x + pw, y + ph)).resize((vw, vh), Image.Resampling.BICUBIC))
            self.photo_key = key
        x0, y0 = (w - vw) // 2, (h - vh) // 2
        x1, y1 = x0 + vw, y0 + vh
        self.view.create_image(x0, y0, image=self.photo, anchor="nw")
        # 元画像の画素の位置から、画面の位置を求めるための値
        self.scale, self.origin = k * img.width / page["size"][0] if page["size"] else k, (x0 - x * k, y0 - y * k)
        self.draw_marks(page, (x0, y0, x1, y1))

    def draw_crop(self, page, area):
        """切り落とす部分を暗くし、境目に線を引く。画素のない部分との境目は橙色で示す。"""
        cv, k, (ox, oy) = self.view, self.scale, self.origin
        x0, y0, x1, y1 = area
        left, top, right, bottom = self.edges(page)
        L, R = (max(x0, min(v, x1)) for v in (left, right))
        T, B = (max(y0, min(v, y1)) for v in (top, bottom))
        for box in ((x0, y0, x1, T), (x0, B, x1, y1), (x0, T, L, B), (R, T, x1, B)):
            if box[2] > box[0] and box[3] > box[1]:
                cv.create_rectangle(*box, fill="black", stipple="gray50", outline="")
        if page["angle"]:   # 元画像の四辺が、直した後にどこへ来るか
            (w, h), g = page["size"], np.radians(page["angle"])
            pts = [((px * np.cos(g) + py * np.sin(g) + w / 2) * k + ox, (-px * np.sin(g) + py * np.cos(g) + h / 2) * k + oy)
                   for px, py in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))]
            for (ax, ay), (bx, by) in zip(pts, pts[1:] + pts[:1]):
                line = clip_line(ax, ay, bx, by, area)
                if line:
                    cv.create_line(*line, fill="#ff922b", width=2)
        for i, v in enumerate((left, top, right, bottom)):
            lo, hi = (x0, x1) if i % 2 == 0 else (y0, y1)
            if lo - 1 <= v <= hi + 1:
                color = "#ff2d55" if i == self.grab else "#00e5ff"
                cv.create_line(*((v, y0 - 8, v, y1 + 8) if i % 2 == 0 else (x0 - 8, v, x1 + 8, v)), fill=color, width=2)

    # -- 切り落とす範囲 --
    def crop(self, page):
        """切り落とす幅（左, 上, 右, 下）。手で変えていなければ、「四隅のすき間」の選び方に従う。"""
        if page["crop"]:
            return tuple(page["crop"])
        return auto_crop(*page["size"], page["angle"]) if self.trim.get() else (0, 0, 0, 0)

    def changed(self, page):
        """直す内容があるページか。"""
        return page["angle"] != 0 or bool(page["crop"] and any(page["crop"]))

    def edges(self, page):
        """切り落とす境目の、画面での位置（左, 上, 右, 下）。"""
        (w, h), (left, top, right, bottom) = page["size"], self.crop(page)
        k, (ox, oy) = self.scale, self.origin
        return ox + left * k, oy + top * k, ox + (w - right) * k, oy + (h - bottom) * k

    def hit(self, e):
        """マウスの近くにある線の番号。"""
        if self.index is None or not self.after.get():
            return None
        page = self.pages[self.index]
        if page["level"] in (None, "開けない"):
            return None
        near = [(abs((e.x if i % 2 == 0 else e.y) - v), i) for i, v in enumerate(self.edges(page))]
        return min(near)[1] if min(near)[0] <= 7 else None

    def on_hover(self, e):
        i = self.hit(e)
        self.view.config(cursor="" if i is None else "sb_v_double_arrow" if i % 2 else "sb_h_double_arrow")

    def on_press(self, e):
        self.cv.focus_set()
        self.grab = self.hit(e)
        if self.grab is None:
            self.on_zoom(e)
        else:
            self.draw_view()

    def on_drag(self, e):
        if self.grab is None:
            return
        i, page = self.grab, self.pages[self.index]
        pos = ((e.x - self.origin[0]) if i % 2 == 0 else (e.y - self.origin[1])) / self.scale
        self.set_crop(i, round(pos if i < 2 else page["size"][i % 2] - pos))
        self.show_crop()

    def on_release(self, _):
        self.grab = None

    def set_crop(self, i, value):
        """i 番目の辺（左, 上, 右, 下）を切る幅を変える。反対側の線は越えない。"""
        page = self.pages[self.index]
        crop = list(self.crop(page))
        crop[i] = max(0, min(value, page["size"][i % 2] - crop[(i + 2) % 4] - 20))
        if crop == list(self.crop(page)):
            return
        page["crop"] = crop
        page.update(on=self.changed(page), touched=True, saved=False)
        self.refresh()
        self.draw_view()

    def on_crop(self, i):
        if self.busy or self.index is None or self.pages[self.index]["level"] in (None, "開けない"):
            return
        text = self.crop_text[i].get()
        if text.isascii() and text.isdigit():
            self.set_crop(i, int(text))

    def show_crop(self):
        page = None if self.index is None else self.pages[self.index]
        self.busy = True
        for i, v in enumerate(self.crop(page) if page and page["size"] else (0, 0, 0, 0)):
            self.crop_text[i].set(str(v))
        self.busy = False

    def reset_crop(self):
        if self.index is None or not self.pages[self.index]["crop"]:
            return
        page = self.pages[self.index]
        page["crop"], page["saved"] = None, False
        page["on"] = page["on"] and self.changed(page)
        self.show_crop()
        self.refresh()
        self.draw_view()

    def on_zoom(self, e):
        if self.index is None or self.detail() is None:
            return
        w, h = (v * self.scale for v in self.pages[self.index]["size"] or self.detail().size)
        x, y = (e.x - self.origin[0]) / w, (e.y - self.origin[1]) / h
        self.zoom = None if self.zoom else (max(0, min(x, 1)), max(0, min(y, 1)))
        self.draw_view()

    def on_tab(self, _):
        self.after.set((self.after.get() + 1) % len(self.VIEWS))
        self.draw_view()
        return "break"

    # -- 角度 --
    def show_angle(self):
        self.busy = True
        self.angle_text.set("0.00" if self.index is None else f"{self.pages[self.index]['angle']:.2f}")
        self.busy = False

    def on_angle(self, *_):
        if self.busy or self.index is None:
            return
        try:
            value = float(self.angle_text.get())
        except ValueError:
            return
        if -15 <= value <= 15:
            self.set_angle(value)

    def turn(self, step):
        if self.index is not None:
            self.set_angle(max(-15, min(self.pages[self.index]["angle"] + step, 15)))
            self.show_angle()

    def reset(self):
        if self.index is not None:
            page = self.pages[self.index]
            page["angle"], page["touched"], page["saved"] = page["found"], False, False
            self.choose(page)
            self.show_angle()
            self.show_crop()
            self.refresh()
            self.draw_view()

    def set_angle(self, value):
        """手で角度を決める。0度でなければ、直すページとして選ぶ。"""
        page, value = self.pages[self.index], round(value, 2) + 0.0
        if page["level"] in (None, "開けない") or value == page["angle"]:
            return
        page["angle"] = value
        page.update(on=self.changed(page), touched=True, saved=False)
        self.show_crop()
        self.refresh()
        self.draw_view()

    # -- 保存 --
    def save(self):
        if self.job or not self.pages:
            return
        in_place = self.app.in_place(self.NAME)
        chosen = [(i, p["path"], self.fixer(p), None if in_place else self.out_dir or p["path"].parent / self.NAME)
                  for i, p in enumerate(self.pages) if p["on"]]
        if not chosen:
            messagebox.showinfo(self.NAME, f"{self.VERB[1]}ページが選ばれていません。\n一覧の左上の印を押して選んでください。")
            return
        template = self.templates()
        for _, path, _, _ in chosen:
            problem = check_names(template, path)
            if problem:
                messagebox.showwarning(self.NAME, problem)
                return
        self.app.store()
        stay, quality = self.app.stay(self.NAME), self.app.quality
        self.start("保存しています", len(chosen), [lambda job: self.write(job, chosen, template, stay, quality)], failed=[], folder="")
        self.refresh()


class SplitPane(SkewPane):
    """見開き分割のタブ。見開きの境目を調べて一覧にし、選んだ画像を左右の2ページに分けて保存する。

    一覧、別スレッドの処理、保存は傾き補正のタブと同じ。page["found"] と page["angle"] には、左右のページの四隅が入る。
    """
    NAME, FOUND, OTHER = "見開き分割", "見開き", "要確認"
    VERB, VIEWS = ("分割して", "分割する"), ("元の画像", "分割の線", "仕上がり")
    HELP = ("矢印：画像を移る　Space：選ぶ・外す　Tab：表示の切り替え　画像をクリック：拡大\n"
            "のどの線をドラッグ、Shift＋←→：分ける位置を動かす　四隅の丸をドラッグ：紙の角に合わせる")
    ORDER_COLORS = ("#e8590c", "#1971c2")   # 先のページ, 後のページ
    LOUPE, ZOOM = 240, 2   # 点や線を動かす間に出す拡大の、一辺の長さと、元の画像に対する倍率

    def __init__(self, app, names, cut_mm, paper):
        self.paper = tk.BooleanVar(value=paper)   # 紙の端に合わせるか。False なら、画像の端まで使って垂直に分ける
        self.names = [tk.StringVar(value=v) for v in names]
        self.cut_mm = cut_mm
        self.full = (None, None)   # 拡大に使う、縮めていない画像。(ページのパス, 画像)
        self.last = self.height = 0   # のどの線をつかんだ位置
        super().__init__(app, None, None)

    def add_options(self, bar2):
        for b, label in (("右綴じ", "右綴じ（先のページが右）"), ("左綴じ", "左綴じ（先のページが左）")):
            ttk.Radiobutton(bar2, text=label, value=b, variable=self.app.binding, takefocus=False,
                            command=self.app.redraw).pack(side="left", padx=(10, 0))
        self.app.binding.trace_add("write", lambda *_: self.draw_view())
        ttk.Label(bar2, text="のどで切り落とす幅").pack(side="left", padx=(24, 4))
        self.cut_text = tk.StringVar(value=f"{self.cut_mm:g}")
        spin = ttk.Spinbox(bar2, textvariable=self.cut_text, from_=0, to=20, increment=0.5, width=5)
        spin.pack(side="left")
        spin.bind("<Return>", lambda e: self.cv.focus_set())
        spin.bind("<FocusOut>", lambda e: self.cut_text.set(f"{self.cut_mm:g}"))
        ttk.Label(bar2, text="mm").pack(side="left", padx=(4, 0))
        self.cut_text.trace_add("write", self.on_cut)

    def add_detail(self, right, row):
        ttk.Label(row, text="分ける位置　左から").pack(side="left", padx=(12, 0))
        self.line_text = tk.StringVar(value="0")
        spin = ttk.Spinbox(row, textvariable=self.line_text, from_=1, to=99999, increment=1, width=7)
        spin.pack(side="left", padx=4)
        spin.bind("<Return>", lambda e: self.cv.focus_set())
        spin.bind("<FocusOut>", lambda e: self.show_values())
        self.line_text.trace_add("write", self.on_line)
        ttk.Label(row, text="画素").pack(side="left")
        row = ttk.Frame(right, padding=(0, 0, 0, 6))
        row.pack(fill="x")
        ttk.Checkbutton(row, text="紙の端に合わせて、背景とゆがみを取り除く（全部の画像）", variable=self.paper,
                        takefocus=False, command=self.on_paper).pack(side="left")
        ttk.Button(row, text="見つけた位置に戻す", takefocus=False, command=self.reset).pack(side="left", padx=10)
        row = ttk.Frame(right, padding=(0, 0, 0, 6))
        row.pack(fill="x")
        for var, label in zip(self.names, ("先のページの名前", "後のページの名前")):
            ttk.Label(row, text=label).pack(side="left")
            entry = ttk.Entry(row, textvariable=var, width=14)
            entry.pack(side="left", padx=(4, 12))
            entry.bind("<Return>", lambda e: self.cv.focus_set())   # 保存はせず、一覧に戻るだけ
            var.trace_add("write", lambda *_: self.draw_view())
        ttk.Label(row, text=f"{STEM}：元の名前", foreground="#666").pack(side="left")
        self.cv.bind("<Shift-Left>", lambda e: self.nudge(-1))
        self.cv.bind("<Shift-Right>", lambda e: self.nudge(1))

    def examine(self, img, dpi):
        return find_spread(img, dpi)

    def arrived(self, page):
        page["paper"] = page["found"]
        page["found"] = page["angle"] = self.base(page)

    def base(self, page):
        """手で動かす前の四隅。"""
        if self.paper.get():
            return page["paper"]
        return straight_quads(page["size"], round(self.middle(page["paper"])))

    @staticmethod
    def middle(quads):
        """のどの線の、横位置の平均。"""
        (_, b, c, _), (e, _, _, h) = quads
        return (b[0] + c[0] + e[0] + h[0]) / 4

    def templates(self):
        return dict(zip(("先のページ", "後のページ"), (v.get() for v in self.names)))

    def fixer(self, page):
        quads, binding, cut = page["angle"], self.app.binding.get(), self.cut(page)
        return lambda img: dict(zip(("先のページ", "後のページ"), split_spread(img, quads, binding, cut)))

    def preview(self, page, img):
        if self.after.get() != 2 or not page["size"] or page["level"] is None:
            return None, lambda: img
        quads, k = trim_gutter(page["angle"], self.cut(page)), img.width / page["size"][0]

        def make():
            """左右に分けた後のページを、すき間を空けて並べる。"""
            left, right = (flatten_page(img, tuple((x * k, y * k) for x, y in quad)) for quad in quads)
            gap = max(4, img.width // 60)
            out = Image.new("RGB", (left.width + gap + right.width, max(left.height, right.height)), "#333")
            out.paste(left, (0, 0))
            out.paste(right, (left.width + gap, 0))
            self.parted = (left.width / out.width, (left.width + gap) / out.width)
            return out
        return quads, make

    def cut(self, page):
        return cut_pixels(self.cut_mm, page["dpi"], page["size"][1])

    def on_screen(self, p):
        return self.origin[0] + p[0] * self.scale, self.origin[1] + p[1] * self.scale

    def draw_marks(self, page, area):
        if not self.after.get() or not page["size"] or page["level"] is None:
            return
        cv, (x0, y0, x1, y1) = self.view, area
        if self.after.get() == 2:
            x, w = self.origin[0], page["size"][0] * self.scale
            self.draw_names(page, area, x + self.parted[0] * w, x + self.parted[1] * w)
            return
        color = "#ffa500" if self.doubtful(page) else "#00e5ff"
        (a, b, c, d), (e, f, g, h) = ([self.on_screen(p) for p in quad] for quad in page["angle"])
        if not self.zoom:   # 保存しない部分を暗くする
            for shape in (((x0, y0), (x1, y0), f, e, b, a), ((x0, y1), (x1, y1), g, h, c, d),
                          ((x0, y0), a, d, (x0, y1)), ((x1, y0), f, g, (x1, y1))):
                cv.create_polygon(*shape, fill="black", stipple="gray50", outline="")
        cut = self.cut(page)
        if cut:   # のどで切り落とす帯
            left, right = trim_gutter(page["angle"], cut)
            band = [self.on_screen(p) for p in (left[1], right[0], right[3], left[2])]
            cv.create_polygon(*band, fill="black", stipple="gray75", outline="")
        lines = [(p, q, color) for p, q in ((a, b), (c, d), (d, a), (e, f), (f, g), (g, h))]
        lines += [(p, q, "#ff2d55" if self.grab == "line" else color) for p, q in ((b, c), (e, h))]
        for p, q, fill in lines:
            seen = clip_line(*p, *q, (x0 - 8, y0 - 8, x1 + 8, y1 + 8))
            if seen:
                cv.create_line(*seen, fill=fill, width=2)
        for i, p in enumerate((a, b, c, d, e, f, g, h)):
            if x0 - 8 <= p[0] <= x1 + 8 and y0 - 8 <= p[1] <= y1 + 8:
                fill = "#ff2d55" if isinstance(self.grab, list) and i in self.grab else color
                cv.create_oval(p[0] - 5, p[1] - 5, p[0] + 5, p[1] + 5, fill=fill, outline="white")
        self.draw_names(page, area, (b[0] + c[0]) / 2, (e[0] + h[0]) / 2)
        if self.grab is not None:
            self.draw_loupe(page, area, color)

    def draw_loupe(self, page, area, color):
        """動かしている点か線の周りを、元の画像の細かさで拡大する。つかんだ所の反対側に出す。"""
        (_, b, c, _), _ = page["angle"]
        if self.grab == "line":
            y = max(b[1], min((self.height - self.origin[1]) / self.scale, c[1]))
            x = b[0] + (c[0] - b[0]) * (y - b[1]) / (c[1] - b[1])
        else:
            x, y = [p for quad in page["angle"] for p in quad][self.grab[0]]
        if self.full[0] != page["path"]:
            try:
                self.full = page["path"], load_image(page["path"])[0]
            except Exception:
                return   # 開いた後にファイルがなくなった
        n, half = self.LOUPE, self.LOUPE / 2
        left, top = round(x - half / self.ZOOM), round(y - half / self.ZOOM)
        size = n // self.ZOOM
        view = Image.new("RGB", (size, size), "#222")   # 画像の外は暗くする
        img = self.full[1]
        box = max(0, left), max(0, top), min(img.width, left + size), min(img.height, top + size)
        if box[0] < box[2] and box[1] < box[3]:
            view.paste(shrink(img.crop(box), (size, size)), (box[0] - left, box[1] - top))
        self.loupe_photo = ImageTk.PhotoImage(view.resize((n, n), Image.Resampling.BICUBIC))
        cv, (x0, y0, x1, y1) = self.view, area
        sx, sy = self.on_screen((x, y))
        ox = x1 - n - 8 if sx < (x0 + x1) / 2 else x0 + 8
        oy = y1 - n - 8 if sy < (y0 + y1) / 2 else y0 + 8
        cv.create_image(ox, oy, image=self.loupe_photo, anchor="nw")

        def spot(p):
            return ox + (p[0] - left) * self.ZOOM, oy + (p[1] - top) * self.ZOOM
        for quad in page["angle"]:
            points = [spot(p) for p in quad]
            for p, q in zip(points, points[1:] + points[:1]):
                seen = clip_line(*p, *q, (ox, oy, ox + n, oy + n))
                if seen:
                    cv.create_line(*seen, fill=color, width=1)
        px, py = spot((x, y))
        if self.grab != "line":
            cv.create_oval(px - 5, py - 5, px + 5, py + 5, outline="#ff2d55", width=2)
        cv.create_rectangle(ox, oy, ox + n, oy + n, outline="white", width=2)

    def draw_names(self, page, area, end, start):
        """左右のページに、保存するときの名前を出す。end は左ページの右端、start は右ページの左端。"""
        cv, (x0, y0, x1, _) = self.view, area
        template, path = self.templates(), page["path"]
        sides = ((x0, min(max(end, x0), x1)), (max(min(start, x1), x0), x1))   # 左, 右
        for i, part in enumerate(template):
            left, right = sides[i if self.app.binding.get() == "左綴じ" else 1 - i]
            if right - left < 40:
                continue
            own = check_names({part: template[part]}, path)
            name = "使えない名前です" if own else file_stem(template[part], path) + path.suffix
            text = f"{i + 1}　{name if len(name) <= 24 else name[:9] + '…' + name[-14:]}"
            t = cv.create_text((left + right) / 2, y0 + 24, text=text, fill="white", font=("Yu Gothic UI", 11, "bold"))
            bx0, by0, bx1, by1 = cv.bbox(t)
            cv.create_rectangle(bx0 - 6, by0 - 2, bx1 + 6, by1 + 2, fill=self.ORDER_COLORS[i], outline="")
            cv.tag_raise(t)

    def show_values(self):
        self.busy = True
        page = None if self.index is None else self.pages[self.index]
        self.line_text.set(str(round(self.middle(page["angle"]))) if page and page["size"] else "0")
        self.busy = False

    # -- 一覧 --
    def tilted(self, page):
        return page["level"] in (SURE, MAYBE)

    def listed(self, page):
        return page["level"] in (MAYBE, "開けない")

    def doubtful(self, page):
        """境目が決めきれず、まだ手で直してもいないページか。"""
        return page["level"] == MAYBE and page["angle"] == page["found"]

    def changed(self, page):
        return True

    def describe(self, page):
        if page["level"] in (None, "開けない"):
            return super().describe(page)
        if page["saved"]:
            return "保存済み", "#8ce99a"
        if page["angle"] != page["found"]:
            return "見開き（手動）", "#74c0fc"
        if page["level"] == UNKNOWN:
            return "縦長", "#aaa"
        return ("見開き", "#ddd") if page["level"] == SURE else ("見開き ?", "#ffa94d")

    # -- 分ける位置 --
    def on_cut(self, *_):
        try:
            value = float(self.cut_text.get())
        except ValueError:
            return
        if 0 <= value <= 20:
            self.cut_mm = value
            self.draw_view()

    def ready(self):
        return self.index is not None and self.pages[self.index]["level"] not in (None, "開けない")

    def on_paper(self):
        """紙の端に合わせるかを切り替える。手で直した画像は変えない。"""
        for page in self.pages:
            if page["size"]:
                same, page["found"] = page["angle"] == page["found"], self.base(page)
                if same:
                    page["angle"] = page["found"]
        self.show_values()
        self.refresh()
        self.draw_view()
        self.cv.focus_set()

    def hit(self, e):
        """マウスの近くにある、四隅の番号の一覧か "line"（のどの線）。なければ None。"""
        if not self.ready() or self.after.get() != 1:
            return None
        points = [self.on_screen(p) for quad in self.pages[self.index]["angle"] for p in quad]
        near, i = min((float(np.hypot(e.x - x, e.y - y)), i) for i, (x, y) in enumerate(points))
        if near <= 10:   # のどの角は左右のページで重なっていることが多いので、一緒に動かす
            return [j for j, p in enumerate(points) if np.hypot(p[0] - points[i][0], p[1] - points[i][1]) <= 2]
        for p, q in ((points[1], points[2]), (points[4], points[7])):
            if p[1] - 8 <= e.y <= q[1] + 8 and abs(p[0] + (q[0] - p[0]) * (e.y - p[1]) / (q[1] - p[1]) - e.x) <= 7:
                return "line"
        return None

    def on_hover(self, e):
        found = self.hit(e)
        self.view.config(cursor="" if found is None else "sb_h_double_arrow" if found == "line" else "fleur")

    def on_press(self, e):
        self.last, self.height = e.x, e.y
        super().on_press(e)

    def on_drag(self, e):
        if self.grab == "line":
            self.height = e.y
            step = round((e.x - self.last) / self.scale)
            if step:
                self.last += step * self.scale
                self.shift_line(step)
            else:
                self.draw_view()   # 拡大する高さだけが変わる
        elif self.grab:
            w, h = self.pages[self.index]["size"]
            x, y = (e.x - self.origin[0]) / self.scale, (e.y - self.origin[1]) / self.scale
            points = [p for quad in self.pages[self.index]["angle"] for p in quad]
            for i in self.grab:
                points[i] = max(0, min(round(x), w)), max(0, min(round(y), h))
            self.set_quads((tuple(points[:4]), tuple(points[4:])))

    def on_release(self, e):
        super().on_release(e)
        self.draw_view()

    def on_line(self, *_):
        text = self.line_text.get()
        if not self.busy and self.ready() and text.isascii() and text.isdigit():
            step = int(text) - round(self.middle(self.pages[self.index]["angle"]))
            self.shift_line(step, show=False)

    def nudge(self, step):
        if self.ready():
            self.shift_line(step)
        return "break"

    def shift_line(self, step, show=True):
        """のどの線を横へ step 画素動かす。左右のページの端は越えない。"""
        (a, b, c, d), (e, f, g, h) = self.pages[self.index]["angle"]
        low = max(a[0], d[0]) + 20 - min(b[0], c[0], e[0], h[0])
        high = min(f[0], g[0]) - 20 - max(b[0], c[0], e[0], h[0])
        step = max(low, min(step, high))
        b, c, e, h = ((x + step, y) for x, y in (b, c, e, h))
        self.set_quads(((a, b, c, d), (e, f, g, h)), show)

    def set_quads(self, quads, show=True):
        """四隅を手で決める。動かした画像は、分割する画像として選ぶ。"""
        page = self.pages[self.index]
        for a, b, c, d in quads:   # 裏返るほど動かさない
            if min(b[0], c[0]) - max(a[0], d[0]) < 10 or min(c[1], d[1]) - max(a[1], b[1]) < 10:
                return
        if quads != page["angle"]:
            page.update(angle=quads, on=True, touched=True, saved=False)
            self.refresh()
            self.draw_view()
        if show:
            self.show_values()

    def reset(self):
        if self.ready():
            page = self.pages[self.index]
            page.update(angle=page["found"], touched=False, saved=False)
            self.choose(page)
            self.show_values()
            self.refresh()
            self.draw_view()


class ShadePane(SkewPane):
    """しわ補正のタブ。折れやしわでできた影を調べて一覧にし、選んだページだけ影を消して保存する。

    一覧、別スレッドの処理、保存は傾き補正のタブと同じ。page["found"] と page["angle"] には、影の濃さが入る。
    """
    NAME, FOUND = "しわ補正", "影あり"
    HELP = ("矢印：ページを移る　Space：選ぶ・外す　Tab：補正前と後の切り替え　画像をクリック：拡大\n"
            "画像の上をドラッグ：枠の中の薄い絵を、消さずに残す　枠を右クリック：枠を消す")

    def __init__(self, app, limit, depth):
        self.depth = depth        # 紙の色との差がこの段階までの所を、影とみなして消す
        self.redo = None          # 濃さの上限を変えた後、表示を描き直す予約
        super().__init__(app, limit, None)
        self.view.bind("<ButtonPress-3>", self.on_erase)

    def add_options(self, bar2):
        self.limit_text = tk.StringVar(value=str(self.limit))
        self.depth_text = tk.StringVar(value=str(self.depth))
        for var, low, high, attr, label, func in (
                (self.limit_text, 1, 60, "limit", "段階以上の影を「影あり」とする", self.on_limit),
                (self.depth_text, 5, 60, "depth", "段階までの影を消す", self.on_depth)):
            spin = ttk.Spinbox(bar2, textvariable=var, from_=low, to=high, increment=1, width=4)
            spin.pack(side="left", padx=(14, 4))
            spin.bind("<Return>", lambda e: self.cv.focus_set())
            spin.bind("<FocusOut>", lambda e, var=var, attr=attr: var.set(str(getattr(self, attr))))
            ttk.Label(bar2, text=label).pack(side="left")
            var.trace_add("write", func)

    def add_detail(self, right, row):
        self.strong = tk.BooleanVar(value=False)
        ttk.Checkbutton(row, text="影を強調して見る（保存には影響しません）", variable=self.strong, takefocus=False,
                        command=self.draw_view).pack(side="left", padx=(12, 0))
        ttk.Button(row, text="枠を全部消す", takefocus=False, command=self.reset_keep).pack(side="left", padx=12)

    def examine(self, img, dpi):
        if img.mode in ("1", "CMYK"):
            return 0, UNKNOWN
        _, _, amount, share = find_shade(img, 30)   # 消す上限の設定が変わっても、濃さの表示は変わらない
        return round(amount), (MAYBE if share >= 0.15 else UNKNOWN)

    def fixer(self, page):
        depth, keep = self.depth, tuple(page["keep"])
        return lambda img: {"ページ": remove_shade(img, depth, keep)}

    def preview(self, page, img):
        after, strong, depth, keep = self.after.get(), self.strong.get(), self.depth, tuple(page["keep"])

        def make():
            out = remove_shade(img, depth, keep) if after else img
            return boost(out) if strong else out
        return (after and (depth, keep), strong), make

    def draw_marks(self, page, area):
        x0, y0, x1, y1 = area
        boxes = [(box, "#00e5ff") for box in page["keep"]]
        if self.grab and self.grab[2]:
            boxes.append((self.drawn(), "#ff2d55"))
        for box, color in boxes:
            left, top, right, bottom = self.on_screen(box)
            left, top, right, bottom = max(left, x0), max(top, y0), min(right, x1), min(bottom, y1)
            if left < right and top < bottom:
                self.view.create_rectangle(left, top, right, bottom, outline=color, width=2)

    def show_values(self):
        pass

    def describe(self, page):
        if page["level"] in (None, "開けない"):
            return super().describe(page)
        text = f"影 {page['found']}"
        if page["saved"]:
            return text + " 保存済み", "#8ce99a"
        if page["level"] == UNKNOWN:
            return UNKNOWN, "#aaa"
        return text, "#ffa94d" if self.tilted(page) else "#ddd"

    def choose(self, page):
        """影と薄い絵は見分けきれないので、最初から選んでおくことはしない。"""

    def changed(self, page):
        return True

    def on_limit(self, *_):
        text = self.limit_text.get()
        if text.isascii() and text.isdigit() and 1 <= int(text) <= 60:
            self.limit = int(text)
            self.refresh()
            self.update_status()

    def on_depth(self, *_):
        text = self.depth_text.get()
        if text.isascii() and text.isdigit() and 5 <= int(text) <= 60 and int(text) != self.depth:
            self.depth = int(text)
            if self.redo:
                self.root.after_cancel(self.redo)
            self.redo = self.root.after(300, self.redraw_depth)   # 続けて変えている間は描き直さない

    def redraw_depth(self):
        self.redo = None
        self.draw_view()

    def close(self):
        if self.redo:
            self.root.after_cancel(self.redo)
        super().close()

    # -- 絵を残す枠 --
    def spot(self, e):
        """マウスの位置を、画像に対する比率にする。"""
        w, h = self.pages[self.index]["size"]
        x, y = (e.x - self.origin[0]) / (w * self.scale), (e.y - self.origin[1]) / (h * self.scale)
        return max(0.0, min(x, 1.0)), max(0.0, min(y, 1.0))

    def on_screen(self, box):
        w, h = (v * self.scale for v in self.pages[self.index]["size"])
        ox, oy = self.origin
        return ox + box[0] * w, oy + box[1] * h, ox + box[2] * w, oy + box[3] * h

    def drawn(self):
        """ドラッグ中の枠（左, 上, 右, 下の比率）。"""
        (ax, ay), (bx, by), _ = self.grab
        return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)

    def ready(self):
        return self.index is not None and self.pages[self.index]["level"] not in (None, "開けない")

    def on_hover(self, e):
        pass

    def on_press(self, e):
        self.cv.focus_set()
        self.press = (e.x, e.y)
        self.grab = [self.spot(e), self.spot(e), False] if self.ready() else None

    def on_drag(self, e):
        if self.grab:
            self.grab[1] = self.spot(e)
            self.grab[2] = self.grab[2] or max(abs(e.x - self.press[0]), abs(e.y - self.press[1])) > 6
            self.draw_view()

    def on_release(self, e):
        if not self.grab:
            return
        box, dragged, self.grab = self.drawn(), self.grab[2], None
        if not dragged:
            self.on_zoom(e)
        elif box[0] < box[2] and box[1] < box[3]:
            self.set_keep(self.pages[self.index]["keep"] + [box])
        else:
            self.draw_view()

    def on_erase(self, e):
        if self.ready():
            x, y = self.spot(e)
            keep = self.pages[self.index]["keep"]
            hits = [b for b in keep if b[0] <= x <= b[2] and b[1] <= y <= b[3]]
            if hits:
                self.set_keep([b for b in keep if b is not hits[-1]])

    def reset_keep(self):
        if self.ready() and self.pages[self.index]["keep"]:
            self.set_keep([])

    def set_keep(self, keep):
        page = self.pages[self.index]
        page.update(keep=keep, saved=False, on=page["on"] or bool(keep))   # 枠を描いたページは、直すページとして選ぶ
        self.refresh()
        self.draw_view()


class BlurPane(SkewPane):
    """ぼけ補正のタブ。のどの近くで紙が浮いてぼけたページを一覧にし、選んだページだけ、ぼけた側の輪郭を強調する。

    一覧、別スレッドの処理、保存は傾き補正のタブと同じ。page["found"] と page["angle"] には鋭さの落ち方（%）、
    page["band"] には直す範囲（左, 右。幅に対する比率）が入る。
    """
    NAME, FOUND = "ぼけ補正", "ぼけあり"
    NOTHING = "直す範囲がないページです。画像の左端か右端の線を内側へドラッグすると選べます"
    HELP = ("矢印：ページを移る　Space：選ぶ・外す　Tab：補正前と後の切り替え　画像をクリック：拡大\n"
            "水色の線をドラッグ：直す範囲を変える（線から外側の端までを直します）")

    def __init__(self, app, limit, power):
        self.power = power        # 輪郭を強調する強さ（%）
        self.redo = None          # 強さを変えた後、表示を描き直す予約
        self.still = None         # 線を動かす間、表示を作り直さないための、動かす前の範囲
        super().__init__(app, limit, None)

    def add_options(self, bar2):
        self.limit_text = tk.StringVar(value=str(self.limit))
        self.power_text = tk.StringVar(value=str(self.power))
        for var, low, high, step, attr, label, func in (
                (self.limit_text, 5, 90, 5, "limit", "%以上鈍ったページを「ぼけあり」とする", self.on_limit),
                (self.power_text, 10, 300, 10, "power", "%の強さで輪郭を強調する", self.on_power)):
            spin = ttk.Spinbox(bar2, textvariable=var, from_=low, to=high, increment=step, width=4)
            spin.pack(side="left", padx=(14, 4))
            spin.bind("<Return>", lambda e: self.cv.focus_set())
            spin.bind("<FocusOut>", lambda e, var=var, attr=attr: var.set(str(getattr(self, attr))))
            ttk.Label(bar2, text=label).pack(side="left")
            var.trace_add("write", func)

    def add_detail(self, right, row):
        ttk.Button(row, text="範囲を自動に戻す", takefocus=False, command=self.reset).pack(side="left", padx=12)
        self.band_text = tk.StringVar()
        ttk.Label(row, textvariable=self.band_text).pack(side="left")

    def examine(self, img, dpi):
        return find_blur(img, dpi)

    def arrived(self, page):
        amount, *band = page["found"]
        page["found"] = page["angle"] = amount
        page["auto"], page["band"] = tuple(band), tuple(band)

    def fixer(self, page):
        band, power, dpi = page["band"], self.power, page["dpi"]
        return lambda img: {"ページ": sharpen(img, band, power, dpi)}

    def preview(self, page, img):
        band = self.still or page.get("band")
        if not self.after.get() or not band or not any(band) or img.mode in ("1", "CMYK"):
            return None, lambda: img
        # 縮めた画像でも、保存するときと同じ太さで効かせる
        dots = cut_pixels(100, page["dpi"], page["size"][1]) / 100 * img.width / page["size"][0]
        power = self.power
        return (band, power), lambda: sharpen(img, band, power, (dots * 25.4, img.height / BOOK_MM * 25.4))

    def lines(self, page):
        """直す範囲の境目の、画面での横位置（左, 右）。"""
        w = page["size"][0] * self.scale
        return self.origin[0] + page["band"][0] * w, self.origin[0] + (1 - page["band"][1]) * w

    def draw_marks(self, page, area):
        if not self.ready():
            return
        x0, y0, x1, y1 = area
        for i, x in enumerate(self.lines(page)):
            if x0 - 1 <= x <= x1 + 1:
                self.view.create_line(x, y0 - 8, x, y1 + 8, width=2, fill="#ff2d55" if i == self.grab else "#00e5ff")

    def show_values(self):
        text = ""
        if self.ready():
            page = self.pages[self.index]
            mm = page["size"][0] / (cut_pixels(100, page["dpi"], page["size"][1]) / 100)
            text = "、".join(f"{name}の端から{v * mm:.0f}mm" for name, v in zip("左右", page["band"]) if v)
            text = f"直す範囲：{text or 'なし'}"
        self.band_text.set(text)

    def describe(self, page):
        if page["level"] in (None, "開けない"):
            return super().describe(page)
        text = f"ぼけ {page['found']}%"
        if page["saved"]:
            return text + " 保存済み", "#8ce99a"
        if page["band"] != page["auto"]:
            return ("" if page["level"] == UNKNOWN else text) + "（手動）", "#74c0fc"
        if page["level"] == UNKNOWN:
            return UNKNOWN, "#aaa"
        return text, "#ffa94d" if self.tilted(page) else "#ddd"

    def choose(self, page):
        """どこまで読みやすくなるかは見ないと分からないので、最初から選んでおくことはしない。"""

    def changed(self, page):
        return any(page.get("band") or ())

    def on_limit(self, *_):
        text = self.limit_text.get()
        if text.isascii() and text.isdigit() and 5 <= int(text) <= 90:
            self.limit = int(text)
            self.refresh()
            self.update_status()

    def on_power(self, *_):
        text = self.power_text.get()
        if text.isascii() and text.isdigit() and 10 <= int(text) <= 300 and int(text) != self.power:
            self.power = int(text)
            if self.redo:
                self.root.after_cancel(self.redo)
            self.redo = self.root.after(300, self.redraw)   # 続けて変えている間は描き直さない

    def redraw(self):
        self.redo = None
        self.draw_view()

    def close(self):
        if self.redo:
            self.root.after_cancel(self.redo)
        super().close()

    # -- 直す範囲 --
    def ready(self):
        return self.index is not None and self.pages[self.index]["level"] not in (None, "開けない")

    def show(self, i):
        self.still = None
        super().show(i)

    def hit(self, e):
        if not self.ready():
            return None
        distance, i = min((abs(e.x - x), i) for i, x in enumerate(self.lines(self.pages[self.index])))
        return i if distance <= 7 else None

    def on_hover(self, e):
        self.view.config(cursor="" if self.hit(e) is None else "sb_h_double_arrow")

    def on_press(self, e):
        self.still = self.pages[self.index]["band"] if self.ready() else None
        super().on_press(e)

    def on_drag(self, e):
        if self.grab is None:
            return
        page, i = self.pages[self.index], self.grab
        x = (e.x - self.origin[0]) / (page["size"][0] * self.scale)
        band = list(page["band"])
        band[i] = max(0.0, min(1 - x if i else x, 1 - band[1 - i]))
        self.set_band(tuple(band))

    def on_release(self, _):
        self.grab = self.still = None
        self.draw_view()

    def set_band(self, band):
        """直す範囲を手で決める。範囲があれば、直すページとして選ぶ。"""
        page = self.pages[self.index]
        if band == page["band"]:
            return
        page["band"] = band
        page.update(on=self.changed(page), touched=True, saved=False)
        self.show_values()
        self.refresh()
        self.draw_view()

    def reset(self):
        if self.ready():
            page = self.pages[self.index]
            page.update(band=page["auto"], saved=False, on=page["on"] and any(page["auto"]))
            self.show_values()
            self.refresh()
            self.draw_view()


class TrimPane(SkewPane):
    """余白トリミングのタブ。文字と絵の外側にある余白を調べ、選んだページだけ切り落とす。

    一覧、別スレッドの処理、切り落とす線は傾き補正のタブと同じ。page["angle"] はいつも0で、
    page["margins"] に余白の幅（左, 上, 右, 下の画素数。文字も絵もなければ None）が入る。
    """
    NAME, FOUND = "余白トリミング", "余白あり"
    NOTHING = "切り落とす余白がないページです。水色の線を内側へドラッグすると選べます"
    VERB, VIEWS = ("切って", "切る"), ("元の画像", "切り落とす範囲")
    HELP = ("矢印：ページを移る　Space：選ぶ・外す　Tab：線を隠す・出す　画像をクリック：拡大\n"
            "水色の線をドラッグ：切り落とす位置を変える（そのページだけ）")

    def __init__(self, app, limit, same, keep):
        self.keep = keep          # 文字や絵の外側に残す余白（mm）
        self.same_first = same
        self.common = (0.0,) * 4  # 全ページでそろえるときに切る幅（左, 上, 右, 下。mm）
        super().__init__(app, limit, None)

    def add_options(self, bar2):
        self.limit_text, self.keep_text = tk.StringVar(value=f"{self.limit:g}"), tk.StringVar(value=f"{self.keep:g}")
        self.add_spin(bar2, self.limit_text, "limit", 0.5, self.on_limit)
        ttk.Label(bar2, text="mm以上を「余白あり」とする").pack(side="left")
        self.same = tk.BooleanVar(value=self.same_first)
        ttk.Label(bar2, text="切る幅").pack(side="left", padx=(24, 4))
        for value, label in ((True, "全ページでそろえる"), (False, "ページごと")):
            ttk.Radiobutton(bar2, text=label, value=value, variable=self.same, takefocus=False,
                            command=self.on_same).pack(side="left", padx=(4, 0))
        ttk.Label(bar2, text="残す余白").pack(side="left", padx=(24, 0))
        self.add_spin(bar2, self.keep_text, "keep", 0, self.on_keep)
        ttk.Label(bar2, text="mm").pack(side="left")

    def add_spin(self, bar, var, attr, low, func):
        spin = ttk.Spinbox(bar, textvariable=var, from_=low, to=50, increment=0.5, width=5)
        spin.pack(side="left", padx=(10, 4))
        spin.bind("<Return>", lambda e: self.cv.focus_set())
        spin.bind("<FocusOut>", lambda e: var.set(f"{getattr(self, attr):g}"))
        var.trace_add("write", func)

    def add_detail(self, right, row):
        self.add_crop(right)
        row = ttk.Frame(right, padding=(0, 0, 0, 6))
        row.pack(fill="x")
        ttk.Button(row, text="この幅を、選んだページ全部に使う", takefocus=False, command=self.spread).pack(side="left")
        ttk.Button(row, text="全ページを自動に戻す", takefocus=False, command=self.reset_all).pack(side="left", padx=8)

    def examine(self, img, dpi):
        return find_content(img, dpi)

    def arrived(self, page):
        page["margins"], page["found"], page["angle"] = page["found"], 0.0, 0.0

    def fixer(self, page):
        crop = self.crop(page)
        return lambda img: {"ページ": straighten(img, 0, crop)}

    def preview(self, page, img):
        return None, lambda: img

    def draw_marks(self, page, area):
        if self.after.get() and self.ready():
            self.draw_crop(page, area)

    def show_values(self):
        self.show_crop()

    # -- 切る幅 --
    def ready(self):
        return self.index is not None and self.pages[self.index]["level"] not in (None, "開けない")

    @staticmethod
    def dots(page):
        """1mmの画素数。"""
        return max(1, cut_pixels(100, page["dpi"], page["size"][1])) / 100

    def spare(self, page):
        """文字や絵にかからずに切れる幅（左, 上, 右, 下の画素数）。文字も絵もなければ None。"""
        margins = page.get("margins")
        if margins is None:
            return None
        return tuple(max(0, int(v - self.keep * self.dots(page))) for v in margins)

    def refresh(self):
        """全ページでそろえる幅を決め直してから、一覧を描く。

        端まで絵がある辺は数えない。汚れなどで余白が狭く見えるページが混じっても、
        全体が狭くならないよう、狭いほうの1割は飛ばす（そのページは、切れる所までを切る）。
        """
        sides = [[], [], [], []]
        for page in self.pages:
            for side, v in zip(sides, self.spare(page) or ()):
                if v:
                    side.append(v / self.dots(page))
        self.common = tuple(sorted(side)[len(side) // 10] if side else 0.0 for side in sides)
        super().refresh()
        if self.index is not None and self.grab is None:
            self.show_crop()

    def crop(self, page):
        if page["crop"]:
            return tuple(page["crop"])
        spare = self.spare(page)
        if spare and not self.same.get():
            return spare
        same = tuple(int(v * self.dots(page)) for v in self.common)
        if spare:
            return tuple(map(min, same, spare))
        # 白紙。文字のあるページと大きさがそろうように切る
        return same if self.same.get() and page["level"] == UNKNOWN else (0, 0, 0, 0)

    def changed(self, page):
        return page["level"] not in (None, "開けない") and any(self.crop(page))

    def tilted(self, page):
        return page["level"] in (SURE, MAYBE) and max(self.spare(page)) >= self.limit * self.dots(page)

    def narrow(self, page):
        """全ページでそろえる幅まで切れず、ほかのページと大きさが2mm以上ずれる辺があるか。"""
        if not self.same.get() or page["crop"]:
            return False
        return any(v - s / self.dots(page) >= 2 for v, s in zip(self.common, self.spare(page) or ()))

    def choose(self, page):
        super().choose(page)
        page["on"] = page["on"] and (page["touched"] or not self.narrow(page))

    def cuts_into(self, page):
        """手で決めた線が、文字や絵にかかっているか。"""
        return bool(page["crop"] and page["margins"]) and any(c > m + 1 for c, m in zip(page["crop"], page["margins"]))

    def describe(self, page):
        if page["level"] in (None, "開けない"):
            return super().describe(page)
        if page["saved"]:
            return "保存済み", "#8ce99a"
        if self.cuts_into(page):
            return "絵や文字にかかる", "#ff8787"
        if page["crop"]:
            return "（手動）", "#74c0fc"
        if page["level"] == UNKNOWN:
            return "白紙？", "#aaa"
        if not self.tilted(page):
            return "余白なし", "#ddd"
        crop, u = self.crop(page), self.dots(page)
        text = " ".join(f"{name}{crop[i] / u:.0f}" for name, i in (("上", 1), ("下", 3), ("左", 0), ("右", 2)))
        return (text, "#ddd") if page["level"] == SURE and not self.narrow(page) else (text + " ?", "#ffa94d")

    def settle(self):
        """そろえる幅が変わった後、選ぶページと表示を決め直す。手で変えた線はそのまま残す。"""
        self.refresh()
        for page in self.pages:
            self.choose(page)
        self.refresh()
        self.draw_view()

    def redo(self):
        self.settle()
        self.update_status()

    def on_same(self):
        self.redo()
        self.cv.focus_set()

    def read(self, var, low):
        """入力欄の数値。範囲の外か、数値でなければ None。"""
        try:
            value = float(var.get())
        except ValueError:
            return None
        return value if low <= value <= 50 else None

    def on_limit(self, *_):
        value = self.read(self.limit_text, 0.5)
        if value is not None and value != self.limit:
            self.limit = value
            self.redo()

    def on_keep(self, *_):
        value = self.read(self.keep_text, 0)
        if value is not None and value != self.keep:
            self.keep = value
            self.redo()

    def finish(self, job):
        super().finish(job)
        if "failed" not in job:   # そろえる幅は、全ページを調べ終えると決まる
            self.settle()

    def on_release(self, _):
        self.grab = None
        self.draw_view()

    def spread(self):
        """表示中のページの切る幅を、選んだページ全部に使う。"""
        if not self.ready():
            return
        page = self.pages[self.index]
        width = [v / self.dots(page) for v in self.crop(page)]
        chosen = [p for p in self.pages if p["on"] and p is not page]
        if not chosen:
            self.update_status("ほかに選んだページがありません")
            return
        for p in chosen:
            crop = [round(v * self.dots(p)) for v in width]
            for i in (0, 1):   # 小さいページでも、切り落としすぎてなくならないように
                crop[i] = max(0, min(crop[i], p["size"][i] - 20))
                crop[i + 2] = max(0, min(crop[i + 2], p["size"][i] - crop[i] - 20))
            p.update(crop=crop, touched=True, saved=False)
        over = sum(map(self.cuts_into, chosen))
        self.refresh()
        self.update_status(f"{len(chosen)}枚に同じ幅を使いました" + (f"。{over}枚で絵や文字にかかります" if over else ""))

    def reset_all(self):
        """手で変えた線を、全ページで自動の位置に戻す。"""
        for page in self.pages:
            if page["crop"]:
                page.update(crop=None, touched=False, saved=False, on=False)
        self.redo()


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
