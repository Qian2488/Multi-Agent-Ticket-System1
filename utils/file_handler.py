"""
确保md5文件存在，且对文档进行md5计算
"""

import hashlib
import os,re
from langchain_core.documents import Document
from langchain_community.document_loaders import PyPDFLoader,TextLoader
from utils.logger_handler import logger
from utils.path_tools import get_abs_path

#知识库文件默认只允许从 data/ 读取；调用方也可显式传入自己的受信任根目录
DEFAULT_TRUSTED_ROOT = get_abs_path("data")


def _normalized_root(trusted_root: str | None = None) -> str:
    return os.path.realpath(os.path.abspath(trusted_root or DEFAULT_TRUSTED_ROOT))


def is_path_within_root(path: str, trusted_root: str | None = None) -> bool:
    """判断 path 的真实路径是否落在受信任根目录内（含根目录本身）。

    使用 realpath 解析 ..、符号链接和 Windows junction，再做公共前缀比较；
    跨盘符、非法路径等无法比较的情况一律视为不在根目录内。
    """
    if not path:
        return False
    try:
        candidate = os.path.realpath(os.path.abspath(path))
        root = _normalized_root(trusted_root)
        common = os.path.commonpath([candidate, root])
    except (OSError, ValueError):
        return False
    return os.path.normcase(common) == os.path.normcase(root)


def _reject_untrusted_path(filepath: str, trusted_root: str | None, action: str) -> bool:
    if is_path_within_root(filepath, trusted_root):
        return False
    logger.error(
        f"[{action}]拒绝访问受信任根目录之外的路径 {filepath}，"
        f"允许的根目录为 {_normalized_root(trusted_root)}"
    )
    return True


def get_file_md5_hex(filepath: str, trusted_root: str | None = None):
    if _reject_untrusted_path(filepath, trusted_root, "md5计算"):
        return None

    if not os.path.exists(filepath):
        logger.error(f"[md5计算]文件{filepath}不存在")
        return

    if not os.path.isfile(filepath):
        logger.error(f"[md5计算]路径{filepath}不是文件")
        return
    md5_obj = hashlib.md5()
    chunk_size = 4096
    try:
        with open(filepath,'rb') as f:
            while chunk := f.read(chunk_size):
                md5_obj.update(chunk)
            md5_hex = md5_obj.hexdigest()
            return md5_hex
    except Exception as e:
        logger.error(f"计算文件{filepath}md5失败，{str(e)}")
        return None

def listdir_with_allowed_type(path: str,allowed_types: tuple[str],trusted_root: str | None = None):
    files = []
    if _reject_untrusted_path(path, trusted_root, "listdir_with_allowed_types"):
        return ()
    if not os.path.isdir(path):
        logger.error(f"[listdir_with_allowed_types]{path}不是文件夹")
        return ()
    normalized_types = tuple(
        f".{ext.lstrip('.').lower()}" for ext in allowed_types
    )
    for f in os.listdir(path):
        if os.path.splitext(f)[1].lower() in normalized_types:
            files.append(os.path.join(path,f))
    return tuple(files)

_CJK = r"\u4e00-\u9fff"
_SENTENCE_END = "。！？；：!?;:…）】」』”’\"'"
_SEPARATOR_LINE = re.compile(r"^[=\-_*·—]{3,}$")
_PRINT_NOISE = (
    re.compile(r"^\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}$"),
    re.compile(r"^file:///\S*"),   #HTML 转 PDF 的打印页脚：file:///.../17.html 1/5
    re.compile(r"^\d+\s*/\s*\d+$"),
)
#说明段只在自身范围内删除；空行在前面已被剔除，所以用分隔线、小标题作为段落边界
_BOILERPLATE_SECTION = re.compile(
    r"【资料性质与使用说明】.*?(?=类目合规要点|【类目名称】|\n【|\n[一二三四五六七八九十]+、|\n[=\-_*·—]{3,}|\Z)",
    re.S,
)
def clean_text(text: str, unwrap: bool = False) -> str:
    text = text.replace("\ufeff", "").replace("\xa0", " ")
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or any(p.match(line) for p in _PRINT_NOISE):
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = _BOILERPLATE_SECTION.sub("", text)
    if unwrap:
        merged: list[str] = []
        for line in text.splitlines():
            prev = merged[-1] if merged else ""
            joinable = (
                prev
                and len(prev) >= 10                     
                and not _SEPARATOR_LINE.match(prev)
                and prev[-1] not in _SENTENCE_END
            )
            if joinable:
                head, tail = prev[-1], line[0]
                joiner = " " if (head.isascii() and head.isalnum()
                                 and tail.isascii() and tail.isalnum()) else ""
                merged[-1] = prev + joiner + line
            else:
                merged.append(line)
        text = "\n".join(merged)
    text = re.sub(rf"(?<=[{_CJK}])\s+(?=[{_CJK}，。；：、）】])", "", text)
    text = re.sub(r"([^\n]{2,20}：)\1+", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def pdf_loader(filepath: str,passwd=None,trusted_root: str | None = None) -> list[Document]:
    if _reject_untrusted_path(filepath, trusted_root, "pdf_loader"):
        return []
    documents = PyPDFLoader(filepath,passwd).load()
    for doc in documents:
        doc.page_content = clean_text(doc.page_content, unwrap=True)
    return [doc for doc in documents if doc.page_content]

def txt_loader(filepath: str,trusted_root: str | None = None) -> list[Document]:
    if _reject_untrusted_path(filepath, trusted_root, "txt_loader"):
        return []
    documents = TextLoader(filepath,encoding='utf-8-sig').load()
    for doc in documents:
        doc.page_content = clean_text(doc.page_content)
    return [doc for doc in documents if doc.page_content]


_MD_FENCE = re.compile(r"^\s*(```|~~~)")
_MD_TABLE_DIVIDER = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$"
)
_MD_HORIZONTAL_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}(?:\s+|$)")
_MD_QUOTE = re.compile(r"^\s*(?:>\s*)+")
_MD_LIST_ITEM = re.compile(r"^\s*(?:[-+*]|\d+[.)])\s+")

