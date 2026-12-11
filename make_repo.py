#!/usr/bin/env python3
"""make_repo.py -- 個人 APT リポジトリ (Sileo / Zebra 用) のメタデータ生成。

debs/ に置かれた *.deb を走査し、各 deb の control を抽出して
Packages / Packages.gz / Packages.bz2 / Release / index.html と、
パッケージごとの紹介ページ packages/<package-id>.html を生成する。
紹介ページは control 情報から自動生成され、Packages の Depiction
フィールドにも自動で入るので、Sileo / Zebra の中でも表示される。
deb 内にアイコン PNG があれば icons/<package-id>.png へ自動で取り出して
一覧と紹介ページの名前の横に表示し、Packages の Icon にも URL が入る。
アイコンが無いパッケージは icons/<package-id>.png を手置きすれば使われる。
Python 標準ライブラリのみで動作する (Python 3.9 以降)。

紹介文を足したい場合は、同じフォルダに descriptions.json を置く:
  {"com.example.pkg": "長めの紹介文",
   "com.example.other": {"description": "紹介文",
                         "homepage": "https://example.com/"}}
書かれていないパッケージは control の Description がそのまま使われる。

使い方: このファイルのあるフォルダで `python3 make_repo.py` を実行するだけ。
GitHub Actions からも同じコマンドで実行される。
"""

import bz2
import email.utils
import functools
import gzip
import hashlib
import html
import io
import json
import lzma
import os
import re
import tarfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DEBS_DIR = os.path.join(ROOT, "debs")
PAGES_DIR = os.path.join(ROOT, "packages")
ICONS_DIR = os.path.join(ROOT, "icons")
DESCRIPTIONS_PATH = os.path.join(ROOT, "descriptions.json")

# 公開時のリポジトリ URL (index.html の案内文用。実際の URL に合わせて変更する)
REPO_URL = "https://crossdarkrix.github.io/apt-repo/"

ORIGIN = "CrossDarkrix"
LABEL = "CrossDarkrix"
SUITE = "stable"
CODENAME = "stable"
ARCHITECTURES = "iphoneos-arm64 iphoneos-arm64e iphoneos-arm"
COMPONENTS = "main"
DESCRIPTION = "CrossDarkrix personal APT repository for jailbroken iOS"


# ---------------------------------------------------------------------------
# ar アーカイブ読み取り (deb の外側の形式)
# ---------------------------------------------------------------------------

def read_ar(data):
    """ar アーカイブを {メンバ名: bytes} の dict で返す。"""
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("ar アーカイブではありません")
    members = {}
    long_names = b""
    off = 8
    total = len(data)
    while off + 60 <= total:
        header = data[off:off + 60]
        if header[58:60] != b"`\n":
            break
        name = header[0:16].decode("ascii", "replace").strip()
        size_text = header[48:58].decode("ascii", "replace").strip()
        size = int(size_text) if size_text else 0
        body = data[off + 60:off + 60 + size]
        if name == "//":
            # GNU 形式のロングネームテーブル
            long_names = body
        elif name.startswith("#1/"):
            # BSD 形式: 本体の先頭がファイル名
            nlen = int(name[3:])
            real = body[:nlen].decode("utf-8", "replace")
            members[real.rstrip("/")] = body[nlen:]
        elif name.startswith("/") and name[1:].isdigit():
            # GNU 形式: ロングネームテーブルへのオフセット
            idx = int(name[1:])
            end = long_names.find(b"\n", idx)
            if end < 0:
                end = len(long_names)
            real = long_names[idx:end].decode("utf-8", "replace")
            members[real.rstrip("/")] = body
        elif name in ("/", "__.SYMDEF", "__.SYMDEF SORTED"):
            pass  # シンボルテーブルは読み飛ばす
        else:
            members[name.rstrip("/")] = body
        off += 60 + size + (size % 2)
    return members


