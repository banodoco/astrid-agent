"""Disposable 87-I9 observer. Never installed into the product; no external I/O."""
import base64
import collections
import decimal
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import struct
import sys
import time
import urllib.request
from pathlib import Path
from i9_inspector_safety import refusal_location, require_location, require_pause

MARKER = "Unexpected Remotion PCM/AAC stitch command; refusing an uncorrected MP4"
FLAGS = ("disable-background-networking", "disable-component-update",
         "disable-domain-reliability", "disable-sync", "disable-client-side-phishing-detection",
         "disable-default-apps", "disable-extensions", "disable-features",
         "enable-features", "host-resolver-rules", "no-proxy-server",
         "proxy-server", "proxy-pac-url", "disable-quic", "remote-debugging-pipe",
         "remote-debugging-port")
FEATURES = ("DnsOverHttps", "AsyncDns", "UseDnsHttpsSvcb", "NetworkService",
            "OptimizationHints", "MediaRouter", "AutofillServerCommunication")
ROLES = {"utility": "utility", "renderer": "renderer", "gpu-process": "gpu",
         "zygote": "zygote", "broker": "broker"}

def policy_projection(argv):
    # No option value is retained except exact pre-reviewed categories.
    flags = {}
    for arg in argv:
        if not arg.startswith(b"--"):
            continue
        key, sep, value = arg[2:].partition(b"=")
        flags.setdefault(key, []).append(value if sep else None)
    types = flags.get(b"type", [])
    role = "browser-main" if not types else ROLES.get(types[0].decode("ascii", "replace"), "other") if len(types) == 1 and types[0] else "unknown"
    subtype = flags.get(b"utility-sub-type", [])
    network = role == "utility" and subtype == [b"network.mojom.NetworkService"]
    def features(name):
        values = flags.get(name.encode(), [])
        tokens = [part for value in values if value for part in value.split(b",")]
        known = [f for f in FEATURES if f.encode() in tokens]
        return {"known_exact": known, "other_count": sum(t not in [f.encode() for f in FEATURES] for t in tokens)}
    return {"role": role, "network_service": network,
            "flag_counts": {f: len(flags.get(f.encode(), [])) for f in FLAGS},
            "disabled_features": features("disable-features"),
            "enabled_features": features("enable-features"),
            "request_origin": "unknown"}

def identity(proc):
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    image = (proc / "exe").stat()
    uid = int(next(s for s in (proc/"status").read_text().splitlines() if s.startswith("Uid:")).split()[1])
    return {"pid": int(proc.name), "ppid": int(stat[1]), "start": stat[19],
            "exe_dev": [os.major(image.st_dev), os.minor(image.st_dev)],
            "exe_inode": image.st_ino, "netns": os.readlink(proc/"ns/net"), "uid": uid}

def owned_listener(proc):
    # The inspector must belong to this exact selected Node, not another listener.
    owned = set()
    for fd in (proc/"fd").iterdir():
        try:
            value = os.readlink(fd)
            if value.startswith("socket:["):
                owned.add(value[8:-1])
        except OSError:
            pass
    return any(row.split()[1] == "0100007F:240D" and row.split()[3] == "0A"
               and row.split()[9] in owned for row in (proc/"net/tcp").read_text().splitlines()[1:])

