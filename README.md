# CrossDarkrix APT Repository

CrossDarkrix が公開している脱獄 iOS 向けパッケージを、Sileo / Zebra からまとめて入れられるようにするための個人 APT リポジトリです。
パッケージの置き場を 1 か所に集めることで、利用する人がリポジトリの URL を 1 つ追加するだけで全部のパッケージとその更新を受け取れるようにします。
配布するパッケージの例として、AdGuard Home の rootless 版や goglances があります。

## 仕組み

`debs/` フォルダに入っている `.deb` ファイルが配布対象です。
`Packages` や `Packages.gz`、`Packages.bz2`、`Release`、`index.html` は、すべて `make_repo.py` が自動生成するファイルです。
これらのファイルを手で編集する必要はありません。
`make_repo.py` は Python の標準ライブラリだけで書かれているため、追加のインストールなしにどこでも動きます。
