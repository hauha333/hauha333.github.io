"""Build GitHub Pages' static weekly view from the school's public spreadsheet PDF."""
import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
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


def discover():
    html = re.sub(r"<!--.*?-->", "", read(SOURCE).decode(), flags=re.S)
    drive = r'https://drive\.google\.com/file/d/([a-zA-Z0-9_-]{12,100})/'
    pupil, = set(re.findall(r'<iframe\b[^>]*?\bsrc=["\']' + drive + "preview", html))
    staff, = set(re.findall(r'<a\b[^>]*?\bhref=["\']' + drive + "view", html)) - {pupil}
    text = " ".join(re.sub("<[^>]+>", " ", html).split())
    term, start, end, date = re.search(
        r"([12])\s*семестр\s*(\d{4})\s*[-/–]\s*(\d{4}).{0,70}?від\s*(\d{2}\.\d{2}\.\d{4})",
        text, re.I
    ).groups()
    if int(start)+1 != int(end) or date[-4:] not in (start, end):
        raise ValueError("Invalid school term")
    pdf = read("https://drive.google.com/uc?export=download&id=" + pupil)
    if not pdf.startswith(b"%PDF-") or b"%%EOF" not in pdf[-1024:]:
        raise ValueError("Not a complete PDF")
    meta = {
        "source": f"https://drive.google.com/file/d/{pupil}/preview",
        "teacher": f"https://drive.google.com/file/d/{staff}/view",
        "date": date,
        "semester": f"{term} семестр {start}/{end[-2:]} навчального року",
        "sha256": hashlib.sha256(pdf).hexdigest(),
    }
    meta["revision"] = hashlib.sha256(json.dumps(meta,sort_keys=True).encode()).hexdigest()
    return meta, pdf


def centers(positions):
    clusters = []
    for value in positions:
        if not clusters or clusters[-1][1]+1 != value:
            clusters.append([value,value])
        else:
            clusters[-1][1] = value
    return [(a+b)/2 for a,b in clusters]


def lesson_list(words, xs, ys, rule):
    left, room, right = xs
    breaks = [0]
    for r in range(1,8):
        if max(rule(y,left,room) for y in [ys[r]-1,ys[r]]) > .8*(room-left):
            breaks.append(r)
    result = []
    for i,j in zip(breaks, breaks[1:]+[8]):
        entries = sorted((y,x,w) for y,x,w in words if left<=x<right and ys[i]<y<ys[j])
        if not entries:
            continue
        subjects = [w for y,x,w in entries if x<room]
        rooms = [w for y,x,w in entries if x>=room]
        if not subjects and result and result[-1]["room"]=="майстерня" and rooms[:1]==["м-"]:
            result[-1]["room"] += " "+"".join(rooms)
            continue
        if not subjects:
            raise ValueError("Missing lesson text")
        if not "".join(subjects).strip("-"):
            continue
        location = ", ".join(rooms)
        if "".join(rooms).startswith("майстерня"):
            location = "".join(rooms).replace("м-"," м-")
        result.append({"start": i+1,"end": j,"room": location,"lines": subjects})
    return result


def tables(page):
    from PIL import Image
    import pymupdf as pdf
    # Narrow horizontal separator bands delimit groups in the Excel export.
    bands = sorted((item["rect"] for item in page.get_drawings()
                    if item["rect"].width>400 and item["rect"].height>3),key=lambda b:b.y0)
    left, right = round(2*bands[0].x0),round(2*bands[0].x1)
    codes, numbers, words = [], [], []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for row in block["lines"]:
            if row["dir"] != (1,0):
                label = "".join(span["text"] for span in row["spans"]).replace(" ","")
                if row["bbox"][0]<110 and re.fullmatch(r"[А-ЯІЇЄҐ]+-\d+[а-яіїєґ]?", label):
                    codes.append((row["bbox"][1],label))
                continue
            for span in row["spans"]:
                x,t,_,b = span["bbox"]
                value = " ".join(span["text"].split())
                if span["color"]==0xff0000 and 2*x<left+60 and re.fullmatch("[1-8]",value):
                    numbers.append((t+b,int(value)))
                if span["color"]==0 and value:
                    words.append((t+b,2*x,value))
    numbers.sort()
    if not codes or [n for _,n in numbers]!=list(range(1,9))*len(codes):
        raise ValueError("Unexpected timetable layout")
    raster=page.get_pixmap(matrix=pdf.Matrix(2,2),colorspace=pdf.csGRAY)
    grid=Image.frombytes("L",(raster.width,raster.height),raster.samples).point(lambda c:255 if c>=95 else 0)
    def rule(y,l=left,r=right):
        return grid.crop((round(l),y,round(r),y+1)).tobytes().count(0)
    top, heading = centers(y for y in range(round(numbers[0][0])) if rule(y)>.68*(right-left))[-2:]
    for index,(_,code) in enumerate(sorted(codes)):
        first=round(heading if index==0 else bands[index-1].y1*2)
        last=round(bands[index].y0*2)
        columns=centers(x for x in range(left-4,right+4)
                        if grid.crop((x,first,x+1,last)).tobytes().count(0)>.8*(last-first))
        if len(columns)!=13:
            raise ValueError("Unexpected number of columns")
        mids=[round(y) for y,_ in numbers[8*index:8*index+8]]
        rows=[first]
        for a,b in zip(mids,mids[1:]):
            line=max(range(a+2,b-1),key=rule)
            if rule(line)<.3*(right-left):
                raise ValueError("Missing row boundary")
            rows.append(line+1)
        rows.append(last)
        days=[lesson_list(words,columns[c:c+3],rows,rule) for c in range(2,12,2)]
        yield code,days,(left/2-1,right/2+1,top/2-1,heading/2,first/2,last/2+1)


