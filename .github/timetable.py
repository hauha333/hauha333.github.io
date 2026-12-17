"""Build GitHub Pages' static weekly view from the school's public spreadsheet PDF."""

import argparse
import hashlib
import json
import re
from bisect import bisect_right
from datetime import UTC, datetime
from itertools import groupby, pairwise
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1] / "docs"
OUTPUT = ROOT / "api/schedule.json"
SOURCE = "https://vpu-19.org.ua/rozklad-urokiv/"


def read(url):
    req = Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "VPU19-Pages/1.0"})
    with urlopen(req, timeout=35) as res:
        data = res.read(12_000_001)
        if len(data) > 12_000_000:
            raise ValueError("Unexpectedly large document")
        return data


WEEK = ["понеділок", "вівторок", "середа", "четвер", "п’ятниця"]


def download(file_id):
    data = read("https://drive.google.com/uc?export=download&id=" + file_id)
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        raise ValueError("Not a complete PDF")
    return data


def discover():
    html = re.sub(r"<!--.*?-->", "", read(SOURCE).decode(), flags=re.DOTALL)
    drive = r"https://drive\.google\.com/file/d/([a-zA-Z0-9_-]{12,100})/"
    (pupil,) = set(re.findall(r'<iframe\b[^>]*?\bsrc=["\']' + drive + "preview", html))
    (staff,) = set(re.findall(r'<a\b[^>]*?\bhref=["\']' + drive + "view", html)) - {pupil}
    text = " ".join(re.sub("<[^>]+>", " ", html).split())
    term, start, end, date = re.search(
        r"([12])\s*семестр\s*(\d{4})\s*[-/–]\s*(\d{4}).{0,70}?від\s*(\d{2}\.\d{2}\.\d{4})",
        text,
        re.IGNORECASE,
    ).groups()
    if int(start) + 1 != int(end) or date[-4:] not in (start, end):
        raise ValueError("Invalid school term")
    pdf, teachers = download(pupil), download(staff)
    meta = {
        "source": f"https://drive.google.com/file/d/{pupil}/preview",
        "teacher": f"https://drive.google.com/file/d/{staff}/view",
        "date": date,
        "semester": f"{term} семестр {start}/{end[-2:]} навчального року",
        "sha256": hashlib.sha256(pdf).hexdigest(),
    }
    meta["teacherSha256"] = hashlib.sha256(teachers).hexdigest()
    meta["schema"] = 2
    meta["revision"] = hashlib.sha256(json.dumps(meta, sort_keys=True).encode()).hexdigest()
    return meta, pdf, teachers


def centers(positions):
    clusters = []
    for value in positions:
        if not clusters or clusters[-1][1] + 1 != value:
            clusters.append([value, value])
        else:
            clusters[-1][1] = value
    return [(a + b) / 2 for a, b in clusters]


def lesson_list(words, xs, ys, rule):
    left, room, right = xs
    breaks = [0]
    for r in range(1, 8):
        if max(rule(y, left, room) for y in [ys[r] - 1, ys[r]]) > 0.8 * (room - left):
            breaks.append(r)
    result = []
    for i, j in zip(breaks, breaks[1:] + [8]):
        entries = sorted((y, x, w) for y, x, w in words if left <= x < right and ys[i] < y < ys[j])
        if not entries:
            continue
        subjects = [w for y, x, w in entries if x < room]
        rooms = [w for y, x, w in entries if x >= room]
        if not subjects and result and result[-1]["room"] == "майстерня" and rooms[:1] == ["м-"]:
            result[-1]["room"] += " " + "".join(rooms)
            continue
        if not subjects:
            raise ValueError("Missing lesson text")
        if not "".join(subjects).strip("-"):
            continue
        location = ", ".join(rooms)
        if "".join(rooms).startswith("майстерня"):
            location = "".join(rooms).replace("м-", " м-")
        result.append({"start": i + 1, "end": j, "room": location, "lines": subjects})
    return result


