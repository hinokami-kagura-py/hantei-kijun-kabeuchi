# tq — 週間トークン枠を余らせないための低優先度キュー

急ぎではない指示（リファクタ、テスト追加、ドキュメント整備、調査…）をキューに積んでおき、
**週の枠が余りそうなときだけ** `claude -p` で自動的にまとめて流す仕組み。
さらに、**外部AIに渡してよい指示は Gemini / Muse など他のエージェントへ自動で回し**、Claude の枠を使わない。
Python 標準ライブラリのみ。

## 振り分け（外部エージェント / Claude）

次の3条件を**すべて**満たす指示だけを外部エージェントに渡す。迷ったら Claude 側に残す。

1. Computer Use（画面操作）を使わない
2. ローカルPCの操作（ファイル・コマンド・手元のリポジトリやアプリ）を含まない＝テキストだけで完結する
3. 外部AIに学習されてもよい（機密・社内情報・個人情報・認証情報・私的な内容を含まない）

判定の順序:

| 段階 | 内容 |
|---|---|
| 明示指定 | `--external` / `--claude`（`/tq-add` では Claude 自身が判定してこれを付ける） |
| `--cwd` 指定 | ローカル作業とみなして Claude |
| キーワード | 「ファイル」「コミット」「.py」「クリック」「社外秘」「個人情報」「家族」…に当たれば Claude |
| LLM判定 | 上を通過したものだけ `claude -p --model haiku`（ツールなし）で3条件を判定。失敗時は Claude |

- 外部行きのタスクは Claude の枠と無関係なので、**次の tick ですぐ**渡す（エージェントごとに1日の上限あり）。
- 外部エージェントは**空の一時ディレクトリ**で実行するので、手元のファイルには触れない。
- 結果は `~/.claude/token-queue/results/<id>.md`、`tq show <id>` でも見られる。
- 失敗したら別のエージェントで再試行し、`external_max_attempts`（既定2）回失敗するか使えるエージェントが尽きたら、Claude 側のキューに回す。
- 判定だけ試す: `tq classify "指示"`／後から変える: `tq route <id> external|claude`
- 判定方式は `tq config classifier claude|rules|off`（`rules` は Claude 枠を使わないが、条件3はキーワードでしか見られない）。

### エージェントの設定

`tq config agents '<JSON>'` で設定する。`{prompt}` が指示文に置き換わる。上から順に、有効かつ当日上限未満のものを使う。

```json
[
  {"name": "gemini", "enabled": true,  "command": ["gemini", "-p", "{prompt}"], "daily_limit": 50, "timeout_sec": 900},
  {"name": "muse",   "enabled": false, "command": ["muse", "-p", "{prompt}"],   "daily_limit": 20, "timeout_sec": 900}
]
```

