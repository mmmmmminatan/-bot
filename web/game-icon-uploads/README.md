# ゲームアイコン画像のアップロード先

このフォルダに変換前の画像を置いてください。

## 対応形式
- PNG
- JPG / JPEG
- BMP
- TIFF

## 変換
リポジトリのルートで次を実行します。

```bash
python web/convert_game_icons.py
```

変換後のWebP画像は `web/game-icons/uploaded/` に出力されます。

## GitHub上で画像を追加する方法
1. `web/game-icon-uploads/` を開く
2. **Add file → Upload files** を選ぶ
3. 画像をアップロードして **Commit changes** を押す

元画像は変換スクリプトでは削除されません。