def cells(spans, columns, first, last):
    # A PDF text span can include the last word of one cell and the start of
    # the next. Split by character coordinates before normalizing whitespace.
    for y, chars in spans:
        if first < y < last:

            def column(char):
                x0, _, x1, _ = char["bbox"]
                return bisect_right(columns, x0 + x1) - 1  # raster units are 2x

            for col, run in groupby(chars, column):
                text = " ".join("".join(c["c"] for c in run).split())
                if text and col >= 2:
                    if col >= len(columns) - 1:
                        raise ValueError("Text beyond timetable grid")
                    yield y, columns[col], text


def tables(page):
    import pymupdf as pdf
    from PIL import Image

    # Narrow horizontal separator bands delimit groups in the Excel export.
    bands = sorted(
        (
            item["rect"]
            for item in page.get_drawings()
            if item["rect"].width > 400 and item["rect"].height > 3
        ),
        key=lambda b: b.y0,
    )
    left, right = round(2 * bands[0].x0), round(2 * bands[0].x1)
    codes, numbers, spans, days = [], [], [], []
    for block in page.get_text("rawdict", flags=0)["blocks"]:
        for row in block["lines"]:
            runs = [
                (s, "".join(c["c"] for c in s["chars"]).strip())
                for s in row["spans"]
                if s["color"] != 0xFFFFFF
            ]  # hidden entries in empty groups
            if row["dir"] != (1, 0):
                label = "".join(value for _, value in runs).replace(" ", "")
                if row["bbox"][0] < 110 and re.fullmatch(r"[А-ЯІЇЄҐ]+-\d+[а-яіїєґ]?", label):
                    codes.append((row["bbox"][1], label))
                continue
            for span, value in runs:
                x, t, _, b = span["bbox"]
                if value.lower().replace("'", "’") in WEEK:
                    days.append((x, value.lower().replace("'", "’")))
                if span["color"] == 0xFF0000 and 2 * x < left + 60 and re.fullmatch("[1-8]", value):
                    numbers.append((t + b, int(value)))
                if value:
                    spans.append((t + b, span["chars"]))
    numbers.sort()
    if [day for _, day in sorted(days)] != WEEK:
        raise ValueError("Unexpected weekdays")
    if not codes or [n for _, n in numbers] != list(range(1, 9)) * len(codes):
        raise ValueError("Unexpected timetable layout")
    raster = page.get_pixmap(matrix=pdf.Matrix(2, 2), colorspace=pdf.csGRAY)
    grid = Image.frombytes("L", (raster.width, raster.height), raster.samples).point(
        lambda c: 255 if c >= 95 else 0
    )

    def rule(y, l=left, r=right):
        return grid.crop((round(l), y, round(r), y + 1)).tobytes().count(0)

    top, heading = centers(
        y for y in range(round(numbers[0][0])) if rule(y) > 0.68 * (right - left)
    )[-2:]
    for index, (_, code) in enumerate(sorted(codes)):
        first = round(heading if index == 0 else bands[index - 1].y1 * 2)
        last = round(bands[index].y0 * 2)
        columns = centers(
            x
            for x in range(left - 4, right + 4)
            if grid.crop((x, first, x + 1, last)).tobytes().count(0) > 0.8 * (last - first)
        )
        if len(columns) != 13:
            raise ValueError("Unexpected number of columns")
        mids = [round(y) for y, _ in numbers[8 * index : 8 * index + 8]]
        rows = [first]
        for a, b in pairwise(mids):
            line = max(range(a + 2, b - 1), key=rule)
            if rule(line) < 0.3 * (right - left):
                raise ValueError("Missing row boundary")
            rows.append(line + 1)
        rows.append(last)
        words = list(cells(spans, columns, first, last))
        days = [lesson_list(words, columns[c : c + 3], rows, rule) for c in range(2, 12, 2)]
        expected = "".join(w for _, _, w in words if w.strip("-"))
        actual = "".join("".join(item["lines"]) + item["room"] for day in days for item in day)
        if sorted(re.sub(r"[\s,]", "", expected)) != sorted(re.sub(r"[\s,]", "", actual)):
            raise ValueError("Unassigned text in " + code)
        yield (
            code,
            days,
            (left / 2 - 1, right / 2 + 1, top / 2 - 1, heading / 2, first / 2, last / 2 + 1),
        )