def _tar_member(members, prefix):
    """ar メンバから <prefix>.tar.* を (bytes, tarfile モード) で返す。"""
    for name, body in members.items():
        base = name.split("/")[-1]
        if base == prefix + ".tar":
            return body, "r:"
        if base.startswith(prefix + ".tar."):
            ext = base.rsplit(".", 1)[-1]
            modes = {"gz": "r:gz", "xz": "r:xz", "bz2": "r:bz2"}
            if ext == "lzma":
                # 旧式 LZMA1 (.lzma) は tarfile が直接読めないので
                # 先に展開して素の tar として返す
                return lzma.decompress(body, format=lzma.FORMAT_ALONE), "r:"
            if ext not in modes:
                raise ValueError("未対応の {} 形式です: {}".format(prefix, base))
            return body, modes[ext]
    return None, None


def deb_control(deb_bytes):
    """deb バイト列から control ファイルのテキストを取り出す。"""
    members = read_ar(deb_bytes)
    tar_bytes, tar_mode = _tar_member(members, "control")
    if tar_bytes is None:
        raise ValueError("control.tar が見つかりません")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode=tar_mode) as tf:
        for member in tf.getmembers():
            if member.name.split("/")[-1] == "control" and member.isfile():
                fobj = tf.extractfile(member)
                if fobj is not None:
                    return fobj.read().decode("utf-8")
    raise ValueError("control ファイルが見つかりません")


def deb_icon_png(deb_bytes, icon_field):
    """deb の中からアイコン PNG を取り出す。無ければ None。

    優先順位: control の Icon: file:///path が指すファイル →
    ペイロード内のアイコンらしい PNG (名前とサイズで判定)。
    """
    members = read_ar(deb_bytes)
    tar_bytes, tar_mode = _tar_member(members, "data")
    if tar_bytes is None:
        return None
    wanted = None
    if icon_field and icon_field.startswith("file://"):
        wanted = icon_field[len("file://"):].lstrip("/")
    candidates = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode=tar_mode) as tf:
        for member in tf.getmembers():
            if not member.isfile() or member.size > 1024 * 1024:
                continue
            path = member.name.lstrip("./")
            if wanted and path == wanted:
                fobj = tf.extractfile(member)
                if fobj is not None:
                    data = fobj.read()
                    if data.startswith(b"\x89PNG"):
                        return data
                return None
            base = path.rsplit("/", 1)[-1].lower()
            if base.endswith(".png") and ("icon" in base or
                                          "/icons/" in path or
                                          "preferencebundles" in path.lower()):
                candidates.append(member)
        if not candidates:
            return None
        # 一番大きい PNG を採用 (小さいサムネイルより表示が綺麗)
        best = max(candidates, key=lambda m: m.size)
        fobj = tf.extractfile(best)
        if fobj is None:
            return None
        data = fobj.read()
        return data if data.startswith(b"\x89PNG") else None


# ---------------------------------------------------------------------------
# Debian control スタンザの読み書き
# ---------------------------------------------------------------------------

def parse_control(text):
    """control テキストを [(フィールド名, 値), ...] に分解する。

    継続行 (空白で始まる行) は直前のフィールドの値に改行付きで連結する。
    """
    fields = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            continue
        if line[0] in (" ", "\t") and fields:
            name, value = fields[-1]
            fields[-1] = (name, value + "\n" + line)
        elif ":" in line:
            name, value = line.split(":", 1)
            fields.append((name.strip(), value.strip()))
    return fields


def format_stanza(fields):
    """[(フィールド名, 値), ...] をスタンザ文字列にする。"""
    lines = []
    for name, value in fields:
        parts = value.split("\n")
        lines.append(name + ": " + parts[0])
        for extra in parts[1:]:
            lines.append(extra if extra[:1] in (" ", "\t") else " " + extra)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Debian バージョン比較 (dpkg の verrevcmp 相当)
# ---------------------------------------------------------------------------

