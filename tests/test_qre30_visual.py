import struct
import zlib
from pathlib import Path
import unittest
import tempfile
from unittest.mock import patch
from devtool import qualification_visual as v
from devtool import qualification_emulator as q
from test_qre29_emulator import records, output

ROOT = Path(__file__).resolve().parents[1]

def golden(case="ready"):
    return v.golden((ROOT / v.golden_path(case)).read_bytes(), case)

def chunk(kind, data):
    return struct.pack(">I", len(data))+kind+data+struct.pack(">I", zlib.crc32(kind+data)&0xffffffff)

def image(rgb=(32,96,160), width=480, height=800):
    return (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,2,0,0,0))
            +chunk(b"IDAT",zlib.compress((b"\0"+bytes(rgb)*width)*height))+chunk(b"IEND",b""))

def xml(case="ready"):
    marker="QRE30 "+case.upper()
    return (f'<hierarchy rotation="0"><node package="{q.PACKAGE}" class="android.widget.TextView" '
            f'text="{marker}" content-desc="{marker}" enabled="true" bounds="[0,380][480,420]"/></hierarchy>').encode()

def scenario(case="ready"):
    return output().replace("INSTRUMENTATION_STATUS_CODE: 0",
                            f"INSTRUMENTATION_STATUS: scenario={case}\nINSTRUMENTATION_STATUS: semantic=QRE30 {case.upper()}\nINSTRUMENTATION_STATUS_CODE: 0").encode()

class QRE30Tests(unittest.TestCase):
    def test_pixels_and_semantics(self):
        g=golden()
        assert all(r["bad_pixels"]==0 for r in v.visual(image(),g))
        assert v.semantics(xml(),g)["matches"]==1
        for raw in (image((32,99,160)),image(width=479),image()[:-1], image()+b"x"):
            with self.assertRaises(q.Refusal): v.visual(raw,g)
        for raw in (xml("complete"),xml().replace(b'rotation="0"',b'rotation="1"'),
                    xml().replace(b'enabled="true"',b'enabled="false"')):
            with self.assertRaises(q.Refusal): v.semantics(raw,g)

    def test_exact_scenario_output(self):
        r,e=records()
        c={"case":"ready","api":29,"golden":golden(),"command":v.argv("ready")}
        assert v.receipt(c,e["guest"],e["installed"],image(),xml(),scenario())["status"]=="passed"
        for raw in (scenario("complete"), output().encode(), scenario().replace(b"CODE: 0",b"CODE: -2")):
            with self.assertRaises(q.Refusal): v.receipt(c,e["guest"],e["installed"],image(),xml(),raw)

    def test_partition_identity(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tmp_path = Path(temp.name)
        import subprocess
        def git(*args):
            return subprocess.check_output(["git","-C",str(tmp_path),*args]).decode().strip()
        git("init","-q")
        for case in v.CASES:
            f=tmp_path/v.golden_path(case); f.parent.mkdir(parents=True,exist_ok=True)
            f.write_bytes((ROOT/v.golden_path(case)).read_bytes())
        def commit():
            git("add",".")
            git("-c","user.name=Test","-c","user.email=t@example.invalid","commit","-qm","fixture")
            return git("rev-parse","HEAD")
        first=commit()
        f=tmp_path/v.golden_path("ready"); f.write_bytes(f.read_bytes()+b"\n")
        second=commit()
        assert v.projection(tmp_path,first,"ready")!=v.projection(tmp_path,second,"ready")
        assert v.projection(tmp_path,first,"complete")==v.projection(tmp_path,second,"complete")
        current={f"{api}/{case}":"a" for api in q.APIS for case in v.CASES}
        prior=dict(current); prior["29/ready"]="b"
        result=v.compare(current,prior)
        assert result["29/ready"]["decision"]=="FRESH_REQUIRED"
        assert result["29/complete"]["decision"]=="COMPATIBLE_CANDIDATE"
        with self.assertRaises(q.Refusal): v.compare(current,{})

    def test_roster_recomputation(self):
        r,e=records()
        mock = patch.object(v,"contract",lambda root,commit,case,review:
                            {"case":case,"api":29,"golden":golden(case),"command":v.argv(case)})
        mock.start()
        self.addCleanup(mock.stop)
        payload={}
        for case,rgb in (("ready",(32,96,160)),("complete",(32,128,64))):
            p,x,o=image(rgb),xml(case),scenario(case)
            c=v.contract(None,None,case,r)
            row=v.receipt(c,e["guest"],e["installed"],p,x,o)
            for ext, raw in (("png",p),("xml",x),("txt",o),("json",q.canonical(row))):
                payload[f"{case}.{ext}"]=raw
        assert set(v.verify(ROOT,"fixture",r,e,payload))==set(v.CASES)
        with self.assertRaises(q.Refusal): v.verify(ROOT,"fixture",r,e,{k:b for k,b in payload.items() if k!="ready.png"})
        payload["ready.png"]=payload["complete.png"]
        with self.assertRaises(q.Refusal): v.verify(ROOT,"fixture",r,e,payload)


    def test_settled_capture_uses_no_golden_and_retains_wrong_frame(self):
        with tempfile.TemporaryDirectory() as d, patch.object(v.time,"sleep"):
            wrong=image((255,255,255)); initial=image()
            frames=iter([initial,wrong,wrong,wrong,wrong])
            def binary(*args):
                return xml() if args[0]=="cat" else next(frames)
            stable,sem=v.settled_capture(lambda *args: "",binary,Path(d),"ready")
            self.assertEqual(stable,wrong)
            self.assertEqual((Path(d)/"ready.png").read_bytes(),wrong)
            with self.assertRaises(q.Refusal): v.visual(stable,golden())

    def test_settled_capture_refuses_transition_during_semantic_capture(self):
        with tempfile.TemporaryDirectory() as d, patch.object(v.time,"sleep"):
            good=image(); wrong=image((0,0,0))
            frames=iter([good,good,good,wrong])
            def binary(*args):
                return xml() if args[0]=="cat" else next(frames)
            with self.assertRaisesRegex(q.Refusal,"frame changed"):
                v.settled_capture(lambda *args: "",binary,Path(d),"ready")
            self.assertEqual((Path(d)/"ready.png").read_bytes(),wrong)
