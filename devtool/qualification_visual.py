"""QRE30: exact Android scenario partitions; original pixels and semantics, not a PASS parser."""
from __future__ import annotations

import struct
import zlib
import re
import time
from pathlib import Path
from xml.etree import ElementTree

from . import qualification_emulator as q
from . import source_reuse as s
from . import qualification_trust as trust

WORKFLOW = ".github/workflows/devtool-qre30-visual.yml"
SCHEMA = "devtool.qre30.visual.v1"
CASES = ("ready", "complete")
ACTIVITY = q.PACKAGE + "/.VisualActivity"
MAX_IMAGE = 4 * 1024 * 1024
MAX_XML = 256 * 1024


def golden_path(case):
    q.require(case in CASES, "unknown scenario")
    return f"tools/qre30/{case}.golden.json"


def golden(raw, case):
    row = s.strict_json(raw)
    q.require(type(row) is dict and set(row) == {"schema", "case", "screen", "width", "height", "density",
              "theme", "color_pipeline", "regions", "max_channel_error", "max_bad_pixels"} and
              row["schema"] == "devtool.qre30.golden.v1" and row["case"] == case and
              row["screen"] == "QRE30 " + case.upper() and
              [row[k] for k in ("width", "height", "density")] == [480, 800, 160] and
              row["theme"] == "material-light-fullscreen" and row["color_pipeline"] == "png-rgb8-srgb" and
              type(row["max_channel_error"]) is int and 0 <= row["max_channel_error"] <= 2 and
              type(row["max_bad_pixels"]) is int and row["max_bad_pixels"] == 0 and
              type(row["regions"]) is list and 1 <= len(row["regions"]) <= 8,
              "invalid reviewed golden")
    for region in row["regions"]:
        q.require(type(region) is dict and set(region) == {"rect", "rgb"} and
                  type(region["rect"]) is list and len(region["rect"]) == 4 and
                  all(type(v) is int for v in region["rect"]) and
                  type(region["rgb"]) is list and len(region["rgb"]) == 3 and
                  all(type(v) is int and 0 <= v <= 255 for v in region["rgb"]), "invalid golden region")
        x, y, x2, y2 = region["rect"]
        q.require(0 <= x < x2 <= 480 and 0 <= y < y2 <= 800 and (x2-x)*(y2-y) >= 4096,
                  "unreviewed golden geometry")
    return row


def paeth(a, b, c):
    p = a + b - c
    aa, bb, cc = abs(p-a), abs(p-b), abs(p-c)
    return a if aa <= bb and aa <= cc else b if bb <= cc else c


def png(raw, width, height):
    """Bounded lossless PNG RGB/RGBA decoder; reject unknown pixel formats and malformed chunks."""
    q.require(type(raw) is bytes and 8 < len(raw) <= MAX_IMAGE and raw[:8] == b"\x89PNG\r\n\x1a\n", "invalid PNG")
    pos, bpp, compressed, ended, seen_data = 8, None, bytearray(), False, False
    while pos < len(raw):
        q.require(pos + 12 <= len(raw), "truncated PNG")
        size, kind = struct.unpack_from(">I4s", raw, pos)
        q.require(size <= MAX_IMAGE and pos + 12 + size <= len(raw), "invalid PNG chunk")
        data = raw[pos+8:pos+8+size]
        crc = struct.unpack_from(">I", raw, pos+8+size)[0]
        q.require(zlib.crc32(kind + data) & 0xffffffff == crc, "PNG CRC mismatch")
        pos += size + 12
        if kind == b"IHDR":
            q.require(bpp is None and len(data) == 13 and pos == 33, "invalid PNG header")
            w,h,depth,color,compression,filt,interlace = struct.unpack(">IIBBBBB", data)
            q.require((w,h)==(width,height) and depth==8 and color in (2,6) and
                      (compression,filt,interlace)==(0,0,0), "capture geometry or color format changed")
            bpp = 3 if color==2 else 4
        elif kind == b"IDAT":
            q.require(bpp is not None, "PNG data before header")
            compressed.extend(data)
            seen_data = True
        elif kind == b"IEND":
            q.require(size==0 and seen_data and pos==len(raw), "invalid PNG end")
            ended = True
            break
        else:
            q.require(bpp is not None and kind[:1].islower() and kind not in (b"tRNS", b"acTL", b"fcTL", b"fdAT"),
                      "unsupported PNG chunk")
    q.require(ended and bpp is not None, "incomplete PNG")
    stride = width*bpp
    bound = height*(stride+1)
    decoder = zlib.decompressobj()
    decoded = decoder.decompress(bytes(compressed), bound+1)
    q.require(len(decoded)==bound and decoder.eof and not decoder.unused_data and not decoder.unconsumed_tail,
              "unexpected expanded PNG size")
    rows = []
    prev = bytearray(stride)
    for y in range(height):
        off = y*(stride+1)
        mode = decoded[off]
        q.require(mode <= 4, "unknown PNG filter")
        row = bytearray(decoded[off+1:off+stride+1])
        if mode:
            for x in range(stride):
                a = row[x-bpp] if x>=bpp else 0
                b = prev[x]
                c = prev[x-bpp] if x>=bpp else 0
                pred = a if mode==1 else b if mode==2 else (a+b)//2 if mode==3 else paeth(a,b,c)
                row[x] = (row[x]+pred)&255
        rows.append(bytes(row))
        prev = row
    return bpp, rows


