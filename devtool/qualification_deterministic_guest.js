'use strict';
// Restricted deterministic qualification host: integer WebAssembly and closed
// Python source. No ambient filesystem, sockets, processes or host clock.
const fs = require('node:fs');
const crypto = require('node:crypto');
const MAX_MODULE = 1024 * 1024;
const MAX_INPUT = 4 * 1024 * 1024;
const MAX_FUEL = 1000000;
const MAX_OUTPUT = 65536;
const I32 = 0x7f, I64 = 0x7e;
const need = (ok, code) => { if (!ok) throw new Error(code); };
const hex = (s, limit) => {
  need(typeof s === 'string' && s.length <= limit*2 && /^(?:[0-9a-f]{2})*$/.test(s), 'BAD_HEX');
  return Buffer.from(s, 'hex');
};
const sigs = {
  fuel: [[], []], clock_ns: [[], [I64]], entropy_u32: [[], [I32]],
  input_count: [[], [I32]], name_len: [[I32], [I32]], name_byte: [[I32,I32],[I32]],
  input_len: [[I32], [I32]], input_byte: [[I32,I32], [I32]], emit_byte: [[I32], []]
};
// Deliberately restricted Preview 1 ABI, not general WASI. The only files are
// exact request slots; paths never reach Node fs. No writable files, symlinks,
// inherited descriptors, directory enumeration, process or network operations.
const DEFAULT_ABI='devtool-integer-v1', FILE_ABI='wasi-preview1-ro-v1', PYTHON_ABI='python-closed-source-v1', JAVASCRIPT_ABI='javascript-closed-commonjs-v1';
const wasiSigs={
  path_open:[[I32,I32,I32,I32,I32,I64,I64,I32,I32],[I32]],
  fd_read:[[I32,I32,I32,I32],[I32]], fd_write:[[I32,I32,I32,I32],[I32]],
  fd_seek:[[I32,I64,I32,I32],[I32]], fd_tell:[[I32,I32],[I32]],
  fd_close:[[I32],[I32]], fd_fdstat_get:[[I32,I32],[I32]],
  fd_filestat_get:[[I32,I32],[I32]], fd_prestat_get:[[I32,I32],[I32]],
  fd_prestat_dir_name:[[I32,I32,I32],[I32]],
  args_sizes_get:[[I32,I32],[I32]], args_get:[[I32,I32],[I32]],
  environ_sizes_get:[[I32,I32],[I32]], environ_get:[[I32,I32],[I32]],
  clock_time_get:[[I32,I64,I32],[I32]], random_get:[[I32,I32],[I32]]
};
const WASI='wasi_snapshot_preview1';
const validPath=s=>s.length>0&&s.length<=128&&!/[^A-Za-z0-9_.\/-]/.test(s)&&s.split('/').every(x=>x&&x!=='.'&&x!=='..');
function closedFiles(slots, memory, charge, emit, clock, entropyBytes){
  const BADF=8, INVAL=28, NOENT=44, MFILE=33, NOTCAPABLE=76;
  const READ=2n, SEEK=4n, TELL=32n, STAT=1n<<21n, WRITE=64n;
  const fileRights=READ|SEEK|TELL|STAT, openRight=1n<<13n;
  const files=new Map(slots.map((slot,i)=>[slot.name.toString('ascii'),{data:slot.data,ino:BigInt(i+2)}]));
  for(const name of files.keys()){const parts=name.split('/');
    for(let i=1;i<parts.length;i++)need(!files.has(parts.slice(0,i).join('/')),'VIRTUAL_FILE_NAMESPACE_CONFLICT');}
  const handles=new Map([[0,{kind:'stdin',rights:READ}],[1,{kind:'stdout',rights:WRITE}],
                         [3,{kind:'root',rights:openRight|STAT}]]);
  let next=4;
  function region(ptr,length){
    ptr>>>=0; length>>>=0;
    const buf=Buffer.from(memory().buffer);
    need(ptr<=buf.length&&length<=buf.length-ptr,'WASI_MEMORY_RANGE');
    return buf.subarray(ptr,ptr+length);
  }
  function u32(ptr,value){region(ptr,4).writeUInt32LE(value>>>0);}
  function u64(ptr,value){region(ptr,8).writeBigUInt64LE(value);}
  function vectors(ptr,count){
    count>>>=0; need(count<=256,'WASI_IOV_LIMIT');
    const descriptors=region(ptr,count*8), ranges=[]; let size=0;
    for(let i=0;i<count;i++){
      const r=region(descriptors.readUInt32LE(i*8),descriptors.readUInt32LE(i*8+4));
      size+=r.length; need(size<=MAX_INPUT,'WASI_IO_LIMIT'); ranges.push(r);
    }
    charge(1+count+Math.ceil(size/64)); return ranges;
  }
  function file(fd,right){const h=handles.get(fd);return h&&h.kind==='file'&&(h.rights&right)===right?h:null;}
  function path_open(fd,lookup,ptr,len,flags,rights,inherit,fdflags,out){
    charge(1); const h=handles.get(fd);
    if(!h||h.kind!=='root')return BADF;
    if(lookup!==0||flags!==0||fdflags!==0||inherit!==0n|| (rights&~fileRights)!==0n)return NOTCAPABLE;
    if((len>>>0)>128||len===0)return NOTCAPABLE;
    const raw=region(ptr,len); if(!raw.every(x=>x<128))return NOTCAPABLE;
    const name=raw.toString('ascii'); if(!validPath(name))return NOTCAPABLE;
    const entry=files.get(name); if(!entry)return NOENT;
    if(handles.size>=256||next>=65536)return MFILE;
    u32(out,next); handles.set(next++,{kind:'file',rights,entry,position:0});return 0;
  }
  function fd_read(fd,iovs,count,out){
    const h=handles.get(fd); if(!h)return BADF;
    if(h.kind==='stdin'){region(out,4);vectors(iovs,count);u32(out,0);return 0;}
    if(!file(fd,READ))return NOTCAPABLE;
    region(out,4);const ranges=vectors(iovs,count);let total=0;
    for(const r of ranges){
      const n=Math.max(0,Math.min(r.length,h.entry.data.length-h.position));
      if(n)h.entry.data.copy(r,0,h.position,h.position+n);
      h.position+=n;total+=n;if(n<r.length)break;
    }
    u32(out,total);return 0;
  }
  function fd_write(fd,iovs,count,out){
    const h=handles.get(fd); if(!h)return BADF;if(h.kind!=='stdout')return NOTCAPABLE;
    region(out,4);const ranges=vectors(iovs,count);let total=0;
    for(const r of ranges){for(const byte of r)emit(byte);total+=r.length;}
    u32(out,total);return 0;
  }
  function fd_seek(fd,offset,whence,out){
    charge(1);const h=file(fd,SEEK);if(!h)return handles.has(fd)?NOTCAPABLE:BADF;
    if(![0,1,2].includes(whence))return INVAL;
    const pos=offset+BigInt(whence===0?0:whence===1?h.position:h.entry.data.length);
    if(pos<0n||pos>BigInt(MAX_INPUT))return INVAL;
    u64(out,pos);h.position=Number(pos);return 0;
  }
  function fd_tell(fd,out){charge(1);const h=file(fd,TELL);if(!h)return handles.has(fd)?NOTCAPABLE:BADF;u64(out,BigInt(h.position));return 0;}
  function fd_close(fd){charge(1);return handles.delete(fd)?0:BADF;}
  function fd_fdstat_get(fd,out){
    charge(1);const h=handles.get(fd);if(!h)return BADF;
    const b=region(out,24);b.fill(0);b[0]=h.kind==='root'?3:h.kind==='file'?4:2;
    b.writeBigUInt64LE(h.rights,8);b.writeBigUInt64LE(h.kind==='root'?fileRights:0n,16);return 0;
  }
  function fd_filestat_get(fd,out){
    charge(1);const h=handles.get(fd);if(!h)return BADF;
    if((h.rights&STAT)===0n)return NOTCAPABLE;
    const b=region(out,64);b.fill(0);b.writeBigUInt64LE(1n,0);
    b.writeBigUInt64LE(h.kind==='root'?1n:h.entry.ino,8);b[16]=h.kind==='root'?3:4;
    b.writeBigUInt64LE(1n,24);b.writeBigUInt64LE(BigInt(h.kind==='root'?0:h.entry.data.length),32);return 0;
  }
  function fd_prestat_get(fd,out){charge(1);if(handles.get(fd)?.kind!=='root')return BADF;const b=region(out,8);b.fill(0);b.writeUInt32LE(1,4);return 0;}
  function fd_prestat_dir_name(fd,out,len){charge(1);if(handles.get(fd)?.kind!=='root')return BADF;if((len>>>0)<1)return INVAL;region(out,1)[0]=46;return 0;}
  function sizes(a,b){charge(1);region(a,4);region(b,4);u32(a,0);u32(b,0);return 0;}
  function empty(){charge(1);return 0;}
  function clock_time_get(id,precision,out){charge(1);if(id!==0&&id!==1)return INVAL;region(out,8);u64(out,clock(id===1));return 0;}
  function random_get(ptr,len){len>>>=0;need(len<=MAX_OUTPUT,'WASI_RANDOM_LIMIT');const b=region(ptr,len);charge(1+Math.ceil(len/32));entropyBytes(b);return 0;}
  return {path_open,fd_read,fd_write,fd_seek,fd_tell,fd_close,fd_fdstat_get,fd_filestat_get,
          fd_prestat_get,fd_prestat_dir_name,args_sizes_get:sizes,args_get:empty,
          environ_sizes_get:sizes,environ_get:empty,clock_time_get,random_get};
}
function uleb(n) {
  const out=[];
  do { const b=n & 127; n=Math.floor(n/128); out.push(b|(n?128:0)); } while(n);
  return Buffer.from(out);
}
class Reader {
  constructor(buf) { this.b=buf; this.i=0; }
  byte() { need(this.i<this.b.length,'TRUNCATED'); return this.b[this.i++]; }
  take(n) { need(Number.isSafeInteger(n)&&n>=0&&n<=this.b.length-this.i,'TRUNCATED'); const x=this.b.subarray(this.i,this.i+n); this.i+=n; return x; }
  u() {
    let n=0;
    for(let j=0;j<5;j++){const v=this.byte(); need(j!==4||v<16,'BAD_ULEB'); n+=(v&127)*2**(7*j); if(!(v&128))return n;}
    throw new Error('BAD_ULEB');
  }
  signed(max){for(let j=0;j<max;j++){if(!(this.byte()&128))return;}throw new Error('BAD_SLEB');}
  name(){const n=this.u();need(n<=128,'NAME_LIMIT');const a=this.take(n);need(a.every(x=>x>=32&&x<127),'BAD_NAME');return a.toString('ascii');}
  count(max){const n=this.u();need(n<=max,'VECTOR_LIMIT');return n;}
  done(){need(this.i===this.b.length,'TRAILING_BYTES');}
}
const vec=(r,max,fn)=>Array.from({length:r.count(max)},()=>fn());
const intType=r=>{const t=r.byte();need(t===I32||t===I64,'NON_INTEGER_TYPE');return t;};
const eq=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
function constExpr(r,type){need(r.byte()===(type===I32?0x41:0x42),'BAD_CONST_EXPR');r.signed(type===I32?5:10);need(r.byte()===0x0b,'BAD_CONST_EXPR');}
function inspectAndMeter(bytes,abi){
  need(bytes.length<=MAX_MODULE && bytes.subarray(0,8).equals(Buffer.from('0061736d01000000','hex')),'BAD_MODULE');
  need(WebAssembly.validate(bytes),'INVALID_WASM');
  const r=new Reader(bytes); const header=r.take(8), sections=[];
  let types=[], imports=[], funcs=[], bodies=[], entry=null, fuel=null, last=0, memory=false, memoryExport=false, dataTotal=0;
  while(r.i<r.b.length){
    const id=r.byte(), payload=r.take(r.u()), s=new Reader(payload);
    if(id===0){continue;} // nonsemantic custom sections are not exposed to guest
    need(id>last,'SECTION_ORDER');last=id;
    switch(id){
      case 1: types=vec(s,128,()=>{need(s.byte()===0x60,'BAD_TYPE');return [vec(s,16,()=>intType(s)),vec(s,1,()=>intType(s))];});break;
      case 2: imports=vec(s,16,()=>{const mod=s.name(),name=s.name();const allowed=mod==='devtool'?sigs:mod===WASI&&abi===FILE_ABI?wasiSigs:null;need(allowed&&Object.hasOwn(allowed,name),'AMBIENT_IMPORT_REFUSED');need(s.byte()===0,'NON_FUNCTION_IMPORT');const t=s.u();need(eq(types[t],allowed[name]),'IMPORT_SIGNATURE');return {mod,name,t};});
        need(new Set(imports.map(x=>x.mod+':'+x.name)).size===imports.length,'DUPLICATE_IMPORT');fuel=imports.findIndex(x=>x.mod==='devtool'&&x.name==='fuel');need(fuel>=0,'METER_IMPORT_REQUIRED');break;
      case 3: funcs=vec(s,128,()=>{const t=s.u();need(t<types.length,'BAD_TYPE');return t;});break;
      case 5: need(s.count(1)===1,'MEMORY_COUNT');need(s.u()===1,'FIXED_PRIVATE_MEMORY_REQUIRED');{const min=s.u(),max=s.u();need(min===max&&max<=64,'MEMORY_LIMIT');}memory=true;break;
      case 6: vec(s,128,()=>{const t=intType(s);need(s.byte()<=1,'BAD_GLOBAL');constExpr(s,t);});break;
      case 7: {const names=new Set();vec(s,2,()=>{const name=s.name(),kind=s.byte(),index=s.u();need(!names.has(name),'DUPLICATE_EXPORT');names.add(name);
        if(name==='qualify'){need(kind===0&&index>=imports.length&&index<imports.length+funcs.length&&eq(types[funcs[index-imports.length]],[[],[I32]]),'ENTRY_SIGNATURE');entry=index;}
        else {need(name==='memory'&&kind===2&&index===0&&memory,'EXPORT_REFUSED');memoryExport=true;}});break;}
      case 10: bodies=vec(s,128,()=>s.take(s.u()));need(bodies.length===funcs.length,'FUNCTION_BODY_COUNT');break;
      case 11: vec(s,128,()=>{need(s.u()===0&&memory,'PASSIVE_DATA_REFUSED');constExpr(s,I32);const n=s.u();dataTotal+=n;need(dataTotal<=MAX_INPUT,'DATA_LIMIT');s.take(n);});break;
      default: throw new Error('UNSUPPORTED_SECTION_'+id); // tables, start, elements, tags, bulk memory
    }
    s.done();sections.push({id,payload});
  }
  need(entry!==null&&fuel!==null&&fuel>=0&&bodies.length>0,'MISSING_ENTRY_OR_METER');
  need(abi!==FILE_ABI||memoryExport,'WASI_EXPORTED_MEMORY_REQUIRED');
  const calls=bodies.map(()=>new Set());
  const metered=bodies.map((body,fi)=>{
    const b=new Reader(body);let locals=0;
    vec(b,128,()=>{locals+=b.u();need(locals<=4096,'LOCALS_LIMIT');intType(b);});
    const out=[body.subarray(0,b.i)], meter=Buffer.concat([Buffer.from([0x10]),uleb(fuel)]);let depth=1,ops=0;
    while(b.i<body.length){
      const start=b.i,op=b.byte();need(++ops<=100000,'OPCODE_LIMIT');
      if(op===0x02||op===0x03||op===0x04){need([0x40,I32,I64].includes(b.byte()),'BLOCK_TYPE_REFUSED');need(++depth<=64,'BLOCK_DEPTH');}
      else if(op===0x0b){depth--;need(depth>=0,'BAD_BLOCK');}
      else if(op===0x0c||op===0x0d||(op>=0x20&&op<=0x24)){b.u();}
      else if(op===0x0e){vec(b,4096,()=>b.u());b.u();}
      else if(op===0x10){const callee=b.u();need(callee<imports.length+funcs.length,'BAD_CALL');if(callee>=imports.length)calls[fi].add(callee-imports.length);}
      else if((op>=0x28&&op<=0x3e)&&![0x2a,0x2b,0x38,0x39].includes(op)){b.u();b.u();}
      else if(op===0x3f){need(b.u()===0,'MEMORY_INDEX');}
      else if(op===0x41||op===0x42){b.signed(op===0x41?5:10);}
      else need([0x00,0x01,0x05,0x0f,0x1a,0x1b,0xa7,0xac,0xad,0xc0,0xc1,0xc2,0xc3,0xc4].includes(op)||(op>=0x45&&op<=0x5a)||(op>=0x67&&op<=0x8a),'OPCODE_REFUSED_'+op.toString(16));
      if(op!==0x05&&op!==0x0b)out.push(meter);
      out.push(body.subarray(start,b.i));
      if(depth===0){b.done();break;}
    }
    need(depth===0,'UNTERMINATED_BODY');const result=Buffer.concat(out);return Buffer.concat([uleb(result.length),result]);
  });
  // No recursion, indirect calls or engine-dependent stack exhaustion from recursion.
  const heights=new Map(), active=new Set();
  function height(i){if(heights.has(i))return heights.get(i);need(!active.has(i),'RECURSION_REFUSED');active.add(i);const h=1+Math.max(0,...Array.from(calls[i],height));active.delete(i);need(h<=32,'CALL_DEPTH');heights.set(i,h);return h;}
  funcs.forEach((_,i)=>height(i));
  const code=Buffer.concat([uleb(metered.length),...metered]);
  const transformed=Buffer.concat([header,...sections.map(x=>{const p=x.id===10?code:x.payload;return Buffer.concat([Buffer.from([x.id]),uleb(p.length),p]);})]);
  need(WebAssembly.validate(transformed),'INVALID_METERED_WASM');return transformed;
}
// Measure actual file-backed mappings of this Node process. A trusted local
// Linux kernel and owner-controlled runtime remain the trust root; a matching
// path or a Node version alone is not an engine identity.
let pinnedRuntime=null;
function mappedRuntime(pin=false){
  if(process.platform!=='linux') return null;
  // In the read-fenced profile, reobserve the actual kernel map through the
  // already-open proc descriptor; no post-admission pathname lookup occurs.
  if(pin) {need(pinnedRuntime===null,'READ_FENCE_ALREADY_PINNED');pinnedRuntime={maps:fs.openSync('/proc/self/maps','r'),files:new Map()};}
  function readPinnedMaps(fd){
    const buffer=Buffer.alloc(65536), chunks=[];let total=0;
    for(;;){const n=fs.readSync(fd,buffer,0,buffer.length,total);if(!n)break;total+=n;need(total<=1024*1024,'RUNTIME_MAP_LIMIT');chunks.push(Buffer.from(buffer.subarray(0,n)));}
    return Buffer.concat(chunks).toString('utf8');
  }
  const maps=pinnedRuntime?readPinnedMaps(pinnedRuntime.maps):fs.readFileSync('/proc/self/maps','utf8');need(maps.length<=1024*1024,'RUNTIME_MAP_LIMIT');
  const rows=new Map();
  for(const line of maps.trim().split('\n')){
    const m=line.match(/^[0-9a-f]+-[0-9a-f]+\s+\S+\s+[0-9a-f]+\s+([0-9a-f]+):([0-9a-f]+)\s+(\d+)\s*(.*)$/);
    need(m!==null,'RUNTIME_MAP_SCHEMA');
    const path=m[4];if(!path||path.startsWith('[')) continue;
    // Node's libuv may allocate an anonymous io_uring ring. It has no guest
    // import or executable mapping; it is not a file-backed runtime input.
    if(path==='anon_inode:[io_uring]' && !line.split(/\s+/)[1].includes('x')) continue;
    need(path.startsWith('/')&&!path.endsWith(' (deleted)')&&!path.includes('\\')&&BigInt(m[3])>0n,'RUNTIME_MAPPING_UNBOUND');
    const key=m[1]+':'+m[2]+':'+m[3];
    if(rows.has(path)) need(rows.get(path)===key,'RUNTIME_MAPPING_CHANGED');
    rows.set(path,key);
  }
  need(rows.size>0&&rows.size<=256,'RUNTIME_MAP_COUNT');
  const manifest=[];let total=0;
  for(const [path,key] of [...rows.entries()].sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0)){
    const fd=pinnedRuntime&&!pin?pinnedRuntime.files.get(path):fs.openSync(path,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW|fs.constants.O_NONBLOCK);
    need(Number.isInteger(fd),'RUNTIME_MAPPING_CHANGED');
    if(pin)pinnedRuntime.files.set(path,fd);
    try{
      const before=fs.fstatSync(fd,{bigint:true});
      const [major,minor,inode]=key.split(':');
      const dev=before.dev;
      const actualMajor=((dev>>8n)&0xfffn)|((dev>>32n)&0xfffff000n);
      const actualMinor=(dev&0xffn)|((dev>>12n)&0xffffff00n);
      need(before.isFile()&&BigInt.asUintN(64,before.ino)===BigInt(inode)&&actualMajor===BigInt('0x'+major)&&actualMinor===BigInt('0x'+minor),'RUNTIME_MAPPING_IDENTITY');
      need(before.size>=0n&&before.size<=512n*1024n*1024n,'RUNTIME_FILE_LIMIT');
      total+=Number(before.size);need(total<=512*1024*1024,'RUNTIME_BYTES_LIMIT');
      const hash=crypto.createHash('sha256'),buf=Buffer.alloc(65536);let read=0;
      for(;;){const n=fs.readSync(fd,buf,0,buf.length,read);if(!n)break;read+=n;need(read<=Number(before.size),'RUNTIME_MAPPING_CHANGED');hash.update(buf.subarray(0,n));}
      const after=fs.fstatSync(fd,{bigint:true});
      need(read===Number(before.size)&&['dev','ino','size','mode','mtimeNs','ctimeNs'].every(k=>before[k]===after[k]),'RUNTIME_MAPPING_CHANGED');
      manifest.push({path,mode:Number(before.mode),size:read,sha256:hash.digest('hex')});
    }finally{if(!pinnedRuntime)fs.closeSync(fd);}
  }
  if(pinnedRuntime)need(pinnedRuntime.files.size===rows.size,'RUNTIME_MAPPING_CHANGED');
  const digest=crypto.createHash('sha256').update(JSON.stringify(manifest)).digest('hex');
  if(pin)pinnedRuntime.initial=digest;
  else if(pinnedRuntime)need(digest===pinnedRuntime.initial,'RUNTIME_MAPPING_CHANGED');
  return digest;
}
// Trusted bootstrap only. The controller injects a reviewed binary path and
// digest into this host (never via guest input). Load the verified open file,
// pin its actual mappings, check inherited descriptors, then synchronize the
// default-deny kernel filter across every runtime thread before reading stdin.
function enterReadFence(spec){
  need(process.platform==='linux'&&spec&&typeof spec.path==='string'&&typeof spec.sha256==='string','READ_FENCE_POLICY');
  const fd=fs.openSync(spec.path,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW|fs.constants.O_NONBLOCK);
  try{
    const before=fs.fstatSync(fd,{bigint:true});
    need(before.isFile()&&before.size>0n&&before.size<=16777216n,'READ_FENCE_BINARY');
    const hash=()=>{const buf=Buffer.alloc(Number(before.size));let n=0;while(n<buf.length){const k=fs.readSync(fd,buf,n,buf.length-n,n);need(k>0,'READ_FENCE_BINARY_CHANGED');n+=k;}return crypto.createHash('sha256').update(buf).digest('hex');};
    need(hash()===spec.sha256,'READ_FENCE_BINARY_CHANGED');
    const addon={exports:{}};process.dlopen(addon,'/proc/self/fd/'+fd);
    const after=fs.fstatSync(fd,{bigint:true});
    need(hash()===spec.sha256&&['dev','ino','size','mode','mtimeNs','ctimeNs'].every(k=>before[k]===after[k]),'READ_FENCE_BINARY_CHANGED');
    // Initialize trusted builtin parser and stdio while paths are still open.
    closedJavaScriptParser();void process.stdin;void process.stdout;void process.stderr;
    mappedRuntime(true);
    const reviewed=new Set([pinnedRuntime.maps,...pinnedRuntime.files.values(),fd]);
    for(const name of fs.readdirSync('/proc/self/fd')){
      const number=Number(name);need(Number.isInteger(number)&&number>=0,'READ_FENCE_DESCRIPTOR');
      if(reviewed.has(number))continue;
      let target;try{target=fs.readlinkSync('/proc/self/fd/'+name);}catch(e){if(e.code==='ENOENT')continue;throw e;}
      // The strict exec launcher admits only stdio, and closes its executable
      // handle at exec. The remaining handles are runtime-created resources.
      const info=fs.fstatSync(number,{bigint:true});
      if(/^pipe:\[\d+\]$/.test(target)&&info.isFIFO())continue;
      if(number>=3&&(target==='anon_inode:[eventpoll]'||target==='anon_inode:[eventfd]'||target==='/dev/null'&&info.isCharacterDevice()))continue;
      need(false,'READ_FENCE_UNREVIEWED_DESCRIPTOR');
    }
    // The measured addon file remains pinned by the runtime inventory; the
    // temporary loader descriptor is closed by the finally block.
    need(addon.exports.install()===true,'READ_FENCE_KERNEL_ADMISSION_FAILED');
    function denied(operation){try{operation();}catch(error){need(error.code==='EPERM','READ_FENCE_KERNEL_PROBE_FAILED');return;}throw new Error('READ_FENCE_KERNEL_PROBE_FAILED');}
    denied(()=>{const opened=fs.openSync(spec.path,'r');fs.closeSync(opened);});
    denied(()=>fs.statSync(spec.path));
    denied(()=>fs.readdirSync('/proc/self/fd'));
    denied(()=>fs.readlinkSync('/proc/self/exe'));
  }finally{fs.closeSync(fd);}
}
function run(req){
  need(req&&Object.keys(req).sort().join(',')===(req.abi===PYTHON_ABI?'abi,epoch_ns,fuel,inputs,module,programs,seed':req.abi===JAVASCRIPT_ABI?'abi,epoch_ns,fuel,inputs,module,modules,seed':'abi,epoch_ns,fuel,inputs,module,seed'),'BAD_REQUEST');
  need([DEFAULT_ABI,FILE_ABI,PYTHON_ABI,JAVASCRIPT_ABI].includes(req.abi),'GUEST_ABI_UNSUPPORTED');
  need(Number.isSafeInteger(req.fuel)&&req.fuel>0&&req.fuel<=MAX_FUEL,'FUEL_LIMIT');
  need(typeof req.epoch_ns==='string'&&/^(0|[1-9][0-9]{0,17})$/.test(req.epoch_ns),'BAD_EPOCH');
  const epoch=BigInt(req.epoch_ns),seed=hex(req.seed,32);need(seed.length===32,'SEED_LENGTH');
  need(Array.isArray(req.inputs)&&req.inputs.length<=256,'INPUT_COUNT');let total=0,previous='';
  const slots=req.inputs.map(x=>{need(x&&Object.keys(x).sort().join(',')==='data,name'&&typeof x.name==='string'&&/^[A-Za-z0-9_.\/-]{1,128}$/.test(x.name)&&x.name>previous,'INPUT_NAME');need(req.abi===DEFAULT_ABI||validPath(x.name),'VIRTUAL_FILE_PATH');previous=x.name;const data=hex(x.data,MAX_INPUT);total+=data.length;need(total<=MAX_INPUT,'INPUT_LIMIT');return {name:Buffer.from(x.name,'ascii'),data};});
  const source=hex(req.module,MAX_MODULE);
  let code=req.abi===PYTHON_ABI?Buffer.from(JSON.stringify(req.programs),'utf8'):req.abi===JAVASCRIPT_ABI?null:inspectAndMeter(source,req.abi);
  let spent=0,clocks=0,entropy=0;const output=[];
  const slot=(i,k)=>{need(Number.isInteger(i)&&i>=0&&i<slots.length,'SLOT_RANGE');return slots[i][k];};
  const read=(i,j,k)=>{const b=slot(i,k);need(Number.isInteger(j)&&j>=0&&j<b.length,'BYTE_RANGE');return b[j];};
  const charge=n=>{need(Number.isSafeInteger(n)&&n>0&&n<=req.fuel-spent,'FUEL_EXHAUSTED');spent+=n;};
  const clock=monotonic=>(monotonic?0n:epoch)+BigInt(clocks++)*1000n;
  const emit=i=>{need(i>=0&&i<=255,'OUTPUT_BYTE_RANGE');need(output.length<MAX_OUTPUT,'OUTPUT_LIMIT');output.push(i);};
  const host={
    fuel(){charge(1);},
    clock_ns(){return clock(false);},
    entropy_u32(){const counter=Buffer.alloc(8);counter.writeBigUInt64BE(BigInt(entropy++));return crypto.createHash('sha256').update('devtool.virtual-entropy.v1\0').update(seed).update(counter).digest().readInt32BE(0);},
    input_count(){return slots.length;},name_len(i){return slot(i,'name').length;},name_byte(i,j){return read(i,j,'name');},input_len(i){return slot(i,'data').length;},input_byte(i,j){return read(i,j,'data');},
    emit_byte:emit
  };
  let instance;
  let status,runtimeBefore;
  if(req.abi===PYTHON_ABI){
    runtimeBefore=mappedRuntime();
    status=runClosedPython(req.programs,slots,charge,emit,clock,host.entropy_u32);
  }else if(req.abi===JAVASCRIPT_ABI){
    const parser=closedJavaScriptParser();
    runtimeBefore=mappedRuntime();
    const execution=runClosedJavaScript(source,req.modules,slots,parser,charge,emit,clock,host.entropy_u32);
    status=execution.status;code=execution.code;
  }else{
  const imports={devtool:host};
  if(req.abi===FILE_ABI){
    const entropyBytes=out=>{
      const counter=Buffer.alloc(16);counter.writeBigUInt64BE(BigInt(entropy++));
      for(let i=0;i<out.length;i+=32){counter.writeBigUInt64BE(BigInt(i/32),8);
        const block=crypto.createHash('sha256').update('devtool.virtual-wasi-entropy.v1\0').update(seed).update(counter).digest();
        block.copy(out,i,0,Math.min(32,out.length-i));}
    };
    imports[WASI]=closedFiles(slots,()=>instance.exports.memory,charge,emit,clock,entropyBytes);
  }
  instance=new WebAssembly.Instance(new WebAssembly.Module(code),imports);
  runtimeBefore=mappedRuntime();
  status=instance.exports.qualify();
  }
  need(Number.isInteger(status)&&status>=0&&status<=255,'RESULT_RANGE');
  const runtimeAfter=mappedRuntime();need(runtimeAfter===runtimeBefore,'RUNTIME_MAPPING_CHANGED');
  return {schema:'devtool.deterministic-guest-result.v1',status,output:Buffer.from(output).toString('hex'),fuel_used:spent,clock_reads:clocks,entropy_reads:entropy,metered_sha256:crypto.createHash('sha256').update(code).digest('hex'),engine:{node:process.versions.node,v8:process.versions.v8,arch:process.arch,platform:process.platform,runtime_sha256:runtimeAfter}};
}
try{if(typeof READ_FENCE_SPEC!=='undefined')enterReadFence(READ_FENCE_SPEC);const raw=fs.readFileSync(0,'utf8');need(raw.length<=11*1024*1024,'REQUEST_SIZE');process.stdout.write(JSON.stringify({ok:true,result:run(JSON.parse(raw))})+'\n');}
catch(e){process.stdout.write(JSON.stringify({ok:false,reason:String(e.message||'EXECUTION_REFUSED').slice(0,200)})+'\n');process.exitCode=2;}

