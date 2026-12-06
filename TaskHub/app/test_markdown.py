"""信件與交接文件 Markdown 顯示＋防 XSS 測試（／）：python TaskHub/app/test_markdown.py。
直接從正式 TaskHub/app/index.html 擷取渲染器與 msSnippet，以無頭 Edge 驗證 DOM 與 XSS 防護，不動任何正式資料。
"""
import html as _html
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf8")

APP = Path(__file__).resolve().parent
INDEX = APP / "index.html"


def find_edge() -> str:
    for p in (
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if p and Path(p).is_file():
            return str(p)
    raise RuntimeError("找不到 msedge.exe")


def extract_js() -> str:
    src = INDEX.read_text(encoding="utf-8")
    i0 = src.index("const esc = (s) =>")
    i1 = src.index("const fmtTime = (iso) =>", i0)
    md_block = src[i0:i1]
    s0 = src.index("function msSnippet(body, words, width = 90)")
    s1 = src.index("function msRow(", s0)
    snip_block = src[s0:s1]
    return md_block + "\n" + snip_block


TESTS_JS = r"""
const results = [];
function ok(c, name, detail = "") {
  results.push({ ok: !!c, name, detail: c ? "" : String(detail) });
}

// 1. 標題 #～####，##### 與 #編號維持純文字，保留 C#
{
  const h = renderMd("# H1\n## H2\n### H3\n#### H4\n##### H5\n#tag\n### 標題 C#");
  ok(h.includes("<h1>H1</h1>"), "h1");
  ok(h.includes("<h2>H2</h2>"), "h2");
  ok(h.includes("<h3>H3</h3>"), "h3");
  ok(h.includes("<h4>H4</h4>"), "h4");
  ok(!h.includes("<h5>") && h.includes("<p>##### H5<br>#tag</p>"), "h5 與 #tag 維持純文字", h);
  ok(h.includes("<h3>標題 C#</h3>"), "標題保留 C#", h);
}

// 2. 行內格式、中文嵌字粗體、底線檔名與乘號不被誤判
{
  const h = renderMd("**粗體** 在**這裡**執行 *斜體* ***強*** ~~刪~~ `test_closing.py` record_report.json 1～2 2 * 3 * 4");
  ok(h.includes("<strong>粗體</strong>"), "粗體", h);
  ok(h.includes("在<strong>這裡</strong>執行"), "中文無空白粗體", h);
  ok(h.includes("<em>斜體</em>"), "斜體", h);
  ok(h.includes("<strong><em>強</em></strong>"), "粗斜體", h);
  ok(h.includes("<del>刪</del>"), "刪除線", h);
  ok(h.includes("<code>test_closing.py</code>"), "行內程式碼", h);
  ok(h.includes("record_report.json") && !h.includes("<em>report</em>"), "底線檔名不誤轉斜體", h);
  ok(h.includes("2 * 3 * 4") && !h.includes("<em> 3 </em>"), "空白乘號不誤轉斜體", h);
}

// 3. 程式碼保護內部語法與 HTML
{
  const h = renderMd("`**not bold**` ``a `b` c`` `<script>alert(1)<\/script>`");
  ok(h.includes("<code>**not bold**</code>"), "行內程式碼不解析粗體", h);
  ok(h.includes("<code>a `b` c</code>"), "雙反引號包含反引號", h);
  ok(h.includes("<code>&lt;script&gt;alert(1)&lt;/script&gt;</code>"), "行內程式碼跳脫 HTML", h);
}

// 4. 程式碼區塊（多行、未閉合、# 不轉標題）
{
  const h = renderMd("```python\n# not heading\nprint('**hi**')\n```\n\n```\nunclosed");
  ok(h.includes('<pre><code class="lang-python"># not heading\nprint(&#39;**hi**&#39;)</code></pre>'), "python 程式碼區塊", h);
  ok(!h.includes("<h1>"), "程式碼區塊內井字號不轉標題", h);
  ok(h.includes("<pre><code>unclosed</code></pre>"), "未閉合程式碼區塊安全收尾", h);
}

// 5. 巢狀清單、start 編號、勾選清單、Windows 反斜線、段落銜接
{
  const md = [
    "1. **第一項**：",
    "   - 子項 `A`",
    "   - 子項 B",
    "     - 孫項",
    "2. **第二項**：",
    "   說明續行",
    "   ```",
    "   Assets\\_Game\\Scripts",
    "   ```",
    "",
    "- [ ] 未勾",
    "- [x] 已勾",
  ].join("\n");
  const h = renderMd(md);
  ok(h.includes("<ol><li><strong>第一項</strong>：<ul><li>子項 <code>A</code></li><li>子項 B<ul><li>孫項</li></ul></li></ul></li>"), "巢狀清單", h);
  ok(h.includes("<li><strong>第二項</strong>：<br>說明續行<pre><code>Assets\\_Game\\Scripts</code></pre></li></ol>"), "清單內續行＋程式碼塊＋反斜線完整保留", h);
  ok(h.includes('<li><input type="checkbox" disabled>未勾</li>') && h.includes('<li><input type="checkbox" disabled checked>已勾</li>'), "核取方塊清單", h);
  ok(renderMd("3. 第三\n4. 第四").includes('<ol start="3"><li>第三</li><li>第四</li></ol>'), "有序清單保留起點編號");
  ok(renderMd("- 項\n  子行\n接續段落\n\n---").includes("<ul><li>項<br>子行</li></ul><p>接續段落</p><hr>"), "清單後正常跳出成段落與分隔線");
}

// 6. 引用、表格、連結
{
  const q = renderMd("> **引用**\n> - 清單項");
  ok(q.includes("<blockquote><p><strong>引用</strong></p><ul><li>清單項</li></ul></blockquote>"), "引用內巢狀區塊", q);

  const tbl = renderMd("| 名稱 | 說明 | 數字 |\n| :--- | :---: | ---: |\n| `a|b` | 含 \\| 符號 | 42 |");
  ok(tbl.includes('<div class="md-table"><table><thead><tr><th style="text-align:left">名稱</th><th style="text-align:center">說明</th><th style="text-align:right">數字</th></tr></thead>'), "表格對齊與表頭", tbl);
  ok(tbl.includes('<tbody><tr><td style="text-align:left"><code>a|b</code></td><td style="text-align:center">含 | 符號</td><td style="text-align:right">42</td></tr></tbody></table></div>'), "表格內容含管線符號", tbl);
  ok(!renderMd("| A | B |\n| - | - |").includes("<table>"), "單一減號不誤判表格分隔線");

  const lnk = renderMd("**[粗體 `cmd`](https://example.com/a*b*c)** 與 [Wiki](https://en.wikipedia.org/wiki/Foo_(bar))");
  ok(lnk.includes('<strong><a href="https://example.com/a*b*c" target="_blank" rel="noopener noreferrer">粗體 <code>cmd</code></a></strong>'), "連結含粗體程式碼與網址星號", lnk);
  ok(lnk.includes('<a href="https://en.wikipedia.org/wiki/Foo_(bar)" target="_blank" rel="noopener noreferrer">Wiki</a>'), "網址含括號", lnk);
}

// 7. 搜尋摘要純文字與網址 fallback
{
  const md = "### 1. **標題**\n- [x] 項目 `code` [文件](https://example.com/doc)";
  const s1 = msSnippet(md, ["標題"]);
  ok(!s1.includes("###") && !s1.includes("**") && s1.includes("標題"), "搜尋摘要剝除 Markdown 符號", s1);
  const s2 = msSnippet(md, ["example.com"]);
  ok(s2.includes("example.com"), "搜尋網址仍可 fallback 命中", s2);
}

// 8. XSS 攻擊向量（實測真實 DOM）
const xss = [
  '<script>alert(1)<\/script>',
  '<img src=x onerror=alert(1)>',
  '<svg onload=alert(1)>',
  '<details open ontoggle=alert(1)>x</details>',
  '<iframe src="javascript:alert(1)"></iframe>',
  '[xss](javascript:alert(1))',
  '[xss](JaVaScRiPt:alert(1))',
  '[xss](  javascript:alert(1))',
  '[xss](javascript&#58;alert(1))',
  '[xss](java\tscript:alert(1))',
  '[xss](data:text/html,<script>alert(1)<\/script>)',
  '[xss](vbscript:msgbox(1))',
  '[xss](file:///C:/Windows/win.ini)',
  '[xss](//evil.com/phish)',
  '[xss](https://evil.com/"onclick="alert(1))',
  "[xss](https://evil.com/'onmouseover='alert(1))",
  '[<img src=x onerror=alert(1)>](https://example.com)',
  '![img](https://evil.com/track.png"onerror="alert(1))',
  '![img](javascript:alert(1))',
  '`<script>alert(1)<\/script>`',
  '```html\n<script>alert(1)<\/script>\n```',
  '> <img src=x onerror=alert(1)>',
  '| <script>alert(1)<\/script> | [x](javascript:alert(1)) |\n| --- | --- |\n| <svg onload=alert(1)> | <a onclick=alert(1)>y</a> |',
  '# <svg onload=alert(1)>',
  '\x00L0\x00 \x00C0\x00 <script>alert(1)<\/script>',
  '**[a](javascript:alert(1))**',
];
const box = document.getElementById("box");
xss.forEach((vec, idx) => {
  box.innerHTML = renderMd(vec);
  const badTags = box.querySelectorAll("script,img,svg,iframe,object,embed,style,link,meta,details");
  let badAttr = false, badHref = false;
  for (const el of box.querySelectorAll("*")) {
    for (const a of el.attributes) if (a.name.toLowerCase().startsWith("on")) badAttr = true;
    if (el.tagName === "A") {
      const hr = el.getAttribute("href") || "";
      if (!/^https?:\/\//i.test(hr) || el.getAttribute("rel") !== "noopener noreferrer") badHref = true;
    }
  }
  ok(badTags.length === 0 && !badAttr && !badHref, `xss_${idx}`, box.innerHTML);
});

document.getElementById("out").textContent = JSON.stringify(results);
"""

HTML = f"""<!doctype html>
<html><body>
<div id="box"></div>
<pre id="out"></pre>
<script>
{extract_js()}
{TESTS_JS}
</script>
</body></html>
"""

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
    p = Path(td) / "test.html"
    prof = Path(td) / "prof"
    prof.mkdir()
    out = Path(td) / "dom.html"
    p.write_text(HTML, encoding="utf-8")
    with open(out, "w", encoding="utf-8") as f:
        r = subprocess.run(
            [find_edge(), "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={prof}", "--dump-dom", p.as_uri()],
            stdout=f, stderr=subprocess.DEVNULL, timeout=20,
        )
    assert r.returncode == 0, f"Edge rc={r.returncode}"
    dom = out.read_text(encoding="utf-8")

s0 = dom.index('<pre id="out">') + len('<pre id="out">')
s1 = dom.index("</pre>", s0)
rows = json.loads(_html.unescape(dom[s0:s1]))
failed = [x for x in rows if not x["ok"]]
for x in rows:
    print(("ok  " if x["ok"] else "FAIL"), x["name"], x["detail"])
if failed:
    sys.exit(1)
print(len(rows), "項全部通過")
