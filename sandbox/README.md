# Nekro Agent 沙盒环境

这是 Nekro Agent 的执行沙盒环境，提供了多种数据处理和可视化功能。

## 功能特性

- 数据分析：pandas, numpy, scipy, scikit-learn
- 图像处理：opencv-python, imageio, pytesseract
- 文档处理：pymupdf, docx, python-pptx, openpyxl
- 数学计算：sympy, numpy
- 可视化：matplotlib, networkx
- 图表生成：py-mermaid, graphviz

## 浏览器

镜像预装了 Playwright 的 headless-shell Chromium（装在 `/opt/playwright-browsers`）与中日韩字体，
所以中文网页截图不会变成方块。沙盒里可以直接用 `nekro_browser` 截网页、把 HTML 录成动图：

```python
from nekro_browser import snapshot, record_gif

page = snapshot("https://example.com", full_page=True)
print(page.summary())   # 标题、最终地址、截图路径与提示；正文看 page.text

gif = record_gif("/app/shared/pelican.html", seconds=3, fps=8)
```

截图与动图都写在 `/app/shared/browser/`；只能打开 http(s) 链接和 `/app/shared` 下的本地文件。
