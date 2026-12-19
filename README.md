# スワップマネージャー (xyz.enoki.swapmanager)

Ubuntu 向けの小さな GUI アプリ。現在のスワップを表示し、
**オフ / 500MB / 1GB / 2GB / 4GB（推奨）** から選んで `/swapfile` の容量を変更できます
（「オフ」ではスワップファイルを無効化し、ファイル自体も削除します）。

コマンドを打たずにスワップ容量を変えたい、という用途のためのものです。
画面は Web（HTML/CSS/JS）で作り、Qt WebEngine の独立ウィンドウで表示します
（PyQt6 WebEngine が無い環境では既定のブラウザで開きます）。
特権操作は pkexec 経由の小さなヘルパーだけに閉じ込めています。

- ライト / ダーク / 自動（システムに合わせる）のテーマ切り替えに対応（設定は `~/.config/swap-manager/settings.json` に保存）
- タッチ操作しやすい大きなボタン（タブレット向け）

## できること

- 現在のスワップを一覧表示（パス・種類・容量・使用量・使用率）
  - 種類は **スワップファイル / パーティション / zram** を判別します
  - 3 秒ごとに自動更新
  - 合計の使用率をリング表示し、メモリ（RAM）の容量と空きも表示します
- オフ / 500MB / 1GB / 2GB / 4GB から選んで適用（**スワップは 4GB が推奨**です。GUI でも「4GB（推奨）」と表示します）（容量は MiB/GiB 換算。
  例: 1GB = 1024 MiB）
- 「オフ」では `swapoff /swapfile` し、`/etc/fstab` の `/swapfile` 行を除去
  （変更前は `.bak` に保存）して、`/swapfile` ファイル自体も削除します
- 適用前に確認ダイアログを表示
- 適用は pkexec（polkit アクション `xyz.enoki.swapmanager.apply`）経由で
  管理者認証してから実行
- 容量適用時は `/etc/fstab` に `/swapfile none swap sw 0 0` の行を保証
  （再起動後も有効。変更前の fstab は `/etc/fstab.swap-manager.bak` に保存）

## できないこと（仕様）

- **パーティションスワップのリサイズはしません。**
  パーティションスワップしかなく `/swapfile` がない環境では、
  警告を表示して適用ボタンを無効にします（パーティション操作は
  失敗時の被害が大きく、このアプリの範囲外のため）。
- `/swapfile` 以外のスワップファイル、zram、パーティションは変更しません。
  「オフ」も `/swapfile` だけが対象で、パーティション／zram のみの環境では
  「オフ対象がない」旨を警告して何も無効化しません。
- 選べるのは上記 5 つ（オフ＋容量 4 つ）だけです（任意容量・任意パスは受け付けません。
  特権ヘルパーを汎用ツールにしないための制限です）。

## インストール

```sh
./build.sh
sudo apt install ./dist/swap-manager.deb
```

`dist/` と `*.deb` は `.gitignore` で git から除外しています。deb はリポジトリに含めず、`./build.sh` でその都度 `dist/swap-manager.deb` を生成してください。

依存パッケージ（`python3`, `python3-pyqt6.qtwebengine`, `pkexec`（または `policykit-1`）, `util-linux`）は
apt が自動で入れます。インストール時にスワップ設定は変更しません。

インストール後はアプリ一覧の「スワップマネージャー」から起動するか、
`swap-manager` コマンドで起動します。

## 使い方

1. 起動すると現在のスワップが表示されます。
2. 新しい容量（オフ / 500MB / 1GB / 2GB / 4GB）のボタンを押して選びます。迷ったら推奨の 4GB を選んでください。
   現在の `/swapfile` に近い容量が最初から選択されています
   （スワップが何もない場合は「オフ」が初期選択です）。
3. 「適用する」を押すと確認ダイアログが出ます。
4. 管理者認証（pkexec）を承認すると適用されます。
5. 完了すると結果（実行した手順）が表示され、一覧が更新されます。

## 適用時の動作（安全策）

ヘルパーは次の順で処理します。**新しいファイルを先に作り、
古いファイルを最後まで残す**ことで、失敗しても元に戻せるようにしています。

1. 事前チェック
   - 容量がホワイトリスト（0=オフ / 500MiB / 1024MiB / 2048MiB / 4096MiB）内か
   - パーティションスワップのみの環境ではないか
   - `/swapfile` がシンボリックリンク／ディレクトリではないか
   - `/swapfile.new` / `/swapfile.old` が残っていないか
   - tmpfs / overlay 等、スワップファイルを作れないファイルシステムでないか
     （btrfs の場合は NOCOW 設定 `chattr +C` を試みます）
   - スワップ使用量が空きメモリより多くないか
     （多いと `swapoff` でメモリ不足になるため中止します）
   - 空き容量が新しいスワップ容量分あるか
     （新旧を並べて作るため、旧容量分の相殺はしません）
2. `/swapfile.new` を作成（`fallocate`、使えない場合は `dd`）、
   `chmod 600`、`mkswap`