def _char_order(ch):
    if ch == "~":
        return -1
    if ch.isdigit():
        return 0
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _verrevcmp(a, b):
    i, j = 0, 0
    la, lb = len(a), len(b)
    while i < la or j < lb:
        while (i < la and not a[i].isdigit()) or (j < lb and not b[j].isdigit()):
            ca = _char_order(a[i]) if i < la else 0
            cb = _char_order(b[j]) if j < lb else 0
            if ca != cb:
                return -1 if ca < cb else 1
            i += 1
            j += 1
        while i < la and a[i] == "0":
            i += 1
        while j < lb and b[j] == "0":
            j += 1
        first_diff = 0
        while i < la and j < lb and a[i].isdigit() and b[j].isdigit():
            if first_diff == 0:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < la and a[i].isdigit():
            return 1
        if j < lb and b[j].isdigit():
            return -1
        if first_diff:
            return -1 if first_diff < 0 else 1
    return 0


def debvercmp(a, b):
    """Debian バージョン文字列同士を比較する (-1 / 0 / 1)。"""
    def split_ver(v):
        epoch = 0
        if ":" in v:
            head, v = v.split(":", 1)
            if head.isdigit():
                epoch = int(head)
        if "-" in v:
            upstream, revision = v.rsplit("-", 1)
        else:
            upstream, revision = v, "0"
        return epoch, upstream, revision

    ea, ua, ra = split_ver(a)
    eb, ub, rb = split_ver(b)
    if ea != eb:
        return -1 if ea < eb else 1
    cmp_up = _verrevcmp(ua, ub)
    if cmp_up:
        return cmp_up
    return _verrevcmp(ra, rb)


# ---------------------------------------------------------------------------
# メタデータ生成
# ---------------------------------------------------------------------------

def collect_stanzas():
    """debs/ の全 deb から Packages 用スタンザ情報を集める。

    戻り値: [(Package, Version, fields, 表示用 dict), ...]
    (Package 名 → バージョン順にソート済み)
    """
    stanzas = []
    if not os.path.isdir(DEBS_DIR):
        return stanzas
    for fname in sorted(os.listdir(DEBS_DIR)):
        if not fname.endswith(".deb"):
            continue
        path = os.path.join(DEBS_DIR, fname)
        with open(path, "rb") as fobj:
            data = fobj.read()
        fields = parse_control(deb_control(data))
        info = {}
        for key, value in fields:
            info[key.lower()] = value
        # ハッシュ系フィールドは付け直すので元にあれば除く
        drop = ("filename", "size", "md5sum", "sha1", "sha256")
        fields = [(k, v) for k, v in fields if k.lower() not in drop]
        # 紹介ページ (packages/<id>.html) を Depiction として自動で付ける。
        # control に既に Depiction がある場合はそちらを尊重する。
        if "depiction" not in info and info.get("package"):
            depiction = REPO_URL + "packages/" + info["package"] + ".html"
            fields.append(("Depiction", depiction))
            info["depiction"] = depiction
        # アイコン: deb 内の PNG を icons/<package-id>.png へ取り出して
        # 一覧と紹介ページに表示する。手置きの icons/<id>.png も使う。
        pkg = info.get("package", "")
        icon_field = info.get("icon", "")
        if icon_field.startswith(("http://", "https://")):
            info["icon_url"] = icon_field
        elif pkg:
            try:
                png = deb_icon_png(data, icon_field)
            except Exception:
                # アイコンは飾りなので、読めない deb があっても
                # メタデータ生成全体は止めない
                png = None
            icon_rel = "icons/" + pkg + ".png"
            icon_path = os.path.join(ROOT, icon_rel)
            if png is not None:
                os.makedirs(ICONS_DIR, exist_ok=True)
                old = None
                if os.path.isfile(icon_path):
                    with open(icon_path, "rb") as fobj:
                        old = fobj.read()
                if old != png:
                    with open(icon_path, "wb") as fobj:
                        fobj.write(png)
            if os.path.isfile(icon_path):
                info["icon_file"] = icon_rel
                icon_url = REPO_URL + icon_rel
                fields = [(k, icon_url if k.lower() == "icon" else v)
                          for k, v in fields]
                if "icon" not in info:
                    fields.append(("Icon", icon_url))
                info["icon"] = icon_url
        fields.append(("Filename", "debs/" + fname))
        fields.append(("Size", str(len(data))))
        fields.append(("MD5sum", hashlib.md5(data).hexdigest()))
        fields.append(("SHA1", hashlib.sha1(data).hexdigest()))
        fields.append(("SHA256", hashlib.sha256(data).hexdigest()))
        info["filename"] = "debs/" + fname
        info["size"] = str(len(data))
        stanzas.append((info.get("package", ""), info.get("version", ""),
                        fields, info))

    def cmp_stanza(x, y):
        if x[0] != y[0]:
            return -1 if x[0] < y[0] else 1
        return debvercmp(x[1], y[1])

    stanzas.sort(key=functools.cmp_to_key(cmp_stanza))
    return stanzas


