#!/usr/bin/env python3
"""Native desktop shift calendar. Uses only Python's standard library."""

from datetime import date, timedelta
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

try:
    import tkinter as tk
    from tkinter import filedialog, ttk
except ModuleNotFoundError as error:
    if error.name not in ("tkinter", "_tkinter"):
        raise
    tk = None
    filedialog = None
    ttk = None


MONTHS = (
    "Ianuarie", "Februarie", "Martie", "Aprilie", "Mai", "Iunie",
    "Iulie", "August", "Septembrie", "Octombrie", "Noiembrie", "Decembrie",
)
WEEKDAYS = ("Lun", "Mar", "Mie", "Joi", "Vin", "Sâm", "Dum")
DAY_SLOTS = (0, 3, 5, 6, 8, 9, 11)
WORK_SLOTS = frozenset((*DAY_SLOTS, *(slot + 14 for slot in DAY_SLOTS)))
SLOT_BY_WEEKDAY = (0, 8, 9, 3, 11, 5, 6)
DATA_FILE = Path.home() / ".shift-calendar" / "schedule.json"
ANNUAL_LEAVE_DAYS = 24
ANNUAL_LEAVE_OVERRIDES = {2026: 27}
INITIAL_LEAVE_YEAR = 2026
INITIAL_LEAVE_REMAINING = 5
INITIAL_LEAVE_USED = ANNUAL_LEAVE_OVERRIDES[INITIAL_LEAVE_YEAR] - INITIAL_LEAVE_REMAINING
INITIAL_LEAVE_TRACKING_START = date(2026, 12, 15)

COLORS = {
    "background": "#10151d",
    "surface": "#181f29",
    "raised": "#202a36",
    "border": "#344150",
    "text": "#eef2f8",
    "muted": "#97a3b2",
    "green": "#67e0b0",
    "blue": "#79b8ff",
    "purple": "#c1a0ff",
    "holiday": "#f2c56b",
    "off": "#657181",
}


def build_schedule(anchor, shift, scope):
    """Return all work shifts in the selected month or year."""
    if scope == "year":
        start = date(anchor.year, 1, 1)
        end = date(anchor.year + 1, 1, 1)
    else:
        start = date(anchor.year, anchor.month, 1)
        end = date(anchor.year + (anchor.month == 12), anchor.month % 12 + 1, 1)

    phase = SLOT_BY_WEEKDAY[anchor.weekday()] + (14 if shift == "night" else 0)
    schedule = {}
    current = start
    while current < end:
        cycle_slot = (phase + (current - anchor).days) % 28
        if cycle_slot in WORK_SLOTS:
            schedule[current.isoformat()] = "day" if cycle_slot < 14 else "night"
        current += timedelta(days=1)
    return schedule, start, end


def orthodox_easter(year):
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month = (d + e + 114) // 31
    day = (d + e + 114) % 31 + 1
    julian_date = date(year, month, day)
    gregorian_offset = year // 100 - year // 400 - 2
    return julian_date + timedelta(days=gregorian_offset)


def romanian_legal_holidays(year):
    holidays = {}

    def add(day, name):
        holidays[day] = f"{holidays[day]} / {name}" if day in holidays else name

    fixed_holidays = (
        (1, 1, "Anul Nou"),
        (1, 2, "A doua zi de Anul Nou"),
        (1, 6, "Boboteaza"),
        (1, 7, "Sfântul Ioan Botezătorul"),
        (1, 24, "Unirea Principatelor"),
        (5, 1, "Ziua Muncii"),
        (6, 1, "Ziua Copilului"),
        (8, 15, "Adormirea Maicii Domnului"),
        (11, 30, "Sfântul Andrei"),
        (12, 1, "Ziua Națională"),
        (12, 25, "Crăciunul"),
        (12, 26, "A doua zi de Crăciun"),
    )
    for month, day, name in fixed_holidays:
        add(date(year, month, day), name)

    easter = orthodox_easter(year)
    movable_holidays = (
        (easter - timedelta(days=2), "Vinerea Mare"),
        (easter, "Paștele"),
        (easter + timedelta(days=1), "A doua zi de Paște"),
        (easter + timedelta(days=49), "Rusaliile"),
        (easter + timedelta(days=50), "A doua zi de Rusalii"),
    )
    for day, name in movable_holidays:
        add(day, name)
    return holidays


def annual_leave_summary(year, vacations, today=None):
    """Calculate this year's leave balance, carrying unused days forward."""
    today = today or date.today()
    first_year = min(INITIAL_LEAVE_YEAR, year)
    carryover = 0
    summary = {}

    for leave_year in range(first_year, year + 1):
        total = ANNUAL_LEAVE_OVERRIDES.get(leave_year, ANNUAL_LEAVE_DAYS) + carryover
        opening_used = INITIAL_LEAVE_USED if leave_year == INITIAL_LEAVE_YEAR else 0
        leave_dates = tuple(
            leave_date
            for leave_date in map(date.fromisoformat, vacations)
            if leave_date.year == leave_year
            and (leave_year != INITIAL_LEAVE_YEAR or leave_date >= INITIAL_LEAVE_TRACKING_START)
        )
        performed = opening_used + sum(leave_date <= today for leave_date in leave_dates)
        scheduled = sum(leave_date > today for leave_date in leave_dates)
        remaining = max(0, total - performed - scheduled)
        summary = {
            "total": total,
            "performed": performed,
            "scheduled": scheduled,
            "remaining": remaining,
        }
        carryover = remaining

    return summary