class CDP:
    """Minimal local-only RFC6455 client; payloads are never printed or retained."""
    def __init__(self, path):
        if not re.fullmatch(r"/[0-9a-fA-F-]{36}", path):
            raise ValueError("unexpected inspector endpoint")
        self.sock = socket.create_connection(("127.0.0.1", 9229), timeout=10)
        self.sock.settimeout(180)
        self.reader = self.sock.makefile("rb")
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall(("GET "+path+" HTTP/1.1\r\nHost: 127.0.0.1:9229\r\n"
                           "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                           "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: "+key+"\r\n\r\n").encode())
        status = self.reader.readline()
        headers = {}
        while True:
            line = self.reader.readline()
            if line == b"\r\n":
                break
            if not line or len(line) > 8192:
                raise ValueError("invalid handshake")
            k, _, v = line.partition(b":")
            headers[k.lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1((key+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if b" 101 " not in status or headers.get(b"sec-websocket-accept") != expected:
            raise ValueError("invalid handshake")
        self.seq = 0
        self.events = collections.deque()

    def close(self):
        self.reader.close()
        self.sock.close()

    def send(self, payload, opcode=1):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n <= 65535:
            head += b"\xfe" + struct.pack(">H", n)
        else:
            head += b"\xff" + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(v ^ mask[i%4] for i,v in enumerate(payload)))

    def read(self, count):
        data = self.reader.read(count)
        if len(data) != count:
            raise EOFError
        return data

    def recv(self):
        parts = bytearray()
        while True:
            a,b = self.read(2)
            op = a & 15
            if b & 128:
                raise ValueError("masked server frame")
            n = b & 127
            if n == 126:
                n = struct.unpack(">H",self.read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q",self.read(8))[0]
            if n > 16*1024*1024 or len(parts)+n > 16*1024*1024:
                raise ValueError("oversized inspector frame")
            data = self.read(n)
            if op == 8:
                raise EOFError
            if op == 9:
                self.send(data,10)
                continue
            if op == 10:
                continue
            if op not in (0,1):
                raise ValueError("unexpected inspector frame")
            parts.extend(data)
            if a & 128:
                return json.loads(parts)

    def call(self, method, params=None):
        self.seq += 1
        seq = self.seq
        self.send(json.dumps({"id":seq,"method":method,"params":params or {}}).encode())
        while True:
            message = self.recv()
            if message.get("id") == seq:
                if "error" in message:
                    raise ValueError("inspector command refused")
                return message.get("result",{})
            if "method" in message:
                self.events.append(message)

    def event(self):
        return self.events.popleft() if self.events else self.recv()

# The original guard is not changed. Its existing pure predicates are evaluated
# only at the existing final throw, in the same short-circuit order. No argv
# leaves the debuggee; no output, input or flag value is returned.
EXPRESSION = r"""(() => {
  if (type !== 'stitcher' || args[args.length-1] !== expectedOutput) return null;
  const checks = [
    ['singleOutput', () => singleOutput(args)],
    ['twoInputs', () => inputs.length === 2],
    ['audioWithinInvocation', () => withinInvocation(args[inputs[1]+1])],
    ['audioWavSuffix', () => !!args[inputs[1]+1]?.endsWith('/audio.wav')],
    ['audioCodecPosition', () => audioCodec === inputs[1]+2],
    ['audioCodecCopy', () => args[audioCodec+1] === 'copy'],
    ['uniqueAudioCodec', () => once(args,'-c:a')],
    ['uniqueVideoCodec', () => once(args,'-c:v')],
    ['videoCodecPresent', () => videoCodec >= 0],
    ['videoCodecAllowed', () => ['copy','libx264'].includes(args[videoCodec+1])],
    ['movflagsFaststart', () => once(args,'-movflags','faststart')],
    ['excludedOptionsAbsent', () => !args.some(a => ['-acodec','-codec:a','-codec:v','-ar','-ac','-b:a','-cutoff','-an'].includes(a))]
  ];
  for (let i=0;i<checks.length;i++) {
    if (!checks[i][1]()) {
      const flags = ['-i','-c:a','-c:v','-movflags','-acodec','-codec:a','-codec:v','-ar','-ac','-b:a','-cutoff','-an'];
      let singleOutputFailure = null;
      if (i===0) {
        for(let j=0;j<args.length-1;j++){
          if(!args[j].startsWith('-')){singleOutputFailure={index:j,reason:'bare-token'};break;}
          if(args[j]!=='-y' && ++j>=args.length-1){singleOutputFailure={index:j,reason:'missing-value'};break;}
        }
      }
      const roles=['single-output','inputs','second-input','second-input','audio-codec','audio-codec','audio-codec','video-codec','video-codec','video-codec','movflags','excluded-option'];
      let audioInputPathClass=null;
      if(i===2){
        const value=args[inputs[1]+1];
        audioInputPathClass=typeof value!=='string'?'missing':/^\/proc\/[0-9]+\/fd\/[0-9]+(?:\/|$)/.test(value)?'proc-fd-alias':value.startsWith('/')?'absolute-other':'relative';
      }
      return {first:checks[i][0], ordinal:i, count:args.length, outputEqualsExpected:true, failureRole:roles[i], audioInputPathClass,
        inputPositions:inputs, audioCodecPosition:audioCodec, videoCodecPosition:videoCodec,
        flagPositions:Object.fromEntries(flags.map(f=>[f,args.flatMap((a,k)=>a===f?[k]:[])])),
        singleOutputFailure};
    }
  }
  return null;
})()"""
PREDICATES = ("singleOutput","twoInputs","audioWithinInvocation","audioWavSuffix",
              "audioCodecPosition","audioCodecCopy","uniqueAudioCodec","uniqueVideoCodec",
              "videoCodecPresent","videoCodecAllowed","movflagsFaststart","excludedOptionsAbsent")
STITCH_FLAGS = ("-i","-c:a","-c:v","-movflags","-acodec","-codec:a","-codec:v","-ar","-ac","-b:a","-cutoff","-an")
FAILURE_ROLES = ("single-output","inputs","second-input","second-input","audio-codec","audio-codec","audio-codec","video-codec","video-codec","video-codec","movflags","excluded-option")

def validated_projection(v):
    assert isinstance(v,dict) and set(v)=={"first","ordinal","count","outputEqualsExpected","inputPositions","audioCodecPosition","videoCodecPosition","flagPositions","singleOutputFailure","failureRole","audioInputPathClass"}
    n=v["count"]; ordinal=v["ordinal"]
    assert type(n) is int and 1<=n<=10000 and type(ordinal) is int and 0<=ordinal<len(PREDICATES)
    assert v["first"]==PREDICATES[ordinal] and v["outputEqualsExpected"] is True
    assert v["failureRole"]==FAILURE_ROLES[ordinal]
    assert v["audioInputPathClass"] in ("missing","proc-fd-alias","absolute-other","relative") if ordinal==2 else v["audioInputPathClass"] is None
    def positions(x):
        return isinstance(x,list) and all(type(i) is int and 0<=i<n for i in x) and x==sorted(set(x))
    assert positions(v["inputPositions"])
    assert all(type(v[k]) is int and -1<=v[k]<n for k in ("audioCodecPosition","videoCodecPosition"))
    assert set(v["flagPositions"])==set(STITCH_FLAGS) and all(positions(x) for x in v["flagPositions"].values())
    assert v["flagPositions"]["-i"]==v["inputPositions"]
    f=v["singleOutputFailure"]
    if ordinal==0:
        assert isinstance(f,dict) and set(f)=={"index","reason"} and type(f["index"]) is int and 0<=f["index"]<n and f["reason"] in ("bare-token","missing-value")
    else:
        assert f is None
    return v

def attach(p,report,node,remotion,private):
    state = {"status":"unavailable"}
    cdp = None
    pidfd = None
    try:
        # Keep the original installed tuple immutable and bind exactly the
        # installed config/stitch source against its official source checkout.
        for name in ("pcm-aac-stitch.ts","remotion.config.ts","package-lock.json"):
            assert (remotion/name).read_bytes()==(p/"agent-src/remotion"/name).read_bytes()
        package = json.loads((remotion/"node_modules/@remotion/renderer/package.json").read_text())
        assert package["version"]=="4.0.509"
        source_sha=hashlib.sha256((remotion/"pcm-aac-stitch.ts").read_bytes()).hexdigest()
        builder_sha=hashlib.sha256((remotion/"node_modules/@remotion/renderer/dist/stitch-frames-to-video.js").read_bytes()).hexdigest()
        deadline=time.monotonic()+120
        receipt=report/"render-child.identity.json"
        while not receipt.is_file() and time.monotonic()<deadline:
            time.sleep(.025)
        obs=json.loads(receipt.read_text())
        proc=Path("/proc")/str(obs["pid"])
        ident=identity(proc)
        uid=int((report/"proof-uid.txt").read_text())
        assert obs["role"]=="render-node" and obs["exe"]==str(node.resolve(strict=True))
        assert ident["uid"]==uid and all(ident[k]==obs[k] for k in ("pid","ppid","start","exe_dev","exe_inode","netns"))
        assert ident["netns"]==os.readlink("/proc/self/ns/net")==obs["expected_netns"]
        assert (proc/"exe").stat().st_ino==node.stat().st_ino and (proc/"exe").stat().st_dev==node.stat().st_dev
        argv=(proc/"cmdline").read_bytes().split(b"\0")
        assert b"render" in argv and any(x.endswith(b"/remotion-cli.js") for x in argv)
        assert not any(x.startswith(b"--inspect") for x in argv)
        assert not any(row.split()[1]=="0100007F:240D" and row.split()[3]=="0A" for row in (proc/"net/tcp").read_text().splitlines()[1:])
        pidfd=os.pidfd_open(ident["pid"])
        assert identity(proc)==ident
        signal.pidfd_send_signal(pidfd,signal.SIGUSR1)
        deadline=time.monotonic()+10
        while not owned_listener(proc) and time.monotonic()<deadline:
            time.sleep(.025)
        assert owned_listener(proc) and identity(proc)==ident
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open("http://127.0.0.1:9229/json/list",timeout=3) as response:
            targets=json.load(response)
        assert len(targets)==1
        endpoint=targets[0]["webSocketDebuggerUrl"]
        assert endpoint.startswith("ws://127.0.0.1:9229/") and owned_listener(proc) and identity(proc)==ident
        cdp=CDP(endpoint.removeprefix("ws://127.0.0.1:9229"))
        cdp.call("Debugger.enable")
        breakpoint_id=None
        while True:
            event=cdp.event()
            if event.get("method")!="Debugger.scriptParsed":
                continue
            script=event["params"]; url=script.get("url","")
            if url and url!="<anonymous>" and "remotion.config" not in url and "load-config.js" not in url:
                continue
            if script.get("length",0)>8*1024*1024:
                continue
            source=cdp.call("Debugger.getScriptSource",{"scriptId":script["scriptId"]}).get("scriptSource","")
            if source.count(MARKER)!=1:
                continue
            # Match the full unique throw statement, not an arbitrary earlier
            # 'throw' or an adjacent executable position on the compiled line.
            location,statement_sha=refusal_location(source,MARKER,script["scriptId"])
            script_sha=hashlib.sha256(source.encode("utf-8")).hexdigest()
            bp=cdp.call("Debugger.setBreakpoint",{"location":location})
            breakpoint_id=bp["breakpointId"]
            try:
                require_location(location,bp["actualLocation"])
            except Exception:
                cdp.call("Debugger.removeBreakpoint",{"breakpointId":breakpoint_id})
                raise
            break
        while True:
            event=cdp.event()
            if event.get("method")!="Debugger.paused":
                continue
            try:
                params=event["params"]
                if breakpoint_id not in params.get("hitBreakpoints",[]):
                    continue
                # V8's resolved breakpoint AND the actual top frame must
                # equal the exact requested script/line/UTF-16 column.
                frame_id=require_pause(location,breakpoint_id,params)
                assert identity(proc)==ident
                result=cdp.call("Debugger.evaluateOnCallFrame",{"callFrameId":frame_id,"expression":EXPRESSION,"returnByValue":True,"silent":True})
                assert "exceptionDetails" not in result
                projection=validated_projection(result["result"]["value"])
                state={"status":"observed","projection":projection,"pid":ident["pid"],
                       "start":ident["start"],"ppid":ident["ppid"],"observed_ns":time.time_ns(),
                       "exe_dev":ident["exe_dev"],"exe_inode":ident["exe_inode"],
                       "renderer_version":"4.0.509","stitch_sha256":source_sha,"builder_sha256":builder_sha,
                       "statement_binding":{"statement_sha256":statement_sha,"script_sha256":script_sha,
                                            "requested":[location["lineNumber"],location["columnNumber"]],
                                            "resolved":[bp["actualLocation"]["lineNumber"],bp["actualLocation"]["columnNumber"]],
                                            "paused":[params["callFrames"][0]["location"]["lineNumber"],params["callFrames"][0]["location"]["columnNumber"]]}}
                # Store only this projected receipt, before resuming the original throw.
                private.write_text(json.dumps(state,sort_keys=True)+"\n")
                cdp.call("Debugger.removeBreakpoint",{"breakpointId":breakpoint_id})
                break
            finally:
                cdp.call("Debugger.resume")
    except (Exception, KeyboardInterrupt):
        # No exception message, inspector URL, command, source, argv or environment.
        pass
    finally:
        if cdp:
            try: cdp.close()
            except Exception: pass
        if pidfd is not None:
            os.close(pidfd)
        if not private.exists():
            private.write_text(json.dumps(state)+"\n")

def groups(path,types):
    out=collections.defaultdict(list)
    for line in path.read_text().splitlines():
        m=re.match(r"^type=([A-Z]+) msg=audit\((\d+\.\d+):(\d+)\):",line)
        if m and m[1] in types:
            out[(int(decimal.Decimal(m[2])*10**9),int(m[3]))].append((m[1],line))
    return out

def field(line,key):
    m=re.search(r'(?:^| )'+key+r'=(?:"([^"]*)"|([^ ]+))',line.split("\x1d")[0])
    return (m[1] if m[1] is not None else m[2]) if m else None

def file_id(line):
    dev=field(line,"dev"); inode=field(line,"inode")
    return (tuple(int(x,16) for x in dev.split(":")),int(inode)) if dev and inode else None

def render_binding(report):
    source=(report/"source-binding.txt").read_text()
    m=re.search(r"^event=([0-9a-f]{40}) run=(\d+) attempt=(1)$",source,re.M)
    assert m
    binding={"harness_commit":m[1],"workflow_run_id":int(m[2]),"workflow_run_attempt":1}
    d=json.loads((report/"render.json").read_text())
    details=d["error"]["details"] if d.get("ok") is False else d.get("data") or {}
    if isinstance(details,dict):
        keys=("kernel_task_id","kernel_run_id","kernel_attempt_id")
        if all(isinstance(details.get(k),str) and re.fullmatch(r"[0-9a-f]{32}",details[k]) for k in keys):
            binding.update({k:details[k] for k in keys})
    return binding,d

def correlate(report,private,policy_file):
    result={"status":"unavailable","events":[]}
    stitch={"status":"unavailable"}
    try:
        begin=int((report/"render-start.ns").read_text())
        end=int((report/"render-end.ns").read_text())
        uid=int((report/"proof-uid.txt").read_text())
        def lost(name): return int(re.search(r"^lost\s+(\d+)",(report/name).read_text(),re.M)[1])
        assert begin<end and lost("audit-before.txt")==lost("audit-after.txt")
        obs=[json.loads(line) for line in (report/"process-observations.jsonl").read_text().splitlines()]
        ids=json.loads((report/"browser-identities-before.json").read_text())
        node=json.loads((report/"render-child.identity.json").read_text())
        node_id=(tuple(ids["node"]["dev"]),ids["node"]["inode"])
        shared_id=(tuple(ids["shared"]["dev"]),ids["shared"]["inode"])
        events=[]
        for (ns,serial),rows in groups(report/"exec-audit.txt",("SYSCALL","PATH")).items():
            calls=[line for typ,line in rows if typ=="SYSCALL" and field(line,"uid")==str(uid) and field(line,"key")=="i9exec"]
            if not calls: continue
            assert len(calls)==1
            call=calls[0]; paths=[line for typ,line in rows if typ=="PATH"]
            assert len(paths)==int(field(call,"items"))
            if field(call,"success")=="yes":
                events.append({"ns":ns,"serial":serial,"pid":int(field(call,"pid")),"ppid":int(field(call,"ppid")),"exe":field(call,"exe"),"ids":{file_id(line) for line in paths}})
        events.sort(key=lambda x:(x["ns"],x["serial"]))
        def latest(pid,stamp):
            prior=[x for x in events if x["pid"]==pid and x["ns"]<=stamp]
            return prior[-1] if prior else None
        def matches(ev,row,image_id,stamp):
            return (ev is not None and ev["pid"]==row["pid"] and ev["ppid"]==row["ppid"] and
                    ev["exe"]==row["exe"] and image_id in ev["ids"] and (tuple(row["exe_dev"]),row["exe_inode"])==image_id and
                    begin<=ev["ns"]<=row["observed_ns"]<=stamp<=end and latest(row["pid"],stamp)==ev and
                    row["netns"]==row["expected_netns"] and {x["start"] for x in obs if x["pid"]==row["pid"]}=={row["start"]})
        n=latest(node["pid"],node["observed_ns"])
        assert matches(n,node,node_id,node["observed_ns"])
        def ancestry(ev):
            chain=[ev["pid"]]; parent=ev["ppid"]
            while parent>1 and parent not in chain and len(chain)<64:
                chain.append(parent)
                prior=latest(parent,ev["ns"])
                if parent==node["pid"]:
                    return chain if prior==n else None
                if prior is None or shared_id not in prior["ids"]: break
                parent=prior["ppid"]
            return None
        # A missing or malformed stitch capture cannot suppress browser analysis.
        try:
            binding,render=render_binding(report)
        except Exception:
            binding,render={},{}
        try:
            if private.is_file():
                s=json.loads(private.read_text())
                if s.get("status")=="observed":
                    validated_projection(s["projection"])
                    statement=s["statement_binding"]
                    assert set(statement)=={"statement_sha256","script_sha256","requested","resolved","paused"}
                    assert all(isinstance(statement[k],str) and re.fullmatch(r"[0-9a-f]{64}",statement[k]) for k in ("statement_sha256","script_sha256"))
                    assert statement["requested"]==statement["resolved"]==statement["paused"]
                    assert isinstance(statement["requested"],list) and len(statement["requested"])==2 and all(type(v) is int and v>=0 for v in statement["requested"])
                    assert all(s[k]==node[k] for k in ("pid","ppid","start","exe_dev","exe_inode"))
                    assert matches(n,node,node_id,s["observed_ns"])
                    assert (report/"render.exit").read_text().strip()!="0" and render.get("ok") is False
                    assert MARKER in (report/"render.json").read_text()
                    assert all(k in binding for k in ("kernel_task_id","kernel_run_id","kernel_attempt_id"))
                    stitch=s|{"attempt_binding":binding,"binding":"one render window, exact audited Node incarnation, original final refusal"}
        except Exception:
            stitch={"status":"unavailable"}
        policies=[json.loads(line) for line in policy_file.read_text().splitlines()] if policy_file.is_file() else []
        count=0
        for (ns,serial),rows in groups(report/"network-audit.txt",("SYSCALL","SOCKADDR")).items():
            calls=[line for typ,line in rows if typ=="SYSCALL" and field(line,"uid")==str(uid) and field(line,"key")=="i9net"]
            if len(calls)!=1 or not begin<=ns<=end: continue
            call=calls[0]
            if (field(call,"arch"),field(call,"syscall"),field(call,"success"))!=("c000003e","42","no"): continue
            for typ,line in rows:
                if typ!="SOCKADDR": continue
                raw=field(line,"saddr")
                if not raw: continue
                b=bytes.fromhex(raw)
                if b[:2]==b"\x02\x00": ip=ipaddress.ip_address(b[4:8])
                elif b[:2]==b"\x0a\x00": ip=ipaddress.ip_address(b[8:24])
                else: continue
                if ip.is_loopback or (getattr(ip,"ipv4_mapped",None) and ip.ipv4_mapped.is_loopback): continue
                count+=1
                pid=int(field(call,"pid")); ppid=int(field(call,"ppid")); ev=latest(pid,ns)
                rows2=[o for o in obs if o["role"]=="browser" and o["pid"]==pid and o["ppid"]==ppid and o["exe"]==ids["shared"]["path"] and matches(ev,o,shared_id,ns)]
                if len(rows2)!=1 or ev["exe"]!=field(call,"exe") or not ancestry(ev): continue
                row=rows2[0]
                candidates=[x for x in policies if all(x[k]==row[k] for k in ("pid","ppid","start","observed_ns","exe_dev","exe_inode","netns"))]
                if len(candidates)!=1: continue
                policy=candidates[0]["policy"]
                chain=ancestry(ev)
                main_pid=chain[-2]
                main_ev=latest(main_pid,ns)
                mains=[o for o in obs if o["role"]=="browser" and o["pid"]==main_pid and o["exe"]==ids["shared"]["path"] and matches(main_ev,o,shared_id,ns)]
                main_policy=None
                if len(mains)==1:
                    main=mains[0]
                    main_candidates=[x for x in policies if all(x[k]==main[k] for k in ("pid","ppid","start","observed_ns","exe_dev","exe_inode","netns"))]
                    if len(main_candidates)==1 and main_candidates[0]["policy"]["role"]=="browser-main":
                        main_policy={k:main[k] for k in ("pid","ppid","start","observed_ns","exe_dev","exe_inode")} | {"policy":main_candidates[0]["policy"]}
                result["events"].append({"audit_ns":ns,"serial":serial,"pid":pid,"ppid":ppid,"start":row["start"],
                    "observed_ns":row["observed_ns"],"exe_dev":row["exe_dev"],"exe_inode":row["exe_inode"],
                    "ancestry":chain,"destination_class":"nonloopback-ipv"+str(ip.version),
                    "port":int.from_bytes(b[2:4],"big"),"errno":int(field(call,"exit")),
                    "policy":policy,"main_browser_policy":main_policy,"request_origin":"unknown"})
        result["denied_connect_count"]=count
        result["attempt_binding"]=binding
        result["status"]="policy-correlated-origin-open" if result["events"] else "unavailable"
    except Exception:
        result={"status":"unavailable","events":[]}
    # These are diagnostic projections only. The original audit/refusal stays
    # decisive and is executed after this best-effort correlation.
    for name,value in (("stitch-diagnostic.json",stitch),("chromium-diagnostic.json",result)):
        (report/name).write_text(json.dumps(value,sort_keys=True,indent=2)+"\n")


if __name__=="__main__":
    try:
        mode,*a=sys.argv[1:]
        if mode=="attach": attach(*(Path(x) for x in a))
        elif mode=="correlate": correlate(*(Path(x) for x in a))
        else: raise ValueError
    except Exception:
        # Never echo arbitrary native diagnostic data, even on malformed input.
        sys.exit(1)