def gzip_deterministic(data):
    """mtime を 0 に固定した gzip バイト列を返す (再実行で同一出力)。"""
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out,
                       compresslevel=9, mtime=0) as gz:
        gz.write(data)
    return out.getvalue()


def build_release(file_blobs):
    """Release ファイルのテキストを組み立てる。

    file_blobs: [(ファイル名, bytes), ...]
    """
    lines = [
        "Origin: " + ORIGIN,
        "Label: " + LABEL,
        "Suite: " + SUITE,
        "Codename: " + CODENAME,
        "Date: " + email.utils.formatdate(time.time(), usegmt=True),
        "Architectures: " + ARCHITECTURES,
        "Components: " + COMPONENTS,
        "Description: " + DESCRIPTION,
    ]
    for algo, hashfn in (("MD5Sum", hashlib.md5),
                         ("SHA1", hashlib.sha1),
                         ("SHA256", hashlib.sha256)):
        lines.append(algo + ":")
        for name, blob in file_blobs:
            lines.append(" %s %8d %s" % (hashfn(blob).hexdigest(),
                                         len(blob), name))
    return "\n".join(lines) + "\n"


def build_index_html(stanzas):
    """簡素なリポジトリ紹介ページ (UTF-8) を組み立てる。"""
    # Architecture 値と脱獄タイプの対応 (roothide と rootless は中身が
    # 同じでアーキテクチャだけが違うため、併記して見分けられるようにする)
    arch_labels = {
        "iphoneos-arm64": "rootless",
        "iphoneos-arm64e": "roothide",
        "iphoneos-arm": "rootful",
    }
    rows = []
    for _pkg, _ver, _fields, info in stanzas:
        name = info.get("name") or info.get("package", "")
        desc = info.get("description", "").split("\n")[0]
        arch = info.get("architecture", "")
        arch_text = arch
        if arch in arch_labels:
            arch_text = "{} ({})".format(arch, arch_labels[arch])
        try:
            size_text = "{:,}".format(int(info.get("size", "0")))
        except ValueError:
            size_text = info.get("size", "")
        page = "packages/" + info.get("package", "") + ".html"
        icon_src = info.get("icon_file") or info.get("icon_url", "")
        icon_img = ""
        if icon_src:
            icon_img = ('<img src="{}" width="24" height="24" alt="" '
                        'style="vertical-align: middle; margin-right: 0.4em">'
                        .format(html.escape(icon_src, quote=True)))
        rows.append(
            '<tr><td><a href="{}">{}</a></td><td>{}{}</td><td>{}</td>'
            "<td>{}</td><td>{}</td><td>{}</td></tr>".format(
                html.escape(page, quote=True),
                html.escape(info.get("package", "")),
                icon_img,
                html.escape(name),
                html.escape(info.get("version", "")),
                html.escape(arch_text),
                html.escape(size_text),
                html.escape(desc),
            ))
    sileo_link = "sileo://source/" + REPO_URL
    zebra_link = "zbra://sources/add/" + REPO_URL
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CrossDarkrix APT Repository</title>
<style>
body {{ font-family: sans-serif; margin: 2em auto; max-width: 44em;
       padding: 0 1em; line-height: 1.7; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #999; padding: 0.3em 0.6em;
          text-align: left; font-size: 0.9em; }}
