"""
PDF Payslip Generator for Ethiopian Payroll Engine

Uses ReportLab to generate professional payslips in PDF format.
Output: A4-sized PDF with company header, employee details, earnings,
deductions, and net pay summary.

Fonts: Helvetica for Latin and digits; embedded NotoSansEthiopic for Amharic.
"""

import base64
import os
import re
import zlib
from datetime import date
from decimal import Decimal
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor, white
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, SimpleDocTemplate, Spacer, TableStyle
from reportlab.platypus import Paragraph as _Paragraph
from reportlab.platypus import Table as _Table

from payroll_engine.ethiopian_calendar import format_ethiopian_period

# Register NotoSansEthiopic font
_FONT_DIR = os.path.join(os.path.dirname(__file__), 'fonts')
_FONT_PATH = os.path.join(_FONT_DIR, 'NotoSansEthiopic-Regular.ttf')
_FONT_REGISTERED = False


def _item_label(line_item):
    """Bilingual display label for one engine line item.

    Labels come from PayItemType.name_en / name_am via the engine's line item,
    never from a hardcoded string in this module. A per-employee custom_label
    wins over the type name, and if only one language is available we show just
    that rather than a half-empty "Label /".
    """
    en = (line_item.get('item_label') or '').strip()
    am = (line_item.get('item_label_am') or '').strip()
    if en and am and en != am:
        return f'{en} / {am}'
    return en or am or (line_item.get('item_key') or '').strip()


def _ensure_font():
    global _FONT_REGISTERED
    if _FONT_REGISTERED:
        return
    if os.path.exists(_FONT_PATH):
        pdfmetrics.registerFont(TTFont('NotoSansEthiopic', _FONT_PATH))
        _FONT_REGISTERED = True


_ensure_font()


_PDF_HEADER_RE = re.compile(rb'^%PDF-(\d+\.\d+)(?:\r\n|\r|\n)')
_PDF_OBJ_RE = re.compile(rb'^(\d+)\s+(\d+)\s+obj\b')
_PDF_STREAM_RE = re.compile(rb'(?<![A-Za-z0-9])stream[ \t]*(?:\r\n|\r|\n)')
_PDF_ENDSTREAM_RE = re.compile(rb'\s*endstream\b')
_PDF_ENDOBJ_RE = re.compile(rb'\s*endobj\b')
_PDF_LENGTH_RE = re.compile(rb'/Length\s+(?:(\d+)\s+(\d+)\s+R\b|(\d+))')
_PDF_ROOT_RE = re.compile(rb'/Root\s+(\d+)\s+(\d+)\s+R\b')
_PDF_PAGES_RE = re.compile(rb'/Pages\s+(\d+)\s+(\d+)\s+R\b')
_PDF_KIDS_RE = re.compile(rb'/Kids\s*\[([^\]]*)\]', re.S)
_PDF_REF_RE = re.compile(rb'(\d+)\s+(\d+)\s+R\b')
_PDF_FILTER_RE = re.compile(rb'/Filter\s*(?:\[([^\]]*)\]|(/[A-Za-z0-9._-]+))')


class _InvalidPdfError(ValueError):
    """Internal signal that PDF bytes fail structural validation."""


def _pdf_object_header(data, offset):
    if offset < 0 or offset >= len(data):
        raise _InvalidPdfError('object offset out of range')
    match = _PDF_OBJ_RE.match(data[offset : offset + 64])
    if match is None:
        raise _InvalidPdfError('object header missing')
    return int(match.group(1)), int(match.group(2)), offset + match.end()


def _decode_pdf_stream(raw, dictionary):
    filter_match = _PDF_FILTER_RE.search(dictionary)
    if filter_match is None:
        return raw
    group = filter_match.group(1) or filter_match.group(2) or b''
    names = re.findall(rb'/([A-Za-z0-9._-]+)', group)
    decoded = raw
    for name in names:
        try:
            if name == b'ASCIIHexDecode':
                stripped = re.sub(rb'\s+', b'', decoded)
                if not stripped.endswith(b'>'):
                    raise _InvalidPdfError('unterminated ASCIIHex stream')
                hex_data = stripped[:-1]
                if len(hex_data) % 2:
                    hex_data += b'0'
                decoded = bytes.fromhex(hex_data.decode('ascii'))
            elif name == b'ASCII85Decode':
                stripped = re.sub(rb'\s+', b'', decoded)
                if not stripped.endswith(b'~>'):
                    raise _InvalidPdfError('unterminated ASCII85 stream')
                stripped = stripped[:-2]
                if stripped.startswith(b'<~'):
                    stripped = stripped[2:]
                decoded = base64.a85decode(stripped, adobe=False)
            elif name == b'FlateDecode':
                decoded = zlib.decompress(decoded)
            else:
                # An unsupported image/font filter still has a verified
                # stream boundary and /Length; its payload is not interpreted.
                return None
        except (ValueError, zlib.error, UnicodeDecodeError) as exc:
            raise _InvalidPdfError('stream payload cannot be decoded') from exc
    return decoded