- **Gemini**: [Gemini CLI](https://github.com/google-gemini/gemini-cli) の非対話モード `gemini -p` を既定で使う（事前に `gemini` でログインしておく）。
- **Muse**: 「Muse」という名前のツールは複数あり、公式のCLIの書式も確認できていないので、**既定では無効**にしてある。
  使っているCLIの「プロンプトを1回渡して結果を標準出力に出す」書式に合わせて `command` を書き換え、`enabled` を true にする。
- 標準出力に結果を出して終了コード0で終わるコマンドなら、何でもエージェントとして足せる。

## しくみ

```
          tq add / /tq-add                 cron（1時間ごと）
                                     ├─ 未判定タスクを振り分け → 外部向けは Gemini/Muse に即渡す
 あなた ─────────────────▶ queue.json ◀──── tq tick
                                              │
           ~/.claude/projects/**/*.jsonl ──▶ 使用量集計 ──▶ 余り見込み = 週間枠×(1-予備) − 使用済み − 通常利用の見込み
           statusLine の rate_limits(任意) ─┘                       │
                                                       放出条件を満たせば優先度順に claude -p で1件ずつ実行
                                                       （毎回使用量を測り直す／上限に当たったら即停止してキューに戻す）
```

- **使用量**: Claude Code の対話ログ（`~/.claude/projects`）の `usage` を重み付きで合算（ユニット）。
  重みは API 単価比に近い値: input 1 / cache作成 1.25 / cacheヒット 0.1 / output 5。
- **通常利用の見込み**: 直近72時間の「tq 以外」の消費ペース × リセットまでの残り時間 × 安全係数1.3。
- **放出条件**（どちらか）:
  - リセットまで `flush_window_hours`（既定36h）を切り、余り見込みがある
  - 余り見込みが枠の `early_release_ratio`（既定35%）以上ある
- **止める条件**: 余りが次のタスクの見積もりに足りない／5時間枠の使用率が70%以上（取れる場合）／利用上限エラー。
- **見積もり**: タスク指定値 → 過去の実績の中央値×1.2 → 既定 400k ユニット。

## セットアップ

```bash
# 1. 配置して PATH に通す
cp -r token-queue ~/.claude/token-queue-tool
ln -s ~/.claude/token-queue-tool/tq.py ~/.local/bin/tq

# 2. 週間枠を教える（Claude Code で /usage を開き、週間の使用率%を入れる）
tq calibrate 37          # 「今週37%使った」なら → 枠を逆算して保存
#   直接指定も可: tq config weekly_budget_units 30000000

# 3. リセット曜日・時刻（ローカル時刻、0=月曜）
tq config reset_weekday 3
tq config reset_hour 9

# 4. cron に登録（表示された1行を crontab -e に貼る）
tq cron

# 5.（任意）Claude Code 内から /tq-add で積めるようにする
cp ~/.claude/token-queue-tool/commands/tq-add.md ~/.claude/commands/
```

### （任意）ステータスラインで公式の使用率を取り込む

Claude Code のステータスライン入力に `rate_limits`（週間・5時間の使用率とリセット時刻）が含まれる版では、
`tq statusline` をステータスラインに設定すると、それを正として判定に使う（ログ推定より正確）。
`~/.claude/settings.json`:

```json
{ "statusLine": { "type": "command", "command": "tq statusline" } }
```

含まれない版でも害はなく、待機タスク数を表示するだけ。週の使用率は時々 `tq calibrate` で補正すればよい。

## 使い方

```bash
tq add "src/ 以下の型ヒント不足を補って、mypy が通る状態にする" --cwd ~/proj -p 4
tq add "README の英語版を作る" --cwd ~/proj --allowed-tools "Read,Write,Edit"
tq add "Rustの所有権を初心者向けに解説" --external --agent gemini   # 外部へ明示
tq show <id>         # 詳細と結果
tq list              # 待機・失敗中のタスク（-a で完了分も）
tq status            # 今週の使用量・余り見込み・次に流す予定
tq tick --dry-run    # 今 tick したら何が流れるか
tq tick --force      # 判定を無視して先頭1件を今すぐ流す
tq retry <id>        # 失敗したタスクを再キュー
tq rm <id>
tq config            # 設定一覧
```

優先度は 1〜5（大きいほど先、同じなら古い順）。実行ログは `~/.claude/token-queue/runs/<id>.log`、
結果の要約は `queue.json` の `result` に残る。データの場所は環境変数 `TQ_DIR` で変えられる。

## 注意

- 無人実行なので、既定は `--permission-mode acceptEdits`（ファイル編集は許可、他のツールは許可リスト次第）。
  Bash などを使わせたいタスクは `--allowed-tools` で必要最小限を渡す。`bypassPermissions` は勧めない。
- 実行は各タスクの `--cwd` で直接行う。git 管理下のディレクトリで、結果はコミット前に目で確認する運用を推奨。
- 週間枠の「ユニット」は推定値。公式の計算方法とは一致しないので、予備（`reserve_ratio` 8%）を残している。
