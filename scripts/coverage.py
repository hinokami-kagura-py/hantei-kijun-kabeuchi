# -*- coding: utf-8 -*-
"""判断OS.md をパースして、分野ごとの判断基準の蓄積状況（カバレッジ）を集計する。

hantei-kijun-kabeuchi スキル（壁打ちインタビュアー）が書き出す判断OS.mdを対象にした
集計ツール。詳細は ../SKILL.md を参照。

使い方:
    python coverage.py                 # 集計結果をテキストで表示
    python coverage.py --html          # output/カバレッジ.html も生成する
    python coverage.py --dir <path>    # 判断OS.mdがあるディレクトリを明示指定

判断OS.mdの場所は、次の優先順で決まる:
    1. --dir で指定したパス
    2. 環境変数 HANTEI_KIJUN_DIR
    3. デフォルト: ~/判断基準壁打ち/output

判断OS.md の各判断基準は次の形式であることを前提とする:

    ### [K-001] 一文で書いた判断基準
    - 分野: 技術
    - 優先順位: ...
    - 適用条件: ...
    - 境界条件: ...
    - 例外: ...
    - 根拠: ...
    - 明言度: 明言
    - 確信度: ★★★★☆
    - 初出: 2026-08-22

分野の一覧は判断OS.md内の「## 分野一覧」セクション（スラッシュ区切り）から動的に読み込む。
そのセクションが見つからない場合はデフォルトの11分野にフォールバックする。
"""

import argparse
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

DEFAULT_DOMAINS = [
    "技術", "AI", "人", "組織", "プロジェクト", "リスク",
    "品質・コスト・納期", "キャリア", "事業・副業", "お金", "人生",
]

TIERS = ["明言", "強い推測", "仮説"]

DOMAIN_SECTION_RE = re.compile(r"^##\s*分野一覧\s*$")

# Windows のコンソールが cp932 でも日本語が化けないようにする
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

HEADING_RE = re.compile(r"^###\s+\[(?P<id>[A-Za-z0-9\-]+)\]\s*(?P<title>.+?)\s*$")
FIELD_RE = re.compile(r"^\s*[-*]\s*(?P<key>[^:：]+)\s*[:：]\s*(?P<val>.*?)\s*$")


def resolve_base_dir(cli_dir: Optional[str]) -> Path:
    """判断OS.mdがあるディレクトリを CLI引数 > 環境変数 > デフォルトの順で決める。"""
    if cli_dir:
        return Path(cli_dir).expanduser()
    env_dir = os.environ.get("HANTEI_KIJUN_DIR")
    if env_dir:
        return Path(env_dir).expanduser() / "output"
    return Path.home() / "判断基準壁打ち" / "output"


def load_domains(path: Path):
    """判断OS.md の「## 分野一覧」セクション（スラッシュ区切り1行）から分野リストを読む。
    見つからなければデフォルトの11分野にフォールバックする。"""
    if not path.exists():
        return DEFAULT_DOMAINS
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if DOMAIN_SECTION_RE.match(line.strip()):
            for follow in lines[i + 1:]:
                follow = follow.strip()
                if not follow:
                    continue
                if follow.startswith("#"):
                    break
                return [d.strip() for d in follow.split("/") if d.strip()]
    return DEFAULT_DOMAINS


def parse(path: Path):
    """判断OS.md から判断基準ブロックのリストを取り出す。"""
    if not path.exists():
        return []
    entries = []
    current = None
    in_fence = False
    for line in path.read_text(encoding="utf-8").splitlines():
        # ``` で囲まれたフォーマット例を実データとして数えないようにする
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = HEADING_RE.match(line)
        if m:
            if current:
                entries.append(current)
            current = {"id": m.group("id"), "title": m.group("title")}
            continue
        if current is None:
            continue
        # 次の見出し（## など）に入ったらブロック終了
        if line.startswith("#") and not line.startswith("###"):
            entries.append(current)
            current = None
            continue
        fm = FIELD_RE.match(line)
        if fm:
            current[fm.group("key").strip()] = fm.group("val").strip()
    if current:
        entries.append(current)
    return entries


def stars(value: str) -> int:
    """確信度の★を数える。★★★☆☆ → 3"""
    return value.count("★") if value else 0


def summarize(entries, domains):
    by_domain = defaultdict(lambda: {"total": 0, "tiers": defaultdict(int), "stars": []})
    unknown_domains = set()
    for e in entries:
        d = e.get("分野", "").strip() or "(分野未設定)"
        if d not in domains and d != "(分野未設定)":
            unknown_domains.add(d)
        tier = e.get("明言度", "").strip() or "(未設定)"
        by_domain[d]["total"] += 1
        by_domain[d]["tiers"][tier] += 1
        s = stars(e.get("確信度", ""))
        if s:
            by_domain[d]["stars"].append(s)
    return by_domain, unknown_domains


def rows(by_domain, domains):
    """正規の分野を必ず全部（0件でも）出す。想定外の分野は末尾に足す。"""
    keys = domains + [k for k in by_domain if k not in domains]
    out = []
    for k in keys:
        d = by_domain.get(k, {"total": 0, "tiers": {}, "stars": []})
        avg = sum(d["stars"]) / len(d["stars"]) if d["stars"] else 0.0
        out.append({
            "domain": k,
            "total": d["total"],
            "明言": d["tiers"].get("明言", 0),
            "強い推測": d["tiers"].get("強い推測", 0),
            "仮説": d["tiers"].get("仮説", 0),
            "avg_stars": avg,
        })
    return out


