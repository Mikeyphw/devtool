// Closed CommonJS source subset. Only the Node executable's embedded parser
// is used; guest source is NEVER passed to eval, Function, vm, or host require.
function closedJavaScriptParser(){
  const id='internal/deps/acorn/acorn/dist/acorn';
  need(Object.hasOwn(process.binding('natives'),id),'JS_EMBEDDED_PARSER_UNAVAILABLE');
  need(require.resolve(id)===id,'JS_EMBEDDED_PARSER_UNAVAILABLE');
  const parser=require(id);
  need(typeof parser.parse==='function','JS_EMBEDDED_PARSER_UNAVAILABLE');
  return parser;
}
function runClosedJavaScript(entry, mapping, slots, parser, charge, emit, clock, entropy){
  const MAX_VALUE=65536, MIN_BIG=-(1n<<63n), MAX_BIG=(1n<<63n)-1n;
  const files=new Map(slots.map(s=>[s.name.toString('ascii'),s.data]));
  const cache=new Map(), compiled=new Map();
  const assertion=Symbol('js-assertion'), returnTag=Symbol('js-return'), breakTag=Symbol('js-break'), continueTag=Symbol('js-continue');
  let calls=0, imports=0, irSize=0;
  const identifier=s=>typeof s==='string'&&/^[A-Za-z_$][A-Za-z0-9_$]{0,63}$/.test(s);
  const forbiddenKey=s=>['__proto__','prototype','constructor','caller','callee','arguments','toString','valueOf','hasOwnProperty','isPrototypeOf','propertyIsEnumerable','toLocaleString','__defineGetter__','__defineSetter__','__lookupGetter__','__lookupSetter__'].includes(s);
  const property=s=>{need(typeof s==='string'&&s.length<=128&&/^[\x20-\x7e]+$/.test(s)&&!forbiddenKey(s),'JS_PROPERTY_REFUSED');return s;};
  const name=n=>{need(n?.type==='Identifier'&&identifier(n.name),'JS_IDENTIFIER_REFUSED');return n.name;};
  const tag=(v,k)=>v!==null&&typeof v==='object'&&v.kind===k;
  const number=v=>{need(typeof v==='number'&&Number.isSafeInteger(v),'JS_SAFE_INTEGER_REQUIRED');return v;};
  const big=v=>{need(typeof v==='bigint'&&v>=MIN_BIG&&v<=MAX_BIG,'JS_BIGINT_LIMIT');return v;};
  const text=v=>{need(typeof v==='string'&&v.length<=MAX_VALUE&&!/[^\x00-\x7f]/.test(v),'JS_TEXT_REQUIRED');charge(1+Math.ceil(v.length/64));return v;};
  const bytes=v=>{need(Buffer.isBuffer(v)&&v.length<=MAX_VALUE,'JS_BYTES_LIMIT');charge(1+Math.ceil(v.length/64));return v;};
  const obj=(entries=[],mutable=true)=>{need(entries.length<=256,'JS_OBJECT_LIMIT');charge(1+entries.length);return {kind:'object',values:new Map(entries),mutable};};
  const array=values=>{need(values.length<=1024,'JS_ARRAY_LIMIT');charge(1+values.length);return {kind:'array',values};};
  const seq=v=>typeof v==='string'||Buffer.isBuffer(v)||tag(v,'array');
  const len=v=>{need(seq(v),'JS_SEQUENCE_REQUIRED');return tag(v,'array')?v.values.length:v.length;};
  const truth=v=>v===undefined||v===null?false:typeof v==='boolean'?v:typeof v==='number'?v!==0:typeof v==='bigint'?v!==0n:typeof v==='string'?v.length!==0:true;
  const scalar=v=>v===undefined||v===null||['boolean','number','bigint','string'].includes(typeof v);
  const scalarText=v=>{need(scalar(v),'JS_COERCION_REFUSED');return String(v);};
  const key=v=>property(typeof v==='string'?v:typeof v==='number'||typeof v==='bigint'?String(v):'');
  const fn=(name,handler,min,max=min)=>({kind:'builtin',name,handler,min,max});
  function get(v,k){
    charge(1);k=key(k);
    if(tag(v,'object'))return v.values.get(k);
    if(seq(v)){if(k==='length')return len(v);if(/^(0|[1-9][0-9]{0,8})$/.test(k)){const i=Number(k);return i>=len(v)?undefined:tag(v,'array')?v.values[i]:v[i];}return undefined;}
    throw new Error('JS_PROPERTY_ACCESS_REFUSED');
  }
  function set(v,k,value){charge(1);k=key(k);need(tag(v,'object')&&v.mutable,'JS_PROPERTY_WRITE_REFUSED');need(v.values.has(k)||v.values.size<256,'JS_OBJECT_LIMIT');v.values.set(k,value);return value;}
  function binary(op,a,b){
    if(op==='==='||op==='!=='){
      if(typeof a==='string'&&typeof b==='string')charge(1+Math.ceil(Math.max(a.length,b.length)/64));
      const equal=a===b;return op==='==='?equal:!equal;
    }
    if(['<','<=','>','>='].includes(op)){
      need(typeof a===typeof b&&['string','number','bigint'].includes(typeof a),'JS_COMPARISON_REFUSED');
      if(typeof a==='string')charge(1+Math.ceil(Math.max(a.length,b.length)/64));
      return op==='<'?a<b:op==='<='?a<=b:op==='>'?a>b:a>=b;
    }
    if(op==='+'&&(typeof a==='string'||typeof b==='string')){a=scalarText(a);b=scalarText(b);need(a.length+b.length<=MAX_VALUE,'JS_TEXT_LIMIT');return text(a+b);}
    need(typeof a===typeof b&&(typeof a==='number'||typeof a==='bigint'),'JS_NUMERIC_TYPE_REFUSED');
    if(op==='/'||op==='%')need(b!==0&&b!==0n,'JS_DIVISION_ZERO');
    let result;
    switch(op){case '+':result=a+b;break;case '-':result=a-b;break;case '*':result=a*b;break;case '/':result=a/b;break;case '%':result=a%b;break;default:throw new Error('JS_OPERATOR_REFUSED');}
    return typeof result==='bigint'?big(result):number(result);
  }
  function environment(parent=null){return {parent,values:new Map()};}
  function declare(env,id,mutable){need(!env.values.has(id)&&env.values.size<256,'JS_BINDING_CONFLICT');env.values.set(id,{mutable,initialized:false,value:undefined});}
  function initialize(env,id,value){const binding=env.values.get(id);need(binding&&!binding.initialized,'JS_BINDING_INITIALIZATION');binding.value=value;binding.initialized=true;}
  function binding(env,id,optional=false){let depth=0;for(let cursor=env;cursor;cursor=cursor.parent){charge(1);need(++depth<=128,'JS_SCOPE_DEPTH');if(cursor.values.has(id)){const b=cursor.values.get(id);need(b.initialized,'JS_UNINITIALIZED_BINDING');return b;}}need(optional,'JS_NAME_UNDECLARED');return null;}
  function bind(env,id,value,mutable=false){declare(env,id,mutable);initialize(env,id,value);}
  function reference(n,env){
    if(n[0]==='name'){const b=binding(env,n[1]);return {get:()=>b.value,set:v=>{need(b.mutable,'JS_CONST_ASSIGNMENT');b.value=v;return v;}};}
    need(n[0]==='member','JS_ASSIGNMENT_REFUSED');const v=expr(n[1],env),k=expr(n[2],env);return {get:()=>get(v,k),set:value=>set(v,k,value)};
  }
  function parse(source){
    need(Buffer.isBuffer(source)&&source.length>0&&source.length<=MAX_VALUE&&source.every(x=>x<128),'JS_SOURCE_LIMIT');
    charge(1+Math.ceil(source.length/64));
    let tree;
    try{tree=parser.parse('"use strict";\n'+source.toString('ascii'),{ecmaVersion:2022,sourceType:'script'});}catch(e){throw new Error('JS_SOURCE_INVALID');}
    let nodes=0;
    function lower(n,depth=0){
      need(n&&++nodes<=20000&&depth<=48,'JS_AST_LIMIT');
      const x=v=>lower(v,depth+1), xs=v=>v.map(x);
      function functionNode(n){
        need(!n.async&&!n.generator&&n.params.length<=16,'JS_FUNCTION_SIGNATURE_REFUSED');const args=n.params.map(name);
        need(new Set(args).size===args.length,'JS_FUNCTION_SIGNATURE_REFUSED');
        return [args,n.body.type==='BlockStatement'?xs(n.body.body):[['return',x(n.body)]]];
      }
      switch(n.type){
        case 'Program':return ['block',xs(n.body)];
        case 'BlockStatement':return ['block',xs(n.body)];
        case 'Literal':
          if(n.bigint!==undefined){big(BigInt(n.bigint));return ['bigint',String(BigInt(n.bigint))];}
          need(n.value===null||typeof n.value==='boolean'||typeof n.value==='number'&&Number.isSafeInteger(n.value)||typeof n.value==='string'&&n.value.length<=MAX_VALUE&&!/[^\x00-\x7f]/.test(n.value),'JS_LITERAL_REFUSED');
          return ['literal',n.value];
        case 'Identifier':return ['name',name(n)];
        case 'MemberExpression':need(!n.optional,'JS_OPTIONAL_CHAIN_REFUSED');return ['member',x(n.object),n.computed?x(n.property):['literal',property(name(n.property))]];
        case 'ArrayExpression':need(n.elements.length<=1024&&n.elements.every(Boolean),'JS_ARRAY_LIMIT');return ['array',xs(n.elements)];
        case 'ObjectExpression':{
          need(n.properties.length<=256,'JS_OBJECT_LIMIT');const keys=new Set();
          return ['object',n.properties.map(p=>{need(p.type==='Property'&&p.kind==='init'&&!p.computed&&!p.method,'JS_OBJECT_PROPERTY_REFUSED');const k=property(p.key.type==='Identifier'?name(p.key):String(p.key.value));need(!keys.has(k),'JS_OBJECT_PROPERTY_CONFLICT');keys.add(k);return [k,x(p.value)];})];}
        case 'FunctionDeclaration':return ['declare-function',name(n.id),...functionNode(n)];
        case 'FunctionExpression':case 'ArrowFunctionExpression':return ['function',n.id?name(n.id):null,...functionNode(n)];
        case 'CallExpression':need(!n.optional&&n.arguments.length<=16,'JS_ARGUMENT_LIMIT');return ['call',x(n.callee),xs(n.arguments)];
        case 'BinaryExpression':need(['+','-','*','/','%','===','!==','<','<=','>','>='].includes(n.operator),'JS_OPERATOR_REFUSED');return ['binary',n.operator,x(n.left),x(n.right)];
        case 'LogicalExpression':need(['&&','||','??'].includes(n.operator),'JS_OPERATOR_REFUSED');return ['logical',n.operator,x(n.left),x(n.right)];
        case 'UnaryExpression':need(['!','+','-','typeof','void'].includes(n.operator),'JS_OPERATOR_REFUSED');return ['unary',n.operator,x(n.argument)];
        case 'ConditionalExpression':return ['choose',x(n.test),x(n.consequent),x(n.alternate)];
        case 'AssignmentExpression':need(['=','+=','-=','*=','/=','%='].includes(n.operator),'JS_ASSIGNMENT_REFUSED');return ['assign',n.operator,x(n.left),x(n.right)];
        case 'UpdateExpression':need(['++','--'].includes(n.operator),'JS_OPERATOR_REFUSED');return ['update',n.operator,n.prefix,x(n.argument)];
        case 'VariableDeclaration':need(n.kind==='const'||n.kind==='let','JS_DECLARATION_REFUSED');return ['declare',n.kind,n.declarations.map(d=>[name(d.id),d.init?x(d.init):null])];
        case 'ExpressionStatement':return ['expression',x(n.expression)];
        case 'ReturnStatement':return ['return',n.argument?x(n.argument):null];
        case 'IfStatement':return ['if',x(n.test),x(n.consequent),n.alternate?x(n.alternate):null];
        case 'WhileStatement':return ['while',x(n.test),x(n.body)];
        case 'ForOfStatement':need(!n.await&&n.left.type==='VariableDeclaration'&&['let','const'].includes(n.left.kind)&&n.left.declarations.length===1&&!n.left.declarations[0].init,'JS_FOR_OF_REFUSED');return ['for-of',n.left.kind,name(n.left.declarations[0].id),x(n.right),x(n.body)];
        case 'BreakStatement':need(!n.label,'JS_LABEL_REFUSED');return ['break'];
        case 'ContinueStatement':need(!n.label,'JS_LABEL_REFUSED');return ['continue'];
        case 'EmptyStatement':return ['pass'];
        default:throw new Error('JS_SYNTAX_UNSUPPORTED:'+n.type);
      }
    }
    const ir=lower(tree);charge(1+nodes);irSize+=Buffer.byteLength(JSON.stringify(ir));need(irSize<=2*1024*1024,'JS_PROGRAM_LIMIT');return ir;
  }
  const globals=environment();
  bind(globals,'undefined',undefined);
  bind(globals,'String',fn('String',v=>text(scalarText(v)),1));
  bind(globals,'Boolean',fn('Boolean',truth,1));
  bind(globals,'Number',fn('Number',v=>{need(scalar(v),'JS_COERCION_REFUSED');return number(Number(v));},1));
  const dev=obj([],false);
  function readFile(path){need(typeof path==='string'&&validPath(path),'JS_FILE_PATH_REFUSED');need(files.has(path),'JS_FILE_UNDECLARED');const data=files.get(path);need(data.length<=MAX_VALUE,'JS_BYTES_LIMIT');return bytes(Buffer.from(data));}
  dev.values.set('readBytes',fn('readBytes',readFile,1));
  dev.values.set('readText',fn('readText',path=>{const b=readFile(path);need(b.every(x=>x<128),'JS_TEXT_REQUIRED');return text(b.toString('ascii'));},1));
  dev.values.set('emit',fn('emit',v=>{const b=typeof v==='string'?Buffer.from(text(v),'ascii'):bytes(v);charge(1+Math.ceil(b.length/64));for(const c of b)emit(c);},1));
  dev.values.set('emitByte',fn('emitByte',v=>{const n=number(v);need(n>=0&&n<=255,'OUTPUT_BYTE_RANGE');charge(1);emit(n);},1));
  dev.values.set('clockNs',fn('clockNs',()=>{charge(1);return big(clock(false));},0));
  dev.values.set('entropyU32',fn('entropyU32',()=>{charge(1);return entropy()>>>0;},0));
  dev.values.set('assert',fn('assert',value=>{if(!truth(value))throw assertion;},1));
  function resolve(request,from){
    need(typeof request==='string'&&request.length>0&&request.length<=128&&/^[A-Za-z0-9_./-]+$/.test(request),'JS_IMPORT_NAME_REFUSED');charge(1);
    if(request==='devtool')return request;
    if(request.startsWith('./')||request.startsWith('../')){
      const parts=from.split('/').slice(0,-1);
      for(const part of request.split('/')){need(part.length>0,'JS_IMPORT_NAME_REFUSED');if(part==='.')continue;if(part==='..'){need(parts.length>0,'JS_IMPORT_PATH_ESCAPE');parts.pop();}else parts.push(part);}
      request=parts.join('/');
    }
    need(validPath(request),'JS_IMPORT_NAME_REFUSED');return request;
  }
  function load(request,from){
    const id=resolve(request,from);if(request==='devtool')return dev;
    if(cache.has(id))return get(cache.get(id),'exports');
    need(Object.hasOwn(mapping,id)&&files.has(mapping[id]),'JS_IMPORT_UNDECLARED');
    return moduleRun(id,files.get(mapping[id]));
  }
  function moduleRun(id,source){
    need(++imports<=32,'JS_IMPORT_DEPTH');charge(1);
    try{
      const ir=parse(source);compiled.set(id,ir);
      const exports=obj(),module=obj([['exports',exports]]);cache.set(id,module);
      const env=environment(globals);bind(env,'module',module);bind(env,'exports',exports,true);
      bind(env,'require',fn('require',request=>load(request,id),1));
      const signal=block(ir[1],env);need(!signal,'JS_TOP_LEVEL_CONTROL');
      return get(module,'exports');
    }finally{imports--;}
  }
  function userFunction(id,args,body,env){
    if(id===null)return {kind:'function',args,body,env};
    const inner=environment(env),value={kind:'function',args,body,env:inner};bind(inner,id,value);return value;
  }
  function invoke(value,args){
    charge(1);need(++calls<=32,'JS_CALL_DEPTH');
    try{
      if(tag(value,'builtin')){need(args.length>=value.min&&args.length<=value.max,'JS_ARGUMENT_COUNT');return value.handler(...args);}
      need(tag(value,'function'),'JS_CALL_REFUSED');
      const env=environment(value.env);for(let i=0;i<value.args.length;i++)bind(env,value.args[i],args[i],true);
      const signal=block(value.body,env);need(!signal||signal.kind===returnTag,'JS_FUNCTION_CONTROL');return signal?.value;
    }finally{calls--;}
  }
  function expr(n,env){
    charge(1);
    switch(n[0]){
      case 'literal':return typeof n[1]==='string'?text(n[1]):n[1];case 'bigint':return big(BigInt(n[1]));
      case 'name':return binding(env,n[1]).value;case 'member':return reference(n,env).get();
      case 'array':return array(n[1].map(x=>expr(x,env)));case 'object':return obj(n[1].map(([k,x])=>[k,expr(x,env)]));
      case 'function':return userFunction(n[1],n[2],n[3],env);
      case 'call':return invoke(expr(n[1],env),n[2].map(x=>expr(x,env)));
      case 'binary':return binary(n[1],expr(n[2],env),expr(n[3],env));
      case 'logical':{const v=expr(n[2],env);return (n[1]==='&&'?truth(v):n[1]==='||'?!truth(v):v===null||v===undefined)?expr(n[3],env):v;}
      case 'choose':return expr(truth(expr(n[1],env))?n[2]:n[3],env);
      case 'unary':{
        if(n[1]==='typeof'&&n[2][0]==='name'&&!binding(env,n[2][1],true))return 'undefined';
        const v=expr(n[2],env);
        if(n[1]==='!')return !truth(v);if(n[1]==='void')return undefined;
        if(n[1]==='typeof')return tag(v,'function')||tag(v,'builtin')?'function':typeof v;
        if(n[1]==='+'){need(typeof v!=='bigint'&&scalar(v),'JS_COERCION_REFUSED');return number(Number(v));}
        if(typeof v==='bigint')return big(-v);need(scalar(v),'JS_COERCION_REFUSED');return number(-Number(v));}
      case 'assign':{const ref=reference(n[2],env);const old=n[1]==='='?undefined:ref.get();const value=expr(n[3],env);return ref.set(n[1]==='='?value:binary(n[1][0],old,value));}
      case 'update':{const ref=reference(n[3],env),old=ref.get();need(typeof old==='number'||typeof old==='bigint','JS_NUMERIC_TYPE_REFUSED');const value=binary(n[1][0],old,typeof old==='bigint'?1n:1);ref.set(value);return n[2]?value:old;}
      default:throw new Error('JS_EXPRESSION_REFUSED');
    }
  }
  function statement(n,env){
    charge(1);
    switch(n[0]){
      case 'block':return block(n[1],environment(env));case 'expression':expr(n[1],env);break;
      case 'declare':for(const [id,value] of n[2])initialize(env,id,value?expr(value,env):undefined);break;
      case 'declare-function':case 'pass':break;
      case 'return':return {kind:returnTag,value:n[1]?expr(n[1],env):undefined};
      case 'break':return {kind:breakTag};case 'continue':return {kind:continueTag};
      case 'if':return truth(expr(n[1],env))?statement(n[2],env):n[3]?statement(n[3],env):null;
      case 'while':while(truth(expr(n[1],env))){charge(1);const result=statement(n[2],env);if(result?.kind===breakTag)break;if(result&&result.kind!==continueTag)return result;}break;
      case 'for-of':{const v=expr(n[3],env);for(let i=0;i<len(v);i++){charge(1);const iteration=environment(env);bind(iteration,n[2],get(v,String(i)),n[1]==='let');const result=statement(n[4],iteration);if(result?.kind===breakTag)break;if(result&&result.kind!==continueTag)return result;}break;}
      default:throw new Error('JS_STATEMENT_REFUSED');
    }
    return null;
  }
  function block(nodes,env){
    for(const n of nodes){charge(1);if(n[0]==='declare')for(const [id] of n[2])declare(env,id,n[1]==='let');else if(n[0]==='declare-function')declare(env,n[1],true);}
    for(const n of nodes)if(n[0]==='declare-function')initialize(env,n[1],userFunction(null,n[2],n[3],env));
    for(const n of nodes){const result=statement(n,env);if(result)return result;}return null;
  }
  let status;
  try{const exported=moduleRun('$entry',entry);const qualify=tag(exported,'function')?exported:get(exported,'qualify');need(tag(qualify,'function')&&qualify.args.length===0,'JS_QUALIFY_REQUIRED');status=invoke(qualify,[]);need(typeof status==='number'&&Number.isInteger(status)&&status>=0&&status<=255,'RESULT_RANGE');}
  catch(e){if(e===assertion)status=1;else throw e;}
  const code=Buffer.from(JSON.stringify([...compiled].sort((a,b)=>a[0]<b[0]?-1:a[0]>b[0]?1:0)),'utf8');
  return {status,code};
}
