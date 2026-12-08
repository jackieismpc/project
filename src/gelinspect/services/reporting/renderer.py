"""用 ``QTextDocument`` 排版、``QPdfWriter`` 输出 A4 PDF；同一套排版也用于预览和打印。

* 只用 PySide6-Essentials 里的 ``QtGui``，不引入 QtPdf（Addons）或其他 PDF 库。
* 英文与数字用 Times New Roman，中文用 SimSun。字体由目标操作系统提供，不随软件分发；
  系统缺少时会记录警告并由系统字体回退。
* 页脚（不可更改声明、版权声明、内容摘要、页码）逐页自绘，因为 ``QTextDocument`` 没有页眉页脚。
* 底部电子签名落款区固定画在正文末页最下方（紧贴页脚之上），不画表框；
  若末页正文数据过多导致剩余空间不足，则顺延到下一页同样位置绘制，保证签名区高度与位置始终固定。
* 排版只依赖“设备”（``QPagedPaintDevice``）：``QPdfWriter`` 出文件，``QPrinter`` 供预览、打印。
* 服务层可以在没有窗口的环境里运行：没有 ``QGuiApplication`` 时用 ``offscreen`` 平台创建一个。
  ``QTextDocument`` 和字体库只能在创建它的线程里用，所以调用方要在主线程渲染。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, tzinfo

from PySide6.QtCore import (
    QBuffer,
    QIODevice,
    QMarginsF,
    QRectF,
    QSizeF,
    Qt,
    QUrl,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPagedPaintDevice,
    QPageLayout,
    QPageSize,
    QPainter,
    QPdfWriter,
    QTextDocument,
    QTextOption,
)

from gelinspect.domain.state_machine import ExperimentState
from gelinspect.services.reporting.document import ExperimentSection, ReportDocument
from gelinspect.services.reporting.html import (
    CJK,
    INK,
    MONO,
    MUTED,
    SANS,
    TITLE,
    WARN,
    image_resource_name,
    render_html,
    render_images_html,
)
from gelinspect.services.reporting.strings import DEFAULT_HOLDER, SOURCES, S
from gelinspect.services.reporting.texts import ReportTexts

_log = logging.getLogger(__name__)

PDF_RESOLUTION = 288
"""PDF 排版分辨率（dpi），是 96 的整数倍，逻辑像素到设备像素的换算因此是整数。"""
MARGINS_MM = QMarginsF(14, 14, 14, 10)
"""页边距（左、上、右、下），毫米。"""
FOOTER_MM = 15.0
"""页脚高度（毫米），在版心内的最下方。"""
SIGNATURE_MM = 28.0
"""底部固定签名落款区高度（毫米），紧贴页脚上方，不随正文数据量改变。"""
SIGNATURE_GAP_MM = 4.0
"""正文内容与底部签名区之间的最小安全间距（毫米）。"""
_BLANK = "–"

_app: QGuiApplication | None = None
_fonts_loaded = False
_report_fonts_available = False


def _stamp(value: datetime | None, zone: tzinfo | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if value is None:
        return _BLANK
    return value.astimezone(zone).strftime(fmt)


def _content_bottom(document: QTextDocument) -> float:
    """返回文档实际排版内容的最底端 Y 坐标（设备像素）。"""
    layout = document.documentLayout()
    bottom = 0.0
    for frame in document.rootFrame().childFrames():
        rect = layout.frameBoundingRect(frame)
        if rect.isValid():
            bottom = max(bottom, rect.bottom())
    block = document.begin()
    while block.isValid():
        if block.text().strip():
            rect = layout.blockBoundingRect(block)
            if rect.isValid():
                bottom = max(bottom, rect.bottom())
        block = block.next()
    return bottom


def _make_text_document(device: QPagedPaintDevice, width: int, page_height: int) -> QTextDocument:
    """创建配置好字体、换行和版心尺寸的 ``QTextDocument``。"""
    text_document = QTextDocument()
    text_document.documentLayout().setPaintDevice(device)
    text_document.setDocumentMargin(0)
    font = QFont(SANS)
    font.setFamilies([SANS, CJK])
    font.setPointSizeF(9)
    text_document.setDefaultFont(font)
    # 没有空格的长串（批号、样品名）也要能换行，否则会撑出版心。
    option = text_document.defaultTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    text_document.setDefaultTextOption(option)
    text_document.setPageSize(QSizeF(width, page_height))
    return text_document


def ensure_gui_application() -> QGuiApplication:
    """取得 ``QGuiApplication``；没有时用 ``offscreen`` 平台创建一个（无窗口环境）。

    已经有应用（界面进程里是 ``QApplication``）时直接返回它。

    Returns:
        应用对象。
    """
    global _app
    existing = QGuiApplication.instance()
    if existing is not None:
        return existing  # type: ignore[return-value]
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _app = QGuiApplication([])
    return _app


def configure_printer(printer: QPagedPaintDevice) -> None:
    """让打印机或预览设备用和 PDF 一样的纸张和页边距（A4）。

    Args:
        printer: ``QPrinter``（预览、打印用的分页设备）。
    """
    printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    printer.setPageMargins(MARGINS_MM, QPageLayout.Unit.Millimeter)


def ensure_fonts() -> bool:
    """Check whether the requested system report fonts are installed.

    Returns:
        True when Times New Roman, SimSun and SimHei are available; missing fonts fall back.
    """
    global _fonts_loaded, _report_fonts_available
    ensure_gui_application()
    if not _fonts_loaded:
        families = set(QFontDatabase.families())
        _report_fonts_available = all(name in families for name in (SANS, CJK, TITLE))
        if SANS not in families:
            _log.warning("报告字体 %s 不可用，报告回退到系统字体", SANS)
        if CJK not in families:
            _log.warning("报告字体 %s 不可用，报告回退到系统字体", CJK)
        if TITLE not in families:
            _log.warning("报告字体 %s 不可用，报告回退到系统字体", TITLE)
        _fonts_loaded = True
    return _report_fonts_available


class ReportRenderer:
    """把 :class:`ReportDocument` 排版成 PDF，或画到打印机、预览设备上。"""

    def __init__(self, *, zone: tzinfo | None = None) -> None:
        """创建渲染器。

        Args:
            zone: 显示时间用的时区，默认本机时区。
        """
        self._zone = zone
        self.last_ideal_width = 0.0
        """最近一次排版里内容的理想宽度（设备像素），测试用来检查没有超出版心。"""
        self.last_page_width = 0.0
        """最近一次排版的版心宽度（设备像素）。"""
        self.last_signature_rect = QRectF()
        """最近一次排版里签名区域的固定绘制矩形（设备像素）。"""
        self.last_signature_page = 0
        """最近一次排版里签名区域所在的页码（从 1 开始）。"""

    # ------------------------------------------------------------------ 输出 PDF

    def render_pdf(self, document: ReportDocument, texts: ReportTexts) -> tuple[bytes, int]:
        """生成 A4 PDF（未签名）。

        Args:
            document: 报告内容。
            texts: 报告语言的文字。

        Returns:
            ``(PDF 字节, 页数)``。

        Raises:
            RuntimeError: 排版或输出失败。
        """
        ensure_fonts()
        buffer = QBuffer()
        if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
            raise RuntimeError("无法创建内存缓冲区")
        writer = QPdfWriter(buffer)
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setPageMargins(MARGINS_MM, QPageLayout.Unit.Millimeter)
        writer.setResolution(PDF_RESOLUTION)
        writer.setPdfVersion(QPagedPaintDevice.PdfVersion.PdfVersion_1_6)
        first = document.sections[0].experiment_id if document.sections else ""
        writer.setTitle(texts.s(S.META_TITLE, id=first))
        writer.setCreator("GelInspect")
        pages = self.paint(document, texts, writer)
        buffer.close()
        data = bytes(buffer.data().data())
        if not data.startswith(b"%PDF"):
            raise RuntimeError("PDF 输出为空")
        return data, pages

    # ------------------------------------------------------------------ 排版与绘制

    def paint(self, document: ReportDocument, texts: ReportTexts, device: QPagedPaintDevice) -> int:
        """把报告画到分页设备上（PDF 写入器、打印机或预览）。

        Args:
            document: 报告内容。
            texts: 报告语言的文字。
            device: 分页设备，页面尺寸和页边距取自设备本身。

        Returns:
            总页数。

        Raises:
            RuntimeError: 无法在设备上开始绘制。
        """
        ensure_fonts()
        resolution = device.logicalDpiX()
        paint_rect = device.pageLayout().paintRectPixels(resolution)
        width, height = paint_rect.width(), paint_rect.height()
        footer = round(FOOTER_MM / 25.4 * resolution)
        page_height = height - footer
        sig_height = round(SIGNATURE_MM / 25.4 * resolution)
        sig_gap = round(SIGNATURE_GAP_MM / 25.4 * resolution)
        logical_width = round(width * 96.0 / resolution)

        body_document = _make_text_document(device, width, page_height)
        body_document.setHtml(
            render_html(
                document, texts, width_px=logical_width, zone=self._zone, include_images=False
            )
        )
        body_document.setPageSize(QSizeF(width, page_height))
        data_pages = max(1, body_document.pageCount())

        # 计算正文末页已占高度；剩余空间不足以容纳固定签名区时，顺延到下一页同样位置。
        content_bottom = _content_bottom(body_document)
        used_on_last_page = max(0.0, content_bottom - (data_pages - 1) * page_height)
        if used_on_last_page <= page_height - sig_height - sig_gap:
            sig_page = data_pages - 1
            report_pages = data_pages
        else:
            sig_page = data_pages
            report_pages = data_pages + 1

        images_html = render_images_html(document, texts, width_px=logical_width, zone=self._zone)
        images_document: QTextDocument | None = None
        image_pages = 0
        if images_html:
            images_document = _make_text_document(device, width, page_height)
            for experiment_id, pairs in document.images.items():
                for pair in pairs:
                    for phase, image in (("before", pair.before), ("after", pair.after)):
                        if image is not None:
                            images_document.addResource(
                                QTextDocument.ResourceType.ImageResource,
                                QUrl(image_resource_name(experiment_id, pair.row_index, phase)),
                                image,
                            )
            images_document.setHtml(images_html)
            images_document.setPageSize(QSizeF(width, page_height))
            image_pages = max(1, images_document.pageCount())

        total_pages = report_pages + image_pages
        self.last_ideal_width = max(
            body_document.idealWidth(),
            images_document.idealWidth() if images_document is not None else 0.0,
        )
        self.last_page_width = float(width)
        sig_top = page_height - sig_height
        self.last_signature_rect = QRectF(0, sig_top, width, sig_height)
        self.last_signature_page = sig_page + 1

        painter = QPainter()
        if not painter.begin(device):
            raise RuntimeError("无法在输出设备上开始绘制")
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            digest = document.content_digest()
            section = document.sections[0] if document.sections else None
            for page in range(report_pages):
                if page:
                    device.newPage()
                if page < data_pages:
                    painter.save()
                    painter.translate(0, -page * page_height)
                    body_document.drawContents(
                        painter, QRectF(0, page * page_height, width, page_height)
                    )
                    painter.restore()
                if page == sig_page and section is not None:
                    self._signature_block(
                        painter,
                        document,
                        section,
                        texts,
                        width,
                        sig_top,
                        sig_height,
                        resolution,
                    )
                self._footer(
                    painter,
                    document,
                    texts,
                    digest,
                    page + 1,
                    total_pages,
                    width,
                    page_height,
                    footer,
                )
            if images_document is not None:
                for img_page in range(image_pages):
                    device.newPage()
                    painter.save()
                    painter.translate(0, -img_page * page_height)
                    images_document.drawContents(
                        painter, QRectF(0, img_page * page_height, width, page_height)
                    )
                    painter.restore()
                    self._footer(
                        painter,
                        document,
                        texts,
                        digest,
                        report_pages + img_page + 1,
                        total_pages,
                        width,
                        page_height,
                        footer,
                    )
        finally:
            painter.end()
        return total_pages

    def _signature_block(
        self,
        painter: QPainter,
        document: ReportDocument,
        section: ExperimentSection,
        texts: ReportTexts,
        width: int,
        top: int,
        height: int,
        resolution: int,
    ) -> None:
        """在页面最下方（页脚之上）绘制固定高度的无边框电子签名落款区。"""
        painter.save()
        col_gap = round(8.0 / 25.4 * resolution)
        col_width = (width - col_gap) / 2.0
        left_x = 0.0
        right_x = col_width + col_gap

        pad_top = round(height * 0.08)
        label_h = round(height * 0.18)
        slot_h = round(height * 0.48)
        meta_h = round(height * 0.18)
        label_y = top + pad_top
        slot_y = label_y + label_h
        meta_y = slot_y + slot_h

        align_left = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        label_font = QFont(SANS)
        label_font.setFamilies([SANS, CJK])
        label_font.setPointSizeF(8.5)

        value_font = QFont(SANS)
        value_font.setFamilies([SANS, CJK])
        value_font.setPointSizeF(9.0)
        value_font.setWeight(QFont.Weight.DemiBold)

        unsigned_font = QFont(SANS)
        unsigned_font.setFamilies([SANS, CJK])
        unsigned_font.setPointSizeF(9.0)

        meta_font = QFont(SANS)
        meta_font.setFamilies([SANS, CJK])
        meta_font.setPointSizeF(8.0)

        ink_color = QColor(INK)
        muted_color = QColor(MUTED)
        warn_color = QColor(WARN)

        # 左列：实验操作人
        painter.setFont(label_font)
        painter.setPen(muted_color)
        painter.drawText(
            QRectF(left_x, label_y, col_width, label_h),
            align_left,
            texts.s(S.SIG_OPERATOR),
        )
        painter.setFont(value_font)
        painter.setPen(ink_color)
        painter.drawText(
            QRectF(left_x, slot_y, col_width, slot_h),
            align_left,
            section.operator_name,
        )
        painter.setFont(meta_font)
        painter.setPen(muted_color)
        operator_meta = f"{section.operator_name} · {_stamp(section.started_at, self._zone)}"
        painter.drawText(
            QRectF(left_x, meta_y, col_width, meta_h),
            align_left,
            operator_meta,
        )

        # 右列：报告签署人
        painter.setFont(label_font)
        painter.setPen(muted_color)
        painter.drawText(
            QRectF(right_x, label_y, col_width, label_h),
            align_left,
            texts.s(S.SIG_SIGNER),
        )
        is_signed = document.signed or section.state is ExperimentState.SIGNED
        sig_img = (
            QImage.fromData(section.signer_signature_png)
            if is_signed and section.signer_signature_png
            else QImage()
        )
        if is_signed and not sig_img.isNull():
            max_sig_w = min(col_width, round(40.0 / 25.4 * resolution))
            scaled = sig_img.size().scaled(
                round(max_sig_w), slot_h, Qt.AspectRatioMode.KeepAspectRatio
            )
            img_y = slot_y + (slot_h - scaled.height()) / 2.0
            painter.drawImage(QRectF(right_x, img_y, scaled.width(), scaled.height()), sig_img)
        elif is_signed:
            painter.setFont(value_font)
            painter.setPen(ink_color)
            painter.drawText(
                QRectF(right_x, slot_y, col_width, slot_h),
                align_left,
                section.signer_name or _BLANK,
            )
        else:
            painter.setFont(unsigned_font)
            painter.setPen(warn_color)
            painter.drawText(
                QRectF(right_x, slot_y, col_width, slot_h),
                align_left,
                texts.s(S.UNSIGNED),
            )

        painter.setFont(meta_font)
        painter.setPen(muted_color)
        signer_meta = (
            f"{section.signer_name} · {_stamp(section.signed_at, self._zone)}"
            if section.signer_name is not None and section.signed_at is not None
            else _BLANK
        )
        painter.drawText(
            QRectF(right_x, meta_y, col_width, meta_h),
            align_left,
            signer_meta,
        )
        painter.restore()

    def _footer(
        self,
        painter: QPainter,
        document: ReportDocument,
        texts: ReportTexts,
        digest: str,
        page: int,
        pages: int,
        width: int,
        top: int,
        height: int,
    ) -> None:
        """画页脚：声明、版权、内容摘要和页码。"""
        painter.save()
        pad = round(height * 0.12)
        painter.setPen(Qt.GlobalColor.black)
        painter.drawLine(0, top + pad, width, top + pad)
        notes = QFont(SANS)
        notes.setFamilies([SANS, CJK])
        notes.setPointSizeF(7)
        painter.setFont(notes)
        painter.setPen(Qt.GlobalColor.darkGray)
        statement = texts.s(S.FOOT_SIGNED if document.signed else S.FOOT_UNSIGNED)
        holder = document.copyright_holder
        if holder == DEFAULT_HOLDER:
            holder = texts.s(S.HOLDER_PLACEHOLDER)
        elif holder == SOURCES[S.CLIENT_COMPANY]:
            holder = texts.s(S.CLIENT_COMPANY)  # 默认的甲方公司名称按报告语言显示
        copyright_text = texts.s(S.FOOT_COPYRIGHT, holder=holder)
        line_height = round((height - pad) / 3)
        wrap = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        painter.drawText(
            QRectF(0, top + pad * 1.6, width, line_height * 2),
            int(wrap),
            f"{statement} {copyright_text}",
        )
        # 摘要标签含汉字，按系统 SimSun 字体回退绘制；摘要数字使用 Times New Roman。
        mono = QFont(MONO)
        mono.setFamilies([MONO, CJK])
        mono.setPointSizeF(6.5)
        base = top + pad * 1.6 + line_height * 2
        label = f"{texts.s(S.FOOT_DIGEST)} "
        painter.setFont(notes)
        label_width = QFontMetricsF(notes, painter.device()).horizontalAdvance(label)
        flags = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        painter.drawText(QRectF(0, base, width * 0.78, line_height), flags, label)
        painter.setFont(mono)
        painter.drawText(
            QRectF(label_width, base, max(0.0, width * 0.78 - label_width), line_height),
            flags,
            digest,
        )
        painter.setFont(notes)
        painter.drawText(
            QRectF(width * 0.78, base, width * 0.22, line_height),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            texts.s(S.FOOT_PAGE, page=page, total=pages),
        )
        painter.restore()