def document(page, rect, name, date):
    import pymupdf as pdf

    l, r, top, head, a, b = rect
    # Remove nonselected text even for PDF search and copying.
    with pdf.open() as selected, pdf.open() as out:
        selected.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        p = selected[0]
        for y, z in [(0, top), (head + 1, a - 1), (b, p.rect.height)]:
            if y < z:
                p.add_redact_annot((0, y, p.rect.width, z), fill=False)
        p.apply_redactions(graphics=0)
        dest = out.new_page(width=r - l + 32, height=head - top + b - a + 46)
        cursor = 16
        for y, z in [(top, head), (a, b)]:
            dest.show_pdf_page(
                pdf.Rect(16, cursor, 16 + r - l, cursor + z - y),
                selected,
                0,
                clip=pdf.Rect(l, y, r, z),
            )
            cursor += z - y
        dest.insert_text((16, cursor + 16), "vpu-19.org.ua  /  " + date, fontsize=9)
        out.set_metadata({"title": name + " · " + date})
        return out.tobytes(garbage=4, deflate=True, no_new_id=True)


def lines(page):
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block["lines"]:
            value = "".join(s["text"] for s in line["spans"] if s["color"] != 0xFFFFFF)
            value = " ".join(value.split())
            if value:
                l, t, r, b = line["bbox"]
                yield (l + r) / 2, (t + b) / 2, value, line["dir"][1] < -0.9


def bell_times(page):
    markers, times = [], []
    for x, y, text, _ in lines(page):
        if re.fullmatch(r"[1-8]", text):
            markers.append((y, int(text)))
        elif re.fullmatch(r"\d{1,2}[.:]\d\d\s*[-–]\s*\d{1,2}[.:]\d\d", text):
            start, end = [
                datetime.strptime(t.strip().replace(".", ":"), "%H:%M")
                for t in re.split(r"[-–]", text)
            ]
            if start >= end:
                raise ValueError("Invalid bell time")
            times.append((x, y, f"{start:%H:%M}–{end:%H:%M}"))
    markers.sort()
    if (
        [n for _, n in markers] != list(range(1, 9)) + list(range(1, 7)) * 2
        or "теоретичного навчання" not in page.get_text()
        or "виробничого" not in page.get_text()
    ):
        raise ValueError("Unknown bell timetable")
    # The final six numbered rows each have two columns, one per shift.
    result = [[], [], [], []]
    for i, (mid, _) in enumerate(markers):
        values = sorted((x, v) for x, y, v in times if abs(y - mid) < 5)
        if len(values) != (2 if i >= 14 else 1):
            raise ValueError("Missing bell time")
        for j, (_, value) in enumerate(values):
            slot = result[0 if i < 8 else 1 if i < 14 else 2 + j]
            if slot and slot[-1][-5:] > value[:5]:
                raise ValueError("Overlapping bell times")
            slot.append(value)
    if len(times) != sum(map(len, result)):
        raise ValueError("Unused bell time")
    return result


