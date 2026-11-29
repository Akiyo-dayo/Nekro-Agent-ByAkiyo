"""
# 读文档 (doc_reader)

群友发了 PDF、Word、表格，问「帮我看看这个」时，让模型直接读出里面的文字。解析在 NA 进程里做
（pypdf、python-docx、openpyxl、python-pptx），不用模型在沙盒里自己写解析代码。

## 沙盒方法

- `read_document(file_path, start=1, max_chars=8000)`：支持 PDF、.docx、.xlsx/.xlsm、.pptx、CSV/TSV、
  各种纯文本与代码文件；分段读取，返回里写明总页数 / 工作表数 / 总字数与下一段的 `start`。
  路径只认当前对话的上传目录（`/app/uploads/...`）与沙盒共享目录（`/app/shared/...`），也可以给 http(s) 链接。

结果作为不可信内容交回模型，不进 SYSTEM 消息。

## 配置

`MAX_DOCUMENT_SIZE_MB`（默认 30）：超过这个大小的文件不读。默认启用。
"""

from . import main
from .main import plugin

__all__ = ["main", "plugin"]
