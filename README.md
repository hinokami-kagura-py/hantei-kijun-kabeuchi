# hantei-kijun-kabeuchi

自分自身の「判断基準」を、AIとの壁打ち会話を通じて掘り下げ・蓄積していく [Claude Code](https://claude.com/claude-code) 用スキル。

A Claude Code skill that interviews you about your own decisions — work, tech, people, career, money, life — and distills the *why* into a persistent, evolving personal "Decision OS" markdown file, tagged by domain, confidence tier (stated / strongly inferred / hypothesis), and boundary conditions.

## これは何か

単なる意見や結論のメモ取りではなく、

- 何を良い／悪いと判断するか
- 判断するとき何を優先するか
- どの条件で判断を変えるか（境界条件）
- 何を絶対に避けるか
- 過去の成功・失敗からどんなルールを得たか

を対話で掘り下げ、「本人が明言したこと」「会話から強く推測できること」「AIの仮説（未確認）」を明確に分けて蓄積する。目的は知識の保存ではなく、「この人ならどう判断するか」を再現できる Decision Model を作ること。

設計思想の全文は [references/original-prompt.md](references/original-prompt.md) にある。

## インストール

このディレクトリを `~/.claude/skills/hantei-kijun-kabeuchi/` に配置する（または git clone する）。

```bash
git clone https://github.com/<your-account>/hantei-kijun-kabeuchi.git ~/.claude/skills/hantei-kijun-kabeuchi
```

Claude Code が自動的にスキルとして認識する。

## 使い方

会話の中で「**判断基準を壁打ちして**」と話しかけると、インタビューが始まる。

- 「**判断OSを更新して**」… 蓄積した判断基準を分野別に整理・統合し、矛盾や変化を洗い出す
- 「**仮想ケースでテストして**」… 蓄積した判断基準から仮想ケースを作り、予測と実際の回答を突き合わせて精度を検証する
- 「**カバレッジを確認して**」… `scripts/coverage.py` で分野ごとの蓄積状況（件数・明言度の内訳・平均確信度）を集計する

## データの保存場所

判断基準は Claude Code の対話ログとは別に、専用のフォルダにMarkdownとして永続化される。

- デフォルト: `~/判断基準壁打ち/output/`
- カスタマイズしたい場合は環境変数 `HANTEI_KIJUN_DIR` を設定する（例: `~/decision-os`）

```
<永続フォルダ>/
├── 判断OS.md        # 統合済みの最新版 Decision Model（正）
└── logs/
    └── YYYY-MM-DD.md # セッションごとの生ログ
```

このデータはこのリポジトリには含まれない（個人の判断基準なので、公開リポジトリに残さないよう `.gitignore` している）。

## カバレッジ集計スクリプト単体での利用

`scripts/coverage.py` は `判断OS.md` を分野別に集計するツールで、スキル本体がなくても単体で動く。

```bash
python scripts/coverage.py            # テキストで集計結果を表示
python scripts/coverage.py --html     # <永続フォルダ>/カバレッジ.html にダッシュボードも生成
python scripts/coverage.py --dir <path>   # 判断OS.mdがあるディレクトリを明示指定
```

分野の一覧は `判断OS.md` 内の「## 分野一覧」セクションから動的に読み込む。見つからない場合はデフォルトの6分野（仕事・キャリア／人間関係／お金／健康・生活／技術・ツール／生き方・価値観）にフォールバックする。この行は自分の状況に合わせて自由に書き換えてよい。

## おまけ: token-queue

`token-queue/` には、週間トークン枠が余りそうなときだけ低優先度の指示を `claude -p` でまとめて流すキュー（`tq`）が入っている。詳しくは [token-queue/README.md](token-queue/README.md)。

## ライセンス

[MIT](LICENSE)