3. 有効なら `swapoff /swapfile`
4. 旧 `/swapfile` を `/swapfile.old` へ退避し、新ファイルを `/swapfile` へ置換
5. `swapon /swapfile`（失敗したら旧ファイルへ戻して再有効化を試みます）
6. `/etc/fstab` の `/swapfile` 行を保証（他の行は保持、変更前を `.bak` に保存）
7. 成功後に `/swapfile.old` を削除

どこで失敗しても、可能な限り元の状態へ復旧し、エラー内容を画面に表示します。

「オフ」の場合は、事前チェック（ホワイトリスト・パーティションのみでないか・
シンボリックリンクでないか・残骸がないか・スワップ使用量が空きメモリ以下か）の
あと、`swapoff /swapfile` → ファイルを退避 → `/etc/fstab` の行を除去
（変更前を `.bak` に保存）→ ファイル削除、の順で処理します。途中で失敗したら
fstab の内容・ファイル・有効状態を可能な限り元に戻します。空き容量や
ファイルシステム種別のチェックはオフでは行いません。

## 注意

- 適用中は一時的にスワップが無効になります。メモリを大量に使う作業中は
  避けてください。スワップ使用量が多い場合は安全のため中止します。
- 新旧ファイルを並べて作るため、適用には「新しい容量分」の空き容量が必要です。
- `fallocate` が使えないファイルシステムでは `dd` で作成するため、
  大きい容量では少し時間がかかります。
- btrfs ではスワップファイルに制約があります。NOCOW 設定を試みますが、
  環境によっては失敗する場合があります。その場合は元の状態のまま終了します。
- アンインストールしても、作成した `/swapfile` と fstab の行は残ります
  （スワップ自体はそのまま使えます）。

## 開発

```sh
./run.sh              # GUI 起動（適用時は pkexec でローカルヘルパーを実行）
./run.sh --dry-run    # 適用しても計画表示のみで、何も変更しない
./run.sh --browser    # 専用ウィンドウではなく既定のブラウザで開く
./run.sh --server-only --dry-run   # サーバーだけ起動して URL を表示（画面の開発用）
python3 swap_manager.py --check   # GUI なしで現在の状態を JSON 表示
python3 swap_helper.py --size-mib 1024 --dry-run   # ヘルパーの計画表示
python3 swap_helper.py --size-mib 0 --dry-run      # オフの計画表示
python3 -m unittest discover -s tests -v           # テスト（実スワップには触れない）
./build.sh            # dist/swap-manager.deb を生成
```

テストはモック（コマンド実行の差し替え）と一時ディレクトリだけで行い、
実機のスワップ・`/etc/fstab` には一切触れません。

### ファイル構成

| ファイル | 役割 |
| --- | --- |
| `swap_manager.py` | アプリ本体（非特権）。127.0.0.1 限定・トークン付きの小さな HTTP サーバーで `web/` を配信し、Qt WebEngine のウィンドウで表示 |
| `web/index.html`, `web/app.css`, `web/app.js` | 画面（ライト／ダークテーマ対応） |
| `web/icon.svg` | 画面用アイコン（`packaging/` のアイコンと同じ） |
| `swap_helper.py` | 特権ヘルパー（pkexec 経由、容量ホワイトリスト・固定パス） |
| `swap_common.py` | 共通ロジック（`/proc/swaps` 解析・状態判定・整形） |
| `packaging/xyz.enoki.swapmanager.desktop` | デスクトップエントリ |
| `packaging/xyz.enoki.swapmanager.policy` | polkit ポリシー |
| `packaging/xyz.enoki.swapmanager.svg` | アイコン |
| `packaging/xyz.enoki.swapmanager.metainfo.xml` | AppStream メタ情報 |
| `build.sh` | `.deb` 生成（ENOKIOSK と同じ形式） |
| `run.sh` | 開発用ランチャー |
| `tests/test_swap.py` | ユニットテスト（モックのみ） |

deb インストール時の配置:

- `/usr/bin/swap-manager` … GUI ランチャー
- `/usr/lib/swap-manager/swap_manager.py`, `swap_common.py`
- `/usr/share/swap-manager/web/` … 画面（HTML/CSS/JS・アイコン）
- `/usr/lib/swap-manager/swap-helper` … 特権ヘルパー（polkit がこのパスを許可）
- `/usr/share/applications/xyz.enoki.swapmanager.desktop`
- `/usr/share/polkit-1/actions/xyz.enoki.swapmanager.policy`

## 仕様意図メモ

- 容量の選択肢は 500MB / 1GB / 2GB / 4GB の 4 つに固定（2026-12-19 の要望）。
  同日に「オフ（0）」も追加（swapoff＋fstab 行除去＋ファイル削除）。
- 2026-12-19 に画面を Tkinter から Web（Qt WebEngine）へ刷新し、ライト／ダーク
  テーマ切り替えと新しいアイコンを追加（他の自作アプリと同じ構成）。
- アプリ名「スワップマネージャー」、アプリ ID `xyz.enoki.swapmanager`、
  対象は Ubuntu。
- 特権ヘルパーは「固定パス `/swapfile` をホワイトリスト容量で作り直す／オフにする」
  ことしかできない形にし、GUI 側が侵害されても被害範囲を限定しています。
- パーティションスワップは警告のみで触らない、が明示仕様です。
