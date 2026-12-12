"""工作流表格解析与本机素材快照。"""
from copy import deepcopy
from collections import Counter
import csv
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from io import BytesIO, StringIO
import ipaddress
from pathlib import Path, PureWindowsPath
import re
import socket
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from .config import MAX_TEXT_LENGTH
from .references import MAX_FILE, MEDIA_TYPES, save_reference

MAX_TABLE_BYTES = 18 * 1024 * 1024
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 101
OUTPUT_COLUMN = "output-install"
_DEVICES = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


class ImportError(ValueError):
    def __init__(self, message, line=1, column=""):
        super().__init__(f"第 {line} 行" + (f" {column} 列" if column else "") + f"：{message}")
        self.issues = [{"line": line, "column": column, "message": message}]


def output_path(value):
    """验证绝对 Windows 目录，不创建目录。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("output-install 必须填写 Windows 绝对目录")
    value = value.strip()
    path = PureWindowsPath(value)
    if not path.is_absolute() or value.startswith(("\\\\?\\", "\\\\.\\")):
        raise ValueError("output-install 必须填写 Windows 绝对目录")
    for part in path.parts[1:]:
        if (part in (".", "..") or part.endswith((" ", ".")) or
                re.search(r'[<>:"|?*\x00-\x1f]', part) or _DEVICES.match(part)):
            raise ValueError("output-install 包含无效目录名")
    return str(path)


def _schema_names(schema):
    names = [field["name"].strip() for field in schema]
    if not names or any(not name for name in names) or len(names) + 1 > MAX_COLUMNS or len(names) != len(set(names)) or OUTPUT_COLUMN in names:
        raise ValueError("工作流输入字段为空、重复或超过 100 列")
    return names


def _header_mapping(schema):
    """显示名用于模板，原字段名始终作为兼容别名保留。"""
    names = _schema_names(schema)
    labels = [(field.get("label") or name).strip() or name for field, name in zip(schema, names)]
    counts = Counter(labels)
    headers = [f"{label} [{name}]" if counts[label] > 1 or label == OUTPUT_COLUMN or
               (label in names and label != name) else label for name, label in zip(names, labels)]
    while True:
        counts = Counter(headers)
        collisions = [index for index, (name, header) in enumerate(zip(names, headers))
                      if counts[header] > 1 or header == OUTPUT_COLUMN or (header in names and header != name)]
        if not collisions:
            break
        for index in collisions:
            headers[index] = names[index]
    return names, headers, dict(zip(names, names)) | dict(zip(headers, names))


def _table_rows(content, filename):
    extension = Path(filename).suffix.lower()
    if extension == ".txt":
        reader = None
        try:
            text = content.decode("utf-8-sig") if isinstance(content, bytes) else content.lstrip("\ufeff")
            reader = csv.reader(StringIO(text, newline=""), delimiter="|", strict=True)
            for row in reader:
                yield reader.line_num, row
        except (UnicodeDecodeError, csv.Error) as error:
            raise ImportError("TXT 必须是 UTF-8，字段以 | 分隔并正确引用", getattr(reader, "line_num", 1)) from error
        return
    if extension != ".xlsx":
        raise ValueError("仅支持 .txt 和 .xlsx 文件")
    from openpyxl import load_workbook
    stream = BytesIO(content)
    try:
        with ZipFile(stream) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES or len(archive.infolist()) > 2000:
                raise ValueError("Excel 解压内容超过 100 MiB 或文件数过多")
            for item in archive.infolist():
                if item.filename.endswith(".xml"):
                    xml = archive.read(item).upper()
                    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
                        raise ValueError("Excel 包含不支持的 XML 实体声明")
        stream.seek(0)
        workbook = load_workbook(stream, read_only=True, data_only=False, keep_links=False)
    except (BadZipFile, KeyError, OSError, ParseError) as error:
        raise ValueError("无法读取 XLSX 文件") from error
    try:
        sheet = workbook.worksheets[0]
        if sheet.max_column and sheet.max_column > MAX_COLUMNS:
            raise ValueError("Excel 最多 101 列")
        for line, cells in enumerate(sheet.iter_rows(), 1):
            if line > MAX_ROWS + 1:
                raise ImportError("最多导入 1000 行数据", line)
            row = []
            for column, cell in enumerate(cells, 1):
                if cell.data_type == "f":
                    raise ImportError("不支持公式，请粘贴为值后导入", line, str(column))
                if cell.data_type == "e":
                    raise ImportError("单元格包含 Excel 错误", line, str(column))
                value = cell.value
                row.append("" if value is None else str(value))
            yield line, row
    finally:
        workbook.close()


def parse_table(content, filename, schema, media_root=""):
    """解析行；只有 output-install 空值继承上一行。"""
    if not isinstance(content, (str, bytes)) or len(content.encode("utf-8") if isinstance(content, str) else content) > MAX_TABLE_BYTES:
        raise ValueError("导入文件不能超过 18 MiB")
    names, display_headers, aliases = _header_mapping(schema)
    if Path(filename).suffix.lower() == ".xlsx" and not isinstance(content, bytes):
        raise ValueError("XLSX 需要二进制内容")
    records = iter(_table_rows(content, filename))
    header = next(records, None)
    if header is None:
        raise ImportError("文件为空")
    columns = [value.strip() for value in header[1]]
    mapped = [aliases.get(column) for column in columns[:-1]]
    if (len(columns) != len(names) + 1 or columns[-1] != OUTPUT_COLUMN or
            len(set(mapped)) != len(names) or set(mapped) != set(names)):
        raise ImportError("表头须包含全部输入字段，末列为 " + OUTPUT_COLUMN + "：" + " | ".join(display_headers), header[0])
    result, directory = [], ""
    fields = dict(zip(names, schema))
    for line, values in records:
        if not any(value.strip() for value in values):
            continue
        if len(result) >= MAX_ROWS:
            raise ImportError("最多导入 1000 行数据", line)
        if len(values) != len(columns):
            raise ImportError(f"须有 {len(columns)} 列；含 | 或换行的字段请用双引号引用", line)
        inputs = {}
        for name, value in zip(mapped, values):
            field = fields[name]
            if field.get("required", False) and not value.strip():
                raise ImportError("输入不能为空，输入列不会继承", line, name)
            if len(value) > MAX_TEXT_LENGTH:
                raise ImportError(f"输入超过 {MAX_TEXT_LENGTH} 字符", line, name)
            inputs[name] = value
        if values[-1].strip():
            try:
                directory = output_path(values[-1])
            except ValueError as error:
                raise ImportError(str(error), line, OUTPUT_COLUMN) from error
        if not directory:
            raise ImportError("第一条数据必须填写输出目录", line, OUTPUT_COLUMN)
        result.append({"line": line, "inputs": inputs, "output_directory": directory, "media_root": media_root})
    if not result:
        raise ImportError("没有可导入的数据", 2)
    return result


def make_template(schema, format="txt"):
    _, headers, _ = _header_mapping(schema)
    names = [*headers, OUTPUT_COLUMN]
    if format == "txt":
        buffer = StringIO(newline="")
        csv.writer(buffer, delimiter="|", lineterminator="\r\n").writerow(names)
        return "workflow-template.txt", buffer.getvalue().encode("utf-8-sig")
    if format != "xlsx":
        raise ValueError("模板仅支持 txt 或 xlsx")
    from openpyxl import Workbook
    workbook = Workbook()
    workbook.active.title = "工作流数据"
    workbook.active.append(names)
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return "workflow-template.xlsx", buffer.getvalue()


class _PinnedHTTPS(HTTPSConnection):
    def __init__(self, host, address, port):
        super().__init__(host, port, timeout=30)
        self.address = address

    def connect(self):
        self.sock = self._context.wrap_socket(socket.create_connection((self.address, self.port), self.timeout),
                                              server_hostname=self.host)


def _download(url, kind):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or
            parsed.fragment or any(char.isspace() or ord(char) < 32 for char in url)):
        raise ValueError("素材必须是有效的 HTTP(S) 地址")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = {item[4][0] for item in socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise ValueError("素材 URL 不允许访问本机、内网或保留地址")
    address = sorted(addresses)[0]
    connection = (_PinnedHTTPS(parsed.hostname, address, port) if parsed.scheme == "https" else
                  HTTPConnection(address, port, timeout=30))
    try:
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        connection.request("GET", (parsed.path or "/") + ("?" + parsed.query if parsed.query else ""),
                           headers={"Host": f"{host}:{port}", "Accept": kind + "/*"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"素材下载失败（HTTP {response.status}），不接受重定向")
        length = response.getheader("Content-Length")
        if length and int(length) > MAX_FILE:
            raise ValueError("单个素材不能超过 40 MiB")
        content = response.read(MAX_FILE + 1)
        if not content or len(content) > MAX_FILE:
            raise ValueError("素材为空或超过 40 MiB")
        if length and len(content) != int(length):
            raise ValueError("素材下载不完整")
        name = Path(unquote(parsed.path)).name
        extension = Path(name).suffix.lower().lstrip(".")
        mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if extension not in MEDIA_TYPES or not MEDIA_TYPES[extension].startswith(kind + "/"):
            extension = next((ext for ext, value in MEDIA_TYPES.items() if value == mime and value.startswith(kind + "/")), "")
        if not extension or (mime and mime != "application/octet-stream" and not mime.startswith(kind + "/")):
            raise ValueError("素材类型与输入字段不符")
        return content, extension, name or "reference." + extension
    except (HTTPException, OSError) as error:
        raise ValueError("素材下载连接失败或响应不完整") from error
    finally:
        connection.close()


def _local_media(value, root, kind):
    path = Path(value)
    if not path.is_absolute():
        if not root or not Path(root).is_absolute():
            raise ValueError("相对素材路径需要填写绝对素材根目录")
        base = Path(root).resolve(strict=True)
        path = (base / path).resolve(strict=True)
        if not path.is_relative_to(base):
            raise ValueError("相对素材路径不能超出素材根目录")
    extension = path.suffix.lower().lstrip(".")
    if extension not in MEDIA_TYPES or not MEDIA_TYPES[extension].startswith(kind + "/"):
        raise ValueError("本机素材类型与输入字段不符")
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_FILE:
        raise ValueError("本机素材不存在、为空或超过 40 MiB")
    with path.open("rb") as stream:
        content = stream.read(MAX_FILE + 1)
    if not content or len(content) > MAX_FILE:
        raise ValueError("本机素材为空或超过 40 MiB")
    return content, extension, path.name


def freeze_inputs(rows, schema, reference_directory, *, cache=None):
    """将媒体固定为哈希缓存，返回与原数据隔离的行快照。"""
    frozen = deepcopy(rows)
    if cache is None:
        cache = {}
    for row in frozen:
        total = 0
        for field in schema:
            if field["kind"] == "text":
                continue
            name, kind = field["name"], field["kind"]
            try:
                value = row["inputs"][name].strip()
                if not value:
                    continue
                key = (value, row.get("media_root", ""), kind)
                if key not in cache:
                    content, extension, filename = (_download(value, kind) if value.lower().startswith(("http://", "https://")) else
                                                    _local_media(value, row.get("media_root", ""), kind))
                    identity = save_reference(Path(reference_directory), BytesIO(content), len(content), extension)
                    cache[key] = ({"file": identity, "name": filename, "kind": kind}, len(content))
                item, size = cache[key]
                total += size
                if total > 100 * 1024 * 1024:
                    raise ValueError("单行素材合计不能超过 100 MiB")
                row["inputs"][name] = dict(item)
            except (OSError, ValueError) as error:
                raise ImportError(str(error), row["line"], name) from error
        row.pop("media_root", None)
    return frozen
