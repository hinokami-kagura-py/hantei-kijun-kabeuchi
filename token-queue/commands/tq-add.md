---
description: 低優先度の指示をトークン余り時用キュー(tq)に積む
argument-hint: <指示文> [--priority 1-5]
allowed-tools: Bash(tq:*), Bash(python3:*)
---

次の指示を、今すぐ実行せずに低優先度キューへ積んでください。実行は週間トークン枠が余りそうなときに `tq tick` が自動で行います。

指示: $ARGUMENTS

手順:
1. 指示文が曖昧なら、無人で実行しても迷わないよう、対象ファイル・完了条件を補って1つのプロンプトに書き直す（意図は変えない）。`--priority` 指定があれば取り出す。
2. `tq add "<プロンプト>" --cwd "$PWD" [--priority N]` を実行する（`tq` が PATH に無ければ `python3 ~/.claude/token-queue-tool/tq.py`）。
3. 追加されたIDと、`tq status` の判定行だけを短く報告する。