def _parse_pdf_xref(data):
    eof_pos = data.rfind(b'%%EOF')
    if eof_pos < 0 or len(data) - (eof_pos + 5) > 1024:
        raise _InvalidPdfError('missing %%EOF')
    if data[eof_pos + 5 :].strip():
        raise _InvalidPdfError('data after %%EOF')
    startxref_pos = data.rfind(b'startxref', 0, eof_pos)
    if startxref_pos < 0 or eof_pos - startxref_pos > 128:
        raise _InvalidPdfError('missing startxref')
    sx_match = re.fullmatch(rb'startxref[ \t\r\n]+(\d+)[ \t\r\n]+', data[startxref_pos:eof_pos])
    if sx_match is None:
        raise _InvalidPdfError('malformed startxref')
    xref_offset = int(sx_match.group(1))
    if not data.startswith(b'xref', xref_offset):
        # ReportLab writes payslips with a classic xref table. Rejecting
        # unknown layouts fails closed instead of guessing at damaged bytes.
        raise _InvalidPdfError('classic xref table missing')
    pos = xref_offset + 4
    if pos >= len(data) or data[pos : pos + 1] not in b' \t\r\n\f\x00':
        raise _InvalidPdfError('xref header malformed')

    entries = {}
    trailer_pos = None
    while pos < len(data):
        while pos < len(data) and data[pos : pos + 1] in b' \t\r\n\f\x00':
            pos += 1
        if data.startswith(b'trailer', pos):
            trailer_pos = pos + len(b'trailer')
            break
        header = re.match(rb'(\d+)[ \t]+(\d+)[ \t]*(?:\r\n|\r|\n)', data[pos : pos + 64])
        if header is None:
            raise _InvalidPdfError('xref subsection malformed')
        start = int(header.group(1))
        count = int(header.group(2))
        if count <= 0 or count > 1_000_000:
            raise _InvalidPdfError('xref subsection count invalid')
        pos += header.end()
        for index in range(count):
            entry = re.match(rb'(\d+)[ \t]+(\d+)[ \t]+([nf])[ \t]*(?:\r\n|\r|\n)?', data[pos : pos + 64])
            if entry is None:
                raise _InvalidPdfError('xref entry malformed')
            obj_offset = int(entry.group(1))
            generation = int(entry.group(2))
            in_use = entry.group(3) == b'n'
            pos += entry.end()
            if in_use:
                entries[start + index] = (obj_offset, generation)
    if trailer_pos is None:
        raise _InvalidPdfError('trailer missing')
    trailer_end = data.find(b'startxref', trailer_pos, eof_pos)
    if trailer_end < 0:
        raise _InvalidPdfError('trailer not terminated')
    trailer = data[trailer_pos:trailer_end].strip()
    if not trailer.startswith(b'<<') or not trailer.endswith(b'>>'):
        raise _InvalidPdfError('trailer dictionary malformed')
    return entries, trailer


def _pdf_read_object(data, offset, entries):
    obj_num, generation, body_start = _pdf_object_header(data, offset)
    stream_match = _PDF_STREAM_RE.search(data, body_start)
    endobj_match = re.search(rb'(?<![A-Za-z0-9])endobj\b', data[body_start:])
    endobj_abs = body_start + endobj_match.start() if endobj_match else -1
    if stream_match is not None and (endobj_abs < 0 or stream_match.start() < endobj_abs):
        dictionary = data[body_start : stream_match.start()]
        length_match = _PDF_LENGTH_RE.search(dictionary)
        if length_match is None:
            raise _InvalidPdfError('stream /Length missing')
        if length_match.group(1) is not None:
            ref_num = int(length_match.group(1))
            ref_gen = int(length_match.group(2))
            ref = entries.get(ref_num)
            if ref is None or ref[1] != ref_gen:
                raise _InvalidPdfError('indirect stream /Length missing')
            ref_num_found, ref_gen_found, ref_body_start = _pdf_object_header(data, ref[0])
            if ref_num_found != ref_num or ref_gen_found != ref_gen:
                raise _InvalidPdfError('indirect /Length object mismatch')
            ref_end = re.search(rb'(?<![A-Za-z0-9])endobj\b', data[ref_body_start:])
            if ref_end is None:
                raise _InvalidPdfError('indirect /Length object unterminated')
            length_value = data[ref_body_start : ref_body_start + ref_end.start()].strip()
            if not length_value.isdigit():
                raise _InvalidPdfError('indirect /Length is not an integer')
            stream_length = int(length_value)
        else:
            stream_length = int(length_match.group(3))
        stream_start = stream_match.end()
        stream_end = stream_start + stream_length
        if stream_end > len(data):
            raise _InvalidPdfError('stream /Length exceeds file')
        raw_stream = data[stream_start:stream_end]
        endstream_match = _PDF_ENDSTREAM_RE.match(data, stream_end)
        if endstream_match is None:
            raise _InvalidPdfError('endstream missing or misaligned')
        endobj_after = _PDF_ENDOBJ_RE.match(data, endstream_match.end())
        if endobj_after is None:
            raise _InvalidPdfError('endobj missing after stream')
        decoded = _decode_pdf_stream(raw_stream, dictionary)
        body = dictionary
        has_stream = True
    else:
        if endobj_abs < 0:
            raise _InvalidPdfError('endobj missing')
        if endobj_match is not None:
            # endobj_abs already anchored relative to body_start
            pass
        body = data[body_start:endobj_abs]
        decoded = None
        has_stream = False
    return {
        'num': obj_num,
        'gen': generation,
        'body': body,
        'has_stream': has_stream,
        'decoded': decoded,
    }


def _pdf_object(data, obj_num, entries, cache):
    if obj_num in cache:
        return cache[obj_num]
    if obj_num not in entries:
        raise _InvalidPdfError(f'object {obj_num} not in xref')
    obj_offset, expected_gen = entries[obj_num]
    parsed = _pdf_read_object(data, obj_offset, entries)
    if parsed['num'] != obj_num or parsed['gen'] != expected_gen:
        raise _InvalidPdfError('object header does not match xref')
    cache[obj_num] = parsed
    return parsed