// Closed Python-source profile. The controller produces inert AST IR from
// exact source bytes. No eval, Function, require, arbitrary property access,
// host Python execution, or ambient module resolution is exposed to guests.
function runClosedPython(programs, slots, charge, emit, clock, entropy){
  const MAX_VALUE=65536, MIN_INT=-(1n<<63n), MAX_INT=(1n<<63n)-1n;
  const files=new Map(slots.map(s=>[s.name.toString('ascii'),s.data]));
  const cache=new Map(), builtins=new Map();
  const assertion=Symbol('python-assertion'), returned=Symbol('python-return');
  let calls=0, imports=0;
  const tag=(v,k)=>v!==null&&typeof v==='object'&&v.kind===k;
  const integer=v=>{need(typeof v==='bigint'&&v>=MIN_INT&&v<=MAX_INT,'PYTHON_INTEGER_LIMIT');return v;};
  const isInt=v=>typeof v==='bigint'||typeof v==='boolean';
  const num=v=>{need(isInt(v),'PYTHON_INTEGER_REQUIRED');return BigInt(v);};
  const string=v=>{need(typeof v==='string'&&v.length<=MAX_VALUE&&!/[^\x00-\x7f]/.test(v),'PYTHON_TEXT_REQUIRED');charge(1+Math.ceil(v.length/64));return v;};
  const bytes=v=>{need(Buffer.isBuffer(v)&&v.length<=MAX_VALUE,'PYTHON_BYTES_LIMIT');charge(1+Math.ceil(v.length/64));return v;};
  const tuple=v=>{need(v.length<=1024,'PYTHON_TUPLE_LIMIT');charge(1+v.length);return {kind:'tuple',values:v};};
  const sequence=v=>typeof v==='string'||Buffer.isBuffer(v)||tag(v,'tuple')||tag(v,'range');
  const length=v=>{need(sequence(v),'PYTHON_SEQUENCE_REQUIRED');return tag(v,'tuple')?v.values.length:tag(v,'range')?v.length:v.length;};
  const item=(v,i)=>{const n=length(v);let k=num(i);if(k<0n)k+=BigInt(n);need(k>=0n&&k<BigInt(n),'PYTHON_INDEX_RANGE');
    if(tag(v,'tuple'))return v.values[Number(k)];if(tag(v,'range'))return integer(v.start+k*v.step);
    return Buffer.isBuffer(v)?BigInt(v[Number(k)]):v[Number(k)];};
  const truth=v=>v===null?false:isInt(v)?num(v)!==0n:sequence(v)?length(v)!==0:true;
  function equal(a,b,depth=0){
    charge(1);need(depth<=32,'PYTHON_VALUE_DEPTH');
    if(isInt(a)&&isInt(b))return num(a)===num(b);
    if(Buffer.isBuffer(a)&&Buffer.isBuffer(b)){charge(1+Math.ceil(Math.max(a.length,b.length)/64));return a.equals(b);}
    if(typeof a==='string'&&typeof b==='string'){charge(1+Math.ceil(Math.max(a.length,b.length)/64));return a===b;}
    if(tag(a,'tuple')&&tag(b,'tuple'))return a.values.length===b.values.length&&a.values.every((v,i)=>equal(v,b.values[i],depth+1));
    if(tag(a,'range')&&tag(b,'range'))return a.length===b.length&&(a.length===0||a.start===b.start&&(a.length===1||a.step===b.step));
    return a===b;
  }
  function compare(op,a,b){
    if(op==='Eq'||op==='NotEq'){const v=equal(a,b);return op==='Eq'?v:!v;}
    if(isInt(a)&&isInt(b)){a=num(a);b=num(b);}
    else if(Buffer.isBuffer(a)&&Buffer.isBuffer(b)){charge(1+Math.ceil(Math.max(a.length,b.length)/64));a=Buffer.compare(a,b);b=0;}
    else {need(typeof a==='string'&&typeof b==='string','PYTHON_COMPARISON_UNSUPPORTED');charge(1+Math.ceil(Math.max(a.length,b.length)/64));}
    return op==='Lt'?a<b:op==='LtE'?a<=b:op==='Gt'?a>b:a>=b;
  }
  function binary(op,a,b){
    if(op==='Add'&&typeof a==='string'&&typeof b==='string'){need(a.length+b.length<=MAX_VALUE,'PYTHON_TEXT_LIMIT');return string(a+b);}
    if(op==='Add'&&Buffer.isBuffer(a)&&Buffer.isBuffer(b)){need(a.length+b.length<=MAX_VALUE,'PYTHON_BYTES_LIMIT');return bytes(Buffer.concat([a,b]));}
    if(op==='Add'&&tag(a,'tuple')&&tag(b,'tuple'))return tuple([...a.values,...b.values]);
    a=num(a);b=num(b);
    if(op==='Add')return integer(a+b);if(op==='Sub')return integer(a-b);if(op==='Mult')return integer(a*b);
    need(b!==0n,'PYTHON_DIVISION_ZERO');let q=a/b,r=a%b;if(r!==0n&&(r<0n)!==(b<0n)){q-=1n;r+=b;}
    return integer(op==='FloorDiv'?q:r);
  }
  const builtin=(name,fn,min,max=min)=>({kind:'builtin',name,fn,min,max});
  function moduleValue(name,packageFlag=false){return {kind:'module',name,package:packageFlag,values:new Map()};}
  const dev=moduleValue('devtool'), importlib=moduleValue('importlib');
  function readFile(path){need(typeof path==='string'&&validPath(path),'PYTHON_FILE_PATH_REFUSED');need(files.has(path),'PYTHON_FILE_UNDECLARED');return bytes(files.get(path));}
  dev.values.set('read_bytes',builtin('read_bytes',readFile,1));
  dev.values.set('read_text',builtin('read_text',path=>{const b=readFile(path);need(b.every(x=>x<128),'PYTHON_TEXT_REQUIRED');return string(b.toString('ascii'));},1));
  dev.values.set('emit',builtin('emit',v=>{const b=typeof v==='string'?Buffer.from(string(v),'ascii'):bytes(v);charge(1+Math.ceil(b.length/64));for(const x of b)emit(x);return null;},1));
  dev.values.set('emit_byte',builtin('emit_byte',v=>{const n=num(v);need(n>=0n&&n<=255n,'OUTPUT_BYTE_RANGE');charge(1);emit(Number(n));return null;},1));
  dev.values.set('clock_ns',builtin('clock_ns',()=>{charge(1);return integer(clock(false));},0));
  dev.values.set('entropy_u32',builtin('entropy_u32',()=>{charge(1);return BigInt(entropy()>>>0);},0));
  importlib.values.set('import_module',builtin('import_module',(name,pkg)=>{
    need(typeof name==='string','PYTHON_IMPORT_NAME_REFUSED');
    if(name.startsWith('.')){const m=/^\.+/.exec(name),tail=name.slice(m[0].length);need(!tail||validModule(tail),'PYTHON_IMPORT_NAME_REFUSED');return load(resolveRelative(tail,m[0].length,pkg));}
    return load(name);
  },1,2));
  cache.set('devtool',dev);cache.set('importlib',importlib);
  builtins.set('len',builtin('len',v=>BigInt(length(v)),1));
  builtins.set('range',builtin('range',(...args)=>{
    let start=args.length===1?0n:num(args[0]),stop=num(args.length===1?args[0]:args[1]),step=args.length===3?num(args[2]):1n;
    need(step!==0n,'PYTHON_RANGE_STEP');let n=step>0n?(stop<=start?0n:1n+(stop-start-1n)/step):(stop>=start?0n:1n+(start-stop-1n)/(-step));
    need(n<=BigInt(MAX_FUEL),'PYTHON_RANGE_LIMIT');return {kind:'range',start,step,length:Number(n)};
  },1,3));
  builtins.set('int',builtin('int',v=>{if(isInt(v))return num(v);need(typeof v==='string'&&v.length<=64&&/^\s*[+-]?[0-9]+\s*$/.test(v),'PYTHON_INT_CONVERSION');return integer(BigInt(v.trim()));},1));
  builtins.set('str',builtin('str',v=>{if(typeof v==='string')return v;need(isInt(v)||v===null,'PYTHON_STR_CONVERSION');return string(v===null?'None':typeof v==='boolean'?(v?'True':'False'):v.toString());},1));
  builtins.set('bool',builtin('bool',truth,1));
  function lookup(env,name){
    if(env.locals.has(name))return env.locals.get(name);
    need(!env.localNames?.has(name),'PYTHON_UNBOUND_LOCAL');
    if(env.globals.has(name))return env.globals.get(name);
    need(builtins.has(name),'PYTHON_NAME_UNDECLARED');return builtins.get(name);
  }
  function attr(v,name){need(tag(v,'module'),'PYTHON_ATTRIBUTE_REFUSED');need(v.values.has(name),'PYTHON_MODULE_ATTRIBUTE_MISSING');return v.values.get(name);}
  function validModule(name){return typeof name==='string'&&name.length<=128&&name.split('.').length<=8&&name.split('.').every(p=>/^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(p)&&!p.includes('__'));}
  function resolveRelative(name,level,pkg){
    need(validModule(pkg)&&Number.isInteger(level)&&level>0,'PYTHON_RELATIVE_IMPORT_REFUSED');
    const parts=pkg.split('.');need(level<=parts.length,'PYTHON_RELATIVE_IMPORT_REFUSED');
    return parts.slice(0,parts.length-level+1).join('.')+(name?'.'+name:'');
  }
  function load(name){
    need(validModule(name),'PYTHON_IMPORT_NAME_REFUSED');charge(1);
    if(cache.has(name))return cache.get(name); // Python's partially initialized module semantics
    need(Object.hasOwn(programs.modules,name),'PYTHON_IMPORT_UNDECLARED');const module=programs.modules[name];
    need(Object.hasOwn(module,'ir'),'PYTHON_IMPORTED_SOURCE_REFUSED:'+String(module.refusal));
    need(++imports<=32,'PYTHON_IMPORT_DEPTH');
    try{
      const split=name.lastIndexOf('.');let parent=null;
      if(split!==-1){parent=load(name.slice(0,split));need(parent.package,'PYTHON_PACKAGE_REQUIRED');}
      // Parent initialization may itself have loaded this child.
      if(cache.has(name))return cache.get(name);
      const v=moduleValue(name,module.package);cache.set(name,v);
      const pkg=module.package?name:split===-1?null:name.slice(0,split);
      block(module.ir[1],{locals:v.values,globals:v.values,localNames:null,package:pkg},false);
      if(parent)parent.values.set(name.slice(split+1),v);
      return v;
    }finally{imports--;}
  }
  function fromAttr(v,name){
    if(v.values.has(name))return v.values.get(name);
    if(v.package&&Object.hasOwn(programs.modules,v.name+'.'+name))return load(v.name+'.'+name);
    return attr(v,name);
  }
  function invoke(fn,args){
    charge(1);need(++calls<=32,'PYTHON_CALL_DEPTH');
    try{
      if(tag(fn,'builtin')){need(args.length>=fn.min&&args.length<=fn.max,'PYTHON_ARGUMENT_COUNT');return fn.fn(...args);}
      need(tag(fn,'function')&&args.length===fn.args.length,'PYTHON_CALL_REFUSED');
      const env={locals:new Map(fn.args.map((n,i)=>[n,args[i]])),globals:fn.globals,localNames:new Set(fn.localNames),package:fn.package};
      const result=block(fn.body,env,true);return result?.kind===returned?result.value:null;
    }finally{calls--;}
  }
  function expr(n,env){
    charge(1);
    switch(n[0]){
      case 'literal':return typeof n[1]==='string'?string(n[1]):n[1];
      case 'integer':return integer(BigInt(n[1]));case 'bytes':return bytes(hex(n[1],MAX_VALUE));
      case 'name':return lookup(env,n[1]);case 'attribute':return attr(expr(n[1],env),n[2]);
      case 'index':return item(expr(n[1],env),expr(n[2],env));case 'tuple':return tuple(n[1].map(x=>expr(x,env)));
      case 'call':return invoke(expr(n[1],env),n[2].map(x=>expr(x,env)));
      case 'binary':return binary(n[1],expr(n[2],env),expr(n[3],env));
      case 'unary':{const v=expr(n[2],env);return n[1]==='Not'?!truth(v):integer(n[1]==='USub'?-num(v):num(v));}
      case 'boolean':{let v;for(const x of n[2]){v=expr(x,env);if(n[1]==='And'?!truth(v):truth(v))break;}return v;}
      case 'compare':{let a=expr(n[1],env);for(let i=0;i<n[2].length;i++){const b=expr(n[3][i],env);if(!compare(n[2][i],a,b))return false;a=b;}return true;}
      case 'choose':return expr(truth(expr(n[1],env))?n[2]:n[3],env);
      default:throw new Error('PYTHON_EXPRESSION_REFUSED');
    }
  }
  function block(nodes,env,inFunction){
    for(const n of nodes){
      charge(1);let result;
      switch(n[0]){
        case 'assign':env.locals.set(n[1],expr(n[2],env));break;
        case 'expression':expr(n[1],env);break;
        case 'return':need(inFunction,'PYTHON_RETURN_OUTSIDE_FUNCTION');return {kind:returned,value:expr(n[1],env)};
        case 'if':result=block(truth(expr(n[1],env))?n[2]:n[3],env,inFunction);break;
        case 'while':while(truth(expr(n[1],env))){charge(1);result=block(n[2],env,inFunction);if(result)return result;}break;
        case 'for':{const seq=expr(n[2],env);const size=length(seq);for(let i=0;i<size;i++){charge(1);env.locals.set(n[1],item(seq,BigInt(i)));result=block(n[3],env,inFunction);if(result)return result;}break;}
        case 'assert':if(!truth(expr(n[1],env)))throw assertion;break;
        case 'pass':break;
        case 'import':for(const [name,alias] of n[1]){const v=load(name),root=name.split('.')[0];env.locals.set(alias||root,alias?v:load(root));}break;
        case 'from':{const v=load(n[2]?resolveRelative(n[1],n[2],env.package):n[1]);for(const [name,alias] of n[3])env.locals.set(alias,fromAttr(v,name));break;}
        case 'function':need(!inFunction,'PYTHON_NESTED_FUNCTION_REFUSED');env.locals.set(n[1],{kind:'function',args:n[2],localNames:n[3],body:n[4],globals:env.globals,package:env.package});break;
        default:throw new Error('PYTHON_STATEMENT_REFUSED');
      }
      if(result)return result;
    }
    return null;
  }
  const globals=new Map();
  try{block(programs.entry[1],{locals:globals,globals,localNames:null,package:null},false);
    const fn=globals.get('qualify');need(tag(fn,'function'),'PYTHON_QUALIFY_REQUIRED');const status=invoke(fn,[]);
    need(isInt(status)&&num(status)>=0n&&num(status)<=255n,'RESULT_RANGE');return Number(num(status));
  }catch(e){if(e===assertion)return 1;throw e;}
}