def clean_md(text: str) -> str:
    """把 Markdown 转为适合向量检索的纯文本，并保留段落边界。"""
    lines = []
    in_fence = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if _MD_FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence and _MD_HORIZONTAL_RULE.match(line):
            continue
        if not in_fence and _MD_TABLE_DIVIDER.match(line):
            continue
        if not in_fence:
            line = _MD_HEADING.sub("", line)
            line = _MD_QUOTE.sub("", line)
            line = _MD_LIST_ITEM.sub("", line)
            line = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", line)
            line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
            line = re.sub(r"\*\*|__|~~|`+", "", line)
            line = re.sub(r"(?<!\\)[*_]([^*_]+)(?<!\\)[*_]", r"\1", line)
            if line.startswith("|"):
                cells = [cell.strip() for cell in line.strip("|").split("|")]
                line = "\ue001".join(cell for cell in cells if cell)
        lines.append(line)

    blocks = re.split(r"\n\s*\n+", "\n".join(lines))
    cleaned_blocks = []
    for block in blocks:
        cleaned_lines = [
            clean_text(line).replace("\ue001", " ")
            for line in block.splitlines()
        ]
        cleaned = "\n".join(line for line in cleaned_lines if line)
        if cleaned:
            cleaned_blocks.append(cleaned)
    return "\n\n".join(cleaned_blocks)


def md_loader(filepath: str,trusted_root: str | None = None) -> list[Document]:
    if _reject_untrusted_path(filepath, trusted_root, "md_loader"):
        return []
    documents = TextLoader(filepath,encoding='utf-8-sig').load()
    for doc in documents:
        doc.page_content = clean_md(doc.page_content)
    return [doc for doc in documents if doc.page_content]


def _docx_table_text(table) -> str:
    """把 Word 表格拍平成文本：单元格用 " | " 分隔，行用 "；" 分隔，空单元格丢弃。"""
    rows = []
    for row in table.rows:
        cells = []
        for cell in row.cells:
            cell_text = " ".join(p.text for p in cell.paragraphs).strip()
            if cell_text:
                cells.append(cell_text)
        if cells:
            rows.append(" | ".join(cells))
    return "；".join(rows)


def _docx_block_texts(document) -> list[str]:
    """按文档顺序取段落与表格文本；旧版 python-docx 无 iter_inner_content 时退化排序。"""
    iter_inner = getattr(document, "iter_inner_content", None)
    if callable(iter_inner):
        blocks = []
        for block in iter_inner():
            if hasattr(block, "rows"):
                blocks.append(_docx_table_text(block))
            else:
                blocks.append(block.text)
        return blocks
    blocks = [p.text for p in document.paragraphs]
    for table in document.tables:
        blocks.append(_docx_table_text(table))
    return blocks


def docx_loader(filepath: str,trusted_root: str | None = None) -> list[Document]:
    """读取 .docx 的段落与表格文本，不解析图片、页眉页脚、批注与宏。"""
    from docx import Document as DocxDocument

    if _reject_untrusted_path(filepath, trusted_root, "docx_loader"):
        return []
    document = DocxDocument(filepath)
    text = clean_text(
        "\n".join(block for block in _docx_block_texts(document) if block)
    )
    if not text:
        return []
    return [Document(page_content=text, metadata={"source": filepath})]