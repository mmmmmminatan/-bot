# ゲームアイコン画像のアップロード先

このフォルダにゲームアイコン画像を追加できます。**枚数制限はありません。**

## 対応形式
- PNG
- JPG / JPEG
- BMP
- TIFF

## 既存ゲームのアイコンを差し替える方法

画像ファイル名を、差し替えたいゲームのIDにしてアップロードしてください。拡張子はそのままで構いません。

| ファイル名（例） | 差し替わるゲーム |
|---|---|
| `blackjack.png` / `bj2枚.png` | BLACKJACK |
| `crazy_time.png` / `crazytime.png` | CRAZY TIME |
| `treasure_hunter.png` / `th.png` | TREASURE HUNT |
| `coin_flip.png` | COIN FLIP |
| `highlow.png` | HIGHLOW |
| `poker.png` | POKER |
| `chicken_classic_road.png` | CHICKEN CLASSIC ROAD |
| `chicken_road.png` | CHICKEN ROAD |
| `cheegyu_slot.png` | CHEEGYU SLOT |
| `excavation.png` | EXCAVATION |
| `mine.png` | MINE |
| `plinko.png` | PLINKO |
| `roulette.png` | ROULETTE |

既存ゲームIDと同じ名前の画像は、そのゲームのアイコンを置き換えます。同じゲームのカードが複数箇所にある場合もすべて更新されます。

## 新しい画像を追加する方法

既存ゲームIDと一致しない名前の画像は、トップページの「その他」に追加カードとして表示されます。

## 反映方法
1. `web/game-icon-uploads/` に画像を追加し、GitHub の `main` にコミット
2. Railway が新しいコミットをデプロイ
3. 起動時に画像が WebP に変換され、ファイル名に対応するゲームへ反映

既存のUUID形式のファイル名はゲームを特定できないため、差し替えたいゲームIDのファイル名に変更してください。元画像の中身は変更されません。

## 手動変換
必要な場合はリポジトリのルートで次を実行します。

```bash
python web/convert_game_icons.py
```

変換後のWebPは `web/game-icons/uploaded/` に保存されます。元画像は削除されません。