def staff_table(raw):
    import pymupdf as pdf

    with pdf.open(stream=raw, filetype="pdf") as doc:
        if len(doc) != 1:
            raise ValueError("Unknown staff timetable layout")
        page = doc[0]
        if any(
            s["color"] == 0xFFFFFF and s["text"].strip()
            for b in page.get_text("dict", flags=0)["blocks"]
            for row in b["lines"]
            for s in row["spans"]
        ):
            raise ValueError("Hidden words in staff table")
        rows = list(lines(page))
        (period,) = [v for _, _, v, _ in rows if re.match(r"з \d+ .* року по \d+ ", v)]
        nx, ny = next((x, y) for x, y, v, rot in rows if rot and v == "№ уроку")
        days = sorted(
            (y, v.lower().replace("'", "’"))
            for x, y, v, rot in rows
            if rot and x < nx and v != "Дні тижня"
        )
        if [d for _, d in days] != WEEK:
            raise ValueError("Unknown staff weekdays")
        # Follow the vertical rules of the header, including blank columns.
        edges = sorted(
            (r.x0 + r.x1) / 2
            for r in (d["rect"] for d in page.get_drawings())
            if r.width < 3 and r.x0 > nx and r.y0 < ny < r.y1
        )
        headers = [[] for _ in edges[:-1]]
        for x, y, v, rot in sorted(rows):
            if rot and edges[0] < x < edges[-1]:
                headers[bisect_right(edges, x) - 1].append(v)
        anchors = sorted(
            (y, v)
            for x, y, v, rot in rows
            if not rot and x < edges[0] and (v == "кабінет" or v.isdigit())
        )
        if [v for _, v in anchors] != ["кабінет", *map(str, range(1, 9))] * 5:
            raise ValueError("Unknown staff lesson numbers")
        ys = [y for y, _ in anchors]
        gap = (ys[-1] - ys[0]) / (len(ys) - 1)
        if any(abs(b - a - gap) > gap * 0.2 for a, b in pairwise(ys)):
            raise ValueError("Invalid staff row spacing")
        grid = [[[] for _ in ys] for _ in headers]
        # Word boxes separate adjacent rooms even when a span crosses a rule.
        for l, t, r, b, text, *_ in page.get_text("words", flags=0, sort=True):
            x, y = (l + r) / 2, (t + b) / 2
            if edges[0] < x < edges[-1] and ys[0] - gap / 2 < y < ys[-1] + gap / 2:
                col = bisect_right(edges, x) - 1
                row = min(range(len(ys)), key=lambda i: abs(y - ys[i]))
                if not headers[col] or abs(ys[row] - y) > gap * 0.4:
                    raise ValueError("Unassigned staff cell")
                grid[col][row].append(text)
    staff, training = [], []
    for header, column in zip(headers, grid):
        name = " ".join(header)
        if not name:
            continue
        if name.lower().startswith("в/н"):
            training.append(
                {
                    "name": name,
                    "days": [
                        [" ".join(cell) for cell in column[i + 1 : i + 9]] for i in range(0, 45, 9)
                    ],
                }
            )
            continue
        rooms = [" ".join(column[i]) for i in range(0, 45, 9)]
        lessons = [
            [
                {"start": k, "end": k, "room": rooms[i], "lines": column[9 * i + k]}
                for k in range(1, 9)
                if column[9 * i + k]
            ]
            for i in range(5)
        ]
        staff.append(
            {
                "name": name,
                "id": "t-" + hashlib.sha256(name.encode()).hexdigest()[:12],
                "days": lessons,
                "rooms": rooms,
            }
        )
    if not staff or len({t["id"] for t in staff}) != len(staff) or len(training) != 2:
        raise ValueError("Incomplete staff columns")
    return {
        "teachers": sorted(staff, key=lambda t: t["name"]),
        "teacherPeriod": period,
        "training": training,
    }