def visual(raw, contract):
    bpp, rows = png(raw, contract["width"], contract["height"])
    results = []
    for region in contract["regions"]:
        x,y,x2,y2 = region["rect"]
        rgb = region["rgb"]
        bad = 0
        max_error = 0
        for line in rows[y:y2]:
            for i in range(x*bpp,x2*bpp,bpp):
                error = max(abs(line[i+j]-rgb[j]) for j in range(3))
                max_error = max(max_error,error)
                bad += error > contract["max_channel_error"] or (bpp==4 and line[i+3]!=255)
        q.require(bad <= contract["max_bad_pixels"], f"visual mismatch: {bad} bad pixels, max channel error {max_error}")
        results.append({"rect":region["rect"],"pixels":(x2-x)*(y2-y),"bad_pixels":bad,"max_error":max_error})
    return results


def semantics(raw, contract):
    q.require(type(raw) is bytes and 0 < len(raw) <= MAX_XML and b"<!" not in raw, "invalid semantic capture")
    document = ElementTree.fromstring(raw)
    q.require(document.tag=="hierarchy" and document.get("rotation")=="0", "wrong semantic orientation")
    nodes = [node for node in document.iter("node") if node.get("package")==q.PACKAGE and
             node.get("text")==contract["screen"] and node.get("content-desc")==contract["screen"] and
             node.get("class")=="android.widget.TextView"]
    q.require(len(nodes)==1 and nodes[0].get("enabled")=="true", "missing or ambiguous semantic assertion")
    bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", nodes[0].get("bounds",""))
    q.require(bounds is not None, "missing semantic bounds")
    x,y,x2,y2=map(int,bounds.groups())
    q.require(0<=x<x2<=480 and 0<=y<y2<=800 and 360 <= (y+y2)//2 <= 400, "semantic marker geometry changed")
    return {"screen":contract["screen"],"bounds":[x,y,x2,y2],"matches":1}


def projection(root, commit, case):
    # Conservative closure: every tracked tree entry except the other case's
    # golden, which is read only by that other partition. No import guessing.
    raw = q.command(["git","-C",root,"ls-tree","-r","--full-tree",commit])
    rows = []
    exclusions = {golden_path(other) for other in CASES if other!=case}
    for line in raw.splitlines():
        meta, path = line.split("\t",1)
        q.require(meta.split()[1]=="blob" and not path.startswith('"'), "unsupported source tree entry")
        if path not in exclusions:
            rows.append(line)
    q.require(rows and any(line.endswith("\t"+golden_path(case)) for line in rows), "missing golden source")
    return q.digest(q.canonical(rows))


def contract(root, commit, case, review):
    raw=s.blob(root,commit,golden_path(case))
    checked=golden(raw,case)
    return {"schema":SCHEMA,"case":case,"api":review["api"],"projection_sha256":projection(root,commit,case),
            "golden_sha256":q.digest(raw),"golden":checked,
            "environment":{k:v for k,v in review.items() if k!="source"},
            "harness":"adb-instrumentation-scenario-v1","comparator":"lossless-rgb-regions-v1",
            "semantic":"unique-enabled-textview-v1","command":argv(case)}


def argv(case):
    q.require(case in CASES, "unknown scenario")
    return ["am","instrument","-w","-r","-e","class",q.CASE,"-e","scenario",case,q.RUNNER]


def members(case):
    return {f"{case}.{ext}" for ext in ("png","xml","txt","json")}


def receipt(contract, guest, installed, png_bytes, xml_bytes, raw_output):
    case=contract["case"]
    output=raw_output.decode("utf-8")
    q.output_passed(output)
    q.require(re.findall(r"(?m)^INSTRUMENTATION_STATUS: scenario=(.*)$",output)==[case] and
              re.findall(r"(?m)^INSTRUMENTATION_STATUS: semantic=(.*)$",output)==[contract["golden"]["screen"]],
              "wrong instrumentation scenario or semantic result")
    return {"schema":SCHEMA,"case":case,"api":contract["api"],"contract_sha256":q.digest(q.canonical(contract)),
            "boot_id":guest["boot_id"],"installed":installed,"command":contract["command"],
            "capture_sha256":q.digest(png_bytes),"semantic_sha256":q.digest(xml_bytes),"output_sha256":q.digest(raw_output),
            "visual":visual(png_bytes,contract["golden"]),"semantic":semantics(xml_bytes,contract["golden"]),
            "status":"passed","mode":"executed","physical_qualified":False,"release_qualified":False}


def settled_capture(shell,binary,output,case):
    """Bounded rendering stabilization independent of expected pixels."""
    previous=None
    # Android's starting window and compositor may outlive am start -W;
    # three unchanged full frames over at least one second are required.
    stable=0
    for _ in range(12):
        time.sleep(0.5)
        image=binary("screencap","-p")
        (output/f"{case}.png").write_bytes(image)
        stable=stable+1 if image==previous else 1
        previous=image
        if stable==3:
            shell("uiautomator","dump","/data/local/tmp/qre30.xml")
            xml=binary("cat","/data/local/tmp/qre30.xml")
            (output/f"{case}.xml").write_bytes(xml)
            final=binary("screencap","-p")
            (output/f"{case}.png").write_bytes(final)
            q.require(final==image,"frame changed during semantic acquisition")
            return final,xml
    raise q.Refusal("fixture never reached a stable rendered frame")


def collect(root, output, review, shell, binary, guest, installed):
    for case in CASES:
        c=contract(root,review["source"]["commit"],case,review)
        raw=shell(*argv(case)).encode()
        # Reopen the same case after instrumentation has verified its actual views.
        result=shell("am","start","-W","-S","-n",ACTIVITY,"--es","scenario",case)
        q.require("Status: ok" in result,"fixture activity launch failed")
        (output/f"{case}.txt").write_bytes(raw)
        image,xml=settled_capture(shell,binary,output,case)
        # Only judge the single settled frame. Never select a screenshot by
        # comparing to the golden, or retry a visual/semantic failure.
        row=receipt(c,guest,installed,image,xml,raw)
        (output/f"{case}.json").write_bytes(q.canonical(row))


def verify(root, commit, review, emulator_receipt, payload):
    q.verify(review,emulator_receipt)
    result={}
    q.require(set(payload)==set().union(*(members(c) for c in CASES)), "missing or extra visual evidence")
    for case in CASES:
        c=contract(root,commit,case,review)
        row=receipt(c,emulator_receipt["guest"],emulator_receipt["installed"],
                    payload[f"{case}.png"],payload[f"{case}.xml"],payload[f"{case}.txt"])
        q.require(s.strict_json(payload[f"{case}.json"])==row,"visual receipt changed")
        result[case]={"contract_sha256":row["contract_sha256"],"receipt_sha256":q.digest(q.canonical(row)),
                      "capture_sha256":row["capture_sha256"]}
    return result


def compare(current, original):
    """Advisory exact partition comparison, not a provider-authorized omission."""
    q.require(set(current)==set(original)=={f"{api}/{case}" for api in q.APIS for case in CASES},
              "incomplete partition roster")
    return {k:{"decision":"COMPATIBLE_CANDIDATE" if current[k]==original[k] else "FRESH_REQUIRED",
               "reason":"EXACT_CONTRACT" if current[k]==original[k] else "INPUT_CHANGED"} for k in sorted(current)}