code {{ background: #eee; padding: 0.1em 0.4em; }}
</style>
</head>
<body>
<h1>CrossDarkrix APT Repository</h1>
<p>An APT repository of packages for jailbroken iOS, published by
CrossDarkrix (for Sileo / Zebra).</p>
<h2>How to add this repository</h2>
<p>Add the following URL as a source in Sileo or Zebra.</p>
<p><code>{url}</code></p>
<p><a href="{sileo}">Add in Sileo</a> /
<a href="{zebra}">Add in Zebra</a></p>
<p>This repository is published unsigned (no Release.gpg).</p>
<h2>Packages</h2>
<table>
<tr><th>Package</th><th>Name</th><th>Version</th><th>Architecture</th>
<th>Size</th><th>Description</th></tr>
{rows}
</table>
</body>
</html>
""".format(url=html.escape(REPO_URL),
           sileo=html.escape(sileo_link, quote=True),
           zebra=html.escape(zebra_link, quote=True),
           rows="\n".join(rows))


def load_descriptions():
    """descriptions.json (任意) を {package-id: {"description":..., 
    "homepage":...}} に正規化して返す。無ければ空 dict。"""
    if not os.path.isfile(DESCRIPTIONS_PATH):
        return {}
    with open(DESCRIPTIONS_PATH, "r", encoding="utf-8") as fobj:
        raw = json.load(fobj)
    out = {}
    for pkg, value in raw.items():
        if isinstance(value, str):
            out[pkg] = {"description": value}
        elif isinstance(value, dict):
            out[pkg] = value
    return out


def description_paragraphs(text):
    """Debian Description (継続行形式) を段落リストにする。"""
    lines = []
    for line in text.split("\n"):
        line = line.strip()
        lines.append("" if line == "." else line)
    paragraphs = []
    current = []
    for line in lines:
        if line:
            current.append(line)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return paragraphs


ARCH_LABELS = {
    "iphoneos-arm64": "rootless",
    "iphoneos-arm64e": "roothide",
    "iphoneos-arm": "rootful",
}

PAGE_CSS = """body { font-family: sans-serif; margin: 2em auto; max-width: 44em;
       padding: 0 1em; line-height: 1.7; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #999; padding: 0.3em 0.6em;
         text-align: left; font-size: 0.9em; }
code { background: #eee; padding: 0.1em 0.4em; }
.meta { color: #555; font-size: 0.9em; }"""


def build_package_page(pkg, entries, extra):
    """1パッケージ分の紹介ページ HTML を組み立てる。

    entries: そのパッケージの stanza info dict のリスト
             (バージョン昇順。表示は新しい順に反転する)
    extra:   descriptions.json の該当エントリ (無ければ {})
    """
    latest = entries[-1]
    name = latest.get("name") or pkg
    # 紹介ページは全形式共通なので、名前末尾の (rootless) 等は外す
    # (一覧ページの行は deb ごとなのでそちらは残す)
    name = re.sub(r"\s*\((rootless|roothide|rootful)\)\s*$", "",
                  name, flags=re.IGNORECASE)
    author = latest.get("author") or latest.get("maintainer", "")
    section = latest.get("section", "")
    homepage = extra.get("homepage") or latest.get("homepage", "")

    body = []
    icon_src = latest.get("icon_file") or latest.get("icon_url", "")
    if icon_src and not icon_src.startswith(("http://", "https://")):
        icon_src = "../" + icon_src
    icon_img = ""
    if icon_src:
        icon_img = ('<img src="{}" width="48" height="48" alt="" '
                    'style="vertical-align: middle; margin-right: 0.4em">'
                    .format(html.escape(icon_src, quote=True)))
    body.append("<h1>{}{}</h1>".format(icon_img, html.escape(name)))
    meta = [html.escape(pkg)]
    if author:
        meta.append("by " + html.escape(author))
    if section:
        meta.append(html.escape(section))
    body.append('<p class="meta">{}</p>'.format(" · ".join(meta)))

    if extra.get("description"):
        for para in extra["description"].split("\n\n"):
            body.append("<p>{}</p>".format(
                html.escape(para.strip()).replace("\n", "<br>")))
    else:
        for para in description_paragraphs(latest.get("description", "")):
            body.append("<p>{}</p>".format(html.escape(para)))

    if homepage:
        body.append('<p><a href="{}">{}</a></p>'.format(
            html.escape(homepage, quote=True), html.escape(homepage)))

    rows = []
    for info in reversed(entries):
        arch = info.get("architecture", "")
        arch_text = arch
        if arch in ARCH_LABELS:
            arch_text = "{} ({})".format(arch, ARCH_LABELS[arch])
        try:
            size_text = "{:,}".format(int(info.get("size", "0")))
        except ValueError:
            size_text = info.get("size", "")
        rows.append(
            '<tr><td>{}</td><td>{}</td><td>{}</td>'
            '<td><a href="../{}">.deb</a></td></tr>'.format(
                html.escape(info.get("version", "")),
                html.escape(arch_text),
                html.escape(size_text),
                html.escape(info.get("filename", ""), quote=True),
            ))
    body.append("<h2>Versions</h2>")
    body.append(
        "<table>\n<tr><th>Version</th><th>Architecture</th>"
        "<th>Size</th><th>Download</th></tr>\n{}\n</table>".format(
            "\n".join(rows)))

    if latest.get("depends"):
        body.append('<p class="meta">Depends: {}</p>'.format(
            html.escape(latest["depends"])))

    sileo_link = "sileo://source/" + REPO_URL
    zebra_link = "zbra://sources/add/" + REPO_URL
    body.append(
        '<p>Add this repository: <code>{}</code><br>'
        '<a href="{}">Add in Sileo</a> / <a href="{}">Add in Zebra</a></p>'
        .format(html.escape(REPO_URL),
                html.escape(sileo_link, quote=True),
                html.escape(zebra_link, quote=True)))
    body.append('<p><a href="../index.html">All packages</a></p>')

    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} - CrossDarkrix APT Repository</title>
<style>
{css}
</style>
</head>
<body>
{body}
</body>
</html>
""".format(title=html.escape(name), css=PAGE_CSS, body="\n".join(body))


def write_package_pages(stanzas, descriptions):
    """packages/<package-id>.html を全パッケージ分生成し、
    無くなったパッケージの古いページを掃除する。生成数を返す。"""
    by_pkg = {}
    for pkg, _ver, _fields, info in stanzas:
        if pkg:
            by_pkg.setdefault(pkg, []).append(info)
    os.makedirs(PAGES_DIR, exist_ok=True)
    written = set()
    for pkg, entries in by_pkg.items():
        page = build_package_page(pkg, entries, descriptions.get(pkg, {}))
        fname = pkg + ".html"
        with open(os.path.join(PAGES_DIR, fname), "w",
                  encoding="utf-8") as fobj:
            fobj.write(page)
        written.add(fname)
    for fname in os.listdir(PAGES_DIR):
        if fname.endswith(".html") and fname not in written:
            os.remove(os.path.join(PAGES_DIR, fname))
    return len(written)


def main():
    stanzas = collect_stanzas()
    packages_text = "".join(format_stanza(s[2]) + "\n" for s in stanzas)
    packages = packages_text.encode("utf-8")
    packages_gz = gzip_deterministic(packages)
    packages_bz2 = bz2.compress(packages, compresslevel=9)

    outputs = [
        ("Packages", packages),
        ("Packages.gz", packages_gz),
        ("Packages.bz2", packages_bz2),
    ]
    release = build_release(outputs).encode("utf-8")
    outputs.append(("Release", release))
    outputs.append(("index.html",
                    build_index_html(stanzas).encode("utf-8")))

    for name, blob in outputs:
        with open(os.path.join(ROOT, name), "wb") as fobj:
            fobj.write(blob)
        print("WROTE {} ({} bytes)".format(name, len(blob)))
    pages = write_package_pages(stanzas, load_descriptions())
    print("WROTE packages/*.html ({} pages)".format(pages))
    print("PACKAGES: {}".format(len(stanzas)))
    for pkg, ver, _fields, _info in stanzas:
        print("  {} {}".format(pkg, ver))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