def print_text(data, total, unknown, domains):
    width = max(len(r["domain"]) for r in data)
    print(f"\n判断基準の蓄積状況（全 {total} 件）\n")
    print(f"{'分野'.ljust(width)}  件数  明言  推測  仮説  平均確信度")
    print("-" * (width + 36))
    for r in data:
        mark = "  ← 未着手" if r["total"] == 0 else ""
        avg = f"{r['avg_stars']:.1f}" if r["avg_stars"] else "-"
        print(f"{r['domain'].ljust(width)}  {r['total']:>4}  {r['明言']:>4}  "
              f"{r['強い推測']:>4}  {r['仮説']:>4}  {avg:>8}{mark}")
    if unknown:
        print(f"\n注意: 分野一覧にない分野が使われています: {', '.join(sorted(unknown))}")
    gaps = [r["domain"] for r in data if r["total"] == 0 and r["domain"] in domains]
    if gaps:
        print(f"\nまだ判断基準が1件もない分野: {', '.join(gaps)}")


def write_html(data, total, unknown, domains, html_path: Path):
    maxv = max([r["total"] for r in data] + [1])
    trs = []
    for r in data:
        pct = r["total"] / maxv * 100
        cls = "zero" if r["total"] == 0 else ""
        avg = f"{r['avg_stars']:.1f}" if r["avg_stars"] else "—"
        trs.append(f"""<tr class="{cls}">
<td class="d">{r['domain']}</td>
<td class="bar"><span style="width:{pct:.1f}%"></span></td>
<td class="n">{r['total']}</td>
<td class="n t1">{r['明言']}</td>
<td class="n t2">{r['強い推測']}</td>
<td class="n t3">{r['仮説']}</td>
<td class="n">{avg}</td>
</tr>""")
    gaps = [r["domain"] for r in data if r["total"] == 0 and r["domain"] in domains]
    gap_html = ("<p class='gap'>まだ1件もない分野: <b>" + "、".join(gaps) + "</b></p>") if gaps else ""
    warn_html = ("<p class='warn'>正規リストにない分野: " + "、".join(sorted(unknown)) + "</p>") if unknown else ""

    html = f"""<!doctype html><html lang="ja"><meta charset="utf-8">
<title>判断基準カバレッジ</title>
<style>
body{{font-family:"Yu Gothic UI",-apple-system,sans-serif;margin:2rem auto;max-width:820px;color:#222;line-height:1.6}}
h1{{font-size:1.4rem;border-bottom:2px solid #333;padding-bottom:.4rem}}
.total{{color:#666;font-size:.95rem}}
table{{width:100%;border-collapse:collapse;margin-top:1.2rem;font-size:.95rem}}
th,td{{padding:.45rem .5rem;border-bottom:1px solid #e5e5e5;text-align:left}}
th{{background:#fafafa;font-weight:600;font-size:.85rem;color:#555}}
td.n,th.n{{text-align:right;font-variant-numeric:tabular-nums}}
td.d{{white-space:nowrap}}
tr.zero td{{color:#bbb}}
.bar{{width:38%}}
.bar span{{display:block;height:12px;background:#4a7dc4;border-radius:2px;min-width:2px}}
tr.zero .bar span{{background:#eee}}
.t1{{color:#1a7f37;font-weight:600}} .t2{{color:#9a6700}} .t3{{color:#999}}
tr.zero .t1,tr.zero .t2,tr.zero .t3{{color:#bbb;font-weight:400}}
.gap{{margin-top:1.2rem;padding:.7rem .9rem;background:#fff8e1;border-left:4px solid #f0b429;font-size:.9rem}}
.warn{{padding:.7rem .9rem;background:#fdecea;border-left:4px solid #d64545;font-size:.9rem}}
.legend{{margin-top:1rem;font-size:.82rem;color:#777}}
</style>
<h1>判断基準カバレッジ</h1>
<p class="total">蓄積済み 合計 <b>{total}</b> 件</p>
<table>
<tr><th>分野</th><th>分布</th><th class="n">件数</th><th class="n">明言</th><th class="n">強い推測</th><th class="n">仮説</th><th class="n">平均確信度</th></tr>
{''.join(trs)}
</table>
{gap_html}{warn_html}
<p class="legend">明言＝本人が明確に述べたもの／強い推測＝複数の発言から推測できるもの／仮説＝根拠が弱く本人確認が必要なもの。<br>
件数だけでなく「明言」の比率と平均確信度を見る。仮説ばかりの分野は、まだ本人の判断基準として使えない。</p>
</html>"""
    html_path.write_text(html, encoding="utf-8")
    return html_path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--html", action="store_true", help="HTMLダッシュボードも生成する")
    ap.add_argument("--dir", dest="dir", default=None,
                     help="判断OS.mdがあるディレクトリ（省略時は $HANTEI_KIJUN_DIR/output、"
                          "さらに未設定なら ~/判断基準壁打ち/output）")
    args = ap.parse_args()

    base = resolve_base_dir(args.dir)
    os_file = base / "判断OS.md"
    html_file = base / "カバレッジ.html"

    if not os_file.exists():
        print(f"判断OS.md がまだありません: {os_file}")
        sys.exit(0)

    domains = load_domains(os_file)
    entries = parse(os_file)
    by_domain, unknown = summarize(entries, domains)
    data = rows(by_domain, domains)
    print_text(data, len(entries), unknown, domains)
    if args.html:
        p = write_html(data, len(entries), unknown, domains, html_file)
        print(f"\nHTML: {p}")


if __name__ == "__main__":
    main()