def build(old, meta, raw, teachers):
    import pymupdf as pdf

    known = {group["name"]: group["id"] for group in old["groups"]}
    same_pdf = meta["sha256"] == old["sha256"] and meta["date"] == old["date"]
    published = {g["name"]: g["pdf"] for g in old["groups"]}
    files = {}
    groups = []
    with pdf.open(stream=raw, filetype="pdf") as doc:
        if not 2 <= len(doc) <= 50 or any(p.rect.width > 1200 or p.rect.height > 1600 for p in doc):
            raise ValueError("Unsupported page size")
        meta["bellTimes"] = bell_times(doc[-1])
        meta["bells"] = meta["bellTimes"][0]
        for page in list(doc)[:-1]:
            for name, days, box in tables(page):
                slug = known.get(name) or "g-" + hashlib.sha256(name.encode()).hexdigest()[:12]
                if not re.fullmatch("[a-z0-9-]+", slug) or any(g["id"] == slug for g in groups):
                    raise ValueError("Unexpected group code")
                group = {"id": slug, "name": name, "page": page.number + 1, "days": days, "pdf": ""}
                groups.append(group)
                if any(days):
                    # A Drive file can change without changing the date or URL.
                    filename = f"/schedules/{slug}-{meta['date']}-{meta['sha256'][:12]}.pdf"
                    if same_pdf and published.get(name):
                        filename = published[name]
                    if not re.fullmatch(r"/schedules/[a-z0-9.-]+\.pdf", filename):
                        raise ValueError("Unexpected PDF path")
                    group["pdf"] = filename
                    binary = document(page, box, name, meta["date"])
                    with pdf.open(stream=binary, filetype="pdf") as check:
                        text = "".join(check[0].get_text().split())
                        if (
                            name not in text
                            or "понеділок" not in text
                            or any(
                                "".join(w.split()) not in text
                                for day in days
                                for item in day
                                for w in item["lines"]
                            )
                        ):
                            raise ValueError("PDF check failed for " + name)
                    files[group["pdf"]] = binary

    def lessons(rows):
        return sum(len(day) for g in rows for day in g["days"])

    if (
        len(groups) < 0.8 * len(known)
        or len(files) < 0.7 * len(groups)
        or lessons(groups) < 0.7 * lessons(old["groups"])
    ):
        raise ValueError("Incomplete timetable")
    meta.update(staff_table(teachers))
    if (
        not lessons(meta["teachers"])
        or len(meta["teachers"]) < 0.8 * len(old.get("teachers", []))
        or lessons(meta["teachers"]) < 0.7 * lessons(old.get("teachers", []))
    ):
        raise ValueError("Incomplete staff timetable")
    print(
        meta["teacherPeriod"],
        len(meta["teachers"]),
        "teachers",
        lessons(meta["teachers"]),
        "lessons",
    )
    meta["groups"] = groups
    print(meta["date"], len(groups), "groups", len(files), "PDFs", lessons(groups), "lessons")
    return files


def refresh(verify=False):
    old = json.loads(OUTPUT.read_bytes())
    meta, raw, teachers = discover()
    same = old["revision"] == meta["revision"]
    if same and not verify:
        print("Unchanged", meta["date"])
        return False
    if datetime.strptime(old["date"], "%d.%m.%Y") > datetime.strptime(meta["date"], "%d.%m.%Y"):
        raise ValueError("Older edition")
    files = build(old, meta, raw, teachers)
    if same:
        if any(old.get(k) != v for k, v in meta.items()):
            raise ValueError("Published timetable differs from source")
        for path in files:
            if not (ROOT / path.lstrip("/")).is_file():
                raise ValueError("Missing group PDF")
        return False
    if verify:
        print("Validated a newer edition without writing files")
        return False
    # No write takes place until both PDFs and every extracted table pass.
    # Reuse the existing files for a teacher-only change.
    for path, content in files.items():
        target = ROOT / path.lstrip("/")
        if meta["groups"] != old["groups"] or not target.exists():
            target.write_bytes(content)
    meta["updatedAt"] = datetime.now(UTC).isoformat(timespec="seconds")
    pending = OUTPUT.with_suffix(".tmp")
    pending.write_text(
        json.dumps(meta, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    pending.replace(OUTPUT)
    return True


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--verify", action="store_true")
    refresh(args.parse_args().verify)