def document(page,rect,name,date):
    import pymupdf as pdf
    l,r,top,head,a,b=rect
    # Remove nonselected text even for PDF search and copying.
    with pdf.open() as selected, pdf.open() as out:
        selected.insert_pdf(page.parent,from_page=page.number,to_page=page.number)
        p=selected[0]
        for y,z in [(0,top),(head+1,a-1),(b,p.rect.height)]:
            if y<z:
                p.add_redact_annot((0,y,p.rect.width,z),fill=False)
        p.apply_redactions(graphics=0)
        dest=out.new_page(width=r-l+32,height=head-top+b-a+46)
        cursor=16
        for y,z in [(top,head),(a,b)]:
            dest.show_pdf_page(pdf.Rect(16,cursor,16+r-l,cursor+z-y),selected,0,clip=pdf.Rect(l,y,r,z))
            cursor+=z-y
        dest.insert_text((16,cursor+16),"vpu-19.org.ua  /  "+date,fontsize=9)
        out.set_metadata({"title":name+" · "+date})
        return out.tobytes(garbage=4,deflate=True)


def build(old,meta,raw):
    import pymupdf as pdf
    known={group["name"]:group["id"] for group in old["groups"]}
    files={}
    groups=[]
    with pdf.open(stream=raw,filetype="pdf") as doc:
        if not 2<=len(doc)<=50 or any(p.rect.width>1200 or p.rect.height>1600 for p in doc):
            raise ValueError("Unsupported page size")
        bells=sorted((s["bbox"][1],s["text"]) for block in doc[-1].get_text("dict",flags=0)["blocks"]
                     for row in block["lines"] for s in row["spans"]
                     if re.fullmatch(r"\d\d\.\d\d - \d\d\.\d\d",s["text"]))
        if len(bells)<8 or "теоретичного навчання" not in doc[-1].get_text():
            raise ValueError("Missing bell times")
        meta["bells"]=[v.replace(".",":").replace(" - ","–") for _,v in bells[:8]]
        for page in list(doc)[:-1]:
            for name,days,box in tables(page):
                slug=known.get(name) or "g-"+hashlib.sha256(name.encode()).hexdigest()[:12]
                if not re.fullmatch("[a-z0-9-]+",slug) or any(g["id"]==slug for g in groups):
                    raise ValueError("Unexpected group code")
                group=dict(id=slug,name=name,page=page.number+1,days=days,pdf="")
                groups.append(group)
                if any(days):
                    group["pdf"]=f"/schedules/{slug}-{meta['date']}.pdf"
                    binary=document(page,box,name,meta["date"])
                    with pdf.open(stream=binary,filetype="pdf") as check:
                        text="".join(check[0].get_text().split())
                        if name not in text or "понеділок" not in text or any(
                            "".join(w.split()) not in text for day in days for item in day for w in item["lines"]
                        ):
                            raise ValueError("PDF check failed for "+name)
                    files[group["pdf"]]=binary
    def lessons(rows):
        return sum(len(day) for g in rows for day in g["days"])
    if len(groups)<.8*len(known) or len(files)<.7*len(groups) or lessons(groups)<.7*lessons(old["groups"]):
        raise ValueError("Incomplete timetable")
    meta["groups"]=groups
    print(meta["date"],len(groups),"groups",len(files),"PDFs",lessons(groups),"lessons")
    return files


def main():
    args=argparse.ArgumentParser()
    args.add_argument("--verify",action="store_true")
    options=args.parse_args()
    old=json.loads(OUTPUT.read_text("utf-8"))
    meta,raw=discover()
    same=old["revision"]==meta["revision"]
    if same and not options.verify:
        print("Unchanged",meta["date"])
        return
    if datetime.strptime(old["date"],"%d.%m.%Y")>datetime.strptime(meta["date"],"%d.%m.%Y"):
        raise ValueError("Older edition")
    files=build(old,meta,raw)
    if options.verify:
        if same and (old["groups"]!=meta["groups"] or old["bells"]!=meta["bells"]):
            raise ValueError("Published timetable differs from source")
        return
    for path,content in files.items():
        (ROOT/path.lstrip("/")).write_bytes(content)
    meta["updatedAt"]=datetime.now(timezone.utc).isoformat(timespec="seconds")
    OUTPUT.write_text(json.dumps(meta,ensure_ascii=False,separators=(",",":")),encoding="utf-8")


if __name__=="__main__":
    main()