def _pdf_bytes_readable(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return False
    data = bytes(data)
    header = _PDF_HEADER_RE.match(data[:32])
    if header is None or len(data) < 64:
        return False
    try:
        entries, trailer = _parse_pdf_xref(data)
        root_match = _PDF_ROOT_RE.search(trailer)
        size_match = re.search(rb'/Size\s+(\d+)\b', trailer)
        if root_match is None or size_match is None:
            raise _InvalidPdfError('trailer missing /Root or /Size')
        root_num = int(root_match.group(1))
        if root_num not in entries:
            raise _InvalidPdfError('catalog not in xref')
        if entries and max(entries) >= int(size_match.group(1)):
            raise _InvalidPdfError('/Size smaller than xref object count')
        cache = {}
        for obj_num in entries:
            _pdf_object(data, obj_num, entries, cache)
        catalog = _pdf_object(data, root_num, entries, cache)
        if not re.search(rb'/Type\s*/Catalog\b', catalog['body']):
            raise _InvalidPdfError('catalog /Type missing')
        pages_match = _PDF_PAGES_RE.search(catalog['body'])
        if pages_match is None:
            raise _InvalidPdfError('catalog /Pages missing')
        pages_num = int(pages_match.group(1))
        if pages_num not in entries:
            raise _InvalidPdfError('page tree not in xref')
        seen = set()
        page_count = 0

        def walk_pages(tree_num, depth):
            nonlocal page_count
            if depth > 64 or tree_num in seen or tree_num not in entries:
                raise _InvalidPdfError('invalid page tree')
            seen.add(tree_num)
            node = _pdf_object(data, tree_num, entries, cache)['body']
            if re.search(rb'/Type\s*/Pages\b', node):
                kids_match = _PDF_KIDS_RE.search(node)
                if kids_match is None:
                    raise _InvalidPdfError('/Kids missing')
                refs = _PDF_REF_RE.findall(kids_match.group(1))
                if not refs:
                    raise _InvalidPdfError('/Kids empty')
                subtotal = 0
                for ref in refs:
                    subtotal += walk_pages(int(ref[0]), depth + 1)
                count_match = re.search(rb'/Count\s+(\d+)\b', node)
                if count_match is not None and int(count_match.group(1)) != subtotal:
                    raise _InvalidPdfError('/Count mismatch')
                return subtotal
            if re.search(rb'/Type\s*/Page\b', node):
                page_count += 1
                return 1
            raise _InvalidPdfError('page tree node has unknown /Type')

        walk_pages(pages_num, 0)
        if page_count < 1:
            raise _InvalidPdfError('PDF has no pages')
        return True
    except (_InvalidPdfError, ValueError, KeyError, IndexError, TypeError, OverflowError):
        return False


def pdf_bytes_are_readable(data):
    """Return True only for structurally complete PDF bytes.

    Validates the header, xref table, every in-use object, stream boundaries
    and known filters, trailer /Root and /Size, and a non-empty page tree.
    This is deliberately stricter than checking for a ``%PDF-`` prefix so a
    truncated or damaged payslip file cannot be served as readable.
    """
    try:
        return bool(_pdf_bytes_readable(data))
    except Exception:
        # Validation must never turn a damaged file into a server error.
        return False


def pdf_file_is_readable(path):
    """Return True when *path* holds structurally complete PDF bytes."""
    if not path:
        return False
    try:
        if not os.path.isfile(path):
            return False
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError:
        return False
    return pdf_bytes_are_readable(data)


def _ensure_pdf(payslip, emp, company_info=None):
    """Ensure a payslip has a generated PDF. Returns the file path.

    Handles race conditions: if two requests hit the same payslip
    simultaneously, only one generates. The other reads the result.

    State machine: not_generated → generating → generated / failed
    """
    from payroll_engine import db

    # Fast path: already generated and the file is present and readable.
    if payslip.pdf_status == 'generated' and pdf_file_is_readable(payslip.pdf_file_path):
        return payslip.pdf_file_path

    # Try to claim the 'generating' state (race-condition guard)
    # Use a DB-level atomic update so only one request wins
    from sqlalchemy import update

    from payroll_engine.models import Payslip

    result = db.session.execute(
        update(Payslip)
        .where(Payslip.id == payslip.id, Payslip.pdf_status != 'generating')
        .values(pdf_status='generating')
    )
    db.session.flush()

    if result.rowcount == 0:
        # Another request claimed it — wait and read the result
        import time

        for _ in range(50):  # Up to 5 seconds
            db.session.expire(payslip)
            if payslip.pdf_status == 'generated' and pdf_file_is_readable(payslip.pdf_file_path):
                return payslip.pdf_file_path
            if payslip.pdf_status == 'failed':
                raise RuntimeError(f'PDF generation previously failed for payslip {payslip.id}')
            time.sleep(0.1)
        # Timed out — try generating anyway

    # We claimed 'generating' — build the data and generate
    try:
        from payroll_engine.frozen_payslip import payslip_pdf_figures
        from payroll_engine.payroll import generate_calculation_flow

        emp_data = {
            'id': emp.employee_id,
            'name': emp.name,
            # Frozen month figures, never today's employee record.
            **payslip_pdf_figures(payslip),
            'bank': emp.bank_or_telebirr or '',
            'department': emp.department or '',
            'position': emp.position or '',
            'period': '',
            'tax_explanation': '',
        }
        from payroll_engine.services.worksheet_review import published_row

        snapshot = published_row(payslip)
        if snapshot:
            emp_data.update(snapshot)
            emp_data['period'] = format_ethiopian_period(date.fromisoformat(snapshot['worksheet_period_start']))
        from payroll_engine.rule_errors import MissingPayrollRuleError, PayrollRuleLookupError

        try:
            emp_data['calc_flow'] = None if emp_data.get('correction_note') else generate_calculation_flow(emp_data)
        except (MissingPayrollRuleError, PayrollRuleLookupError):
            emp_data['calc_flow'] = None

        # Get period from the payroll run
        from payroll_engine.models import PayrollRun

        run = PayrollRun.query.filter_by(id=payslip.payroll_run_id, company_id=payslip.company_id).first()
        if run and not snapshot:
            emp_data['period'] = run.period or (format_ethiopian_period(run.run_date) if run.run_date else '')

        if company_info is None:
            from payroll_engine.models import Company

            company = db.session.get(Company, run.company_id) if run else None
            company_info = {
                'name': company.name if company else 'Company',
                'address': company.address if company else '',
                'tin': company.tin if company else '',
                'phone': company.phone if company else '',
                'logo_path': os.path.join('payroll_engine', 'static', company.logo_path)
                if company and company.logo_path
                else '',
            }

        from flask import current_app

        output_dir = os.path.join(
            current_app.config['UPLOAD_FOLDER'], 'payslips', str(payslip.company_id), str(payslip.payroll_run_id)
        )
        pdf_path = generate_payslip(emp_data, company=company_info, output_dir=output_dir, file_key=str(payslip.id))
        if not pdf_file_is_readable(pdf_path):
            raise RuntimeError('Generated payslip PDF is missing or unreadable')
        payslip.pdf_file_path = pdf_path
        payslip.pdf_status = 'generated'
        db.session.flush()
        return pdf_path

    except Exception:
        payslip.pdf_status = 'failed'
        db.session.flush()
        raise


def _money_text(value) -> str:
    """Money for PDF text: negatives get a leading minus, positives a plain form."""
    amount = Decimal(str(value))
    return f"{amount:,.2f}" if amount >= 0 else f"-{abs(amount):,.2f}"


FONT = 'Helvetica'
# Updated2026 design system colors
PRIMARY = HexColor('#2563eb')
ACCENT = HexColor('#1d4ed8')
LIGHT_BG = HexColor('#eff6ff')
DARK_BG = HexColor('#0f172a')
NET_BG = HexColor('#10b981')
GRAY = HexColor('#64748b')
BORDER = HexColor('#e2e8f0')
SUCCESS = HexColor('#10b981')
WARNING = HexColor('#f59e0b')
DANGER = HexColor('#ef4444')


def _bilingual_markup(text):
    # NotoSansEthiopic contains Ethiopic glyphs but lacks Latin letters/digits.
    # Keep Latin in Helvetica and explicitly select the embedded Ethiopic font.
    return re.sub(r'([\u1200-\u139f\u2d80-\u2ddf\uab00-\uab2f]+)', r'<font name="NotoSansEthiopic">\1</font>', text)


def _paragraph(text, *args, **kwargs):
    return _Paragraph(_bilingual_markup(text), *args, **kwargs)


def _table(data, *args, **kwargs):
    style = ParagraphStyle('BilingualCell', fontName=FONT, fontSize=8, leading=11)
    rows = [
        [
            _paragraph(escape(cell), style)
            if isinstance(cell, str) and re.search(r'[\u1200-\u139f\u2d80-\u2ddf\uab00-\uab2f]', cell)
            else cell
            for cell in row
        ]
        for row in data
    ]
    return _Table(rows, *args, **kwargs)


def generate_payslip(
    emp: dict, output_dir: str | None = None, company: dict | None = None, file_key: str | None = None
) -> str:
    """
    Generate a PDF payslip for a single employee.

    Args:
        emp: Employee dict with keys: id, name, basic, allowances, gross,
             tax, pension_employee, pension_employer, net, bank,
             tax_explanation, department, position, period
        output_dir: Directory to save PDF
        company: Company dict with keys: name, address, phone, tin, logo_path

    Returns:
        Absolute path to the generated PDF file
    """
    _ensure_font()

    if output_dir is None:
        output_dir = os.getcwd()
    os.makedirs(output_dir, exist_ok=True)

    from werkzeug.utils import secure_filename

    filename_id = secure_filename(file_key or str(emp['id'])) or 'employee'
    filename = f'payslip_{filename_id}_{date.today().strftime("%Y%m%d")}.pdf'
    filepath = os.path.join(output_dir, filename)

    # Company defaults
    company = company or {}
    company_name = company.get('name', 'Company')
    company_address = company.get('address', '')
    company_tin = company.get('tin', '')
    company_phone = company.get('phone', '')
    logo_path = company.get('logo_path', '')

    # Employee defaults
    department = emp.get('department', '')
    position = emp.get('position', '')
    period = emp.get('period') or format_ethiopian_period(date.today())

    doc = SimpleDocTemplate(
        filepath,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'CustomTitle', parent=styles['Title'], fontName=FONT, textColor=PRIMARY, fontSize=16, spaceAfter=2
    )
    ParagraphStyle(
        'CustomSubtitle',
        parent=styles['Normal'],
        fontName=FONT,
        textColor=ACCENT,
        fontSize=10,
        alignment=TA_CENTER,
        spaceAfter=6,
    )
    section_style = ParagraphStyle(
        'Section', parent=styles['Heading3'], fontName=FONT, textColor=PRIMARY, fontSize=10, spaceBefore=8, spaceAfter=3
    )
    ParagraphStyle('NormalCustom', parent=styles['Normal'], fontName=FONT, fontSize=8, spaceAfter=2)
    ParagraphStyle('Label', parent=styles['Normal'], fontName=FONT, fontSize=8, textColor=PRIMARY)
    ParagraphStyle('Value', parent=styles['Normal'], fontName=FONT, fontSize=8)

    elements = []

    # ── HEADER: Logo + Company Info ──
    header_data = []

    # Logo column
    if logo_path and os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, height=18 * mm, width=18 * mm)
            logo_img.hAlign = 'LEFT'
        except Exception:
            logo_img = _paragraph(f'<b>{company_name[0]}</b>', title_style)
    else:
        # First letter circle as placeholder
        logo_img = _paragraph(
            f'<font size="20" color="#1a5276"><b>{company_name[0].upper()}</b></font>',
            ParagraphStyle('LogoLetter', alignment=TA_CENTER, fontName=FONT),
        )

    # Company info column
    company_lines = [f'<b>{company_name}</b>']
    if company_address:
        company_lines.append(company_address)
    if company_tin:
        company_lines.append(f'TIN: {company_tin}')
    if company_phone:
        company_lines.append(f'Tel: {company_phone}')
    company_info = _paragraph(
        '<br/>'.join(company_lines), ParagraphStyle('CompanyInfo', fontName=FONT, fontSize=9, alignment=TA_LEFT)
    )

    # Period column
    period_info = _paragraph(
        f'<b>Payslip</b><br/>{period}',
        ParagraphStyle('Period', fontName=FONT, fontSize=9, alignment=TA_RIGHT, textColor=PRIMARY),
    )

    header_data.append([logo_img, company_info, period_info])
    header_table = _table(header_data, colWidths=[22 * mm, 100 * mm, 48 * mm])
    header_table.setStyle(
        TableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]
        )
    )
    elements.append(header_table)

    # Divider line
    divider = _table([['']], colWidths=[170 * mm], rowHeights=[1])
    divider.setStyle(
        TableStyle(
            [
                ('LINEABOVE', (0, 0), (-1, 0), 1.5, PRIMARY),
            ]
        )
    )
    elements.append(divider)
    elements.append(Spacer(1, 6))

    # ── EMPLOYEE INFO (bilingual) ──
    info_data = [
        ['Employee ID / የሰራተኛ መለያ:', emp['id'], 'Name / ስም:', emp['name']],
        ['Department / ክፍል:', department or '—', 'Position / የሥራ መደብ:', position or '—'],
        ['Pay Period / የክፍያ ጊዜ:', period, 'Payment / የክፍያ ዘዴ:', emp.get('bank', '—')],
    ]
    info_table = _table(info_data, colWidths=[35 * mm, 48 * mm, 35 * mm, 52 * mm])
    info_table.setStyle(
        TableStyle(
            [
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('TEXTCOLOR', (0, 0), (0, -1), PRIMARY),
                ('TEXTCOLOR', (2, 0), (2, -1), PRIMARY),
                ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
                ('ALIGN', (2, 0), (2, -1), 'RIGHT'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ('TOPPADDING', (0, 0), (-1, -1), 2),
                ('BACKGROUND', (0, 0), (-1, -1), LIGHT_BG),
            ]
        )
    )
    elements.append(info_table)
    elements.append(Spacer(1, 8))

    if emp.get('correction_note'):
        elements.append(_paragraph(escape(emp['correction_note']), styles['Normal']))
        elements.append(Spacer(1, 8))

    # ── EARNINGS ──
    elements.append(_paragraph('Earnings / ገቢዎች', section_style))
    earnings_data = [
        ['Description', 'Amount (ETB)'],
    ]

    # line_items is the elements engine's own breakdown, snapshotted onto the
    # payslip at approval time. It is authoritative when present: the PDF is
    # generated lazily, so recomputing here could diverge from what was paid.
    # Bilingual labels come from PayItemType.name_en / name_am.
    line_items = emp.get('line_items') or []
    earning_lines = [li for li in line_items if li.get('classification') == 'earning' and li.get('earned_amount')]
    deduction_lines = [li for li in line_items if li.get('classification') in ('deduction', 'tax')]

    if earning_lines:
        for li in earning_lines:
            label = _item_label(li)
            if label:
                earnings_data.append([label, f'{li.get("earned_amount", 0):,.2f}'])
    else:
        # Legacy payslip with no engine breakdown (not yet backfilled).
        # A regenerated legacy payslip has no frozen basic (basic=None): omit
        # the split rather than print today's salary for a past month.
        if emp.get('basic') is not None:
            earnings_data.append(['Basic Salary', f'{emp["basic"]:,.2f}'])
        if (emp.get('allowances') or 0) > 0:
            earnings_data.append(['Allowances', f'{emp["allowances"]:,.2f}'])
        if emp.get('ot_pay', 0) > 0:
            earnings_data.append(['Overtime', f'{emp["ot_pay"]:,.2f}'])

    earnings_data.append(['Gross Salary', f'{emp["gross"]:,.2f}'])

    earnings_table = _table(earnings_data, colWidths=[110 * mm, 60 * mm])
    earnings_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
                ('TEXTCOLOR', (0, 0), (-1, 0), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('BACKGROUND', (0, -1), (-1, -1), LIGHT_BG),
                ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(earnings_table)
    elements.append(Spacer(1, 6))

    # ── DEDUCTIONS ──
    elements.append(_paragraph('Deductions / ተቀናሾች', section_style))
    deductions_data = [
        ['Description', 'Amount (ETB)'],
    ]

    # Pension and income tax are engine-managed SYSTEM items. They are always
    # present on the payslip, but when the engine supplied a breakdown we use
    # its labels so a company that renamed them is honoured.
    if deduction_lines:
        for li in deduction_lines:
            label = _item_label(li)
            if label:
                deductions_data.append([label, f'{li.get("earned_amount", 0):,.2f}'])
    else:
        # Pension
        deductions_data.append(['Employee Pension (7%)', f'{emp["pension_employee"]:,.2f}'])

        # Tax with bracket breakdown
        tax_breakdown = emp.get('tax_breakdown')
        if tax_breakdown and tax_breakdown.get('brackets'):
            deductions_data.append(['Income Tax', f'{emp["tax"]:,.2f}'])
            for b in tax_breakdown['brackets']:
                if b['rate_pct'] == 0:
                    label = f'  {b["rate_pct"]}% on first {b["upper"]:,.0f}'
                elif b['upper'] is None:
                    label = f'  {b["rate_pct"]}% on remaining {b["taxable_amount"]:,.0f}'
                else:
                    label = f'  {b["rate_pct"]}% on next {b["taxable_amount"]:,.0f}'
                deductions_data.append([label, f'{b["bracket_tax"]:,.2f}'])
        else:
            deductions_data.append(['Income Tax', f'{emp["tax"]:,.2f}'])

    total_deductions = emp['gross'] - emp['net']
    deductions_data.append(['Total Deductions', f'{total_deductions:,.2f}'])
    deductions_table = _table(deductions_data, colWidths=[110 * mm, 60 * mm])
    deductions_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
                ('TEXTCOLOR', (0, 0), (-1, 0), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('BACKGROUND', (0, -1), (-1, -1), LIGHT_BG),
                ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(deductions_table)
    elements.append(Spacer(1, 4))

    # ── CALCULATION FLOW SUMMARY ──
    flow_data = emp.get('calc_flow')
    if flow_data and flow_data.get('steps'):
        flow_summary = (
            f'Gross {emp["gross"]:,.2f} - total deductions {total_deductions:,.2f} = net {emp["net"]:,.2f} (ETB)'
        )
        elements.append(
            _paragraph(
                flow_summary,
                ParagraphStyle(
                    'FlowSummary',
                    fontName=FONT,
                    fontSize=7,
                    textColor=HexColor('#666666'),
                    alignment=TA_CENTER,
                    spaceAfter=4,
                ),
            )
        )

    elements.append(Spacer(1, 8))

    # ── NET PAY ──
    net_data = [['NET PAY / የተጣራ ክፍያ (ETB)', f'{emp["net"]:,.2f}']]
    net_table = _table(net_data, colWidths=[110 * mm, 60 * mm])
    net_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, -1), NET_BG),
                ('TEXTCOLOR', (0, 0), (-1, -1), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 12),
                ('ALIGN', (0, 0), (0, -1), 'LEFT'),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(net_table)
    elements.append(Spacer(1, 12))

    # ── FOOTER ──
    footer_style = ParagraphStyle(
        'Footer', parent=styles['Normal'], fontName=FONT, fontSize=7, textColor=HexColor('#888888'), alignment=TA_CENTER
    )
    elements.append(_paragraph('This is a computer-generated document. / ይህ ሰነድ በኮምፒውተር የተመረተ ነው።', footer_style))
    from payroll_engine.constants import PENDING_PAYE_NOTICE_TEXT, pending_paye_notice_enabled

    if pending_paye_notice_enabled():
        elements.append(_paragraph(f'<font size="6">{PENDING_PAYE_NOTICE_TEXT}</font>', footer_style))
    if company_tin:
        elements.append(_paragraph(f'{company_name} — TIN: {company_tin}', footer_style))

    doc.build(elements)
    return filepath


def generate_settlement_pdf(
    settlement,
    output_dir: str | None = None,
    company_info: dict | None = None,
    file_key: str | None = None,
) -> str:
    """Generate a signature-ready final-settlement PDF from stored figures only.

    Reads ``FinalSettlement`` columns and the frozen ``calculation_details``;
    never calls the settlement calculator, so the document always shows what
    was stored. Every earning/deduction line, the tax working, the net payment
    and signature/date lines for the employee and the employer are included.

    Args:
        settlement: FinalSettlement row (must be loaded with its employee).
        output_dir: Directory to save the PDF (default: the app upload folder).
        company_info: Company dict with name/address/tin/phone/logo_path.
        file_key: Safe file-name key; defaults to the settlement id.

    Returns:
        Absolute path to the generated PDF.
    """
    from xml.sax.saxutils import escape

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Spacer
    from reportlab.platypus import Paragraph as _Paragraph
    from reportlab.platypus import Table as _Table

    from payroll_engine.ethiopian_calendar import format_ethiopian_period

    _ensure_font()

    from flask import current_app

    if output_dir is None:
        output_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'settlements', str(settlement.company_id))
    os.makedirs(output_dir, exist_ok=True)

    from werkzeug.utils import secure_filename

    filename_id = secure_filename(file_key or str(settlement.id)) or 'settlement'
    filepath = os.path.join(output_dir, f'settlement_{filename_id}.pdf')

    company = company_info or {}
    company_name = company.get('name') or 'Company'
    company_address = company.get('address') or ''
    company_tin = company.get('tin') or ''
    company_phone = company.get('phone') or ''
    logo_path = company.get('logo_path') or ''

    emp = settlement.employee
    details = settlement.calculation_details or {}
    paid_at_text = (
        settlement.paid_at.strftime('%Y-%m-%d %H:%M UTC') if settlement.paid_at else 'Not marked paid yet'
    )
    payer_name = None
    if settlement.paid_by is not None:
        from payroll_engine.models import User

        payer = User.query.filter_by(id=settlement.paid_by).first()
        payer_name = getattr(payer, 'phone', None) or f'user #{settlement.paid_by}'

    doc = SimpleDocTemplate(
        filepath,
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        'SettlementTitle', parent=styles['Title'], fontName=FONT, textColor=PRIMARY, fontSize=16, spaceAfter=2
    )
    subtitle_style = ParagraphStyle(
        'SettlementSubtitle',
        parent=styles['Normal'],
        fontName=FONT,
        textColor=ACCENT,
        fontSize=10,
        alignment=TA_CENTER,
        spaceAfter=6,
    )
    section_style = ParagraphStyle(
        'SettlementSection',
        parent=styles['Heading3'],
        fontName=FONT,
        textColor=PRIMARY,
        fontSize=10,
        spaceBefore=8,
        spaceAfter=3,
    )
    meta_style = ParagraphStyle('Meta', parent=styles['Normal'], fontName=FONT, fontSize=8)

    elements = []

    header_data = []
    if logo_path and os.path.exists(logo_path):
        try:
            logo_img = Image(logo_path, height=18 * mm, width=18 * mm)
            logo_img.hAlign = 'LEFT'
        except Exception:
            logo_img = _paragraph(f'<b>{company_name[0]}</b>', title_style)
    else:
        logo_img = _paragraph(
            f'<font size="20" color="#1a5276"><b>{company_name[0].upper()}</b></font>',
            ParagraphStyle('LogoLetter', alignment=TA_CENTER, fontName=FONT),
        )

    company_lines = [f'<b>{company_name}</b>']
    if company_address:
        company_lines.append(company_address)
    if company_tin:
        company_lines.append(f'TIN: {company_tin}')
    if company_phone:
        company_lines.append(f'Tel: {company_phone}')
    company_info_paragraph = _paragraph(
        '<br/>'.join(company_lines),
        ParagraphStyle('CompanyInfo', fontName=FONT, fontSize=9, alignment=TA_LEFT),
    )

    period_info = _paragraph(
        f'<b>Final settlement</b><br/>{format_ethiopian_period(settlement.end_date)}<br/>'
        f'End date: {settlement.end_date.isoformat()}',
        ParagraphStyle('Period', fontName=FONT, fontSize=9, alignment=TA_RIGHT, textColor=PRIMARY),
    )

    header_data.append([logo_img, company_info_paragraph, period_info])
    header_table = _Table(header_data, colWidths=[22 * mm, 100 * mm, 48 * mm])
    header_table.setStyle(
        TableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                ('ALIGN', (0, 0), (0, 0), 'CENTER'),
                ('ALIGN', (2, 0), (2, 0), 'RIGHT'),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ]
        )
    )
    elements.append(header_table)

    divider = _Table([['']], colWidths=[170 * mm], rowHeights=[1])
    divider.setStyle(TableStyle([('LINEABOVE', (0, 0), (-1, 0), 1.5, PRIMARY)]))
    elements.append(divider)
    elements.append(Spacer(1, 6))

    _title_para = _paragraph('Final settlement / ' + 'የመጨረስ ወጪ', title_style)
    elements.append(_title_para)
    elements.append(_paragraph(f'Employee: {emp.name} ({emp.employee_id})', subtitle_style))

    elements.append(
        _paragraph(
            f'<b>Company:</b> {company_name}<br/>'
            f'<b>Termination reason:</b> {settlement.termination_reason.replace("_", " ").title()}<br/>'
            f'<b>Service period:</b> {settlement.start_date.isoformat()} to {settlement.end_date.isoformat()} '
            f'({settlement.years_of_service} years)<br/>'
            f'<b>Payment method:</b> {settlement.payment_method or "Not specified"}'
            + (f' / reference: {settlement.payment_reference}' if settlement.payment_reference else '')
            + f'<br/><b>Marked paid:</b> {paid_at_text}'
            + (f' by {payer_name}' if settlement.paid_at else '')
        )
    )
    elements.append(Spacer(1, 8))

    # ── EARNINGS (stored only) ──
    elements.append(_paragraph('Earnings / ገቢዎች', section_style))
    earnings_data = [['Description', 'Amount (ETB)']]
    earnings_rows = [
        ('Outstanding salary', settlement.outstanding_salary, 'Taxable'),
        ('Severance pay', settlement.severance_pay, 'Taxable'),
        ('Pay in lieu of notice', settlement.notice_pay, 'Taxable'),
        ('Leave encashment', settlement.leave_encashment, 'Taxable'),
    ]
    for label, amount, taxability in earnings_rows:
        if amount is not None and (Decimal(str(amount)) != 0 or label == 'Outstanding salary'):
            earnings_data.append(
                [
                    f'{label} <font size="7" color="#64748b">({taxability})</font>',
                    f'{_money_text(amount)}',
                ]
            )
    earnings_data.append(
        ['Total Earnings', _money_text(settlement.total_earnings)]
    )
    earnings_table = _Table(earnings_data, colWidths=[110 * mm, 60 * mm])
    earnings_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
                ('TEXTCOLOR', (0, 0), (-1, 0), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('BACKGROUND', (0, -1), (-1, -1), LIGHT_BG),
                ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(earnings_table)
    elements.append(Spacer(1, 6))

    # ── TAX WORKING (stored calculation details) ──
    if details.get('taxable_income') is not None:
        elements.append(_paragraph('Tax working / የግስት መሠረት', section_style))
        tax_data = [['Description', 'Amount (ETB)']]
        if details.get('pension_deducted_before_tax'):
            tax_data.append(['Less employee pension (deducted before tax)', f'- {details.get("pension_off_tax_base", "0.00")}'])
        tax_data.append(['Taxable employment income', f'{Decimal(str(settlement.taxable_income)):,.2f}'])
        if details.get('tax_salary_only') is not None:
            tax_data.append(['Tax on salary alone', str(details.get('tax_salary_only'))])
        if details.get('tax_on_termination_payments') is not None:
            tax_data.append(
                ['Additional tax from severance, notice pay and leave encashment', str(details.get('tax_on_termination_payments'))]
            )
        tax_data.append(['Total income tax', f'{Decimal(str(settlement.tax_on_salary)):,.2f}'])
        tax_table = _Table(tax_data, colWidths=[110 * mm, 60 * mm])
        tax_table.setStyle(
            TableStyle(
                [
                    ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
                    ('TEXTCOLOR', (0, 0), (-1, 0), white),
                    ('FONTNAME', (0, 0), (-1, -1), FONT),
                    ('FONTSIZE', (0, 0), (-1, -1), 8),
                    ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                    ('BACKGROUND', (0, -1), (-1, -1), LIGHT_BG),
                    ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
                    ('TOPPADDING', (0, 0), (-1, -1), 3),
                    ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
                ]
            )
        )
        elements.append(tax_table)
        if details.get('tax_method_note'):
            elements.append(_paragraph(details['tax_method_note'], meta_style))
        elements.append(Spacer(1, 6))

    # ── DEDUCTIONS (stored only) ──
    elements.append(_paragraph('Deductions / ተቀናሾች', section_style))
    deductions_data = [['Description', 'Amount (ETB)']]
    deductions_data.append(['Pension (7% of basic salary)', f'- {Decimal(str(settlement.pension_deduction)):,.2f}'])
    deductions_data.append(
        [
            'Income Tax'
            + (
                ' (salary, severance, notice pay and leave encashment)'
                if details.get('taxable_income') is not None
                else ' on salary portion'
            ),
            f'- {Decimal(str(settlement.tax_on_salary)):,.2f}',
        ]
    )
    if settlement.pending_deductions > 0 or settlement.deduction_details:
        for ded in settlement.deduction_details or []:
            deductions_data.append(
                [
                    f"{ded.get('label', 'Deduction')} ({ded.get('source', '')} #{ded.get('id', '')})",
                    f"- {Decimal(str(ded.get('collected', ded.get('amount', '0')))):,.2f}",
                ]
            )
        deductions_data.append(['Pending Deductions', f'- {Decimal(str(settlement.pending_deductions)):,.2f}'])
    deductions_data.append(['Total Deductions', f'- {Decimal(str(settlement.total_deductions)):,.2f}'])
    deductions_table = _Table(deductions_data, colWidths=[110 * mm, 60 * mm])
    deductions_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, 0), PRIMARY),
                ('TEXTCOLOR', (0, 0), (-1, 0), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 8),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('BACKGROUND', (0, -1), (-1, -1), LIGHT_BG),
                ('GRID', (0, 0), (-1, -1), 0.5, BORDER),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]
        )
    )
    elements.append(deductions_table)
    elements.append(Spacer(1, 6))

    net_data = [
        [
            'NET FINAL PAYMENT (ETB)',
            _money_text(settlement.net_final_payment),
        ]
    ]
    net_table = _Table(net_data, colWidths=[110 * mm, 60 * mm])
    net_table.setStyle(
        TableStyle(
            [
                ('BACKGROUND', (0, 0), (-1, -1), NET_BG),
                ('TEXTCOLOR', (0, 0), (-1, -1), white),
                ('FONTNAME', (0, 0), (-1, -1), FONT),
                ('FONTSIZE', (0, 0), (-1, -1), 12),
                ('ALIGN', (0, 0), (0, -1), 'LEFT'),
                ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                ('TOPPADDING', (0, 0), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(net_table)
    elements.append(Spacer(1, 14))

    elements.append(
        _paragraph(
            'By signing, the employee confirms receipt of the final settlement amount above and the employer '
            'confirms the obligation is settled.',
            meta_style,
        )
    )
    elements.append(Spacer(1, 18))

    signature_data = [
        [meta_style, meta_style],
        [_paragraph('Employee signature / ስም ላይ ሰግ', meta_style), _paragraph('Employer signature / የተማረበ ፍቺ ሰግ', meta_style)],
        [_paragraph('Name: ______________________________', meta_style), _paragraph('Name: ______________________________', meta_style)],
        [_paragraph('Date: ______________', meta_style), _paragraph('Date: ______________', meta_style)],
        [Spacer(1, 16), Spacer(1, 16)],
    ]
    signature_table = _Table(signature_data, colWidths=[85 * mm, 85 * mm])
    signature_table.setStyle(
        TableStyle(
            [
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LINEBELOW', (0, 0), (-1, 0), 0.5, BORDER),
            ]
        )
    )
    elements.append(signature_table)

    footer_style = ParagraphStyle(
        'SettlementFooter', parent=styles['Normal'], fontName=FONT, fontSize=7, textColor=HexColor('#888888'), alignment=TA_CENTER
    )
    elements.append(Spacer(1, 16))
    elements.append(_paragraph('This is a computer-generated document. / ይህ ሰነድ በኮምፒውተር የተመረተ ነው።', footer_style))
    if company_tin:
        elements.append(_paragraph(f'{company_name} — TIN: {company_tin}', footer_style))

    doc.build(elements)
    return filepath
