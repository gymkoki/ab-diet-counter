"""食材の行は必要な文字だけにする（オーナー指示 2026-12-31）。"""
import json
import os
import re
import shutil
import subprocess

import pytest

INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "index.html")


def _fn(name):
    html = open(INDEX, encoding="utf-8").read()
    return re.search(r"function " + name + r"\(.*?\n\}", html, re.S).group(0)


@pytest.mark.skipif(not shutil.which("node"), reason="node が無い")
def test_row_text():
    js = """
const QTY_FACTORS=[{f:0.5,label:'0.5倍'},{f:1.5,label:'1.5倍'},{f:2,label:'2倍'}];
const esc=s=>String(s); const fmtCount=n=>String(n);
%s
%s
const text=f=>buildFoodRows([f],'food',1).replace(/<[^>]*>/g,' ').replace(/\\s+/g,' ').trim();
console.log(JSON.stringify([
 text({name:'ハッシュドポテト',category:'B',kcal_per_serving:140,amount:'1個・約140kcal',b_count:0.5,protein_g:1,veg_g:10,qtyFactor:2}),
 text({name:'コーヒー',category:'A',kcal_per_serving:'約5kcal',amount:'Mサイズ1杯',b_count:0}),
 ['204','1個・約140kcal','100〜120kcal','約1,200kcal',90,null,undefined,'不明'].map(foodKcalText)]));
""" % (_fn("foodKcalText"), _fn("buildFoodRows"))
    b, a, kcal = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert b == "ハッシュドポテト B 0.5 B食材 140kcal タンパク質1g 野菜10g 量 0.5倍 1.5倍 2倍"
    assert a == "コーヒー − A食材 5kcal 量 0.5倍 1.5倍 2倍"
    assert kcal == ["204kcal", "140kcal", "100〜120kcal", "1,200kcal", "90kcal", "", "", ""]


def test_amount_is_kept_as_data():
    """画面に出さないだけで、量のデータは残す（バナナの本数などの判定に使う）。"""
    assert "food.amount = next === 1" in _fn("setFoodQty")
