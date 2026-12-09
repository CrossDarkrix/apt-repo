#!/usr/bin/env python3
"""make_repo.py -- 個人 APT リポジトリ (Sileo / Zebra 用) のメタデータ生成。

debs/ に置かれた *.deb を走査し、各 deb の control を抽出して
Packages / Packages.gz / Packages.bz2 / Release / index.html を生成する。
Python 標準ライブラリのみで動作する (Python 3.9 以降)。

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
import os
import tarfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
DEBS_DIR = os.path.join(ROOT, "debs")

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


def deb_control(deb_bytes):
    """deb バイト列から control ファイルのテキストを取り出す。"""
    members = read_ar(deb_bytes)
    tar_bytes = None
    tar_mode = None
    for name, body in members.items():
        base = name.split("/")[-1]
        if base == "control.tar":
            tar_bytes, tar_mode = body, "r:"
            break
        if base.startswith("control.tar."):
            ext = base.rsplit(".", 1)[-1]
            modes = {"gz": "r:gz", "xz": "r:xz", "bz2": "r:bz2"}
            if ext not in modes:
                raise ValueError("未対応の control.tar 形式です: " + base)
            tar_bytes, tar_mode = body, modes[ext]
            break
    if tar_bytes is None:
        raise ValueError("control.tar が見つかりません")
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode=tar_mode) as tf:
        for member in tf.getmembers():
            if member.name.split("/")[-1] == "control" and member.isfile():
                fobj = tf.extractfile(member)
                if fobj is not None:
                    return fobj.read().decode("utf-8")
    raise ValueError("control ファイルが見つかりません")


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
        rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td>"
            "<td>{}</td><td>{}</td></tr>".format(
                html.escape(info.get("package", "")),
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
    print("PACKAGES: {}".format(len(stanzas)))
    for pkg, ver, _fields, _info in stanzas:
        print("  {} {}".format(pkg, ver))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