def monthly_shift_summary(year, month, schedule, vacations):
    month_prefix = f"{year:04d}-{month:02d}-"
    summary = {"day": 0, "night": 0, "day_hours": 0, "night_hours": 0}
    for key, shift in schedule.items():
        if not key.startswith(month_prefix):
            continue
        summary[shift] += 1
        if key in vacations:
            continue
        if shift == "day":
            summary["day_hours"] += 12
        elif shift == "night":
            summary["day_hours"] += 4
            summary["night_hours"] += 8
    return summary


def _read_schedule_file(path):
    if not path.exists():
        return {}, set(), "missing"
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        return {}, set(), str(error)

    if not isinstance(stored, dict):
        return {}, set(), "fișierul are un format invalid"

    if "schedule" in stored or "vacations" in stored:
        saved_schedule = stored.get("schedule", {})
        saved_vacations = stored.get("vacations", [])
        if not isinstance(saved_schedule, dict) or not isinstance(saved_vacations, list):
            return {}, set(), "fișierul are un format invalid"
    else:
        saved_schedule = stored
        saved_vacations = []

    schedule = {}
    for key, shift in saved_schedule.items():
        if not isinstance(key, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", key) or shift not in ("day", "night"):
            continue
        try:
            date.fromisoformat(key)
        except ValueError:
            continue
        schedule[key] = shift
    vacations = set()
    for key in saved_vacations:
        if not isinstance(key, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
            continue
        try:
            date.fromisoformat(key)
        except ValueError:
            continue
        vacations.add(key)
    return schedule, vacations, ""


def _write_atomically(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f"{path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(contents)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def read_schedule():
    backup_file = DATA_FILE.with_name(f"{DATA_FILE.name}.bak")
    schedule, vacations, primary_error = _read_schedule_file(DATA_FILE)
    if not primary_error:
        return schedule, vacations, ""

    backup_schedule, backup_vacations, backup_error = _read_schedule_file(backup_file)
    if not backup_error:
        try:
            _write_atomically(DATA_FILE, backup_file.read_bytes())
        except OSError as error:
            message = f"Programul a fost recuperat din copia de siguranță, dar fișierul principal nu a putut fi refăcut: {error}"
        else:
            message = "Programul a fost recuperat din copia de siguranță, iar fișierul principal a fost refăcut."
        return backup_schedule, backup_vacations, message

    if primary_error == "missing" and backup_error == "missing":
        return {}, set(), ""
    errors = []
    if primary_error != "missing":
        errors.append(f"fișier principal: {primary_error}")
    if backup_error != "missing":
        errors.append(f"copie de siguranță: {backup_error}")
    return {}, set(), f"Programul salvat nu a putut fi citit ({'; '.join(errors)})."


def write_schedule(schedule, vacations):
    backup_file = DATA_FILE.with_name(f"{DATA_FILE.name}.bak")
    contents = json.dumps(
        {"schedule": schedule, "vacations": sorted(vacations)},
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    _, _, primary_error = _read_schedule_file(DATA_FILE)
    _, _, backup_error = _read_schedule_file(backup_file)

    if primary_error and backup_error and (primary_error != "missing" or backup_error != "missing"):
        raise OSError("Nu există o copie validă; fișierele existente nu au fost suprascrise.")

    if not primary_error:
        _write_atomically(backup_file, DATA_FILE.read_bytes())
    elif backup_error:
        _write_atomically(backup_file, contents)
    _write_atomically(DATA_FILE, contents)


def write_vacation_report(path, year, vacations):
    month_dates = {month: [] for month in range(1, 13)}
    for key in vacations:
        leave_date = date.fromisoformat(key)
        if leave_date.year == year:
            month_dates[leave_date.month].append(leave_date)

    weekdays = ("luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică")
    worksheets = []
    for month, month_name in enumerate(MONTHS, start=1):
        leave_dates = sorted(month_dates[month])
        if leave_dates:
            rows = [("Data concediului", "Ziua săptămânii")]
            rows.extend(
                (leave_date.isoformat(), weekdays[leave_date.weekday()])
                for leave_date in leave_dates
            )
            worksheets.append((month_name, rows))
    if not worksheets:
        worksheets.append(("Info", [("Raport concedii",), (f"Nu există zile CO în {year}.",)]))

    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    document_rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    content_types_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    ET.register_namespace("", main_ns)
    ET.register_namespace("r", document_rel_ns)
    ET.register_namespace("rel", package_rel_ns)
    ET.register_namespace("ct", content_types_ns)

    def tag(namespace, name):
        return f"{{{namespace}}}{name}"

    content_types = ET.Element(tag(content_types_ns, "Types"))
    ET.SubElement(
        content_types,
        tag(content_types_ns, "Default"),
        {"Extension": "rels", "ContentType": "application/vnd.openxmlformats-package.relationships+xml"},
    )
    ET.SubElement(
        content_types,
        tag(content_types_ns, "Default"),
        {"Extension": "xml", "ContentType": "application/xml"},
    )
    ET.SubElement(
        content_types,
        tag(content_types_ns, "Override"),
        {
            "PartName": "/xl/workbook.xml",
            "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        },
    )
    for index, _ in enumerate(worksheets, start=1):
        ET.SubElement(
            content_types,
            tag(content_types_ns, "Override"),
            {
                "PartName": f"/xl/worksheets/sheet{index}.xml",
                "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
            },
        )

    package_relationships = ET.Element(tag(package_rel_ns, "Relationships"))
    ET.SubElement(
        package_relationships,
        tag(package_rel_ns, "Relationship"),
        {
            "Id": "rId1",
            "Type": f"{document_rel_ns}/officeDocument",
            "Target": "xl/workbook.xml",
        },
    )

    workbook = ET.Element(tag(main_ns, "workbook"))
    sheets = ET.SubElement(workbook, tag(main_ns, "sheets"))
    for index, (sheet_name, _) in enumerate(worksheets, start=1):
        ET.SubElement(
            sheets,
            tag(main_ns, "sheet"),
            {
                "name": sheet_name,
                "sheetId": str(index),
                tag(document_rel_ns, "id"): f"rId{index}",
            },
        )

    workbook_relationships = ET.Element(tag(package_rel_ns, "Relationships"))
    for index, _ in enumerate(worksheets, start=1):
        ET.SubElement(
            workbook_relationships,
            tag(package_rel_ns, "Relationship"),
            {
                "Id": f"rId{index}",
                "Type": f"{document_rel_ns}/worksheet",
                "Target": f"worksheets/sheet{index}.xml",
            },
        )

    workbook_buffer = io.BytesIO()
    with zipfile.ZipFile(workbook_buffer, "w", compression=zipfile.ZIP_DEFLATED) as workbook_file:
        workbook_file.writestr("[Content_Types].xml", ET.tostring(content_types, encoding="utf-8", xml_declaration=True))
        workbook_file.writestr("_rels/.rels", ET.tostring(package_relationships, encoding="utf-8", xml_declaration=True))
        workbook_file.writestr("xl/workbook.xml", ET.tostring(workbook, encoding="utf-8", xml_declaration=True))
        workbook_file.writestr(
            "xl/_rels/workbook.xml.rels",
            ET.tostring(workbook_relationships, encoding="utf-8", xml_declaration=True),
        )
        for index, (_, rows) in enumerate(worksheets, start=1):
            worksheet = ET.Element(tag(main_ns, "worksheet"))
            sheet_data = ET.SubElement(worksheet, tag(main_ns, "sheetData"))
            for row_index, values in enumerate(rows, start=1):
                row = ET.SubElement(sheet_data, tag(main_ns, "row"), {"r": str(row_index)})
                for column_index, value in enumerate(values):
                    cell_reference = f"{chr(ord('A') + column_index)}{row_index}"
                    cell = ET.SubElement(row, tag(main_ns, "c"), {"r": cell_reference, "t": "inlineStr"})
                    inline_string = ET.SubElement(cell, tag(main_ns, "is"))
                    ET.SubElement(inline_string, tag(main_ns, "t")).text = value
            workbook_file.writestr(
                f"xl/worksheets/sheet{index}.xml",
                ET.tostring(worksheet, encoding="utf-8", xml_declaration=True),
            )
    _write_atomically(Path(path), workbook_buffer.getvalue())


class ShiftCalendarApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Calendarul turelor")
        self.root.geometry("1120x780")
        self.root.minsize(900, 660)
        self.root.configure(bg=COLORS["background"])

        self.schedule, self.vacations, load_message = read_schedule()
        today = date.today()
        self.selected_date = today
        self.shift_var = tk.StringVar(value="day")
        self.scope_var = tk.StringVar(value="month")
        self.day_var = tk.StringVar()
        self.month_var = tk.StringVar()
        self.year_var = tk.StringVar()
        self.message_var = tk.StringVar(value=load_message)
        self._holiday_tooltip = None
        self._calendar_cells = []
        self._calendar_dates = []
        self._calendar_holidays = []
        self._summary_value_labels = []

        self._configure_styles()
        self._build_layout()
        self._sync_date_controls()
        self._render_calendar()

    def _configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "TCombobox",
            fieldbackground="#151c25",
            background=COLORS["raised"],
            foreground=COLORS["text"],
            arrowcolor=COLORS["text"],
            bordercolor=COLORS["border"],
            padding=7,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#151c25")],
            foreground=[("readonly", COLORS["text"])],
        )

    def _label(self, parent, text, *, size=10, color=None, bold=False, **kwargs):
        return tk.Label(
            parent,
            text=text,
            bg=kwargs.pop("bg", COLORS["surface"]),
            fg=color or COLORS["text"],
            font=("TkDefaultFont", size, "bold" if bold else "normal"),
            **kwargs,
        )

    def _build_layout(self):
        page = tk.Frame(self.root, bg=COLORS["background"], padx=26, pady=22)
        page.pack(fill="both", expand=True)

        self._label(page, "PROGRAM PERSONAL  ·  TURE DE 12 ORE", size=10, color=COLORS["green"]).pack(anchor="w")
        self._label(page, "Calendarul turelor", size=26, bold=True).pack(anchor="w", pady=(12, 3))
        self._label(
            page,
            "Planifică turele de zi și de noapte după ritmul tău de lucru.",
            size=11,
            color=COLORS["muted"],
        ).pack(anchor="w")

        content = tk.Frame(page, bg=COLORS["background"])
        content.pack(fill="both", expand=True, pady=(22, 0))
        content.grid_columnconfigure(1, weight=1)
        content.grid_rowconfigure(0, weight=1)

        controls = tk.Frame(content, bg=COLORS["surface"], padx=10, pady=12, width=330)
        controls.grid(row=0, column=0, sticky="nsw", padx=(0, 16))
        controls.grid_propagate(False)
        tab_container = tk.Frame(controls, bg=COLORS["surface"])
        tab_container.pack(fill="both", expand=True)
        tab_bar = tk.Frame(tab_container, bg=COLORS["surface"])
        tab_bar.pack(fill="x")
        tab_content = tk.Frame(tab_container, bg=COLORS["surface"])
        tab_content.pack(fill="both", expand=True, pady=(8, 0))

        schedule_tab = tk.Frame(tab_content, bg=COLORS["surface"], padx=10, pady=12)
        vacation_tab = tk.Frame(tab_content, bg=COLORS["surface"], padx=10, pady=12)
        work_hours_tab = tk.Frame(tab_content, bg=COLORS["surface"], padx=10, pady=12)
        self.tab_frames = {
            "vacation": vacation_tab,
            "work_hours": work_hours_tab,
            "schedule": schedule_tab,
        }
        for frame in self.tab_frames.values():
            frame.grid(row=0, column=0, sticky="nsew")
        tab_content.grid_rowconfigure(0, weight=1)
        tab_content.grid_columnconfigure(0, weight=1)

        self.tab_buttons = {}
        for key, title in (
            ("vacation", "Programare concediu"),
            ("work_hours", "Ore lucrate"),
            ("schedule", "Configurează programul"),
        ):
            button = tk.Button(
                tab_bar,
                text=title,
                command=lambda tab_key=key: self._select_tab(tab_key),
                anchor="w",
                bg=COLORS["raised"],
                fg=COLORS["muted"],
                activebackground=COLORS["raised"],
                activeforeground=COLORS["green"],
                relief="flat",
                borderwidth=0,
                font=("TkDefaultFont", 9, "bold"),
                cursor="hand2",
                padx=9,
                pady=7,
            )
            button.pack(fill="x", pady=1)
            self.tab_buttons[key] = button
        self._select_tab("schedule")

        self._label(schedule_tab, "DATA DE REFERINȚĂ", size=9, color=COLORS["muted"]).pack(anchor="w", pady=(0, 7))
        date_row = tk.Frame(schedule_tab, bg=COLORS["surface"])
        date_row.pack(fill="x")
        self.day_box = ttk.Combobox(date_row, textvariable=self.day_var, width=4, state="readonly")
        self.day_box.pack(side="left", padx=(0, 6))
        self.month_box = ttk.Combobox(
            date_row, textvariable=self.month_var, values=MONTHS, width=12, state="readonly"
        )
        self.month_box.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.year_box = ttk.Combobox(date_row, textvariable=self.year_var, width=6, state="readonly")
        self.year_box.pack(side="left")
        self.day_box.bind("<<ComboboxSelected>>", self._date_control_changed)
        self.month_box.bind("<<ComboboxSelected>>", self._date_control_changed)
        self.year_box.bind("<<ComboboxSelected>>", self._date_control_changed)

        self._label(schedule_tab, "TURA ÎN ZIUA ALEASĂ", size=9, color=COLORS["muted"]).pack(anchor="w", pady=(19, 8))
        self._radio(schedule_tab, self.shift_var, "day", "Tura de zi", "12 ore · zi")
        self._radio(schedule_tab, self.shift_var, "night", "Tura de noapte", "12 ore · noapte")

        self._label(schedule_tab, "COMPLETEAZĂ", size=9, color=COLORS["muted"]).pack(anchor="w", pady=(18, 8))
        self._radio(schedule_tab, self.scope_var, "month", "Luna selectată")
        self._radio(schedule_tab, self.scope_var, "year", "Tot anul")

        generate_button = tk.Button(
            schedule_tab,
            text="Generează programul",
            command=self._generate,
            bg=COLORS["green"],
            fg="#10211c",
            activebackground="#82ecc4",
            activeforeground="#10211c",
            relief="flat",
            font=("TkDefaultFont", 10, "bold"),
            cursor="hand2",
            pady=11,
        )
        generate_button.pack(fill="x", pady=(19, 0))
        self._label(
            schedule_tab,
            "Alege o zi în care știi sigur că lucrezi și tipul turei. Ciclul se repetă la fiecare 4 săptămâni.",
            size=9,
            color=COLORS["muted"],
            justify="left",
            wraplength=210,
        ).pack(anchor="w", pady=(12, 0))

        self.leave_stat_labels = {}
        self.leave_stats_frame = tk.Frame(vacation_tab, bg=COLORS["surface"])
        self.leave_stats_frame.pack(fill="x", pady=(0, 12))
        for column in range(2):
            self.leave_stats_frame.grid_columnconfigure(column, weight=1, uniform="leave-stat")
        leave_stats = (
            ("total", "Total zile an curent", COLORS["text"]),
            ("performed", "Zile efectuate", COLORS["blue"]),
            ("scheduled", "Zile programate", COLORS["purple"]),
            ("remaining", "Zile rămase", COLORS["green"]),
        )
        for index, (key, title, color) in enumerate(leave_stats):
            card = tk.Frame(self.leave_stats_frame, bg=COLORS["raised"], padx=8, pady=7)
            card.grid(row=index // 2, column=index % 2, sticky="ew", padx=3, pady=3)
            self._label(
                card,
                title,
                size=8,
                color=COLORS["muted"],
                bg=COLORS["raised"],
                wraplength=120,
                justify="left",
            ).pack(anchor="w")
            value_label = self._label(card, "0", size=14, color=color, bold=True, bg=COLORS["raised"])
            value_label.pack(anchor="w", pady=(2, 0))
            self.leave_stat_labels[key] = value_label
        self._label(
            vacation_tab,
            "Selectează o zi din calendar, apoi marcheaz-o ca zi de concediu. Marcajul CO nu șterge tura configurată.",
            size=9,
            color=COLORS["muted"],
            justify="left",
            wraplength=210,
        ).pack(anchor="w", pady=(0, 14))
        tk.Button(
            vacation_tab,
            text="Marchează ziua selectată CO",
            command=lambda: self._set_vacation_day(True),
            bg=COLORS["green"],
            fg="#10211c",
            activebackground="#82ecc4",
            activeforeground="#10211c",
            relief="flat",
            font=("TkDefaultFont", 9, "bold"),
            cursor="hand2",
            pady=9,
            wraplength=190,
        ).pack(fill="x")
        tk.Button(
            vacation_tab,
            text="Elimină marcajul CO",
            command=lambda: self._set_vacation_day(False),
            bg=COLORS["raised"],
            fg=COLORS["text"],
            activebackground=COLORS["border"],
            activeforeground=COLORS["text"],
            relief="flat",
            font=("TkDefaultFont", 9, "bold"),
            cursor="hand2",
            pady=9,
        ).pack(fill="x", pady=(8, 0))
        tk.Button(
            vacation_tab,
            text="Extragere raport",
            command=self._export_leave_report,
            bg=COLORS["blue"],
            fg="#10211c",
            activebackground="#9fcaff",
            activeforeground="#10211c",
            relief="flat",
            font=("TkDefaultFont", 9, "bold"),
            cursor="hand2",
            pady=9,
        ).pack(fill="x", pady=(8, 0))

        self.work_hours_labels = {}
        self.work_hours_month_label = self._label(work_hours_tab, "", size=15, bold=True)
        self.work_hours_month_label.pack(anchor="w", pady=(0, 12))
        work_hours_frame = tk.Frame(work_hours_tab, bg=COLORS["surface"])
        work_hours_frame.pack(fill="x")
        for column in range(2):
            work_hours_frame.grid_columnconfigure(column, weight=1, uniform="work-hours")
        for key, title, color, row, column, columnspan in (
            ("day", "Ore de zi", COLORS["blue"], 0, 0, 1),
            ("night", "Ore de noapte", COLORS["purple"], 0, 1, 1),
            ("total", "Ore totale", COLORS["green"], 1, 0, 2),
        ):
            card = tk.Frame(work_hours_frame, bg=COLORS["raised"], padx=8, pady=8)
            card.grid(row=row, column=column, columnspan=columnspan, sticky="ew", padx=3, pady=3)
            self._label(
                card,
                title,
                size=8,
                color=COLORS["muted"],
                bg=COLORS["raised"],
                wraplength=120,
                justify="left",
            ).pack(anchor="w")
            value_label = self._label(card, "0 ore", size=14, color=color, bold=True, bg=COLORS["raised"])
            value_label.pack(anchor="w", pady=(3, 0))
            self.work_hours_labels[key] = value_label
        self._label(
            work_hours_tab,
            "Tura de zi (08:00–20:00) înseamnă 12 ore de zi. Tura de noapte (20:00–08:00) înseamnă 8 ore de noapte (22:00–06:00) și 4 ore de zi. Orele sunt alocate lunii din data turei din calendar.",
            size=9,
            color=COLORS["muted"],
            justify="left",
            wraplength=210,
        ).pack(anchor="w", pady=(12, 0))

        calendar = tk.Frame(content, bg=COLORS["surface"], padx=17, pady=17)
        calendar.grid(row=0, column=1, sticky="nsew")
        calendar.grid_columnconfigure(0, weight=1)
        calendar.grid_rowconfigure(2, weight=1)
        self._build_calendar(calendar)

        status = tk.Label(
            page,
            textvariable=self.message_var,
            bg=COLORS["background"],
            fg="#ff9a9a" if "nu a putut" in self.message_var.get() else COLORS["green"],
            anchor="w",
            font=("TkDefaultFont", 9),
        )
        status.pack(fill="x", pady=(10, 0))
        self.status_label = status

    def _radio(self, parent, variable, value, title, subtitle=None):
        row = tk.Frame(parent, bg=COLORS["raised"], padx=9, pady=7)
        row.pack(fill="x", pady=3)
        button = tk.Radiobutton(
            row,
            variable=variable,
            value=value,
            bg=COLORS["raised"],
            fg=COLORS["text"],
            activebackground=COLORS["raised"],
            activeforeground=COLORS["text"],
            selectcolor=COLORS["surface"],
            highlightthickness=0,
            cursor="hand2",
        )
        button.pack(side="left", padx=(0, 4))
        labels = tk.Frame(row, bg=COLORS["raised"])
        labels.pack(side="left", fill="x")
        self._label(labels, title, size=10, bold=True, bg=COLORS["raised"]).pack(anchor="w")
        if subtitle:
            self._label(labels, subtitle, size=8, color=COLORS["muted"], bg=COLORS["raised"]).pack(anchor="w", pady=(2, 0))

    def _select_tab(self, tab_key):
        self.tab_frames[tab_key].tkraise()
        for key, button in self.tab_buttons.items():
            selected = key == tab_key
            button.configure(
                bg=COLORS["surface"] if selected else COLORS["raised"],
                fg=COLORS["green"] if selected else COLORS["muted"],
            )

    def _build_calendar(self, parent):
        header = tk.Frame(parent, bg=COLORS["surface"])
        header.grid(row=0, column=0, sticky="ew", pady=(0, 15))
        header.grid_columnconfigure(0, weight=1)
        heading = tk.Frame(header, bg=COLORS["surface"])
        heading.grid(row=0, column=0, sticky="w")
        title_buttons = tk.Frame(heading, bg=COLORS["surface"])
        title_buttons.pack(anchor="w")
        self.month_button = tk.Button(
            title_buttons,
            text="",
            command=self._show_month_menu,
            bg=COLORS["surface"],
            fg=COLORS["text"],
            activebackground=COLORS["raised"],
            activeforeground=COLORS["text"],
            relief="flat",
            borderwidth=0,
            font=("TkDefaultFont", 17, "bold"),
            cursor="hand2",
            padx=4,
            pady=0,
        )
        self.month_button.pack(side="left")
        self.year_button = tk.Button(
            title_buttons,
            text="",
            command=self._show_year_menu,
            bg=COLORS["surface"],
            fg=COLORS["text"],
            activebackground=COLORS["raised"],
            activeforeground=COLORS["text"],
            relief="flat",
            borderwidth=0,
            font=("TkDefaultFont", 17, "bold"),
            cursor="hand2",
            padx=4,
            pady=0,
        )
        self.year_button.pack(side="left")
        self.month_menu = tk.Menu(
            self.month_button,
            tearoff=False,
            bg=COLORS["raised"],
            fg=COLORS["text"],
            activebackground=COLORS["border"],
            activeforeground=COLORS["text"],
        )
        for month, name in enumerate(MONTHS, start=1):
            self.month_menu.add_command(label=name, command=lambda value=month: self._select_month(value))
        self.year_menu = tk.Menu(
            self.year_button,
            tearoff=False,
            bg=COLORS["raised"],
            fg=COLORS["text"],
            activebackground=COLORS["border"],
            activeforeground=COLORS["text"],
        )
        self.selected_title = self._label(heading, "", size=9, color=COLORS["muted"])
        self.selected_title.pack(anchor="w", pady=(4, 0))

        nav = tk.Frame(header, bg=COLORS["surface"])
        nav.grid(row=0, column=1, sticky="e")
        self._small_button(nav, "Astăzi", self._go_today).pack(side="left", padx=(0, 6))
        self._small_button(nav, "‹", self._previous_month, width=3).pack(side="left", padx=3)
        self._small_button(nav, "›", self._next_month, width=3).pack(side="left", padx=(3, 0))

        weekdays = tk.Frame(parent, bg=COLORS["surface"])
        weekdays.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        for column, name in enumerate(WEEKDAYS):
            weekdays.grid_columnconfigure(column, weight=1, uniform="weekday")
            self._label(weekdays, name, size=9, color=COLORS["muted"], bg=COLORS["surface"]).grid(
                row=0, column=column, sticky="ew", pady=4
            )

        self.days_frame = tk.Frame(parent, bg=COLORS["surface"])
        self.days_frame.grid(row=2, column=0, sticky="nsew")
        for column in range(7):
            self.days_frame.grid_columnconfigure(column, weight=1, uniform="day")
        for row in range(6):
            self.days_frame.grid_rowconfigure(row, weight=1, uniform="week")

        self.summary_frame = tk.Frame(parent, bg=COLORS["surface"])
        self.summary_frame.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        for column in range(4):
            self.summary_frame.grid_columnconfigure(column, weight=1, uniform="summary")

        self._label(
            parent,
            "Model: săptămâna 1 — luni, joi, sâmbătă, duminică · săptămâna 2 — marți, miercuri, vineri. "
            "Următoarele două săptămâni repetă modelul pentru turele de noapte. Sărbătorile legale nelucrătoare sunt marcate cu auriu.",
            size=8,
            color=COLORS["muted"],
            justify="left",
            wraplength=720,
        ).grid(row=4, column=0, sticky="w", pady=(13, 0))

    def _small_button(self, parent, text, command, width=None):
        return tk.Button(
            parent,
            text=text,
            command=command,
            width=width,
            bg=COLORS["raised"],
            fg=COLORS["text"],
            activebackground=COLORS["border"],
            activeforeground=COLORS["text"],
            relief="flat",
            cursor="hand2",
            padx=8,
            pady=6,
        )

    def _show_month_menu(self):
        try:
            self.month_menu.tk_popup(
                self.month_button.winfo_rootx(),
                self.month_button.winfo_rooty() + self.month_button.winfo_height(),
            )
        finally:
            self.month_menu.grab_release()

    def _show_year_menu(self):
        if self.year_menu.index(tk.END) is not None:
            self.year_menu.delete(0, tk.END)
        for year in range(self.selected_date.year - 8, self.selected_date.year + 9):
            self.year_menu.add_command(label=str(year), command=lambda value=year: self._select_year(value))
        try:
            self.year_menu.tk_popup(
                self.year_button.winfo_rootx(),
                self.year_button.winfo_rooty() + self.year_button.winfo_height(),
            )
        finally:
            self.year_menu.grab_release()

    def _select_month(self, month):
        selected = self.selected_date
        days = (date(selected.year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
        self._set_date(date(selected.year, month, min(selected.day, days)))

    def _select_year(self, year):
        selected = self.selected_date
        days = (date(year + (selected.month == 12), selected.month % 12 + 1, 1) - timedelta(days=1)).day
        self._set_date(date(year, selected.month, min(selected.day, days)))

    def _sync_date_controls(self):
        selected = self.selected_date
        days = (date(selected.year + (selected.month == 12), selected.month % 12 + 1, 1) - timedelta(days=1)).day
        self.day_box.configure(values=tuple(str(day) for day in range(1, days + 1)))
        self.year_box.configure(values=tuple(str(year) for year in range(selected.year - 8, selected.year + 9)))
        self.day_var.set(str(selected.day))
        self.month_var.set(MONTHS[selected.month - 1])
        self.year_var.set(str(selected.year))

    def _date_control_changed(self, _event=None):
        try:
            year = int(self.year_var.get())
            month = MONTHS.index(self.month_var.get()) + 1
            day = min(int(self.day_var.get()), (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day)
        except (ValueError, IndexError):
            return
        self.selected_date = date(year, month, day)
        self._sync_date_controls()
        self._render_calendar()

    def _set_date(self, new_date):
        self.selected_date = new_date
        self._sync_date_controls()
        self._render_calendar()

    def _go_today(self):
        self._set_date(date.today())

    def _show_holiday_tooltip(self, event, holiday_name):
        self._hide_holiday_tooltip()
        tooltip = tk.Toplevel(self.root)
        tooltip.wm_overrideredirect(True)
        tooltip.configure(bg=COLORS["holiday"])
        self._label(
            tooltip,
            holiday_name,
            size=9,
            color="#332812",
            bg=COLORS["holiday"],
            padx=8,
            pady=4,
        ).pack()
        tooltip.geometry(f"+{event.x_root + 12}+{event.y_root + 12}")
        self._holiday_tooltip = tooltip

    def _hide_holiday_tooltip(self, _event=None):
        if self._holiday_tooltip is not None:
            self._holiday_tooltip.destroy()
            self._holiday_tooltip = None

    def _select_calendar_cell(self, index):
        self._set_date(self._calendar_dates[index])

    def _show_calendar_holiday_tooltip(self, event, index):
        holiday_name = self._calendar_holidays[index]
        if holiday_name:
            self._show_holiday_tooltip(event, holiday_name)

    def _previous_month(self):
        year, month = self.selected_date.year, self.selected_date.month - 1
        if month == 0:
            year, month = year - 1, 12
        day = min(self.selected_date.day, (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day)
        self._set_date(date(year, month, day))

    def _next_month(self):
        year, month = self.selected_date.year, self.selected_date.month + 1
        if month == 13:
            year, month = year + 1, 1
        day = min(self.selected_date.day, (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day)
        self._set_date(date(year, month, day))

    def _render_calendar(self):
        self._hide_holiday_tooltip()
        selected = self.selected_date
        holidays = {}
        for holiday_year in range(selected.year - 1, selected.year + 2):
            holidays.update(romanian_legal_holidays(holiday_year))
        self.month_button.configure(text=f"{MONTHS[selected.month - 1]} ▾")
        self.year_button.configure(text=f"{selected.year} ▾")
        weekday_name = ("luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică")[selected.weekday()]
        selected_title = f"Ziua de referință: {weekday_name}, {selected.day} {MONTHS[selected.month - 1]}"
        if selected in holidays:
            selected_title += f" · Liber legal: {holidays[selected]}"
        self.selected_title.configure(text=selected_title)

        first_day = date(selected.year, selected.month, 1)
        next_month = date(
            selected.year + (selected.month == 12),
            selected.month % 12 + 1,
            1,
        )
        days_in_month = (next_month - timedelta(days=1)).day
        first_weekday = first_day.weekday()
        visible_weeks = (first_weekday + days_in_month + 6) // 7
        for row in range(6):
            self.days_frame.grid_rowconfigure(row, weight=1 if row < visible_weeks else 0, uniform="week")
        today = date.today().isoformat()
        totals = monthly_shift_summary(selected.year, selected.month, self.schedule, self.vacations)
        totals["vacation"] = sum(
            1
            for key in self.vacations
            if key.startswith(f"{selected.year:04d}-{selected.month:02d}-")
        )

        for day_offset in range(days_in_month):
            current = date(selected.year, selected.month, day_offset + 1)
            calendar_position = first_weekday + day_offset
            key = current.isoformat()
            shift = self.schedule.get(key)
            holiday_name = holidays.get(current)
            is_selected = current == selected
            if key in self.vacations:
                background, foreground = "#263b32", COLORS["green"]
                label = "CO"
            elif shift == "day":
                background, foreground = "#1c3041", COLORS["blue"]
                label = "Zi · 12h"
            elif shift == "night":
                background, foreground = "#2b2640", COLORS["purple"]
                label = "Noapte · 12h"
            elif is_selected:
                background, foreground = "#20362f", COLORS["green"]
                label = "Dată aleasă"
            else:
                background, foreground = COLORS["raised"], COLORS["text"]
                label = "Liber"

            if is_selected:
                background = "#254438"
                foreground = COLORS["green"]
            elif key == today and not shift and key not in self.vacations and not holiday_name:
                background = "#303844"

            text = f"{current.day}\n{label}" if label else str(current.day)

            if day_offset == len(self._calendar_cells):
                self._calendar_dates.append(current)
                self._calendar_holidays.append(holiday_name)
                cell = tk.Frame(self.days_frame, bg=background)
                cell.grid_columnconfigure(0, weight=1)
                cell.grid_rowconfigure(0, weight=1)
                button = tk.Button(
                    cell,
                    command=lambda cell_index=day_offset: self._select_calendar_cell(cell_index),
                    anchor="nw",
                    justify="left",
                    activebackground="#354354",
                    activeforeground=COLORS["text"],
                    disabledforeground=COLORS["off"],
                    relief="flat",
                    borderwidth=0,
                    padx=8,
                    pady=6,
                    font=("TkDefaultFont", 9, "bold"),
                    cursor="hand2",
                )
                button.grid(row=0, column=0, sticky="nsew")
                holiday_label = tk.Label(
                    cell,
                    text="Liber legal",
                    bg=COLORS["holiday"],
                    fg="#332812",
                    font=("TkDefaultFont", 8, "bold"),
                    cursor="hand2",
                    padx=2,
                    pady=1,
                )
                holiday_label.bind(
                    "<Enter>",
                    lambda event, cell_index=day_offset: self._show_calendar_holiday_tooltip(event, cell_index),
                )
                holiday_label.bind("<Leave>", self._hide_holiday_tooltip)
                holiday_label.bind(
                    "<Button-1>",
                    lambda _event, cell_index=day_offset: self._select_calendar_cell(cell_index),
                )
                self._calendar_cells.append((cell, button, holiday_label))
            else:
                cell, button, holiday_label = self._calendar_cells[day_offset]
                self._calendar_dates[day_offset] = current
                self._calendar_holidays[day_offset] = holiday_name

            cell.configure(bg=background)
            cell.grid(
                row=calendar_position // 7,
                column=calendar_position % 7,
                sticky="nsew",
                padx=2,
                pady=2,
            )
            button.configure(
                text=text,
                bg=background,
                fg=foreground,
            )
            if holiday_name:
                holiday_label.grid(row=1, column=0, sticky="ew")
            elif holiday_label.winfo_manager() == "grid":
                holiday_label.grid_remove()

        for cell, _, _ in self._calendar_cells[days_in_month:]:
            if cell.winfo_manager() == "grid":
                cell.grid_remove()

        self._render_summary(totals)
        self._render_leave_summary()
        self._render_work_hours_summary(totals)

    def _render_summary(self, totals):
        summary = (
            ("Ture luna aceasta", str(totals["day"] + totals["night"]), COLORS["text"]),
            ("Ture de zi", str(totals["day"]), COLORS["blue"]),
            ("Ture de noapte", str(totals["night"]), COLORS["purple"]),
            ("Concedii luna aceasta", str(totals["vacation"]), COLORS["green"]),
        )
        if not self._summary_value_labels:
            for column, (title, value, color) in enumerate(summary):
                card = tk.Frame(self.summary_frame, bg=COLORS["raised"], padx=8, pady=8)
                card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 3, 3))
                self._label(
                    card,
                    title,
                    size=8,
                    color=COLORS["muted"],
                    bg=COLORS["raised"],
                    wraplength=140,
                    justify="left",
                ).pack(anchor="w")
                value_label = self._label(card, value, size=14, color=color, bold=True, bg=COLORS["raised"])
                value_label.pack(anchor="w", pady=(3, 0))
                self._summary_value_labels.append(value_label)
        else:
            for label, (_, value, color) in zip(self._summary_value_labels, summary):
                label.configure(text=value, fg=color)

    def _render_leave_summary(self):
        summary = annual_leave_summary(self.selected_date.year, self.vacations)
        for key, label in self.leave_stat_labels.items():
            label.configure(text=str(summary[key]))

    def _render_work_hours_summary(self, totals):
        selected = self.selected_date
        self.work_hours_month_label.configure(text=f"{MONTHS[selected.month - 1]} {selected.year}")
        self.work_hours_labels["day"].configure(text=f"{totals['day_hours']} ore")
        self.work_hours_labels["night"].configure(text=f"{totals['night_hours']} ore")
        self.work_hours_labels["total"].configure(
            text=f"{totals['day_hours'] + totals['night_hours']} ore"
        )

    def _export_leave_report(self):
        year = self.selected_date.year
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Salvează raportul de concedii",
            initialfile=f"Raport concedii {year}.xlsx",
            defaultextension=".xlsx",
            filetypes=(("Excel (*.xlsx)", "*.xlsx"),),
        )
        if not path:
            return
        try:
            write_vacation_report(path, year, self.vacations)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            self._set_message(f"Raportul nu a putut fi salvat: {error}", error=True)
            return
        self._set_message(f"Raportul de concedii pentru {year} a fost salvat: {path}")

    def _set_message(self, text, error=False):
        self.message_var.set(text)
        self.status_label.configure(fg="#ff9a9a" if error else COLORS["green"])

    def _set_vacation_day(self, is_vacation):
        key = self.selected_date.isoformat()
        if (key in self.vacations) == is_vacation:
            message = "Ziua selectată este deja marcată CO." if is_vacation else "Ziua selectată nu are marcaj CO."
            self._set_message(message)
            return

        updated = set(self.vacations)
        if is_vacation:
            updated.add(key)
        else:
            updated.remove(key)
        try:
            write_schedule(self.schedule, updated)
        except OSError as error:
            self._set_message(f"Marcajul CO nu a putut fi salvat: {error}", error=True)
            return

        self.vacations = updated
        self._set_message(
            f"Ziua de {self.selected_date.day} {MONTHS[self.selected_date.month - 1]} "
            f"{'marcată CO' if is_vacation else 'nu mai este marcată CO'}."
        )
        self._render_calendar()

    def _generate(self):
        scope = self.scope_var.get()
        generated, start, end = build_schedule(self.selected_date, self.shift_var.get(), scope)
        updated = {
            key: shift
            for key, shift in self.schedule.items()
            if not (start.isoformat() <= key < end.isoformat())
        }
        updated.update(generated)
        try:
            write_schedule(updated, self.vacations)
        except OSError as error:
            self._set_message(f"Programul nu a putut fi salvat: {error}", error=True)
            return

        self.schedule = updated
        range_name = "tot anul" if scope == "year" else MONTHS[self.selected_date.month - 1]
        self._set_message(f"Program generat pentru {range_name}: {len(generated)} ture.")
        self._render_calendar()


def main():
    if tk is None:
        print(
            "Calendarul are nevoie de Tkinter pentru interfața desktop.\n"
            "Pe Bazzite, instalează-l din terminal cu:\n"
            "  sudo rpm-ostree install python3-tkinter\n"
            "Apoi repornește sistemul și deschide din nou run-calendar.py.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    root = tk.Tk()
    ShiftCalendarApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
